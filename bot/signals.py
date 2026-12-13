"""Механические сигналы стратегии v3 (правила T и B из лаборатории Opus) на 4h-свечах BYDFi.
Считаются по последней ЗАКРЫТОЙ 4h-свече — так же, как в бэктесте (решение на закрытии, вход сразу после)."""
import time
from . import market

COINS = ['BTC_USDT', 'ETH_USDT', 'SOL_USDT', 'XRP_USDT', 'DOGE_USDT']
N, K_ATR, ATR_N, EMA_N = 30, 2.5, 42, 200
B_DROP, B_RR = 0.12, 2.5


def _ema(xs, n):
    a, e, out = 2 / (n + 1), xs[0], []
    for x in xs:
        e = a * x + (1 - a) * e
        out.append(e)
    return out


def scan(coins=COINS):
    res, info = [], []
    now = time.time()
    for sym in coins:
        try:
            k = market.klines(sym, '4h', 500)
        except Exception as e:
            info.append(f'{sym}: нет данных ({e})'); continue
        k = [x for x in k if x['t'] + 4 * 3600 <= now + 30]          # только закрытые свечи
        if len(k) < N + ATR_N + 2:
            continue
        o, h, l, c = ([x[f] for x in k] for f in 'ohlc')
        tr = [h[0] - l[0]] + [max(h[i], c[i - 1]) - min(l[i], c[i - 1]) for i in range(1, len(k))]
        atr = sum(tr[-ATR_N:]) / ATR_N
        ema = _ema(c, EMA_N)[-1]
        i = len(k) - 1
        hh, ll = max(h[i - N:i]), min(l[i - N:i])
        hh_prev, ll_prev = max(h[i - 1 - N:i - 1]), min(l[i - 1 - N:i - 1])
        bar = time.strftime('%m-%d %H:%M', time.gmtime(k[i]['t']))
        base = dict(symbol=sym, bar=bar, bar_t=k[i]['t'], close=c[i], atr=atr, atr_pct=atr / c[i] * 100)
        if c[i] > hh and c[i - 1] <= hh_prev and c[i] > ema:
            res.append({**base, 'rule': 'T', 'side': 'long', 'stop': c[i] - K_ATR * atr, 'take': None, 'hold_hours': 480})
        if c[i] < ll and c[i - 1] >= ll_prev and c[i] < ema:
            res.append({**base, 'rule': 'T', 'side': 'short', 'stop': c[i] + K_ATR * atr, 'take': None, 'hold_hours': 480})
        ret12 = c[i] / c[i - 12] - 1
        rng = h[i] - l[i]
        if ret12 < -B_DROP and rng > 0 and (c[i] - l[i]) / rng > 0.5:
            st = min(l[i - 11:i + 1]) - 0.5 * atr
            res.append({**base, 'rule': 'B', 'side': 'long', 'stop': st, 'take': c[i] + B_RR * (c[i] - st), 'hold_hours': 48})
        info.append(f"{sym} 4h-закрытие {bar}: {c[i]:.6g} | канал30 {ll:.6g}–{hh:.6g} | EMA200 {ema:.6g} ({'выше' if c[i] > ema else 'ниже'}) | "
                    f"ATR42 {atr/c[i]*100:.2f}% | 48ч {ret12*100:+.1f}%")
    return res, info


def fmt(s):
    t = f"{s['take']:.6g}" if s['take'] else 'нет'
    return (f"СИГНАЛ {s['rule']} {s['symbol']} {s['side']} (свеча {s['bar']} UTC закрылась {s['close']:.6g}): "
            f"стоп {s['stop']:.6g} ({abs(s['close']-s['stop'])/s['close']*100:.1f}%), тейк {t}, удержание {s['hold_hours']}ч")
