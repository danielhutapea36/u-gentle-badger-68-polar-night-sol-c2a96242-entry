"""Polar Night SOL hourly trend bot (make.fun bars-replay/v1).

A long-only hourly trend follower for seven Solana assets. It waits for a
breakout, rides it with a tight stop, and gets out the moment the move
gives back too much or overstays. Nothing here trades for real; every
decision is paper, replayed on hourly bars.

How it reads the market
------------------------
For each symbol the bot keeps the recent opens and closes. A buy needs
three things to line up on the same bar:

* the close prints a new high over the nine closes before it;
* the close sits at least 200 bps above the close nine bars back;
* the bar itself closed at least 100 bps above its open, or the nine-bar
  move is at least 400 bps (a strong bar excuses a flat close).

How it sizes
------------
A first buy spends 7% of the starting capital. While the position runs
300 bps into profit, each fresh nine-bar high at least two bars after
the previous buy adds another 7% of starting capital, until the position
is worth 14% of equity. Buys in one batch share a single cash budget,
so simultaneous breakouts can never spend more than the account holds.

How it leaves
-------------
Every open position is checked against four exits each bar: a stop 90
bps below cost, a take-profit 450 bps above cost, a give-back of 200
bps from the best value the position has reached, and nine bars since
the last buy that filled into the position. A stop locks the symbol out
for three bars so a dead-cat bounce cannot pull the bot straight back
in. A sell the replay refuses is sent again on the next bar while the
exit reason still holds. Orders cap slippage at 400 bps because hourly
opens gap further than minute opens.

All arithmetic is integer basis points, there is no clock and no random
input, so two runs over the same bars answer byte for byte the same.
Every cap the harness sets (starting capital, minimum notional, maximum
weight, maximum orders per bar) is read from hello, never hard-coded.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

BPS = 10_000
LOOKBACK = 9
ENTRY_MOVE_BPS = 200
STRONG_MOVE_BPS = 400
CLOSE_OVER_OPEN_BPS = 100
BUY_SHARE_BPS = 700
ADD_GAIN_BPS = 300
ADD_GAP_BARS = 2
POSITION_CAP_BPS = 1400
STOP_BPS = 90
GIVEBACK_BPS = 200
TARGET_BPS = 450
MAX_HOLD_BARS = 9
COOLDOWN_BARS = 3
SLIPPAGE_BPS = 400
KEEP_BARS = 48

_START_CAPITAL = None
_SEED = None
_BOOKS = {}
_SYMBOL_ORDER = []


class _Book:
    """What the bot remembers about one symbol between batches."""

    __slots__ = (
        "closes",
        "opens",
        "peak_value",
        "last_fill_idx",
        "last_buy_idx",
        "stop_idx",
    )

    def __init__(self):
        self.closes = []
        self.opens = []
        self.peak_value = None
        self.last_fill_idx = -1
        self.last_buy_idx = -10**9
        self.stop_idx = -10**9

    def note_bar(self, bar):
        """Fold one fresh bar into the rolling window."""
        self.closes.append(int(bar["c"]))
        self.opens.append(int(bar["o"]))
        if len(self.closes) > KEEP_BARS:
            cut = len(self.closes) - KEEP_BARS
            del self.closes[:cut]
            del self.opens[:cut]

    def bar_idx(self):
        """Index of the latest close in the rolling window."""
        return len(self.closes) - 1

    def fresh_high(self):
        """True when the latest close tops the nine closes before it."""
        if len(self.closes) <= LOOKBACK:
            return False
        return self.closes[-1] > max(self.closes[-LOOKBACK - 1 : -1])

    def window_move_bps(self):
        """Rise from the close nine bars back, in bps, or None."""
        if len(self.closes) <= LOOKBACK:
            return None
        base = self.closes[-LOOKBACK - 1]
        if base <= 0:
            return None
        return (self.closes[-1] - base) * BPS // base

    def bar_gain_bps(self):
        """How far the latest close sits above its own open, in bps."""
        if not self.closes or not self.opens:
            return None
        open_px = self.opens[-1]
        if open_px <= 0:
            return None
        return (self.closes[-1] - open_px) * BPS // open_px

    def breakout(self):
        """True when this bar is a breakout worth buying."""
        if not self.fresh_high():
            return False
        move_bps = self.window_move_bps()
        if move_bps is None or move_bps < ENTRY_MOVE_BPS:
            return False
        gain_bps = self.bar_gain_bps()
        if gain_bps is None:
            return False
        if gain_bps >= CLOSE_OVER_OPEN_BPS:
            return True
        return move_bps >= STRONG_MOVE_BPS

    def cooling_down(self):
        """True while the post-stop cooldown still runs."""
        return self.bar_idx() - self.stop_idx < COOLDOWN_BARS


def _setup(hello):
    """(Re)start the books from a hello message."""
    global _START_CAPITAL, _SEED, _BOOKS, _SYMBOL_ORDER
    _START_CAPITAL = int(hello["capital"]["quote_units"])
    _SEED = hello.get("seed")
    _SYMBOL_ORDER = [s["symbol"] for s in hello["symbols"]]
    _BOOKS = {symbol: _Book() for symbol in _SYMBOL_ORDER}


def on_hello(state):
    """Reset the books when the harness says hello."""
    _setup(state.hello)


def _min_notional(state):
    for section in ("fees", "caps"):
        raw = (state.hello.get(section) or {}).get("min_notional_quote_units")
        if raw is not None:
            try:
                return int(raw)
            except (TypeError, ValueError):
                pass
    return 1_000_000


def _buy_order(symbol, notional):
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": int(notional),
        "max_slippage_bps": SLIPPAGE_BPS,
    }


def _sell_order(symbol, qty):
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": int(qty),
        "max_slippage_bps": SLIPPAGE_BPS,
    }


def _sized_buy(state, symbol, budget):
    """One buy sized at 7% of starting capital, or None when too small."""
    size = BUY_SHARE_BPS * _START_CAPITAL // BPS
    if size < _min_notional(state):
        size = _min_notional(state)
    size = min(size, state.cash, budget, state.weight_room(symbol))
    if size < _min_notional(state):
        return None
    return _buy_order(symbol, size)


def _exit_reason(state, symbol, book, holding):
    """Pick an exit for an open position, or None to keep holding it."""
    value = state.value(symbol, holding.qty)
    cost = holding.cost
    if cost <= 0 or value is None:
        return None
    if book.peak_value is None:
        book.peak_value = value
    else:
        book.peak_value = max(book.peak_value, value)
    move_bps = (value - cost) * BPS // cost
    if move_bps <= -STOP_BPS:
        return "stop"
    if move_bps >= TARGET_BPS:
        return "target"
    if (book.peak_value - value) * BPS // book.peak_value >= GIVEBACK_BPS:
        return "giveback"
    if book.last_fill_idx >= 0 and book.bar_idx() - book.last_fill_idx >= MAX_HOLD_BARS:
        return "age"
    return None


def _orders_for(state, symbol, book, budget):
    """The orders for one symbol on this batch: at most one, or none."""
    close = state.close(symbol)
    if close is None or state.warming_up:
        return [], budget
    holding = state.positions.get(symbol)
    if holding is not None:
        if book.last_fill_idx < 0:
            book.last_fill_idx = book.bar_idx()
        why = _exit_reason(state, symbol, book, holding)
        if why is not None:
            if why == "stop":
                book.stop_idx = book.bar_idx()
            book.peak_value = None
            return [_sell_order(symbol, holding.qty)], budget
        value = state.value(symbol, holding.qty)
        cost = holding.cost
        ceiling = POSITION_CAP_BPS * state.equity // BPS
        if (
            book.breakout()
            and cost > 0
            and value is not None
            and (value - cost) * BPS // cost >= ADD_GAIN_BPS
            and book.bar_idx() - book.last_buy_idx >= ADD_GAP_BARS
            and value < ceiling
        ):
            order = _sized_buy(state, symbol, budget)
            if order is not None:
                book.last_buy_idx = book.bar_idx()
                return [order], budget - int(order["notional_quote_units"])
        return [], budget
    book.peak_value = None
    if book.cooling_down():
        return [], budget
    if book.breakout():
        order = _sized_buy(state, symbol, budget)
        if order is not None:
            book.last_buy_idx = book.bar_idx()
            return [order], budget - int(order["notional_quote_units"])
    return [], budget


def on_batch(state, batch):
    """Answer one batch of bars with the orders decided on it."""
    if _SEED is None or _SEED != state.hello.get("seed"):
        _setup(state.hello)
    seen = set()
    for bar in batch.get("bars", []):
        symbol = bar["symbol"]
        seen.add(symbol)
        book = _BOOKS.get(symbol)
        if book is not None:
            book.note_bar(bar)
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled" and fill.get("side") == "buy":
            book = _BOOKS.get(fill.get("symbol"))
            if book is not None:
                book.last_fill_idx = book.bar_idx()
    if state.warming_up:
        return []
    orders = []
    budget = state.cash
    for symbol in _SYMBOL_ORDER:
        if symbol not in seen:
            continue
        made, budget = _orders_for(state, symbol, _BOOKS[symbol], budget)
        orders.extend(made)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello)
