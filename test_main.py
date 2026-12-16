"""Tests for main.py: protocol, determinism and PnL on synthetic hourly bars.

Runs the real entrypoint (python3 -P -s main.py) as a subprocess and plays
the bars-replay/v1 protocol at it: hello, one batch per bar (all seven
symbols, one bar each), done. Fills follow the harness model: orders
decided on bar k fill at bar k+1's open, 10 bps fee, 5 bps modelled
slippage, constant-product impact against the bar's open depth.
Standard library only; run with:

    python3 -m unittest test_main -v
"""

import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MAIN = os.path.join(HERE, "main.py")

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
START_PRICE = 150_000_000  # $150.00 at price_scale 6
CAPITAL = 10_000_000_000  # 10,000 USDC in quote units
MIN_NOTIONAL = 1_000_000  # 1 USDC in quote units
DEPTH = 20_000_000_000_000  # 20,000,000 USDC of pool depth per hop
FEE_BPS = 10
SLIP_BPS = 5


def make_hello():
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "1",
        "symbols": [
            {"symbol": s, "mint": "So11111111111111111111111111111111111111112",
             "price_scale": 6, "qty_scale": 9}
            for s in SYMBOLS
        ],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(CAPITAL)},
        "bar_interval": "1h",
        "first_close_ms": 1765852800000,
        "caps": {
            "max_open_positions": 10,
            "max_orders_per_bar": 16,
            "max_weight_bps": 2500,
            "shorts": False,
            "leverage": False,
        },
        "fees": {
            "fee_bps": FEE_BPS,
            "slippage_bps": SLIP_BPS,
            "min_notional_quote_units": str(MIN_NOTIONAL),
        },
        "latency_bars": 1,
    }


def make_bars(kind, n=72):
    """Deterministic synthetic hourly bars per symbol: {symbol: [bars]}."""
    out = {}
    for idx, sym in enumerate(SYMBOLS):
        bars = []
        price = START_PRICE + idx * 1_000_000
        for i in range(n):
            o = price
            if kind == "up":
                c = o * 1008 // 1000
                if i % 2:
                    c = c * 999 // 1000
            elif kind == "down":
                c = o * 992 // 1000
                if i % 2:
                    c = c * 1001 // 1000
            elif kind == "chop":
                c = o * 1015 // 1000 if i % 2 == 0 else o * 985 // 1000
            else:  # flat
                c = o
            bars.append({
                "symbol": sym, "o": o, "h": max(o, c), "l": min(o, c),
                "c": c, "v": 1_000_000,
                "c_depth": [DEPTH, DEPTH],
            })
            price = c
        out[sym] = bars
    return out


