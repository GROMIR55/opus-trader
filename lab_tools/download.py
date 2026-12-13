"""Скачивает историю Binance USDT-M в /srv/opus-lab/data (parquet). Повторный запуск докачивает новое."""
import io, os, sys, zipfile, datetime as dt, concurrent.futures as cf
import httpx, pandas as pd

OUT = '/srv/opus-lab/data'
COINS = ['BTC', 'ETH', 'SOL', 'XRP', 'DOGE', 'BNB', 'ADA', 'AVAX', 'LINK', 'SUI', 'LTC', 'TRX', 'DOT', 'BCH', 'NEAR']
B = 'https://data.binance.vision/data/futures/um'
H = httpx.Client(timeout=60)
KCOLS = ['open_time', 'open', 'high', 'low', 'close', 'volume', 'close_time', 'quote_volume', 'trades', 'taker_buy_volume', 'taker_buy_quote', 'ignore']


def get_zip(url):
    for _ in range(3):
        try:
            r = H.get(url)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            z = zipfile.ZipFile(io.BytesIO(r.content))
            raw = z.read(z.namelist()[0])
            first = raw[:200].decode(errors='ignore')
            header = 0 if any(c.isalpha() for c in first.split('\n')[0]) else None
            return pd.read_csv(io.BytesIO(raw), header=header)
        except Exception as e:
            err = e
    print('fail', url, err, flush=True)
    return None


def months(start):
    d = start
    today = dt.date.today().replace(day=1)
    while d < today:
        yield d.strftime('%Y-%m')
        d = (d + dt.timedelta(days=32)).replace(day=1)


def days(n):
    t = dt.date.today()
    first_of_month = t.replace(day=1)
    d = first_of_month if n is None else t - dt.timedelta(days=n)
    while d < t:
        yield d.strftime('%Y-%m-%d')
        d += dt.timedelta(days=1)


def klines(coin, tf, start):
    sym = coin + 'USDT'
    urls = [f'{B}/monthly/klines/{sym}/{tf}/{sym}-{tf}-{m}.zip' for m in months(start)]
    urls += [f'{B}/daily/klines/{sym}/{tf}/{sym}-{tf}-{d}.zip' for d in days(None)]
    with cf.ThreadPoolExecutor(8) as ex:
        dfs = [d for d in ex.map(get_zip, urls) if d is not None]
    if not dfs:
        return
    df = pd.concat([d.set_axis(KCOLS, axis=1) for d in dfs])
    df = df[['open_time', 'open', 'high', 'low', 'close', 'volume', 'quote_volume', 'taker_buy_quote']].astype(float)
    df['time'] = pd.to_datetime(df.pop('open_time'), unit='ms', utc=True)
    df = df.drop_duplicates('time').sort_values('time').set_index('time')
    df.to_parquet(f'{OUT}/{coin}_{tf}.parquet')
    print(coin, tf, len(df), df.index[0], df.index[-1], flush=True)


def funding(coin, start):
    sym = coin + 'USDT'
    with cf.ThreadPoolExecutor(8) as ex:
        dfs = [d for d in ex.map(get_zip, [f'{B}/monthly/fundingRate/{sym}/{sym}-fundingRate-{m}.zip' for m in months(start)]) if d is not None]
    if not dfs:
        return
    df = pd.concat(dfs)
    df = df.rename(columns={'last_funding_rate': 'rate'})
    df['time'] = pd.to_datetime(df['calc_time'], unit='ms', utc=True)
    df = df[['time', 'rate']].drop_duplicates('time').sort_values('time').set_index('time')
    df.to_parquet(f'{OUT}/{coin}_funding.parquet')
    print(coin, 'funding', len(df), flush=True)


def metrics(coin, n):
    sym = coin + 'USDT'
    with cf.ThreadPoolExecutor(8) as ex:
        dfs = [d for d in ex.map(get_zip, [f'{B}/daily/metrics/{sym}/{sym}-metrics-{d}.zip' for d in days(n)]) if d is not None]
    if not dfs:
        return
    df = pd.concat(dfs)
    df['time'] = pd.to_datetime(df['create_time'], utc=True)
    df = df.drop(columns=['create_time', 'symbol']).drop_duplicates('time').sort_values('time').set_index('time').astype(float)
    df.to_parquet(f'{OUT}/{coin}_metrics.parquet')
    print(coin, 'metrics', len(df), flush=True)


if __name__ == '__main__':
    for c in COINS:
        klines(c, '1h', dt.date(2024, 1, 1))
        klines(c, '5m', (dt.date.today() - dt.timedelta(days=183)).replace(day=1))
        funding(c, dt.date(2024, 1, 1))
        metrics(c, 90)
    os.system(f'chmod -R g+rw {OUT}')
    print('DONE', flush=True)
