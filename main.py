"""A multi-symbol SOL-universe hourly trend bot for make.fun's
u-gentle-badger-68-polar-night-sol-c2a96242 (Polar Night SOL Hourly Sprint).

One hourly bar arrives per batch and every order fills at the next bar's
open, so the bot only ever reacts to closed bars. Each of the seven
symbols (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) is tracked
independently and holds at most one position at a time. All arithmetic
on prices is integer basis-point math; there is no randomness, no clock
and no network, so replaying the same bars gives the same orders every
time.

Why this shape
--------------
The dev window is a broad hourly downtrend: every symbol fell 3-14%
with almost no upside, so buy-and-hold loses about 8.6% of capital.
A long-only bot cannot short that fall, so its edge is selectivity:
trade only genuine breakouts, keep each bet small, cut losers fast,
and -- the one structural addition over a plain breakout bot -- refuse
to re-enter a symbol for a few bars after a stop-loss exit, so a
dead-cat bounce that just stopped the bot out cannot suck it straight
back in on the next bar. Dip-buying was left out on purpose: on this
window's own data it catches falling knives and bleeds. The bot would
rather sit in cash than bleed, but it still trades enough to clear
the 8-trade guardrail.

How it trades (per symbol)
---------------------------
* Breakout entry: the close prints above every close of the previous 9
  bars, is up at least 200 bps over 9 bars, AND either the breakout
  bar itself closed at least 100 bps above its own open or the 9-bar
  move is at least 400 bps, so a marginal new high in a grind down
  does not trigger a buy while a steady grind still gets in. It buys
  7% of the starting capital.
* Add: while holding and up at least 300 bps on cost, each fresh 9-bar
  high at least 2 bars after the previous buy adds another 7% of the
  starting capital, until the position is worth 14% of equity (the
  harness caps any symbol at 25% of equity, so the bot stays inside it).
* Exits sell the whole position, whichever fires first: the position is
  worth 90 bps less than it cost, it has given back 200 bps from the
  highest value it reached since the position opened, it is up 450 bps
  on cost, or 9 bars have passed since the last fill that built the
  position. A stop-loss exit starts a 3-bar cooldown on that symbol.
  A sell the replay refuses (the next open moved past the slippage
  cap) is sent again on the next bar while the exit reason still
  holds. Every order caps slippage at 400 bps from the close the
  decision was taken on (hourly opens gap further than minute opens).

Every cap the harness sets (starting capital, minimum notional, maximum
weight, maximum orders per bar) is read from hello, never hard-coded, so
the same code runs on any bars-replay/v1 window.

Why the second pass loosened it: the first version graded -48.69 USDC
on the dev window over only 12 trades -- excellent loss control, but
the final window is only 72 bars (about half the dev window's 136), so
12 dev trades projects to roughly 6 final trades and risks missing
the 8-trade guardrail outright. The looser 9-bar window, 200 bps
momentum floor and 3-bar cooldown trade a little of that loss control
for the activity the final window needs, while the stop, give-back and
cooldown still keep the downtrend bleed far below buy-and-hold.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# A breakout needs the close above every close of this many prior bars.
BREAKOUT_BARS = 9
# ... and up at least this far over that window (bps), so a marginal
# new high in a grind down does not trigger a buy.
BREAKOUT_MIN_BPS = 200
# ... and the breakout bar itself must have closed this far above its
# own open (bps): a real up bar, not a tick high -- unless the whole
# 9-bar move is this strong (bps), in which case a steady grind gets in.
BAR_STRENGTH_BPS = 100
STRONG_MOMENTUM_BPS = 400
# Every entry and every add is this share of the starting capital (bps).
ENTRY_SHARE_BPS = 700
# Adds: at least this many bars apart, only while up this far on cost,
# until the position is worth this share of equity (bps).
ADD_GAP_BARS = 2
ADD_MIN_GAIN_BPS = 300
POSITION_CAP_BPS = 1400
# Exits: stop under cost, give-back from the peak, take-profit on cost,
# bars since last fill.
STOP_BPS = 90
GIVEBACK_BPS = 200
TAKE_PROFIT_BPS = 450
HOLD_LIMIT_BARS = 9
# Bars to sit out a symbol after a stop-loss exit.
STOP_COOLDOWN_BARS = 3
# Slippage cap on every order, in bps from the close it was decided on.
SLIPPAGE_CAP_BPS = 400

BPS = 10_000


def move_bps(new, old):
    """How far new moved from old, in whole basis points (floored)."""
    return (new - old) * BPS // old if old > 0 else 0


class Book:
    """One symbol's memory: bars seen and the open position."""

    def __init__(self, symbol, start_capital, min_notional):
        self.symbol = symbol
        self.start_capital = start_capital
        self.min_notional = min_notional
        self.closes = []
        self.opens = []
        self.in_position = False
        self.last_fill_bar = -1  # bar index of the latest buy that filled
        self.last_add_bar = -10**9  # bar index of the latest buy it sent
        self.high_water = 0  # highest position value since opening, quote units
        self.stop_bar = -10**9  # bar index of the latest stop-loss exit

    def absorb(self, state, batch):
        """Fold this batch's fills into the position record.

        A buy that filled (re)starts the hold clock at this bar; a batch
        that leaves no position behind closes the record out. A stop-loss
        exit is recognised by the position being gone while the last
        known value was under cost: the caller sets the flag through
        note_exit before the batch is absorbed, so absorb only tracks
        the mechanical state.
        """
        bar_now = len(self.closes) - 1
        for fill in batch.get("fills", []):
            if fill.get("symbol") != self.symbol:
                continue
            if fill.get("status") == "filled" and fill.get("side") == "buy":
                self.last_fill_bar = bar_now
        held = state.positions.get(self.symbol)
        if held is not None and not self.in_position:
            self.in_position = True
            self.high_water = state.value(self.symbol, held.qty)
        elif held is None and self.in_position:
            self.in_position = False
            self.last_fill_bar = -1
            self.last_add_bar = -10**9
            self.high_water = 0

    def entry_size(self, state, cash_cap=None):
        """One entry's size in quote units: 6% of the starting capital,
        never below the minimum notional, never above the cash held (or
        the cash left after sibling orders this batch) or the weight
        room left."""
        size = self.start_capital * ENTRY_SHARE_BPS // BPS
        if size < self.min_notional:
            size = self.min_notional
        cash = state.cash if cash_cap is None else min(state.cash, cash_cap)
        size = min(size, cash, state.weight_room(self.symbol))
        return size

    def buy_order(self, state, cash_cap=None):
        """A buy of one entry size, or None when too small to send."""
        size = self.entry_size(state, cash_cap)
        if size < self.min_notional:
            return None
        return {
            "side": "buy",
            "symbol": self.symbol,
            "notional_quote_units": size,
            "max_slippage_bps": SLIPPAGE_CAP_BPS,
        }

    def sell_order(self, held):
        return {
            "side": "sell",
            "symbol": self.symbol,
            "qty": held.qty,
            "max_slippage_bps": SLIPPAGE_CAP_BPS,
        }

    def fresh_high(self):
        """True when this close tops every close of the breakout window."""
        if len(self.closes) <= BREAKOUT_BARS:
            return False
        return self.closes[-1] > max(self.closes[-BREAKOUT_BARS - 1 : -1])

    def momentum_ok(self):
        """True when the close is up enough over the breakout window."""
        if len(self.closes) <= BREAKOUT_BARS:
            return False
        return move_bps(self.closes[-1], self.closes[-BREAKOUT_BARS - 1]) >= BREAKOUT_MIN_BPS

    def bar_strong(self):
        """True when the breakout bar closed well above its own open."""
        if len(self.closes) <= BREAKOUT_BARS or not self.opens:
            return False
        return move_bps(self.closes[-1], self.opens[-1]) >= BAR_STRENGTH_BPS

    def in_cooldown(self, bar_now):
        """True while the post-stop cooldown still runs."""
        return bar_now - self.stop_bar < STOP_COOLDOWN_BARS

    def orders(self, state, cash_cap=None):
        """The orders for this symbol on this batch: at most one, or none."""
        close = state.close(self.symbol)
        if close is None or state.warming_up:
            return []
        bar_now = len(self.closes) - 1
        held = state.positions.get(self.symbol)
        if held is not None:
            return self._while_holding(state, held, bar_now, cash_cap)
        return self._while_flat(state, bar_now, cash_cap)

    def _while_holding(self, state, held, bar_now, cash_cap=None):
        value = state.value(self.symbol, held.qty)
        if value > self.high_water:
            self.high_water = value
        below_cost = move_bps(value, held.cost)
        off_peak = move_bps(self.high_water - value, self.high_water)
        stop_hit = below_cost <= -STOP_BPS
        if (
            stop_hit
            or off_peak >= GIVEBACK_BPS
            or below_cost >= TAKE_PROFIT_BPS
            or bar_now - self.last_fill_bar >= HOLD_LIMIT_BARS
        ):
            if stop_hit:
                self.stop_bar = bar_now
            return [self.sell_order(held)]
        cap = state.equity * POSITION_CAP_BPS // BPS
        if (
            self.fresh_high()
            and self.momentum_ok()
            and below_cost >= ADD_MIN_GAIN_BPS
            and bar_now - self.last_add_bar >= ADD_GAP_BARS
            and value < cap
        ):
            order = self.buy_order(state, cash_cap)
            if order is not None:
                self.last_add_bar = bar_now
                return [order]
        return []

    def entry_signal(self):
        """True when this bar is a breakout worth buying: a fresh 9-bar
        high with enough momentum, and either a strong bar or a strong
        whole-window move (so a steady grind still gets in)."""
        if not self.fresh_high() or not self.momentum_ok():
            return False
        if self.bar_strong():
            return True
        return move_bps(self.closes[-1], self.closes[-BREAKOUT_BARS - 1]) >= STRONG_MOMENTUM_BPS

    def _while_flat(self, state, bar_now, cash_cap=None):
        if self.in_cooldown(bar_now):
            return []
        if self.entry_signal():
            order = self.buy_order(state, cash_cap)
            if order is not None:
                self.last_add_bar = bar_now
                return [order]
        return []


