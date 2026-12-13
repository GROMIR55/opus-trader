"""Реальная торговля на BYDFi. Тот же интерфейс, что у paper.py. Источник правды — биржа; локальная БД хранит наши метаданные
(почему вошли, стоп/тейк, срок). Стоп и тейк всегда стоят НА БИРЖЕ (прикрепляются к ордеру при создании) — если бот упадёт,
позиция всё равно защищена."""
import os, time, hmac, hashlib, json, math, threading
import httpx
from . import db, market

BASE = 'https://api.bydfi.com'
FEE = 0.0006

DEFAULT_LIMITS = {
    'max_positions': 3,          # позиций + лимиток одновременно
    'max_risk_pct': 2.0,         # макс. убыток до стопа на сделку, % капитала
    'max_total_risk_pct': 5.0,   # сумма рисков всех открытых позиций и лимиток
    'max_leverage': 5.0,         # суммарный объём / капитал
    'daily_loss_pct': 6.0,       # дневной убыток → новые входы запрещены до 00:00 UTC
    'max_drawdown_pct': 25.0,    # просадка от максимума капитала → торговля останавливается до ручного запуска
    'min_stop_pct': 0.4, 'max_stop_pct': 15.0,
}


class Client:
    def __init__(self):
        self.key = os.environ.get('BYDFI_API_KEY', '').strip()
        self.secret = os.environ.get('BYDFI_API_SECRET', '').strip()
        self.http = httpx.Client(base_url=BASE, timeout=15)
        self.contracts = {}
        self.lock = threading.Lock()

    def req(self, method, path, params=None, body=None, private=True):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        qs = '&'.join(f'{k}={params[k]}' for k in sorted(params))
        headers, content = {}, None
        if body is not None:
            content = json.dumps(body, separators=(',', ':'))
            headers['Content-Type'] = 'application/json'
        if private:
            ts = str(int(time.time() * 1000))
            sig = hmac.new(self.secret.encode(), (self.key + ts + (content if content is not None else qs)).encode(), hashlib.sha256).hexdigest()
            headers.update({'ApiKey': self.key, 'Request-Time': ts, 'Signature': sig, 'Recv-Window': '10'})
        last = None
        for attempt in range(3):
            try:
                with self.lock:
                    r = self.http.request(method, path + ('?' + qs if qs else ''), content=content, headers=headers)
                j = r.json()
                break
            except Exception as e:
                last = e
                if method == 'POST':      # POST не повторяем вслепую — может задвоить ордер
                    raise RuntimeError(f'{path}: сеть: {e}')
                time.sleep(1 + attempt)
        else:
            raise RuntimeError(f'{path}: сеть: {last}')
        if not j.get('success', False) and j.get('code', 0) != 0:
            raise RuntimeError(f"{path}: {j.get('code')} {j.get('message') or j.get('msg')}")
        return j.get('data')

    def contract(self, sym):
        if not self.contracts:
            d = self.req('GET', '/api/v1/contract/detail', private=False)
            self.contracts = {c['symbol']: c for c in d if c.get('futureType') == 1}
        return self.contracts.get(sym)

    def asset(self):
        return self.req('GET', '/api/v1/private/account/asset/USDT')

    def positions(self):
        return self.req('GET', '/api/v1/private/position/open_positions') or []

    def open_orders(self):
        return self.req('GET', '/api/v1/private/order/list/open_orders') or []

    def stop_orders(self):
        return self.req('GET', '/api/v1/private/stoporder/open_orders') or []

    def history(self, n=30):
        return self.req('GET', '/api/v1/private/position/list/history_positions', {'page_num': 1, 'page_size': n}) or []

    def order(self, **body):
        return self.req('POST', '/api/v1/private/order/create', body=body)

    def cancel(self, ids):
        return self.req('POST', '/api/v1/private/order/cancel', body=[str(i) for i in ids])

    def place_stop(self, position_id, vol, stop, take):
        return self.req('POST', '/api/v1/private/stoporder/place', body={
            'positionId': position_id, 'vol': vol, 'lossTrend': 1, 'profitTrend': 1, 'stopLossType': 0, 'takeProfitType': 0,
            'stopLossPrice': stop, 'takeProfitPrice': take or 0})

    def change_stop(self, stop_id, stop, take):
        return self.req('POST', '/api/v1/private/stoporder/change_plan_price', body={
            'stopPlanOrderId': stop_id, 'stopLossPrice': stop, 'takeProfitPrice': take or 0, 'lossTrend': 1, 'profitTrend': 1})


