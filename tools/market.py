#!/usr/bin/env python3
"""Инструмент рынка для Opus (только чтение). Примеры:
  market.py top [N]                 — топ-N USDT-перпетуалов BYDFi по обороту 24ч: цена, изм. 24ч/7д, фандинг
  market.py kline SYMBOL TF [N]     — свечи (TF: 5m 15m 1h 4h 1d), N до 500, CSV
  market.py oi SYMBOL [TF] [N]      — позиционирование с OKX (ликвидная биржа): открытый интерес в $, соотношение лонг/шорт
                                      аккаунтов, объём тейкер-покупок/продаж. TF: 5m 15m 1h 4h 1d (по умолч. 1h), N строк (24)
  market.py movers [N]              — сильнейшие росты/падения 24ч среди ликвидных (оборот > $5M)
  market.py funding [N]             — крайние ставки фандинга среди ликвидных
  market.py trades [N]              — мои закрытые сделки
  market.py signals                 — сигналы правил T/B на последней закрытой 4h-свече и положение монет в канале
"""
import sys, os, time, datetime
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from bot import market, db


def oi_change(sym, hold, hours):
    r = db.rows('SELECT hold FROM oi WHERE symbol=? AND ts<=? ORDER BY ts DESC LIMIT 1', (sym, time.time() - hours * 3600))
    return f"{(hold / r[0]['hold'] - 1) * 100:+.1f}%" if r and r[0]['hold'] else 'н/д'


def row(t):
    p = float(t['lastPrice']); hold = float(t['holdVol'])
    r = t.get('riseFallRates') or {}
    return (f"{t['symbol']:<16} {p:<12.6g} 24ч {float(t['riseFallRate'])*100:+6.1f}% 7д {float(r.get('r7') or 0)*100:+6.1f}% "
            f"об24ч ${float(t['amount24'])/1e6:8.1f}M фанд {float(t.get('fundingRate') or 0)*100:+.4f}%")


def liquid(tk, mn=5e6):
    return [t for t in tk.values() if float(t['amount24']) > mn]


def main(a):
    cmd = a[0] if a else 'help'
    if cmd == 'top':
        n = int(a[1]) if len(a) > 1 else 30
        for t in sorted(market.tickers().values(), key=lambda t: -float(t['amount24']))[:n]:
            print(row(t))
    elif cmd == 'movers':
        n = int(a[1]) if len(a) > 1 else 10
        L = sorted(liquid(market.tickers()), key=lambda t: float(t['riseFallRate']))
        print('-- падения'); [print(row(t)) for t in L[:n]]
        print('-- рост'); [print(row(t)) for t in L[::-1][:n]]
    elif cmd == 'funding':
        n = int(a[1]) if len(a) > 1 else 10
        L = sorted(liquid(market.tickers()), key=lambda t: float(t.get('fundingRate') or 0))
        print('-- самый отрицательный'); [print(row(t)) for t in L[:n]]
        print('-- самый положительный'); [print(row(t)) for t in L[::-1][:n]]
    elif cmd == 'kline':
        sym, tf = a[1].upper(), a[2]
        n = min(int(a[3]) if len(a) > 3 else 100, 500)
        print('time_utc,open,high,low,close,turnover_usd')
        for k in market.klines(sym, tf, n):
            ts = time.strftime('%m-%d %H:%M', time.gmtime(k['t']))
            print(f"{ts},{k['o']},{k['h']},{k['l']},{k['c']},{k['v']:.0f}")
    elif cmd == 'oi':
        sym = a[1].upper()
        tf = {'5m': '5m', '15m': '15m', '1h': '1H', '4h': '4H', '1d': '1D'}.get(a[2].lower() if len(a) > 2 else '1h', '1H')
        n = min(int(a[3]) if len(a) > 3 else 24, 100)
        inst = sym.replace('_USDT', '') + '-USDT-SWAP'
        import httpx
        def okx(path, **p):
            r = httpx.get('https://www.okx.com/api/v5/' + path, params=p, timeout=15).json()
            if r.get('code') != '0':
                raise RuntimeError(f"OKX {path}: {r.get('msg')}")
            return {int(x[0]): x[1:] for x in r['data']}
        try:
            oi = okx('rubik/stat/contracts/open-interest-history', instId=inst, period=tf, limit=n)
        except Exception as e:
            print(f'на OKX нет {inst} ({e}) — данных позиционирования нет'); return
        ls = okx('rubik/stat/contracts/long-short-account-ratio-contract', instId=inst, period=tf, limit=n)
        tv = okx('rubik/stat/taker-volume-contract', instId=inst, period=tf, limit=n, unit=2)
        print(f'OKX {inst}, шаг {tf}: OI_usd (открытый интерес), dOI% к пред., long/short аккаунтов, taker buy/sell объём $, buy%')
        print('time_utc,oi_usd_M,dOI%,long_short_ratio,taker_buy_M,taker_sell_M,buy%')
        prev = None
        for ts in sorted(oi):
            v = float(oi[ts][2]); d = f'{(v/prev-1)*100:+.2f}' if prev else ''
            prev = v
            b, sl = (float(tv[ts][0]), float(tv[ts][1])) if ts in tv else (0, 0)
            print(f"{time.strftime('%m-%d %H:%M', time.gmtime(ts/1000))},{v/1e6:.2f},{d},{round(float(ls[ts][0]),2) if ts in ls else ''},"
                  f"{b/1e6:.2f},{sl/1e6:.2f},{b/(b+sl)*100 if b+sl else 0:.0f}")
    elif cmd == 'signals':
        from bot import signals
        sg, info = signals.scan()
        print('\n'.join([signals.fmt(x) for x in sg] or ['сигналов нет'])); print('\n'.join(info))
    elif cmd == 'trades':
        n = int(a[1]) if len(a) > 1 else 30
        for t in db.rows('SELECT * FROM trades ORDER BY closed DESC LIMIT ?', (n,)):
            print(f"{time.strftime('%m-%d %H:%M', time.gmtime(t['closed']))} {t['symbol']} {t['side']} "
                  f"{t['entry']:.6g}->{t['exit']:.6g} {t['pnl']:+.2f}$ R={t['r'] if t['r'] is None else round(t['r'],2)} "
                  f"выход:{t['exit_reason']} | {t['reason'][:150]}")
    else:
        print(__doc__)


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Exception as e:
        print('ошибка:', e); print(__doc__)
