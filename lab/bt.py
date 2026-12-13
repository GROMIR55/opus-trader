"""Библиотека бэктеста для лаборатории Opus. Данные Binance USDT-M (почти как BYDFi — цены совпадают с точностью до долей %).

    import sys; sys.path.insert(0, '/srv/opus-lab/lib'); from bt import *

ДАННЫЕ (/srv/opus-lab/data), индекс — время UTC начала свечи:
    load('BTC', '1h')   — свечи 1h с 2024-01: open high low close volume quote_volume taker_buy_quote
    load('BTC', '5m')   — свечи 5m за ~6 последних месяцев
    funding('BTC')      — ставка фандинга (rate) каждые 8ч с 2024-01
    metrics('BTC')      — 5-минутные метрики за ~90 дней: sum_open_interest_value (OI в $),
                          count_long_short_ratio, sum_toptrader_long_short_ratio, sum_taker_long_short_vol_ratio
    COINS               — список монет
    atr(df, n)          — средний истинный диапазон; resample(df, '4h') — свечи старшего ТФ

СИГНАЛЫ — DataFrame или список dict, по одному на сделку:
    time   — время свечи, на ЗАКРЫТИИ которой принято решение (вход — по open следующей свечи; так нет заглядывания вперёд)
    side   — 'long' / 'short'
    stop   — цена стопа (обязательно); take — цена тейка или None
    hold   — максимум свечей удержания (по умолчанию 48)
    limit  — необязательно: цена лимитного входа; ждём касания не дольше ttl свечей (по умолч. 6), иначе отмена
    coin   — для мультимонетных тестов (тогда передавайте dict {coin: df} в data)

    res = backtest(df_or_dict, signals)   →  res.trades (DataFrame), res.stats (dict), print(res) — сводка
    walk_forward(res.trades, parts=4)      →  статистика по последовательным периодам (устойчивость!)

ИЗДЕРЖКИ: тейкер 0.06% за сторону, проскальзывание 0.05% на рыночных входах и стопах (лимитка/тейк — без проскальзывания,
мейкер 0.02%). Внутри одной свечи, если задеты и стоп, и тейк — считаем СТОП (консервативно).
Позиция одна на монету: сигналы, пришедшие пока позиция открыта, пропускаются.

ЧЕСТНОСТЬ: не подбирайте параметры на всей истории и не хвалите себя за лучший из 50 вариантов. Подбор — на первой
половине, проверка — на второй (split='2025-07-01' и т.п.), смотрите walk_forward: стратегия должна быть в плюсе в большинстве
периодов, а не за счёт одного месяца. Меньше ~40 сделок — статистически почти ничего не значит.
"""
import os
import numpy as np
import pandas as pd

DATA = '/srv/opus-lab/data'
COINS = sorted({f.split('_')[0] for f in os.listdir(DATA) if f.endswith('_1h.parquet')}) if os.path.isdir(DATA) else []
TAKER, MAKER, SLIP = 0.0006, 0.0002, 0.0005


def load(coin, tf='1h'):
    return pd.read_parquet(f'{DATA}/{coin}_{tf}.parquet')


def funding(coin):
    return pd.read_parquet(f'{DATA}/{coin}_funding.parquet')


def metrics(coin):
    return pd.read_parquet(f'{DATA}/{coin}_metrics.parquet')


def resample(df, rule):
    return df.resample(rule, label='left', closed='left').agg(
        {'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum', 'quote_volume': 'sum',
         'taker_buy_quote': 'sum'}).dropna()


