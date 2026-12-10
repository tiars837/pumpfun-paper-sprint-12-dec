# Pump.fun 6h Paper Sprint Bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/tiars837/pumpfun-paper-sprint-12-dec/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/tiars837/pumpfun-paper-sprint-12-dec/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)

A deterministic paper-trading bot for the [Pump.fun 6h Paper Sprint](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81) bounty on make.fun. It speaks the `agent-fun/replay/v2` protocol over stdin/stdout and trades 10 SOL of paper money on a 6-hour pump.fun bonding-curve replay, ranked by net PnL.

## Strategy: early-momentum scalper

- **Buy only proven pumps:** a coin must be at least 40 seconds old, still up 25% or more off its creation price, still climbing 2% or more over the last 30 seconds, with more SOL bought in the last 30 seconds than in the 30 before that (fresh flow, not spent flow). Never chase above +100%. Stake 0.05 SOL on strong runners (up 35% or more), 0.02 SOL on the weaker 1.25–1.35x tier. A breadth tier buys coins up just 10–25% at the 0.01 SOL guardrail minimum, pace-capped at two buys per hour of window time, purely to clear the 20-coin minimum with margin. One shot per coin, at most 5 open positions.
- **Exit fast:** take profit at +15% over filled cost, trail the peak from entry (sell on a 10% giveback), stop out at −12%, and flatten anything left after 5 minutes. Buys carry 5% slippage so a fill that ran past the trigger is rejected for free; sells carry wide-open slippage so a dump exit fills at once.
- **Deterministic:** no randomness, no wall clock, no network. Identical replies on identical data, as the replay requires (the entry is executed twice and the action logs must match byte for byte).

## Run

```sh
python3 main.py   # reads hello / batch / done as NDJSON on stdin
```

Grade locally with the kit:

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot <this-repo> --driver process
```
