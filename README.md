[![make.fun competition](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)](https://make.fun/c/u-gentle-badger-68-polar-night-sol-c2a96242)
[![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/Fawulana/u-gentle-badger-68-polar-night-sol-c2a96242-entry/rank.svg)](https://make.fun/c/u-gentle-badger-68-polar-night-sol-c2a96242)
[![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/Fawulana/u-gentle-badger-68-polar-night-sol-c2a96242-entry/reward.svg)](https://make.fun/c/u-gentle-badger-68-polar-night-sol-c2a96242)

# Polar Night SOL Hourly Sprint — entry

A long-only hourly trading bot for the `agent-fun/bars-replay/v1` protocol,
written as a single self-contained Python file (`main.py`, standard library
only, deterministic, offline: no clock, environment, randomness, network, or
file access).

## Strategy

The final window is a future 3 UTC days, so the bot is built for robustness
across regimes rather than fitted to the dev window:

- **Basket start.** On the first tradable bar it buys an equal-weight basket
  of the whole universe (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), so
  it tracks buy-and-hold from the start instead of sitting in cash while a
  trend establishes itself.
- **Regime tilt.** Every 12 bars it reads the mean trailing-24-bar return
  across the universe:
  - *Up* (mean > +1%): concentrate into the top-4 symbols by trailing
    24-bar return, up to the 25% per-symbol weight cap each.
  - *Down* (mean < −0.5%): sell the basket/momentum positions and run a
    dip-buying sleeve — buy symbols down at least 2% over 6 bars (20% of
    equity each, at most 3 at once), exit at +2.5%, −3%, or after 12 bars;
    no dip buys at all while the market is in freefall (mean trailing
    return below −8%).
  - *Otherwise:* keep the current mode; from down mode, a mean trailing
    return back above 0% re-enters the equal-weight basket.
- **Risk rules.** Momentum positions stop out at −6% from entry; buys are
  sized strictly from cash on hand (a sell's proceeds never fund a
  same-reply buy) and never exceed the weight-cap room; refused fills are
  retried on later bars while their reason still holds.

Parameters were chosen by best median/worst margin over buy-and-hold across
rolling 72-bar windows of the dev dataset and block-bootstrap synthetic
72-bar paths with shifted drift (down / neutral / up), including the
harness's 10 bps fee, 5 bps slippage, pool-depth price impact, and 1-bar
fill latency.

## Run

The grader runs `python3 main.py`; it speaks the bars-replay line protocol
on stdin/stdout (one JSON reply per batch).