def atr(df, n=14):
    pc = df['close'].shift()
    tr = pd.concat([df['high'] - df['low'], (df['high'] - pc).abs(), (df['low'] - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


class Result:
    def __init__(self, trades):
        self.trades = trades
        self.stats = stats(trades)

    def __repr__(self):
        s = self.stats
        if not s['n']:
            return 'сделок нет'
        return (f"сделок {s['n']} | win {s['win']:.0%} | средний R {s['avg_r']:+.3f} | сумма R {s['sum_r']:+.1f} | PF {s['pf']:.2f} | "
                f"макс. просадка {s['max_dd_r']:.1f}R | лонг {s['long_n']} ({s['long_avg']:+.2f}R) шорт {s['short_n']} ({s['short_avg']:+.2f}R) | "
                f"капитал при риске 1%: x{s['growth_1pct']:.2f}")


def stats(t):
    if t is None or not len(t):
        return {'n': 0}
    r = t['r']
    eq = r.cumsum()
    g = (1 + 0.01 * r).prod()
    pos, neg = r[r > 0].sum(), -r[r < 0].sum()
    L, S = t[t.side == 'long'], t[t.side == 'short']
    return {'n': len(t), 'win': (r > 0).mean(), 'avg_r': r.mean(), 'sum_r': r.sum(), 'pf': pos / neg if neg else np.inf,
            'max_dd_r': (eq.cummax() - eq).max(), 'growth_1pct': g,
            'long_n': len(L), 'long_avg': L.r.mean() if len(L) else 0, 'short_n': len(S), 'short_avg': S.r.mean() if len(S) else 0}


def walk_forward(t, parts=4):
    if not len(t):
        return pd.DataFrame()
    t = t.sort_values('entry_time')
    bounds = np.array_split(np.arange(len(t)), parts)
    rows = []
    for b in bounds:
        x = t.iloc[b]
        st = stats(x)
        rows.append({'с': x.entry_time.iloc[0].date(), 'по': x.entry_time.iloc[-1].date(), 'сделок': st['n'],
                     'win': round(st['win'], 2), 'avg_r': round(st['avg_r'], 3), 'sum_r': round(st['sum_r'], 1)})
    return pd.DataFrame(rows)


def _run_one(df, sigs, coin=''):
    o, h, l, c = (df[k].to_numpy() for k in ('open', 'high', 'low', 'close'))
    idx = df.index
    pos_of = {t: i for i, t in enumerate(idx)}
    out, busy_until = [], -1
    for s in sigs:
        i = pos_of.get(pd.Timestamp(s['time']))
        if i is None or i + 1 >= len(df) or i < busy_until:
            continue
        side = s['side']; sg = 1 if side == 'long' else -1
        stop, take = float(s['stop']), (float(s['take']) if s.get('take') is not None and not pd.isna(s.get('take')) else None)
        hold = int(s.get('hold', 48))
        lim = s.get('limit')
        j = i + 1
        if lim is not None and not pd.isna(lim):
            ttl = int(s.get('ttl', 6)); filled = None
            for k in range(i + 1, min(i + 1 + ttl, len(df))):
                if (sg > 0 and l[k] <= lim) or (sg < 0 and h[k] >= lim):
                    filled = k; break
            if filled is None:
                continue
            j, entry, fee_in = filled, float(lim), MAKER
        else:
            entry, fee_in = o[j] * (1 + sg * SLIP), TAKER
        risk = (entry - stop) * sg
        if risk <= 0:
            continue
        exit_px, why, k = None, 'time', j
        last = min(j + hold, len(df) - 1)
        for k in range(j, last + 1):
            if k == j and lim is None:
                pass
            hit_stop = l[k] <= stop if sg > 0 else h[k] >= stop
            hit_take = take is not None and (h[k] >= take if sg > 0 else l[k] <= take)
            if hit_stop:
                gap = o[k] if (sg > 0 and o[k] < stop) or (sg < 0 and o[k] > stop) else stop
                exit_px, why, fee_out = gap * (1 - sg * SLIP), 'stop', TAKER; break
            if hit_take:
                exit_px, why, fee_out = take, 'take', MAKER; break
        if exit_px is None:
            exit_px, fee_out, k = c[last] * (1 - sg * SLIP), TAKER, last
        pnl = (exit_px - entry) * sg - entry * fee_in - exit_px * fee_out
        out.append({'coin': coin or s.get('coin', ''), 'side': side, 'entry_time': idx[j], 'exit_time': idx[k], 'entry': entry,
                    'exit': exit_px, 'stop': stop, 'take': take, 'why': why, 'r': pnl / risk, 'stop_pct': risk / entry * 100,
                    'bars': k - j + 1})
        busy_until = k + 1
    return out


def backtest(data, signals):
    sigs = signals.to_dict('records') if isinstance(signals, pd.DataFrame) else list(signals)
    sigs.sort(key=lambda s: pd.Timestamp(s['time']))
    if isinstance(data, dict):
        out = []
        for coin, df in data.items():
            out += _run_one(df, [s for s in sigs if s.get('coin') == coin], coin)
    else:
        out = _run_one(data, sigs)
    t = pd.DataFrame(out)
    if len(t):
        t = t.sort_values('entry_time').reset_index(drop=True)
    return Result(t)