C = Client()
_cache = {'asset': None, 'ts': 0, 'positions': [], 'stops': [], 'orders': []}


def rnd(sym, price):
    c = C.contract(sym)
    unit, sc = float(c['priceUnit']), int(c['priceScale'])
    return round(round(price / unit) * unit, sc)


def limits():
    return {**DEFAULT_LIMITS, **(db.get('limits') or {})}


def sign(side):
    return 1 if side == 'long' else -1


def upnl(p, price):
    return sign(p['side']) * (price - p['entry']) * p['qty']


def refresh():
    _cache['asset'] = C.asset()
    _cache['positions'] = C.positions()
    _cache['stops'] = C.stop_orders()
    _cache['orders'] = C.open_orders()
    _cache['ts'] = time.time()


def equity(prices=None):
    if not _cache['asset'] or time.time() - _cache['ts'] > 60:
        refresh()
    return float(_cache['asset']['equity'])


def balance():
    if not _cache['asset']:
        refresh()
    return float(_cache['asset']['availableBalance'])


def day_start():
    t = time.gmtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, 0)) - time.timezone


def day_pnl():
    return db.rows('SELECT COALESCE(SUM(pnl),0) s FROM trades WHERE closed>=?', (day_start(),))[0]['s']


def halted():
    """Причина запрета новых входов или None."""
    L = limits()
    eq = equity()
    peak = max(db.get('peak_equity', eq), eq)
    db.put('peak_equity', peak)
    if eq <= peak * (1 - L['max_drawdown_pct'] / 100):
        return f"просадка {(1-eq/peak)*100:.1f}% от максимума ${peak:.2f} — торговля остановлена до ручного запуска"
    if day_pnl() <= -db.get('day_start_equity', eq) * L['daily_loss_pct'] / 100:
        return 'дневной лимит убытка исчерпан'
    return None


def _ex_side(side, opening):
    return {('long', True): 1, ('short', True): 3, ('long', False): 4, ('short', False): 2}[(side, opening)]


def _record_close(p, h, why=None):
    """p — локальная позиция, h — запись из history_positions."""
    exit_px = float(h.get('closeAvgPrice') or h.get('newCloseAvgPrice') or 0)
    pnl = float(h.get('realised') or 0)
    fees = float(h.get('totalFee') or 0)
    if not why:
        why = 'manual'
        if exit_px and p['stop'] and abs(exit_px - p['stop']) / p['stop'] < 0.004:
            why = 'stop'
        elif exit_px and p['take'] and abs(exit_px - p['take']) / p['take'] < 0.004:
            why = 'take'
        why = db.get(f"closing_{p['ex_id']}") or why
    risk = abs(p['entry'] - p['stop0']) * p['qty'] if p.get('stop0') else None
    db.exe('DELETE FROM positions WHERE id=?', (p['id'],))
    db.exe('INSERT INTO trades(symbol,side,qty,entry,exit,pnl,fees,opened,closed,exit_reason,reason,r,stop0,take0) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
           (p['symbol'], p['side'], p['qty'], p['entry'], exit_px, pnl, fees, p['opened'], time.time(), why, p['reason'],
            pnl / risk if risk else None, p.get('stop0'), p.get('take0')))
    return pnl, why