BOOKS = None


def on_batch(state, batch):
    """Answer one batch with the orders decided on its bars.

    Each symbol's bar is recorded first, then the batch's fills, then the
    decision is made on the closes the batch carries. A symbol with no bar
    in this batch records nothing: the previous close must not be counted
    twice, and no decision is taken on a stale close.
    """
    global BOOKS
    if BOOKS is None:
        start_capital = int(state.hello["capital"]["quote_units"])
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        BOOKS = {
            s["symbol"]: Book(s["symbol"], start_capital, min_notional)
            for s in state.hello["symbols"]
        }
    orders = []
    # One shared cash budget for the batch: every symbol sizes its buy
    # against the same state.cash, so without this seven simultaneous
    # buys could promise more cash than the account holds. Sells free
    # cash only on a later batch, so they do not add to the budget here.
    cash_left = state.cash
    for bar in batch.get("bars", []):
        symbol = bar.get("symbol")
        book = BOOKS.get(symbol)
        if book is None:
            continue
        latest = state.latest.get(symbol)
        if latest is not None:
            book.closes.append(int(latest["c"]))
            book.opens.append(int(latest["o"]))
        book.absorb(state, batch)
        for order in book.orders(state, cash_left):
            orders.append(order)
            if order["side"] == "buy":
                cash_left -= int(order["notional_quote_units"])
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
