# Drift core + dip-slice scalps — BTC 24h race

Candidate B for `btc-race-24h-20261201-1800` ("Race a BTC trading bot
live for 24 hours"). Python 3.13, standard library only, deterministic.

## Idea

* **Drift core.** Buy the whole $1,000 stake once the slow trend
  confirms (close above the 120-minute EMA) and hold through the drift.
  On a trending day one slow trade captures most of the move; 1-minute
  noise is not tradeable at ~26 bps a round trip, so the core does not
  churn. No timer filler, no trade-count manufacturing — this race's
  guardrail is only >= 1 trade and max drawdown <= 25%.
* **Trailing exit.** Once the core is up 150 bps, a stop arms 100 bps
  below the running peak. Rally pullbacks stay well inside 100 bps, so
  the stop survives the rally and fires only when the trend genuinely
  turns (the fade). After an exit, re-entry needs a new high above the
  peak that stopped us out — never buy back into the same fade.
* **Dip-slice scalps.** When the core is well up (+200 bps) and
  stretched (+100 bps above its 60-minute EMA), trim 15% into cash.
  That cash buys one small slice (max $200) only on a *confirmed* dip:
  40+ bps below the 60-bar high, then a 10+ bps bounce off the dip low
  with the trend still up. The slice exits at +40 bps, -25 bps, or
  after 120 bars. If no dip comes within 240 bars the trim cash
  rejoins the core. Slices are small and rare by design — each one must
  clear the round-trip cost, so most bars do nothing.

## Measured (local grade, `grade-local`, exact harness)

See the build report: dev-window net PnL, trades, max drawdown, fees,
per-block PnL, out-of-sample PnL on the 4h race kit, and the
determinism check (two runs, `action_log_sha256` must match).

## Files

* `main.py` — the bot (protocol `agent-fun/bars-replay/v1`).
* `vendor/makefun_bars.py` — kit SDK shim, copied byte-for-byte.

## Run

```sh
cd <kit-dir>
node cli/makefun.mjs grade-local --kit . \
  --bot <this directory> --driver process --json
```