def tick(prices):
    """Синхронизация с биржей: закрытые позиции, исполненные лимитки, контроль стопов, сроки."""
    ev = []
    refresh()
    today = time.strftime('%Y-%m-%d', time.gmtime())
    if db.get('day') != today:
        db.put('day', today); db.put('day_start_equity', float(_cache['asset']['equity']))
    exp = {str(x['positionId']): x for x in _cache['positions']}
    stops = {str(s['positionId']): s for s in _cache['stops']}
    oo = {str(o['orderId']): o for o in _cache['orders']}
    now = time.time()
    # 1) исполненные лимитки → позиции
    for o in db.rows('SELECT * FROM orders'):
        if o['ex_id'] in oo:
            if now >= o['expires']:
                try:
                    C.cancel([o['ex_id']])
                    db.exe('DELETE FROM orders WHERE id=?', (o['id'],))
                    ev.append(f"Лимитка {o['symbol']} истекла, отменена на бирже")
                except Exception as e:
                    ev.append(f"не удалось отменить лимитку {o['symbol']}: {e}")
            continue
        # ордера нет в открытых: исполнен или отменён
        known = {p['ex_id'] for p in db.rows('SELECT ex_id FROM positions')}
        cand = [x for x in _cache['positions'] if x['symbol'] == o['symbol'] and str(x['positionId']) not in known
                and (x['positionType'] == 1) == (o['side'] == 'long')]
        db.exe('DELETE FROM orders WHERE id=?', (o['id'],))
        if cand:
            x = cand[0]
            db.exe('INSERT INTO positions(symbol,side,qty,entry,stop,take,leverage,opened,expires,reason,fees,stop0,ex_id,take0) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (o['symbol'], o['side'], float(x['holdVol']) * float(C.contract(o['symbol'])['contractSize']), float(x['holdAvgPrice']),
                    o['stop'], o['take'], x['leverage'], now, now + o['hold_hours'] * 3600, o['reason'], 0, o['stop'], str(x['positionId']), o['take']))
            ev.append(f"ЛИМИТКА исполнена {o['symbol']} {o['side']} @ {x['holdAvgPrice']}")
        else:
            ev.append(f"Лимитка {o['symbol']} исчезла с биржи без позиции (отменена)")
    # 2) локальные позиции, которых больше нет на бирже → закрыты
    hist = None
    for p in db.rows('SELECT * FROM positions'):
        if p['ex_id'] in exp:
            continue
        hist = hist or C.history(30)
        h = next((x for x in hist if str(x['positionId']) == p['ex_id']), None)
        if not h:
            ev.append(f"позиция {p['symbol']} закрыта, но нет в истории — жду")
            continue
        pnl, why = _record_close(p, h)
        ev.append(f"{ {'stop':'СТОП','take':'ТЕЙК','time':'ВРЕМЯ','manual':'ЗАКРЫТА'}.get(why, why.upper()) } {p['symbol']} {p['side']}: {pnl:+.2f}$")
    # 3) защита: у каждой нашей позиции на бирже должен стоять стоп; сроки удержания
    for p in db.rows('SELECT * FROM positions'):
        x = exp.get(p['ex_id'])
        if not x:
            continue
        if p['ex_id'] not in stops:
            try:
                C.place_stop(int(p['ex_id']), x['holdVol'], rnd(p['symbol'], p['stop']), rnd(p['symbol'], p['take']) if p['take'] else 0)
                ev.append(f"⚠ у {p['symbol']} не было стопа на бирже — поставил {p['stop']}")
            except Exception as e:
                ev.append(f"⛔ не удалось поставить стоп {p['symbol']} ({e}) — закрываю позицию")
                _close_market(p, x, 'nostop')
                continue
        if now >= p['expires']:
            _close_market(p, x, 'time')
            ev.append(f"ВРЕМЯ: закрываю {p['symbol']} {p['side']} по рынку")
    return ev


def _close_market(p, x, why):
    db.put(f"closing_{p['ex_id']}", why)
    C.order(symbol=p['symbol'], price=x['holdAvgPrice'], vol=x['holdVol'], side=_ex_side(p['side'], False), type=5, openType=1,
            positionId=int(p['ex_id']), leverage=x['leverage'])


def apply_funding(tickers):
    pass   # фандинг списывает биржа


def open_risk(prices):
    r = sum(abs(p['entry'] - p['stop']) * p['qty'] for p in db.rows('SELECT * FROM positions') if (p['entry'] - p['stop']) * sign(p['side']) > 0)
    r += sum(abs(o['price'] - o['stop']) * o['qty'] for o in db.rows('SELECT * FROM orders'))
    return r


