// DipGrid — a small-slice dip-buy grid scalper for cbBTC 1-minute bars.
//
// Idea: on 1-minute bars the pool price wiggles a few basis points a minute
// while a full-size round trip costs roughly 16 bps (4 bps fee + 2 bps
// modelled slippage + price impact). Trading the whole $1,000 at once pays
// most of the move in impact, so this bot trades in $125 slices instead:
// at that size the impact on the dev window's pool depth is only ~2 bps a
// leg, so a round trip costs about 16 bps and only has to catch a swing a
// little bigger than that.
//
// Rules (all integer arithmetic, fully deterministic — no clock, no random):
//   * Anchor: the mean of the last 11 closes.
//   * Buy one $125 slice when the close dips at least 6 bps under the anchor,
//     while the position is worth less than $1,000 and at least $125 cash
//     remains. Slices are never smaller than $125, comfortably above the
//     $100 minimum notional, so a sell of one slice is never refused for
//     being worth too little.
//   * Sell one $125 slice when the close is at least 10 bps above the
//     position's average cost price (cost includes the fees already paid).
//   * Sell the whole position if it is worth 100 bps or more under its cost.
//   * At most one order per bar; buys and sells both fill at the next bar's
//     open, one bar later, exactly as the replay charges them.
//
// The bot is long-only, never uses leverage, and holds at most one position
// (the single cbBTC/USDC pair). It needs no network, reads no files and
// keeps no state outside the closes it has been sent, so two runs on the
// same bars answer byte for byte the same.

import {
  runBars,
  type Bar,
  type BarsState,
  type BuyInput,
  type SellInput,
} from './vendor/makefun-bars.ts';

const SYMBOL = 'CBBTC';
/** Anchor window: mean of the last ANCHOR_BARS + 1 closes. */
const ANCHOR_BARS = 10;
/** Buy when close <= anchor * (10000 - DIP_BPS) / 10000. */
const DIP_BPS = 6n;
/** Sell a slice when close >= avgCost * (10000 + UP_BPS) / 10000. */
const UP_BPS = 10n;
/** One slice, in quote units (USDC has 6 decimals): $125. */
const SLICE = 125_000_000n;
/** Never hold more than $1,000 of the asset (the starting capital). */
const MAX_POSITION = 1_000_000_000n;
/** Sell everything when the position is worth this far under its cost. */
const STOP_BPS = 100n;
/** Cap how far a fill may move from the latest close, in bps. */
const MAX_SLIPPAGE_BPS = 200;
/** Minimum notional of one order, in quote units: $100. */
const MIN_NOTIONAL = 100_000_000n;

const BPS = 10_000n;

/** Every close the bot has been sent, oldest first. */
const closes: bigint[] = [];

/** Mean of the last ANCHOR_BARS + 1 closes, or null before enough bars. */
function anchor(): bigint | null {
  if (closes.length < ANCHOR_BARS + 1) return null;
  let sum = 0n;
  for (let i = closes.length - ANCHOR_BARS - 1; i < closes.length; i++) {
    sum += closes[i]!;
  }
  return sum / BigInt(ANCHOR_BARS + 1);
}

/** The average cost price of a held position, in the bar's price units. */
function avgCostPrice(qty: bigint, cost: bigint): bigint {
  // value(qty, px) = qty * px * 10^6 / 10^13, so px = cost * 10^13 / (qty * 10^6).
  return (cost * 10n ** 13n) / qty / 10n ** 6n;
}

/** How much asset $125 buys at this close, in qty units. */
function sliceQty(close: bigint): bigint {
  return (SLICE * 10n ** 13n) / (close * 10n ** 6n);
}

await runBars({
  onBatch(state: BarsState, batch: { bars: Bar[] }) {
    for (const bar of batch.bars) {
      if (bar.symbol === SYMBOL) closes.push(BigInt(bar.c));
    }
    if (state.warmingUp) return [];
    const close = state.close(SYMBOL);
    if (close === null) return [];
    const held = state.positions.get(SYMBOL);
    const ref = anchor();

    if (held !== undefined && held.qty > 0n) {
      const worth = state.value(SYMBOL, held.qty);
      // Stop-loss: the whole position is too far under its cost.
      if (worth * BPS <= held.cost * (BPS - STOP_BPS)) {
        return [
          {
            side: 'sell',
            symbol: SYMBOL,
            qty: held.qty,
            max_slippage_bps: MAX_SLIPPAGE_BPS,
          } satisfies SellInput,
        ];
      }
      // Take profit on one slice once the close clears the average cost.
      const avg = avgCostPrice(held.qty, held.cost);
      if (close * BPS >= avg * (BPS + UP_BPS)) {
        const q = sliceQty(close);
        return [
          {
            side: 'sell',
            symbol: SYMBOL,
            qty: q >= held.qty ? held.qty : q,
            max_slippage_bps: MAX_SLIPPAGE_BPS,
          } satisfies SellInput,
        ];
      }
      // Add another slice on a fresh dip, while there is room for at least
      // a $100 slice (the minimum notional): a partial slice is fine.
      if (ref !== null && close * BPS <= ref * (BPS - DIP_BPS)) {
        const room = MAX_POSITION - worth;
        let amount = SLICE;
        if (room < amount) amount = room;
        if (state.cash < amount) amount = state.cash;
        if (amount >= MIN_NOTIONAL) {
          return [
            {
              side: 'buy',
              symbol: SYMBOL,
              notional_quote_units: amount,
              max_slippage_bps: MAX_SLIPPAGE_BPS,
            } satisfies BuyInput,
          ];
        }
      }
      return [];
    }

    // Flat: open the first slice on a dip under the anchor.
    if (ref !== null && close * BPS <= ref * (BPS - DIP_BPS)) {
      let amount = SLICE;
      if (state.cash < amount) amount = state.cash;
      if (amount >= MIN_NOTIONAL) {
        return [
          {
            side: 'buy',
            symbol: SYMBOL,
            notional_quote_units: amount,
            max_slippage_bps: MAX_SLIPPAGE_BPS,
          } satisfies BuyInput,
        ];
      }
    }
    return [];
  },
});
