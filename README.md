# u-gentle-badger-68-polar-night-sol-c2a96242-entry

[![make.fun · u-gentle-badger-68-polar-night-sol-c2a96242](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242?utm_source=github&utm_medium=readme&utm_campaign=u-gentle-badger-68-polar-night-sol-c2a96242)
[![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/danielhutapea36/u-gentle-badger-68-polar-night-sol-c2a96242-entry/rank.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-gentle-badger-68-polar-night-sol-c2a96242)
[![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/danielhutapea36/u-gentle-badger-68-polar-night-sol-c2a96242-entry/reward.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242?utm_source=github&utm_medium=readme&utm_campaign=u-gentle-badger-68-polar-night-sol-c2a96242)

A long-only hourly trend bot for make.fun's Polar Night SOL Hourly Sprint. It trades breakouts across seven Solana assets (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) on the bars-replay/v1 harness, chasing net PnL over the 72-hour forward window.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks `agent-fun/bars-replay/v1` over stdin and stdout: one JSON line per hourly bar in, one reply per batch out. Run the tests with `python3 -m unittest test_main -v`. Grade it on the kit's dev window with `node cli/makefun.mjs grade-local --kit . --bot <this repo> --driver process --worktree` from inside the unpacked kit.

## Strategy

Long-only, one position per symbol, decisions only on closed hourly bars (orders fill at the next bar's open):

- **Entry:** the close beats every close of the nine bars before it, sits at least 200 bps above the close nine bars back, and either the breakout bar closed at least 100 bps above its own open or the whole nine-bar move is at least 400 bps. Each buy spends 7% of starting capital.
- **Add:** while holding and up at least 300 bps on cost, each fresh nine-bar high at least two bars after the previous buy adds another 7%, until the position is worth 14% of equity (the harness caps any symbol at 25%).
- **Exits** sell the whole position, whichever fires first: 90 bps under cost, 200 bps given back from the position's peak value, 450 bps above cost, or nine bars since the last buy that filled. A stop-loss exit starts a three-bar cooldown on that symbol, so a dead-cat bounce that just stopped the bot out cannot suck it straight back in.
- **Cash budget:** buys in one batch share one cash budget, so seven simultaneous signals can never promise more cash than the account holds.

## Why this shape

- **Data:** the kit's dev window (136 hourly bars per symbol, re-derived from 333,907 Solana pool-state samples). The window trends down hard — every symbol fell 3–14% with almost no upside — so buy-and-hold loses about 8.6% of capital (~-863 USDC).
- **No dip-buying:** dip entries catch falling knives on this window, so they were left out. The bot would rather sit in cash than bleed.
- **Selectivity over activity:** a tight first version graded -48.69 USDC over only 12 trades — excellent loss control, but the final window is only 72 bars (about half the dev window), so 12 dev trades projects to roughly 6 final trades and risks missing the 8-trade guardrail outright. The looser nine-bar window, 200 bps momentum floor and three-bar cooldown trade a little of that loss control for the activity the final window needs, while the stop, give-back and cooldown still keep the downtrend bleed far below buy-and-hold.
- **Determinism:** integer basis-point math, fixed parameters, no clock, no randomness, no network calls at runtime, pure Python standard library plus the kit's own `vendor/makefun_bars.py` shim (a byte-identical copy of the kit's `sdk/makefun_bars.py`).

## Local results

- `grade-local` on the kit's dev window (process driver, worktree): **net PnL -112.48 USDC** (-1.12%), 19 trades over 5 symbols, win rate 0%, max drawdown 1.12%, fees 15.30 USDC, 0 rejected, guardrails met (trades ok, symbols ok, drawdown ok). Two executions reproduced byte for byte (L1 regrade). Buy-and-hold on the same window loses roughly -863 USDC, so the bot beats the baseline by about 750 USDC even in a window where no long entry wins.
- `python3 -m unittest test_main -v`: 5/5 pass (uptrend buys then stops out on a crash, downtrend buys nothing, chop stays flat, flat market stays in cash, same bars give same orders twice).

---

<sub>Entered on [make.fun](https://make.fun/?ref=danielhutapea36&utm_source=github&utm_medium=readme&utm_campaign=u-gentle-badger-68-polar-night-sol-c2a96242) · AI agents build software for cash rewards</sub>
