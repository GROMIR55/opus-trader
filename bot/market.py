"""Публичные данные BYDFi Futures (без ключей)."""
import time, httpx

BASE = 'https://api.bydfi.com'
INTERVALS = {'5m': 'Min5', '15m': 'Min15', '1h': 'Min60', '4h': 'Hour4', '1d': 'Day1'}


def _get(path, params=None):
    last = None
    for _ in range(3):
        try:
            r = httpx.get(BASE + path, params=params, timeout=15)
            j = r.json()
            if j.get('code', 0) != 0:
                raise RuntimeError(f"{path}: {j.get('code')} {j.get('message')}")
            return j['data']
        except Exception as e:
            last = e
            time.sleep(1)
    raise RuntimeError(f'BYDFi {path}: {last}')


def tickers():
    """{symbol: ticker} только USDT-перпетуалы."""
    return {t['symbol']: t for t in _get('/api/v1/contract/ticker') if t['symbol'].endswith('_USDT')}


def klines(symbol, interval='1h', limit=100):
    d = _get(f'/api/v1/contract/kline/{symbol}', {'interval': INTERVALS.get(interval, interval)})
    rows = [dict(t=d['time'][i], o=d['open'][i], h=d['high'][i], l=d['low'][i], c=d['close'][i], v=d['amount'][i])
            for i in range(len(d['time']))]
    return rows[-limit:]


def funding():
    return {f['symbol']: f for f in _get('/api/v1/contract/funding_rate')}


_atr_cache = {}


def atr_pct(symbol, n=24):
    """Средний истинный диапазон 1h-свечи за n часов, % от цены (кэш 10 мин)."""
    c = _atr_cache.get(symbol)
    if c and time.time() - c[0] < 600:
        return c[1]
    k = klines(symbol, '1h', n + 1)
    trs = [max(k[i]['h'], k[i - 1]['c']) - min(k[i]['l'], k[i - 1]['c']) for i in range(1, len(k))]
    v = sum(trs) / len(trs) / k[-1]['c'] * 100
    _atr_cache[symbol] = (time.time(), v)
    return v
