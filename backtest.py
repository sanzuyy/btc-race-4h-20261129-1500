#!/usr/bin/env python3
"""Faithful backtester for btc-race-4h-20261129-1500, replicating harness sim/bars/engine.ts
fill math exactly (bigint integer arithmetic, floor division).

Bars: price_scale=5, qty_scale=8, quote_scale=6. Fee 4bps, slippage 2bps.
Buy: spend = N*(10000-4)/10000; price = open*(10000+2)*M/10000 where M from BarsPool.buy.
Sell: price = max(1, open*(10000-2)/(10000*M_sell)); gross = value(qty,price); proceeds = gross*(10000-4)/10000.
Orders decided on bar i fill at open of bar i+1 against o_depth[i+1]. Flatten at last close vs c_depth.
"""
import gzip, json, math
from fractions import Fraction

BPS = 10000
FEE_BPS = 4
SLIP_BPS = 2
START_CASH = 1_000_000_000  # quote units = $1000
MIN_NOTIONAL = 100_000_000  # $100
MAX_SLIP_BPS = 200


def load_bars(path):
    rows = [json.loads(l) for l in gzip.open(path, 'rt')]
    return rows


class Pool:
    """Exact replica of BarsPool (single hop case, but generic)."""
    def __init__(self, depth):
        # depth: list of bigint raw units
        d = [x * 10**6 for x in depth]  # quoteScale=6
        prod = 1
        for x in d:
            prod *= x
        s = 0
        for i in range(len(d)):
            p = 1
            for j, x in enumerate(d):
                if j != i:
                    p *= x
            s += p
        g = math.gcd(prod, s)
        self.yn = prod // g
        self.yd = s // g
        self.kn = (prod // g) ** 2
        self.kd = (s // g) ** 2
        self.unit = 10**6

    def buy_factor(self, spend):
        yn2 = self.yn + spend * self.unit * self.yd
        num = self.yn * yn2 * self.kd
        den = self.yd * self.yd * self.kn
        return num, den, Pool._from(self, yn2)

    def sell_factor(self, value):
        t = self.kn * self.yd + value * self.unit * self.yn * self.kd
        num = t * self.yd
        den = self.kd * self.yn * self.yn
        return num, den, Pool._from(self, self.kn * self.yn, t)

    @staticmethod
    def _from(old, yn2, t=None):
        p = Pool.__new__(Pool)
        p.yn = yn2
        p.yd = old.yd
        p.kn = old.kn
        p.kd = old.kd
        p.unit = old.unit
        return p


def value(qty, price):
    return (qty * price * 10**6) // 10**13


def buy_fill(notional, open_px, depth):
    spend = (notional * (BPS - FEE_BPS)) // BPS
    pool = Pool(depth)
    num, den, _ = pool.buy_factor(spend)
    price = (open_px * (BPS + SLIP_BPS) * num) // (BPS * den)
    qty = (spend * 10**13) // (price * 10**6)
    return price, spend, notional - spend, qty


def sell_fill(qty, open_px, depth):
    pool = Pool(depth)
    v = value(qty, open_px)
    num, den, _ = pool.sell_factor(v)
    slipped = (open_px * (BPS - SLIP_BPS) * den) // (BPS * num)
    price = slipped if slipped >= 1 else 1
    gross = value(qty, price)
    proceeds = (gross * (BPS - FEE_BPS)) // BPS
    return price, gross, gross - proceeds, proceeds


def run_strategy(bars, decide):
    """decide(i, closes, state) -> 'buy'|'sell'|None ; state holds cash, qty, cost, peak etc.
    Returns dict with pnl (quote units), trades, max_dd (fraction of start), equity curve."""
    cash = START_CASH
    qty = 0
    cost = 0
    trades = 0
    peak = START_CASH
    max_dd = 0.0
    # pending orders decided on bar i, fill at open of bar i+1
    pending = None  # ('buy', notional) or ('sell', qty)
    n = len(bars)
    closes = [int(b['c']) for b in bars]
    opens = [int(b['o']) for b in bars]
    for i in range(n):
        # fills from previous decision at this bar's open
        if pending is not None and i > 0:
            kind, amt = pending
            depth = [int(x) for x in bars[i]['o_depth']]
            ref_close = closes[i - 1]
            if kind == 'buy':
                price, spend, fee, q = buy_fill(amt, opens[i], depth)
                # max slippage check vs latest close
                if price * BPS <= ref_close * (BPS + MAX_SLIP_BPS):
                    cash -= amt
                    qty += q
                    cost += spend
                    trades += 1
            else:
                price, gross, fee, proceeds = sell_fill(amt, opens[i], depth)
                if price * BPS >= ref_close * (BPS - MAX_SLIP_BPS):
                    cash += proceeds
                    qty -= amt
                    if qty == 0:
                        cost = 0
                    trades += 1
            pending = None
        # mark equity at close
        equity = cash + value(qty, closes[i])
        if equity > peak:
            peak = equity
        dd = (peak - equity) / START_CASH
        if dd > max_dd:
            max_dd = dd
        # decide on this bar (not on last bar)
        if i < n - 1:
            st = {'cash': cash, 'qty': qty, 'cost': cost, 'trades': trades}
            action = decide(i, closes, st)
            if action == 'buy' and qty == 0 and cash >= MIN_NOTIONAL:
                pending = ('buy', cash)  # full equity
            elif action == 'sell' and qty > 0:
                pending = ('sell', qty)
    # flatten at last close vs c_depth
    if qty > 0:
        depth = [int(x) for x in bars[-1]['c_depth']]
        price, gross, fee, proceeds = sell_fill(qty, closes[-1], depth)
        cash += proceeds
        qty = 0
    pnl = cash - START_CASH
    return {'pnl': pnl, 'pnl_usd': pnl / 1e6, 'trades': trades, 'max_dd': max_dd,
            'final_cash': cash}


def ema_series(closes, period):
    k = 2.0 / (period + 1)
    out = []
    e = None
    for c in closes:
        e = c if e is None else c * k + e * (1 - k)
        out.append(e)
    return out


def make_trend(fast=5, slow=20, tp_bps=60, sl_bps=40, trail_bps=None, min_hold=0):
    """EMA-cross trend follower, full-size, TP/SL/trailing in bps vs cost."""
    def decide(i, closes, st):
        if i < slow:
            return None
        ef = ema_series(closes[:i + 1], fast)[-1]
        es = ema_series(closes[:i + 1], slow)[-1]
        c = closes[i]
        if st['qty'] == 0:
            if ef > es and c > ef:
                return 'buy'
            return None
        # held: check exits
        cost = st['cost']
        val = value(st['qty'], c)
        if val * 10000 >= cost * (10000 + tp_bps):
            return 'sell'
        if val * 10000 <= cost * (10000 - sl_bps):
            return 'sell'
        if ef < es:
            return 'sell'
        return None
    return decide


if __name__ == '__main__':
    bars = load_bars('/home/hatch/workspace/makefun/btc-race-4h-20261129-1500-kit/dataset/bars/CBBTC.ndjson.gz')
    print('bars', len(bars))
    # quick sanity: buy-and-hold
    r = run_strategy(bars, lambda i, c, s: 'buy' if i == 0 and s['qty'] == 0 else None)
    print('buy&hold:', r)
    # grid over EMA trend params
    best = []
    for fast in (3, 5, 8):
        for slow in (13, 20, 30):
            for tp in (40, 60, 100, 150):
                for sl in (30, 50, 80):
                    d = make_trend(fast, slow, tp, sl)
                    r = run_strategy(bars, d)
                    best.append((r['pnl_usd'], r['trades'], r['max_dd'], fast, slow, tp, sl))
    best.sort(reverse=True)
    for row in best[:15]:
        print(f"pnl=${row[0]:.2f} trades={row[1]} dd={row[2]*100:.1f}% fast={row[3]} slow={row[4]} tp={row[5]} sl={row[6]}")


def make_rsi_bb(rsi_p=14, band_p=20, entry_rsi=30, exit_rsi=70, roi_bps=1000, stop_bps=2500):
    """Replica of rsi-bollinger baseline: buy RSI<30 & close<lower band; sell RSI>70 or +10% or -25%."""
    def decide(i, closes, st):
        if i < max(rsi_p, band_p):
            return None
        # RSI Wilder
        gains = []; losses = []
        for k in range(1, rsi_p + 1):
            ch = closes[i - rsi_p + k] - closes[i - rsi_p + k - 1]
            gains.append(max(ch, 0)); losses.append(max(-ch, 0))
        g = sum(gains) / rsi_p; l = sum(losses) / rsi_p
        # Wilder smoothing from there to i
        for k in range(i - rsi_p + 1, i + 1):
            ch = closes[k] - closes[k - 1]
            g = (g * (rsi_p - 1) + max(ch, 0)) / rsi_p
            l = (l * (rsi_p - 1) + max(-ch, 0)) / rsi_p
        rsi = 50 if g + l == 0 else 100 * g / (g + l)
        if st['qty'] == 0:
            if i < band_p:
                return None
            typ = [(closes[j] + closes[j] + closes[j]) / 3 for j in range(i - band_p + 1, i + 1)]  # h/l approx = c (flat-ish); use closes
            mean = sum(typ) / band_p
            var = sum((x - mean) ** 2 for x in typ) / band_p
            lower = mean - 2 * math.sqrt(var)
            if rsi < entry_rsi and closes[i] < lower:
                return 'buy'
            return None
        val = value(st['qty'], closes[i])
        if rsi > exit_rsi:
            return 'sell'
        if val * 10000 >= st['cost'] * (10000 + roi_bps):
            return 'sell'
        if val * 10000 <= st['cost'] * (10000 - stop_bps):
            return 'sell'
        return None
    return decide


def make_donchian(n_hi=20, n_lo=20, tp_bps=100, sl_bps=60):
    def decide(i, closes, st):
        if i < max(n_hi, n_lo):
            return None
        c = closes[i]
        if st['qty'] == 0:
            if c >= max(closes[i - n_hi:i]):
                return 'buy'
            return None
        val = value(st['qty'], c)
        if val * 10000 >= st['cost'] * (10000 + tp_bps):
            return 'sell'
        if val * 10000 <= st['cost'] * (10000 - sl_bps):
            return 'sell'
        if c <= min(closes[i - n_lo:i]):
            return 'sell'
        return None
    return decide


def make_mom(look=10, entry_bps=25, exit_bps=-25, tp_bps=80, sl_bps=50):
    """Buy when trailing look-bar return > entry_bps; sell when < exit_bps or TP/SL."""
    def decide(i, closes, st):
        if i < look:
            return None
        c = closes[i]
        ret = (c / closes[i - look] - 1) * 10000
        if st['qty'] == 0:
            if ret > entry_bps:
                return 'buy'
            return None
        val = value(st['qty'], c)
        if val * 10000 >= st['cost'] * (10000 + tp_bps):
            return 'sell'
        if val * 10000 <= st['cost'] * (10000 - sl_bps):
            return 'sell'
        if ret < exit_bps:
            return 'sell'
        return None
    return decide


def rolling_4h(bars, decide_factory, step=60):
    """Evaluate decide on rolling 240-bar windows; returns list of (pnl_usd, trades)."""
    out = []
    for start in range(0, len(bars) - 240, step):
        sub = bars[start:start + 240]
        r = run_strategy(sub, decide_factory())
        out.append((r['pnl_usd'], r['trades'], r['max_dd']))
    return out


def run_grid(bars, decide):
    """Simulator with partial buys/sells. decide(i, closes, st) -> ('buy', notional) | ('sell', qty) | None.
    st: cash, qty, cost, avg_cost_px (cost per unit qty), trades."""
    cash = START_CASH
    qty = 0
    cost = 0
    trades = 0
    peak = START_CASH
    max_dd = 0.0
    pending = None
    n = len(bars)
    closes = [int(b['c']) for b in bars]
    opens = [int(b['o']) for b in bars]
    for i in range(n):
        if pending is not None and i > 0:
            kind, amt = pending
            depth = [int(x) for x in bars[i]['o_depth']]
            ref_close = closes[i - 1]
            if kind == 'buy':
                if amt >= MIN_NOTIONAL and cash >= amt:
                    price, spend, fee, q = buy_fill(amt, opens[i], depth)
                    if price * BPS <= ref_close * (BPS + MAX_SLIP_BPS):
                        cash -= amt
                        qty += q
                        cost += amt  # engine: cost += full notional (fee included)
                        trades += 1
            else:
                if amt > 0 and amt <= qty:
                    v = value(amt, ref_close)
                    if v >= MIN_NOTIONAL or amt == qty:
                        price, gross, fee, proceeds = sell_fill(amt, opens[i], depth)
                        if price * BPS >= ref_close * (BPS - MAX_SLIP_BPS):
                            cash += proceeds
                            qty -= amt
                            if qty == 0:
                                cost = 0
                            else:
                                cost = cost * qty // (qty + amt) if False else cost - (cost * amt // (qty + amt))
                            trades += 1
            pending = None
        equity = cash + value(qty, closes[i])
        if equity > peak:
            peak = equity
        dd = (peak - equity) / START_CASH
        if dd > max_dd:
            max_dd = dd
        if i < n - 1:
            avg_cost_px = (cost * 10**13 // qty // 10**6) if qty > 0 else 0  # price-scale units approx
            st = {'cash': cash, 'qty': qty, 'cost': cost, 'trades': trades,
                  'avg_cost_px': avg_cost_px, 'close': closes[i]}
            action = decide(i, closes, st)
            if action is not None:
                kind, amt = action
                if kind == 'buy' and qty == 0 or (kind == 'buy' and action):
                    pass
                pending = action
    if qty > 0:
        depth = [int(x) for x in bars[-1]['c_depth']]
        price, gross, fee, proceeds = sell_fill(qty, closes[-1], depth)
        cash += proceeds
        qty = 0
    return {'pnl': cash - START_CASH, 'pnl_usd': (cash - START_CASH) / 1e6,
            'trades': trades, 'max_dd': max_dd, 'final_cash': cash}


def make_grid(slice_usd=150, dip_bps=15, up_bps=15, anchor_bars=30, sl_bps=150, max_pos_usd=1000):
    """Grid scalper: buy a slice when close dips `dip_bps` below anchor (EMA of last anchor_bars
    closes, reset to close after each buy); sell a slice when close rises `up_bps` above the
    position's average cost price; sell all if value falls sl_bps below cost."""
    slice_units = slice_usd * 1_000_000
    max_pos = max_pos_usd * 1_000_000

    def decide(i, closes, st):
        if i < anchor_bars:
            return None
        c = closes[i]
        anchor = sum(closes[i - anchor_bars:i + 1]) / (anchor_bars + 1)
        if st['qty'] > 0:
            val = value(st['qty'], c)
            # stop loss on whole position
            if val * 10000 <= st['cost'] * (10000 - sl_bps):
                return ('sell', st['qty'])
            # take profit on one slice when above avg cost
            avg_px = st['cost'] * 10**13 // st['qty'] // 10**6  # price units
            if c * 10000 >= avg_px * (10000 + up_bps):
                # sell qty worth ~slice at current price
                q = slice_units * 10**13 // (c * 10**6)
                q = min(q, st['qty'])
                return ('sell', q)
            # buy another slice if dipped below anchor and room
            if val < max_pos and c * 10000 <= anchor * (10000 - dip_bps):
                amt = min(slice_units, st['cash'], max_pos - val)
                if amt >= MIN_NOTIONAL:
                    return ('buy', amt)
            return None
        # flat: buy first slice on dip below anchor
        if c * 10000 <= anchor * (10000 - dip_bps) and st['cash'] >= MIN_NOTIONAL:
            amt = min(slice_units, st['cash'])
            return ('buy', amt)
        return None
    return decide


def make_ladder(slice_usd=100, step_bps=10, up_bps=12, sl_bps=100, max_pos_usd=1000):
    """Ladder grid: buy a slice each time close falls `step_bps` below the last buy price
    (first buy: below the rolling 10-bar mean); sell a slice each time close rises `up_bps`
    above average cost; sell all on stop-loss."""
    slice_units = slice_usd * 1_000_000
    max_pos = max_pos_usd * 1_000_000

    def decide(i, closes, st):
        c = closes[i]
        if st['qty'] > 0:
            val = value(st['qty'], c)
            if val * 10000 <= st['cost'] * (10000 - sl_bps):
                return ('sell', st['qty'])
            avg_px = st['cost'] * 10**13 // st['qty'] // 10**6
            if c * 10000 >= avg_px * (10000 + up_bps):
                q = min(slice_units * 10**13 // (c * 10**6), st['qty'])
                return ('sell', q)
            # ladder buy: below last buy anchor (stored in st via closure? use avg cost as proxy)
            # buy when dipped step below the highest close since... use avg cost minus step
            if val < max_pos and c * 10000 <= avg_px * (10000 - step_bps):
                amt = min(slice_units, st['cash'], max_pos - val)
                if amt >= MIN_NOTIONAL:
                    return ('buy', amt)
            return None
        if i < 10:
            return None
        mean10 = sum(closes[i - 9:i + 1]) / 10
        if c * 10000 <= mean10 * (10000 - step_bps) and st['cash'] >= MIN_NOTIONAL:
            return ('buy', min(slice_units, st['cash']))
        return None
    return decide


def eval4h_grid(factory, step=60):
    out = []
    for start in range(0, len(BARS) - 240, step):
        sub = BARS[start:start + 240]
        r = run_grid(sub, factory())
        out.append((r['pnl_usd'], r['trades'], r['max_dd']))
    import statistics
    return {'med_pnl': statistics.median([x[0] for x in out]),
            'med_trades': statistics.median([x[1] for x in out]),
            'min_trades': min(x[1] for x in out),
            'n_ge20': sum(1 for x in out if x[1] >= 20),
            'n': len(out),
            'pos': sum(1 for x in out if x[0] > 0)}


def make_grid2(slice_usd=125, dip_bps=6, up_bps=8, anchor_bars=10, sl_bps=100,
               breakout_bps=20, max_hold=60, max_pos_usd=1000):
    """Dual-mode grid: dip-buy below EMA anchor, breakout-buy on strong 10-bar momentum,
    sell slice above avg cost, sell all on stop-loss or stale hold (max_hold bars without profit)."""
    slice_units = slice_usd * 1_000_000
    max_pos = max_pos_usd * 1_000_000
    stt = {'first_buy_bar': None}

    def decide(i, closes, st):
        if i < anchor_bars:
            return None
        c = closes[i]
        anchor = sum(closes[i - anchor_bars:i + 1]) / (anchor_bars + 1)
        if st['qty'] > 0:
            if stt['first_buy_bar'] is None:
                stt['first_buy_bar'] = i
            val = value(st['qty'], c)
            if val * 10000 <= st['cost'] * (10000 - sl_bps):
                stt['first_buy_bar'] = None
                return ('sell', st['qty'])
            if i - stt['first_buy_bar'] >= max_hold and val <= st['cost']:
                stt['first_buy_bar'] = None
                return ('sell', st['qty'])
            avg_px = st['cost'] * 10**13 // st['qty'] // 10**6
            if c * 10000 >= avg_px * (10000 + up_bps):
                q = min(slice_units * 10**13 // (c * 10**6), st['qty'])
                if st['qty'] - q == 0:
                    stt['first_buy_bar'] = None
                return ('sell', q)
            if val < max_pos and c * 10000 <= anchor * (10000 - dip_bps):
                amt = min(slice_units, st['cash'], max_pos - val)
                if amt >= MIN_NOTIONAL:
                    return ('buy', amt)
            return None
        # flat
        stt['first_buy_bar'] = None
        if c * 10000 <= anchor * (10000 - dip_bps):
            return ('buy', min(slice_units, st['cash']))
        if i >= 10 and (c / closes[i - 10] - 1) * 10000 >= breakout_bps:
            return ('buy', min(slice_units, st['cash']))
        return None
    return decide


def run_dual(bars, decide):
    """Simulator with per-lot tracking. decide(i, closes, st) -> ('buy', amt, leg) | ('sell', qty, leg) | None.
    st: cash, qty, cost, lots=[{'qty','cost','leg','bar'}], trades, close."""
    cash = START_CASH
    lots = []
    trades = 0
    peak = START_CASH
    max_dd = 0.0
    pending = None
    n = len(bars)
    closes = [int(b['c']) for b in bars]
    opens = [int(b['o']) for b in bars]
    for i in range(n):
        if pending is not None and i > 0:
            kind, amt, leg = pending
            depth = [int(x) for x in bars[i]['o_depth']]
            ref_close = closes[i - 1]
            if kind == 'buy':
                if amt >= MIN_NOTIONAL and cash >= amt:
                    price, spend, fee, q = buy_fill(amt, opens[i], depth)
                    if price * BPS <= ref_close * (BPS + MAX_SLIP_BPS):
                        cash -= amt
                        lots.append({'qty': q, 'cost': amt, 'leg': leg, 'bar': i - 1})
                        trades += 1
            else:
                # sell amt qty from lots of `leg` (FIFO), or 'all'
                if leg == 'all':
                    sell_lots = list(lots)
                else:
                    sell_lots = [l for l in lots if l['leg'] == leg]
                avail = sum(l['qty'] for l in sell_lots)
                q = min(amt, avail)
                if q > 0 and (value(q, ref_close) >= MIN_NOTIONAL or q == avail):
                    price, gross, fee, proceeds = sell_fill(q, opens[i], depth)
                    if price * BPS >= ref_close * (BPS - MAX_SLIP_BPS):
                        cash += proceeds
                        rem = q
                        for l in list(sell_lots):
                            take = min(rem, l['qty'])
                            l['qty'] -= take
                            l['cost'] = l['cost'] * l['qty'] // (l['qty'] + take) if l['qty'] > 0 else 0
                            rem -= take
                            if rem == 0:
                                break
                        lots = [l for l in lots if l['qty'] > 0]
                        trades += 1
            pending = None
        qty = sum(l['qty'] for l in lots)
        cost = sum(l['cost'] for l in lots)
        equity = cash + value(qty, closes[i])
        if equity > peak:
            peak = equity
        dd = (peak - equity) / START_CASH
        if dd > max_dd:
            max_dd = dd
        if i < n - 1:
            st = {'cash': cash, 'qty': qty, 'cost': cost, 'lots': lots, 'trades': trades, 'close': closes[i]}
            pending = decide(i, closes, st)
    qty = sum(l['qty'] for l in lots)
    if qty > 0:
        depth = [int(x) for x in bars[-1]['c_depth']]
        price, gross, fee, proceeds = sell_fill(qty, closes[-1], depth)
        cash += proceeds
    return {'pnl': cash - START_CASH, 'pnl_usd': (cash - START_CASH) / 1e6,
            'trades': trades, 'max_dd': max_dd, 'final_cash': cash}


def make_dual(fast_slice=100, fast_dip=6, fast_up=6, fast_cap=400,
              slow_slice=125, slow_dip=8, slow_up=15, slow_cap=600,
              anchor_bars=10, sl_bps=100):
    """Two legs sharing one $1000 position (fast_cap + slow_cap = 1000)."""
    def leg_exposure(lots, leg):
        return sum(value(l['qty'], 0) if False else l['cost'] for l in lots if l['leg'] == leg)

    def decide(i, closes, st):
        if i < anchor_bars:
            return None
        c = closes[i]
        anchor = sum(closes[i - anchor_bars:i + 1]) / (anchor_bars + 1)
        lots = st['lots']
        # stop loss: sell all if total value below cost by sl
        if lots:
            val = value(st['qty'], c)
            if val * 10000 <= st['cost'] * (10000 - sl_bps):
                return ('sell', st['qty'], 'all')
            # sell fast lots at fast target
            for l in lots:
                if l['leg'] == 'fast':
                    avg_px = l['cost'] * 10**13 // l['qty'] // 10**6
                    if c * 10000 >= avg_px * (10000 + fast_up):
                        return ('sell', l['qty'], 'fast')
            for l in lots:
                if l['leg'] == 'slow':
                    avg_px = l['cost'] * 10**13 // l['qty'] // 10**6
                    if c * 10000 >= avg_px * (10000 + slow_up):
                        return ('sell', l['qty'], 'slow')
            # buys
            fast_exp = sum(l['cost'] for l in lots if l['leg'] == 'fast')
            slow_exp = sum(l['cost'] for l in lots if l['leg'] == 'slow')
            if c * 10000 <= anchor * (10000 - fast_dip) and fast_exp + fast_slice * 1_000_000 <= fast_cap * 1_000_000:
                amt = min(fast_slice * 1_000_000, st['cash'])
                if amt >= MIN_NOTIONAL:
                    return ('buy', amt, 'fast')
            if c * 10000 <= anchor * (10000 - slow_dip) and slow_exp + slow_slice * 1_000_000 <= slow_cap * 1_000_000:
                amt = min(slow_slice * 1_000_000, st['cash'])
                if amt >= MIN_NOTIONAL:
                    return ('buy', amt, 'slow')
            return None
        # flat: buy whichever leg's dip triggers (fast first)
        if c * 10000 <= anchor * (10000 - fast_dip):
            return ('buy', min(fast_slice * 1_000_000, st['cash']), 'fast')
        if c * 10000 <= anchor * (10000 - slow_dip):
            return ('buy', min(slow_slice * 1_000_000, st['cash']), 'slow')
        return None
    return decide


def make_grid3(slice_usd=125, dip_bps=6, anchor_bars=10, sl_bps=100,
               trail_bps=6, tp_bps=40, exit_mode='trail'):
    """Buy slice on dip below EMA anchor; exit by trailing stop from post-buy peak,
    hard TP, or stop-loss. exit_mode: 'trail' or 'anchor' (sell when back above anchor+up)."""
    slice_units = slice_usd * 1_000_000
    stt = {'peak': 0, 'buy_bar': -1}

    def decide(i, closes, st):
        if i < anchor_bars:
            return None
        c = closes[i]
        anchor = sum(closes[i - anchor_bars:i + 1]) / (anchor_bars + 1)
        if st['qty'] > 0:
            if stt['buy_bar'] < 0:
                stt['buy_bar'] = i
                stt['peak'] = c
            stt['peak'] = max(stt['peak'], c)
            val = value(st['qty'], c)
            if val * 10000 <= st['cost'] * (10000 - sl_bps):
                stt['buy_bar'] = -1
                return ('sell', st['qty'])
            avg_px = st['cost'] * 10**13 // st['qty'] // 10**6
            if c * 10000 >= avg_px * (10000 + tp_bps):
                stt['buy_bar'] = -1
                return ('sell', st['qty'])
            if exit_mode == 'trail':
                if c * 10000 <= stt['peak'] * (10000 - trail_bps) and c > avg_px:
                    # sell one slice on trailing exit
                    q = min(slice_units * 10**13 // (c * 10**6), st['qty'])
                    if st['qty'] - q == 0:
                        stt['buy_bar'] = -1
                    return ('sell', q)
            else:  # anchor
                if c >= anchor:
                    q = min(slice_units * 10**13 // (c * 10**6), st['qty'])
                    if st['qty'] - q == 0:
                        stt['buy_bar'] = -1
                    return ('sell', q)
            if val < 1000 * 1_000_000 and c * 10000 <= anchor * (10000 - dip_bps):
                amt = min(slice_units, st['cash'], 1000 * 1_000_000 - val)
                if amt >= MIN_NOTIONAL:
                    return ('buy', amt)
            return None
        stt['buy_bar'] = -1
        stt['peak'] = 0
        if c * 10000 <= anchor * (10000 - dip_bps):
            return ('buy', min(slice_units, st['cash']))
        return None
    return decide


def make_grid4(slice_usd=125, dip_bps=8, up_bps=15, anchor_bars=5, sl_bps=150,
               idle_step=20, min_dip=2, max_pos_usd=1000):
    """Fixed-target grid with adaptive dip: each `idle_step` bars without a trade shrinks the
    dip threshold by 1bp (floor min_dip), so quiet/trending windows still trade."""
    slice_units = slice_usd * 1_000_000
    max_pos = max_pos_usd * 1_000_000
    stt = {'last_trade_bar': -10**9}

    def decide(i, closes, st):
        if i < anchor_bars:
            return None
        c = closes[i]
        anchor = sum(closes[i - anchor_bars:i + 1]) / (anchor_bars + 1)
        idle = i - stt['last_trade_bar']
        dip = max(min_dip, dip_bps - idle // idle_step)
        if st['qty'] > 0:
            val = value(st['qty'], c)
            if val * 10000 <= st['cost'] * (10000 - sl_bps):
                stt['last_trade_bar'] = i
                return ('sell', st['qty'])
            avg_px = st['cost'] * 10**13 // st['qty'] // 10**6
            if c * 10000 >= avg_px * (10000 + up_bps):
                q = min(slice_units * 10**13 // (c * 10**6), st['qty'])
                stt['last_trade_bar'] = i
                return ('sell', q)
            if val < max_pos and c * 10000 <= anchor * (10000 - dip):
                amt = min(slice_units, st['cash'], max_pos - val)
                if amt >= MIN_NOTIONAL:
                    stt['last_trade_bar'] = i
                    return ('buy', amt)
            return None
        if c * 10000 <= anchor * (10000 - dip) and st['cash'] >= MIN_NOTIONAL:
            stt['last_trade_bar'] = i
            return ('buy', min(slice_units, st['cash']))
        return None
    return decide


def make_grid5(slice_usd=125, dip_bps=8, up_bps=10, anchor_bars=5, sl_bps=100,
               tight_dip=6, tight_up=6, pace_bars=12, lag=2, max_pos_usd=1000):
    """Pace-adaptive grid: base bands normally; if trades fall behind the pace
    needed for 20 trades per 240 bars (1 per `pace_bars`), switch to tight bands
    until the pace recovers."""
    slice_units = slice_usd * 1_000_000
    max_pos = max_pos_usd * 1_000_000

    def decide(i, closes, st):
        if i < anchor_bars:
            return None
        c = closes[i]
        anchor = sum(closes[i - anchor_bars:i + 1]) / (anchor_bars + 1)
        # pace check: trades so far vs bars seen
        expected = i / pace_bars
        tight = st['trades'] < expected - lag
        dip = tight_dip if tight else dip_bps
        up = tight_up if tight else up_bps
        if st['qty'] > 0:
            val = value(st['qty'], c)
            if val * 10000 <= st['cost'] * (10000 - sl_bps):
                return ('sell', st['qty'])
            avg_px = st['cost'] * 10**13 // st['qty'] // 10**6
            if c * 10000 >= avg_px * (10000 + up):
                q = min(slice_units * 10**13 // (c * 10**6), st['qty'])
                return ('sell', q)
            if val < max_pos and c * 10000 <= anchor * (10000 - dip):
                amt = min(slice_units, st['cash'], max_pos - val)
                if amt >= MIN_NOTIONAL:
                    return ('buy', amt)
            return None
        if c * 10000 <= anchor * (10000 - dip) and st['cash'] >= MIN_NOTIONAL:
            return ('buy', min(slice_units, st['cash']))
        return None
    return decide


def make_grid6(slice_usd=125, dip_bps=8, up_bps=10, anchor_bars=5, sl_bps=100,
               pace_bars=12, lag=6, filler_up_bps=3, filler_max_hold=10, max_pos_usd=1000):
    """Base grid + bounded filler: when flat and at least `lag` trades behind the
    pace for 20 trades per 240 bars, buy one slice at market; exit it at +filler_up_bps
    or after filler_max_hold bars, whichever first."""
    slice_units = slice_usd * 1_000_000
    max_pos = max_pos_usd * 1_000_000
    stt = {'filler_bar': -1, 'filler_close': 0}

    def decide(i, closes, st):
        if i < anchor_bars:
            return None
        c = closes[i]
        anchor = sum(closes[i - anchor_bars:i + 1]) / (anchor_bars + 1)
        if stt['filler_bar'] >= 0:
            # holding a filler slice: exit on small profit or timeout
            if st['qty'] == 0:
                stt['filler_bar'] = -1
                return None
            if c * 10000 >= stt['filler_close'] * (10000 + filler_up_bps) or i - stt['filler_bar'] >= filler_max_hold:
                stt['filler_bar'] = -1
                return ('sell', st['qty'])
            return None
        if st['qty'] > 0:
            val = value(st['qty'], c)
            if val * 10000 <= st['cost'] * (10000 - sl_bps):
                return ('sell', st['qty'])
            avg_px = st['cost'] * 10**13 // st['qty'] // 10**6
            if c * 10000 >= avg_px * (10000 + up_bps):
                q = min(slice_units * 10**13 // (c * 10**6), st['qty'])
                return ('sell', q)
            if val < max_pos and c * 10000 <= anchor * (10000 - dip_bps):
                amt = min(slice_units, st['cash'], max_pos - val)
                if amt >= MIN_NOTIONAL:
                    return ('buy', amt)
            return None
        # flat: base dip-buy, or filler when far behind pace
        if c * 10000 <= anchor * (10000 - dip_bps) and st['cash'] >= MIN_NOTIONAL:
            return ('buy', min(slice_units, st['cash']))
        if st['trades'] < i / pace_bars - lag and st['cash'] >= MIN_NOTIONAL:
            stt['filler_bar'] = i
            stt['filler_close'] = c
            return ('buy', min(slice_units, st['cash']))
        return None
    return decide
