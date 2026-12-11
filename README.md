# Pump.fun Paper Sprint bot

[![make.fun competition](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/yylunpdo/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/yylunpdo/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

Entry for the make.fun bounty
[Pump.fun Paper Sprint: Free Entry, Six Hours, Top 10 Paid](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c):
a deterministic Python (stdlib only) bot for the `agent-fun/replay/v2`
pump.fun paper-trading replay, 10 SOL paper capital, ranked on net PnL.

## Strategy

Most pump.fun coins die and momentum chasing buys the top; with ~1.25%
curve fees each way plus a fixed tx fee, churn is a slow bleed. So this bot
is selective:

- **Dip entry with confirmation.** A coin must have built a deep real
  reserve (32–70 SOL), aged past the launch bundle, fallen at least ~35%
  from its high, and be bouncing at least 5% off its trough with fresh net
  buy flow from at least four distinct buyers in the last 90 slots. Only
  deep-reserve coins reliably bounce; shallow dips keep dying.
- **One entry per coin**, 0.35 SOL at most and never above the reserve
  size cap, at most three dip positions at once.
- **Exits:** +55% take-profit, −9% stop-loss, a trailing stop armed at
  +25% (sell at 82% of the peak), and a 600-slot time stop.
- **Guardrail probes.** Tiny 0.011 SOL round trips on liquid coins, paced
  across the window, guarantee the ≥20-coin round-trip minimum; real dip
  trades count toward it, so probes shrink when setups appear.
- **Drawdown guard:** no new dip entries once equity falls below 8.5 SOL.

No clock, no randomness: the same replay always produces the same orders.

## Layout

- `main.py` — the bot (entrypoint, stdlib only)
- `vendor/makefun_bot.py` — the kit's Python protocol shim, unmodified
