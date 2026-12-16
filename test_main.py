"""Tests for main.py: entries, exits and determinism on synthetic bars.

Drives on_batch in-process through makefun_bars.BarsState: a hello, then
one batch per bar. Positions are injected straight into the batch
account wherever an exit is under test, which is exactly what the
harness reports after a fill. Standard library only; run with:

    python3 -m unittest test_main -v
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars
import main

CAPITAL = 10_000_000_000
PRICE = 100_000_000
MIN_NOTIONAL = 1_000_000
DEPTH = 20_000_000_000_000


def _hello(seed, symbols=("SOL", "WIF")):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": seed,
        "symbols": [
            {
                "symbol": s,
                "mint": "So11111111111111111111111111111111111111112",
                "price_scale": 6,
                "qty_scale": 6,
            }
            for s in symbols
        ],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(CAPITAL)},
        "bar_interval": "1h",
        "first_close_ms": 1765852800000,
        "caps": {
            "max_open_positions": 10,
            "max_orders_per_bar": 16,
            "max_weight_bps": 2500,
        },
        "fees": {
            "fee_bps": 10,
            "slippage_bps": 5,
            "min_notional_quote_units": str(MIN_NOTIONAL),
        },
        "warmup_bars": 0,
    }


def _bar(symbol, seq, open_px, close_px):
    return {
        "symbol": symbol,
        "t": 1765852800000 + seq * 3600_000,
        "o": str(open_px),
        "h": str(max(open_px, close_px)),
        "l": str(min(open_px, close_px)),
        "c": str(close_px),
        "v": None,
        "o_depth": [str(DEPTH)],
        "c_depth": [str(DEPTH)],
    }


class _Feed:
    """A tiny bars feed: builds batches and hands them to on_batch."""

    def __init__(self, seed="7", symbols=("SOL", "WIF")):
        self.symbols = symbols
        self.state = makefun_bars.BarsState(_hello(seed, symbols))
        main.on_hello(self.state)
        self.seq = -1
        self.cash = CAPITAL
        self.held = {}

    def _equity(self, closes):
        total = self.cash
        for symbol, (qty, _cost) in self.held.items():
            total += qty * closes[symbol] // 1_000_000
        return total

    def step(self, closes, opens=None, positions=None, fills=None):
        """Feed one batch; closes maps symbol -> close, opens -> open."""
        self.seq += 1
        opens = opens or closes
        if positions is not None:
            self.held = dict(positions)
        bars = [
            _bar(symbol, self.seq, opens[symbol], closes[symbol])
            for symbol in self.symbols
        ]
        account = {
            "cash_quote_units": str(self.cash),
            "equity_quote_units": str(self._equity(closes)),
            "positions": [
                {
                    "symbol": symbol,
                    "qty": str(qty),
                    "cost_quote_units": str(cost),
                }
                for symbol, (qty, cost) in self.held.items()
            ],
        }
        batch = {
            "type": "batch",
            "seq": self.seq,
            "t": 1765852800000 + self.seq * 3600_000,
            "bars": bars,
            "fills": fills or [],
            "account": account,
        }
        self.state.apply_batch(batch)
        return main.on_batch(self.state, batch)


def _walk(start, step_bps, count):
    """A staircase of (open, close) pairs rising or falling step_bps a bar."""
    out = []
    price = start
    for _ in range(count):
        close = price * (10_000 + step_bps) // 10_000
        out.append((price, close))
        price = close
    return out


class TestBot(unittest.TestCase):
    def test_uptrend_buys_then_stop_exits(self):
        feed = _Feed()
        buys = []
        for open_px, close_px in _walk(PRICE, 150, 12):
            bars = {"SOL": close_px, "WIF": close_px}
            opens = {"SOL": open_px, "WIF": open_px}
            buys += feed.step(bars, opens)
        self.assertTrue(
            any(o["side"] == "buy" for o in buys),
            "a steady climb should open a position",
        )
        self.assertTrue(
            all(o["side"] == "buy" for o in buys),
            "no exit should fire while the climb is unbroken",
        )
        crash = feed.step(
            {"SOL": 90_000_000, "WIF": 115_000_000},
            {"SOL": 115_000_000, "WIF": 115_000_000},
            positions={"SOL": (7_000_000, 700_000_000)},
        )
        sells = [o for o in crash if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["symbol"], "SOL")
        self.assertEqual(sells[0]["qty"], 7_000_000)

    def test_downtrend_buys_nothing(self):
        feed = _Feed()
        seen_buys = []
        for open_px, close_px in _walk(PRICE, -100, 14):
            bars = {"SOL": close_px, "WIF": close_px}
            opens = {"SOL": open_px, "WIF": open_px}
            seen_buys += [
                o for o in feed.step(bars, opens) if o["side"] == "buy"
            ]
        self.assertEqual(seen_buys, [], "a steady fall is no breakout")
        reply = feed.step(
            {"SOL": 85_000_000, "WIF": 85_000_000},
            {"SOL": 86_000_000, "WIF": 86_000_000},
            positions={"SOL": (7_000_000, 700_000_000)},
        )
        self.assertEqual(len(reply), 1)
        self.assertEqual(reply[0]["side"], "sell")

    def test_chop_buys_nothing(self):
        feed = _Feed()
        orders = []
        price = PRICE
        for i in range(20):
            close = price * 10_004 // 10_000 if i % 2 == 0 else price * 9_996 // 10_000
            bars = {"SOL": close, "WIF": close}
            opens = {"SOL": price, "WIF": price}
            orders += feed.step(bars, opens)
            price = close
        self.assertEqual(orders, [], "sideways chop must not trigger a buy")

    def test_flat_buys_nothing(self):
        feed = _Feed()
        orders = []
        for _ in range(15):
            bars = {"SOL": PRICE, "WIF": PRICE}
            orders += feed.step(bars)
        self.assertEqual(orders, [], "a flat market must stay in cash")

    def test_determinism(self):
        def run_once():
            feed = _Feed(seed="11")
            replies = []
            series = _walk(PRICE, 150, 8) + _walk(112_000_000, -120, 6)
            series += _walk(104_000_000, 150, 6) + _walk(113_000_000, -100, 4)
            for open_px, close_px in series:
                bars = {"SOL": close_px, "WIF": close_px}
                opens = {"SOL": open_px, "WIF": open_px}
                replies.append(feed.step(bars, opens))
            return json.dumps(replies, sort_keys=True)

        self.assertEqual(run_once(), run_once())


if __name__ == "__main__":
    unittest.main()