class Replay:
    """Minimal bars-replay/v1 harness: drives main.py over synthetic bars."""

    def __init__(self, kind, n=72):
        self.bars = make_bars(kind, n)
        self.n = n
        self.proc = subprocess.Popen(
            [sys.executable, "-P", "-s", MAIN],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, cwd=HERE,
            env={**os.environ, "PYTHONHASHSEED": "0"},
        )
        self._send(make_hello())
        self.cash = CAPITAL
        self.positions = {}  # symbol -> [qty, cost]
        self.trades = 0
        self.pending = []  # orders decided on bar k, fill at bar k+1 open

    def _send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _read_reply(self):
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError("bot exited early: " + self.proc.stderr.read())
        return json.loads(line)

    def _fill_price(self, symbol, side, amount_quote=None, qty=None):
        bar = self.bars[symbol][self._bar_idx]
        depth = DEPTH
        if side == "buy":
            # open price with slippage + constant-product impact
            impact = amount_quote * 10_000 // depth if depth else 0
            return bar["o"] * (10_000 + SLIP_BPS + impact) // 10_000
        impact = (qty * bar["o"] // 10**9) * 10_000 // depth if depth else 0
        return bar["o"] * (10_000 - SLIP_BPS - impact) // 10_000

    def run(self):
        for k in range(self.n):
            self._bar_idx = k
            # Fills for orders decided on the previous bar land at this
            # bar's open, before the batch is sent, so the account the
            # batch carries already reflects them.
            fills = []
            for order in self.pending:
                sym = order["symbol"]
                if order["side"] == "buy":
                    spend = int(order["notional_quote_units"])
                    fee = spend * FEE_BPS // 10_000
                    px = self._fill_price(sym, "buy", spend - fee)
                    # qty at qty_scale 9, price at price_scale 6; an add
                    # accumulates onto the position already held.
                    qty = (spend - fee) * 10**9 // px
                    old_qty, old_cost = self.positions.get(sym, (0, 0))
                    self.positions[sym] = [old_qty + qty, old_cost + spend]
                    self.cash -= spend
                    fills.append({"symbol": sym, "side": "buy",
                                  "status": "filled"})
                else:
                    qty, cost = self.positions.pop(sym, (0, 0))
                    px = self._fill_price(sym, "sell", qty=qty)
                    proceeds = qty * px // 10**9
                    fee = proceeds * FEE_BPS // 10_000
                    self.cash += proceeds - fee
                    fills.append({"symbol": sym, "side": "sell",
                                  "status": "filled"})
                self.trades += 1
            self.pending = []
            batch = {"type": "batch", "seq": k, "t": 1765852800000 + k * 3600_000,
                     "bars": [self.bars[s][k] for s in SYMBOLS],
                     "fills": fills, "account": self._account()}
            self._send(batch)
            reply = self._read_reply()
            self.assert_reply(reply, k)
            for order in reply.get("orders", []):
                self.pending.append(order)
        self._send({"type": "done", "seq": self.n,
                    "account": self._account()})
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        return self

    def _account(self):
        equity = self.cash
        positions = []
        for sym, (qty, cost) in self.positions.items():
            px = self.bars[sym][self._bar_idx]["c"] if hasattr(self, "_bar_idx") else START_PRICE
            value = qty * px // 10**9
            equity += value
            positions.append({"symbol": sym, "qty": str(qty),
                              "cost_quote_units": str(cost)})
        return {"cash_quote_units": str(self.cash),
                "equity_quote_units": str(equity),
                "positions": positions}

    def assert_reply(self, reply, seq):
        assert reply["type"] == "reply" and reply["seq"] == seq, reply
        assert len(reply.get("orders", [])) <= 16
        for o in reply.get("orders", []):
            assert o["side"] in ("buy", "sell")
            assert o["symbol"] in SYMBOLS
            assert 0 <= o["max_slippage_bps"] <= 10_000

    def pnl(self):
        return (self._account()["equity_quote_units"] and
                int(self._account()["equity_quote_units"]) - CAPITAL)


class TestBot(unittest.TestCase):
    def test_uptrend_trades_and_profits(self):
        r = Replay("up").run()
        self.assertGreater(r.trades, 0)
        self.assertGreater(r.pnl(), 0)

    def test_downtrend_sits_out_or_loses_little(self):
        r = Replay("down").run()
        # In a steady downtrend the bot must not bleed like buy-and-hold
        # (-8% of capital); a small loss from a few stopped-out tries is ok.
        self.assertGreater(r.pnl(), -CAPITAL * 5 // 100)

    def test_flat_makes_no_trades(self):
        r = Replay("flat").run()
        self.assertEqual(r.trades, 0)
        self.assertEqual(r.pnl(), 0)

    def test_chop_does_not_blow_up(self):
        r = Replay("chop").run()
        self.assertGreater(r.pnl(), -CAPITAL * 5 // 100)

    def test_deterministic(self):
        a = Replay("chop").run()
        b = Replay("chop").run()
        self.assertEqual(a.pnl(), b.pnl())
        self.assertEqual(a.trades, b.trades)


if __name__ == "__main__":
    unittest.main()