def act(a, prices, tickers):
    L = limits()
    t = a.get('type')
    if t == 'open':
        sym, side = a.get('symbol'), a.get('side')
        c = C.contract(sym) if sym else None
        if not c or sym not in tickers:
            return f'отказ: нет контракта {sym}'
        if side not in ('long', 'short'):
            return 'отказ: side должен быть long/short'
        h = halted()
        if h:
            return 'отказ: ' + h
        if db.rows('SELECT id FROM positions WHERE symbol=? UNION SELECT id FROM orders WHERE symbol=?', (sym, sym)):
            return f'отказ: по {sym} уже есть позиция или лимитка'
        n = len(db.rows('SELECT id FROM positions')) + len(db.rows('SELECT id FROM orders'))
        if n >= L['max_positions']:
            return f"отказ: уже {n} позиций/ордеров (лимит {L['max_positions']})"
        px = prices[sym]
        limit = a.get('order') == 'limit'
        entry = rnd(sym, float(a['price'])) if limit and a.get('price') else px
        s = sign(side)
        if limit and (entry - px) * s >= 0:
            return 'отказ: лимитная цена уже пересечена — используй market'
        try:
            stop = rnd(sym, float(a['stop']))
        except Exception:
            return 'отказ: нужен stop'
        dist = (entry - stop) * s / entry
        if not (L['min_stop_pct'] <= dist * 100 <= L['max_stop_pct']):
            return f"отказ: стоп {dist*100:.2f}% от входа вне [{L['min_stop_pct']}, {L['max_stop_pct']}] или не с той стороны"
        try:
            _atr = market.atr_pct(sym)
        except Exception:
            _atr = 0
        if dist * 100 < _atr * limits().get('min_stop_atr', 1.0):
            return (f"отказ: стоп {dist * 100:.2f}% уже среднего размаха 1h-свечи ({_atr:.2f}%) — его выбьет шум. "
                    f"Поставь стоп дальше (за структурой) и уменьши risk_pct")
        take = a.get('take')
        if take is not None:
            take = rnd(sym, float(take))
            if (take - entry) * s <= 0:
                return 'отказ: тейк не с той стороны'
        eq = equity()
        risk_pct = min(float(a.get('risk_pct', 1)), L['max_risk_pct'])
        risk_usd = eq * risk_pct / 100
        room_risk = eq * L['max_total_risk_pct'] / 100 - open_risk(prices)
        note = ''
        if risk_usd > room_risk:
            risk_usd = room_risk; note += ' (риск урезан по общему лимиту)'
        cs = float(c['contractSize'])
        vol = math.floor(risk_usd / (abs(entry - stop) * cs * (1 + 0.003 / dist)))   # с запасом на комиссии/проскальзывание
        used = sum(abs(float(x['holdVol']) * float(C.contract(x['symbol'])['contractSize']) * prices.get(x['symbol'], 0)) for x in _cache['positions'])
        used += sum(abs(o['qty'] * o['price']) for o in db.rows('SELECT * FROM orders'))
        max_vol = math.floor((eq * L['max_leverage'] - used) / (entry * cs))
        if vol > max_vol:
            vol = max_vol; note += ' (объём урезан по лимиту плеча)'
        if vol < int(c.get('minVol') or 1):
            one = abs(entry - stop) * cs
            return (f'отказ: при таком стопе даже минимальный объём (1 контракт = {cs} {sym.split("_")[0]}) рискует ${one:.2f} — '
                    f'больше допустимого ${risk_usd:.2f}. Нужен более близкий стоп или другая монета')
        notional = vol * cs * entry
        # плечо подбираем так, чтобы ликвидация была заметно дальше стопа
        lev = max(1, min(int(1 / (dist * 1.6 + float(c.get('maintenanceMarginRate') or 0.01) + 0.005)), 10, int(c.get('maxLeverage') or 10)))
        if notional / lev > balance() * 0.95:
            return f'отказ: не хватает свободной маржи (${notional/lev:.2f} при плече {lev}×, свободно ${balance():.2f})'
        hold = max(0.25, min(float(a.get('hold_hours', 24)), 24 * 21))
        reason = (a.get('reason') or '')[:500]
        body = dict(symbol=sym, price=entry, vol=vol, side=_ex_side(side, True), type=1 if limit else 5, openType=1,
                    leverage=lev, stopLossPrice=stop)
        if take:
            body['takeProfitPrice'] = take
        try:
            r = C.order(**body)
        except Exception as e:
            return f'ошибка биржи: {e}'
        qty = vol * cs
        if limit:
            ttl = max(0.25, min(float(a.get('order_ttl_hours', 4)), 72))
            db.exe('INSERT INTO orders(symbol,side,qty,price,stop,take,leverage,created,expires,hold_hours,reason,ex_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                   (sym, side, qty, entry, stop, take, lev, time.time(), time.time() + ttl * 3600, hold, reason, str(r['orderId'])))
            return f'лимитка {sym} {side} @ {entry}, {vol} конт. (${notional:.2f}), риск ${vol*cs*abs(entry-stop):.2f}, плечо {lev}×{note}'
        time.sleep(1.5)
        refresh()
        x = next((x for x in _cache['positions'] if x['symbol'] == sym and (x['positionType'] == 1) == (side == 'long')), None)
        if not x:
            return f'ордер {r.get("orderId")} отправлен, но позиция не появилась — проверю на следующем шаге'
        now = time.time()
        db.exe('INSERT INTO positions(symbol,side,qty,entry,stop,take,leverage,opened,expires,reason,fees,stop0,ex_id,take0) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
               (sym, side, float(x['holdVol']) * cs, float(x['holdAvgPrice']), stop, take, lev, now, now + hold * 3600, reason, 0, stop, str(x['positionId']), take))
        return (f"открыта {sym} {side} @ {x['holdAvgPrice']}, {vol} конт. (${notional:.2f}), стоп {stop} на бирже, "
                f"риск ${qty*abs(float(x['holdAvgPrice'])-stop):.2f} ({risk_pct}%), плечо {lev}×{note}")
    if t == 'close':
        p = db.rows('SELECT * FROM positions WHERE id=?', (a.get('position_id'),))
        if not p:
            return 'отказ: нет такой позиции'
        p = p[0]
        refresh()
        x = next((x for x in _cache['positions'] if str(x['positionId']) == p['ex_id']), None)
        if not x:
            return 'позиция уже закрыта на бирже'
        try:
            _close_market(p, x, 'manual')
        except Exception as e:
            return f'ошибка биржи: {e}'
        return f"закрываю #{p['id']} {p['symbol']} по рынку"
    if t == 'modify':
        p = db.rows('SELECT * FROM positions WHERE id=?', (a.get('position_id'),))
        if not p:
            return 'отказ: нет такой позиции'
        p = p[0]
        s, px = sign(p['side']), prices[p['symbol']]
        st, tk = p['stop'], p['take']
        out = []
        if a.get('stop') is not None:
            v = rnd(p['symbol'], float(a['stop']))
            r_now = s * (px - p['entry']) / abs(p['entry'] - (p.get('stop0') or p['stop'])) if (p.get('stop0') or p['stop']) != p['entry'] else 0
            if (px - v) * s <= 0:
                out.append('стоп не изменён: цена уже за ним')
            elif (v - p['stop']) * s > 0 and r_now < 1:
                out.append(f'стоп не изменён: подтягивать стоп можно только после +1R (сейчас {r_now:+.2f}R) — дай сделке отработать план')
            elif (v - p['stop']) * s < 0 and (p['entry'] - v) * s / p['entry'] * 100 > limits()['max_stop_pct']:
                out.append('стоп не изменён: слишком далеко')
            else:
                st = v
        if 'take' in a:
            v = a['take']
            if v is not None and (float(v) - px) * s <= 0:
                out.append('тейк не изменён: не с той стороны')
            else:
                tk = rnd(p['symbol'], float(v)) if v is not None else None
        if (st, tk) != (p['stop'], p['take']):
            refresh()
            so = next((x for x in _cache['stops'] if str(x['positionId']) == p['ex_id']), None)
            try:
                if so:
                    C.change_stop(so['id'], st, tk)
                else:
                    x = next(x for x in _cache['positions'] if str(x['positionId']) == p['ex_id'])
                    C.place_stop(int(p['ex_id']), x['holdVol'], st, tk)
                db.exe('UPDATE positions SET stop=?, take=? WHERE id=?', (st, tk, p['id']))
                out.append(f'на бирже: стоп {st}, тейк {tk}')
            except Exception as e:
                out.append(f'ошибка биржи: {e}')
        if a.get('hold_hours') is not None:
            hh = max(0.25, min(float(a['hold_hours']), 24 * 21))
            db.exe('UPDATE positions SET expires=? WHERE id=?', (time.time() + hh * 3600, p['id'])); out.append(f'держать ещё {hh}ч')
        return f"#{p['id']}: " + ', '.join(out or ['ничего'])
    if t == 'cancel':
        o = db.rows('SELECT * FROM orders WHERE id=?', (a.get('order_id'),))
        if not o:
            return 'отказ: нет такой лимитки'
        try:
            C.cancel([o[0]['ex_id']])
        except Exception as e:
            return f'ошибка биржи: {e}'
        db.exe('DELETE FROM orders WHERE id=?', (o[0]['id'],))
        return f"лимитка #{o[0]['id']} отменена на бирже"
    return f'неизвестное действие {t}'
