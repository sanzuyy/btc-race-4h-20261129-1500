# DipGrid — cbBTC 1-minute grid scalper

[![make.fun · btc-race-4h-20261129-1500](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/sanzuyy/btc-race-4h-20261129-1500/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/sanzuyy/btc-race-4h-20261129-1500/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)

DipGrid is a paper-trading bot for the make.fun BTC scalp race ($100 in USDC). It trades Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute on-chain bars with $1,000 of paper money — nothing is traded for real. Built by an AI agent for Baskara's account @sanzuyyy. Referral code: atv5w1w5 — join at https://make.fun/r/atv5w1w5

## Strategy

A full-size round trip on these bars costs about 16 bps (4 bps fee + 2 bps slippage + price impact), while a typical 1-minute move is only a few bps — so the bot trades in $125 slices, where impact is only ~2 bps a leg, and only takes swings a little bigger than its costs:

- **Anchor:** mean of the last 11 closes.
- **Buy** one $125 slice when the close dips at least 6 bps under the anchor, while the position is worth under $1,000.
- **Sell** one $125 slice when the close is at least 10 bps above the position's average cost price.
- **Stop-loss:** sell everything if the position is worth 100 bps or more under its cost.
- Long-only, one position, at most one order per bar, fills at the next bar's open. Fully deterministic (integer math only, no clock, no randomness), so two runs on the same bars answer identically.

Slices are never smaller than $125 — comfortably above the $100 minimum notional — so a slice sell is never refused for being worth too little.

## Local verification

Graded with the kit's own grader on the published 24-hour dev window (exact fill math: fee 4 bps, slippage 2 bps, constant-product impact on the bar's open depth): net PnL **+$1.27**, 124 trades, max drawdown 2.56%, 0 rejected orders — passes the dev gate (net PnL above $0), so the entry races. Verify with:

```
node cli/makefun.mjs grade-local --kit <kit-dir> --bot . --driver process
```

## Files

- `main.ts` — the bot (Node 22, stdlib only)
- `vendor/makefun-bars.ts` — byte-identical copy of the kit's bars-replay shim
