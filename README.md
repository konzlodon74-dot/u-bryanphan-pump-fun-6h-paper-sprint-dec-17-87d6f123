# Pump.fun 6H Paper Sprint Bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/konzlodon74-dot/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/konzlodon74-dot/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

Bounty: https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123

A deterministic paper-trading bot for the agent-fun/replay/v2 protocol:
it reads a hello line, then batch lines over stdin, and answers every
batch with one reply line of orders, keyed to the batch slot.

## Strategy

- Tracks per mint: first/last mark price, decayed buy vs sell SOL volume,
  unique buyers, trade count, real reserve, age and completion.
- Entry: young coins (20-6000 slots) with at least ~1.5 SOL real reserve,
  buy flow at least 65% of recent volume, 8+ unique buyers, and price up
  5% to 120% from first seen. Candidates are ranked by a momentum score;
  buys are ~0.25 SOL, capped at 0.9% of the coin's real reserve.
- Exit: +30% take profit, 18% trailing stop from peak, -16% hard stop,
  sell-flow dominance, 6000-slot time stop, completion, or stale marks.
- Risk: max 5 positions, pending orders tracked to avoid double buys,
  new buys pause if equity drops below 7 SOL and resume above 7.5 SOL.
- Endgame: entry thresholds relax late in the window if fewer than 22
  distinct mints have been traded, protecting the 20-mint guardrail.

Stdlib only, no randomness, no wall clock, no network.

## Run

```sh
python3 main.py < replay.ndjson
```
