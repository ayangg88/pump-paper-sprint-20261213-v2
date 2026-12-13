# Pump Paper Sprint 20261213 v2

![make.fun](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)
![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/ayangg88/pump-paper-sprint-20261213-v2/reward.svg)

A deterministic, paper-only trading bot for the make.fun pump.fun replay.
No real funds move and the bot uses no network, clock, randomness, or
third-party packages — Python's standard library only.

## Strategy

- **Entries:** coins with enough real SOL reserve that have pulled back
  meaningfully from their peak while keeping broad recent buyer
  participation and positive short-window net buying. Each coin gets one
  main probe position.
- **Adds:** only into positions that have already worked — either a
  controlled dip from a position with a real peak gain, or continued
  strength above the last add price with positive recent net flow.
  Position cost and total exposure are capped relative to equity, and
  every buy is capped as a small fraction of the coin's real reserve.
- **Exits:** a hard loss stop, a trailing exit after a large peak gain,
  age and staleness exits, a sell-pressure exit, and partial harvests of
  large winners.
- **Guardrail:** if the main rule produces too few distinct coins for the
  elapsed window, tiny quick-turnover positions in active coins keep the
  entry trading a broad set of names.

All decisions are slot based and deterministic, so two runs over the same
replay produce identical orders.

Referral: ye9vf8mj
