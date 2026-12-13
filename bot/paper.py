"""Бумажная биржа: позиции, лимитки, стопы/тейки, комиссии, фандинг. Жёсткие лимиты риска — здесь, не у модели."""
import time
from . import db, market

FEE = 0.0006       # тейкер BYDFi ~0.06%
SLIP = 0.0005      # проскальзывание рыночных ордеров и стопов

DEFAULT_LIMITS = {
    'max_positions': 4,        # одновременно открытых позиций (+ лимиток)
    'max_risk_pct': 2.0,       # макс. убыток до стопа на сделку, % капитала
    'max_leverage': 5.0,       # суммарный объём позиций / капитал
    'daily_loss_pct': 6.0,     # дневной убыток → новые входы запрещены до 00:00 UTC
    'min_stop_pct': 0.3, 'max_stop_pct': 25.0,
}


def limits():
    return {**DEFAULT_LIMITS, **(db.get('limits') or {})}


def balance():
    return db.get('balance', 1000.0)


def sign(side):
    return 1 if side == 'long' else -1


def upnl(p, price):
    return sign(p['side']) * (price - p['entry']) * p['qty']


def equity(prices):
    eq = balance()
    for p in db.rows('SELECT * FROM positions'):
        px = prices.get(p['symbol'])
        if px:
            eq += upnl(p, px)
    return eq


def day_start():
    t = time.gmtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, 0)) - time.timezone


def day_pnl():
    r = db.rows('SELECT COALESCE(SUM(pnl),0) s FROM trades WHERE closed>=?', (day_start(),))
    return r[0]['s']


def _close(p, price, why):
    fee = abs(price * p['qty']) * FEE
    pnl = upnl(p, price) - fee - p['fees']
    risk = abs(p['entry'] - p['stop0']) * p['qty'] if p.get('stop0') else None
    db.exe('DELETE FROM positions WHERE id=?', (p['id'],))
    db.put('balance', balance() + upnl(p, price) - fee)
    db.exe('INSERT INTO trades(symbol,side,qty,entry,exit,pnl,fees,opened,closed,exit_reason,reason,r,stop0,take0) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
           (p['symbol'], p['side'], p['qty'], p['entry'], price, pnl, fee + p['fees'], p['opened'], time.time(), why,
            p['reason'], pnl / risk if risk else None, p.get('stop0'), p.get('take0')))
    return pnl


def _open(o, price):
    fee = abs(price * o['qty']) * FEE
    db.put('balance', balance() - fee)
    return db.exe('INSERT INTO positions(symbol,side,qty,entry,stop,take,leverage,opened,expires,reason,fees,stop0,take0) '
                  'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                  (o['symbol'], o['side'], o['qty'], price, o['stop'], o.get('take'), 0, time.time(),
                   time.time() + o['hold_hours'] * 3600, o['reason'], fee, o['stop'], o.get('take')))


def tick(prices):
    """Проверка стопов/тейков/таймаутов/лимиток. Возвращает список событий."""
    ev = []
    now = time.time()
    for p in db.rows('SELECT * FROM positions'):
        px = prices.get(p['symbol'])
        if not px:
            continue
        s = sign(p['side'])
        if (px - p['stop']) * s <= 0:
            fill = p['stop'] * (1 - s * SLIP)
            ev.append(f"СТОП {p['symbol']} {p['side']}: {_close(p, fill, 'stop'):+.2f}$")
        elif p['take'] and (px - p['take']) * s >= 0:
            ev.append(f"ТЕЙК {p['symbol']} {p['side']}: {_close(p, p['take'], 'take'):+.2f}$")
        elif now >= p['expires']:
            ev.append(f"ВРЕМЯ {p['symbol']} {p['side']}: {_close(p, px * (1 - s * SLIP), 'time'):+.2f}$")
    for o in db.rows('SELECT * FROM orders'):
        px = prices.get(o['symbol'])
        if not px:
            continue
        s = sign(o['side'])
        if (px - o['price']) * s <= 0:          # long: цена опустилась до лимита; short: поднялась
            db.exe('DELETE FROM orders WHERE id=?', (o['id'],))
            _open(o, o['price'])
            ev.append(f"ЛИМИТКА исполнена {o['symbol']} {o['side']} @ {o['price']}")
        elif now >= o['expires']:
            db.exe('DELETE FROM orders WHERE id=?', (o['id'],))
            ev.append(f"Лимитка {o['symbol']} истекла")
    return ev


def apply_funding(tickers):
    """Раз в 8ч (00/08/16 UTC) списываем/начисляем фандинг."""
    slot = int(time.time() // 28800)
    if db.get('funding_slot') == slot:
        return
    db.put('funding_slot', slot)
    for p in db.rows('SELECT * FROM positions'):
        t = tickers.get(p['symbol'])
        if t:
            pay = sign(p['side']) * float(t.get('fundingRate') or 0) * p['qty'] * float(t['lastPrice'])
            db.put('balance', balance() - pay)
            db.exe('UPDATE positions SET fees=fees+? WHERE id=?', (pay, p['id']))


# ---------- действия модели (с проверкой лимитов) ----------

def act(a, prices, tickers):
    L = limits()
    t = a.get('type')
    if t == 'open':
        sym, side = a.get('symbol'), a.get('side')
        if sym not in tickers:
            return f'отказ: нет контракта {sym}'
        if side not in ('long', 'short'):
            return 'отказ: side должен быть long/short'
        if day_pnl() <= -balance() * L['daily_loss_pct'] / 100:
            return 'отказ: дневной лимит убытка исчерпан'
        n = len(db.rows('SELECT id FROM positions')) + len(db.rows('SELECT id FROM orders'))
        if n >= L['max_positions']:
            return f"отказ: уже {n} позиций/ордеров (лимит {L['max_positions']})"
        px = prices[sym]
        limit = a.get('order') == 'limit'
        entry = float(a['price']) if limit and a.get('price') else px
        s = sign(side)
        if limit and (entry - px) * s >= 0:
            return 'отказ: лимитная цена уже пересечена — используй market'
        try:
            stop = float(a['stop'])
        except Exception:
            return 'отказ: нужен stop'
        dist = (entry - stop) * s / entry * 100
        if not (L['min_stop_pct'] <= dist <= L['max_stop_pct']):
            return f"отказ: стоп {dist:.2f}% от входа вне [{L['min_stop_pct']}, {L['max_stop_pct']}] или не с той стороны"
        try:
            _atr = market.atr_pct(sym)
        except Exception:
            _atr = 0
        if dist < _atr * limits().get('min_stop_atr', 1.0):
            return (f"отказ: стоп {dist:.2f}% уже среднего размаха 1h-свечи ({_atr:.2f}%) — его выбьет шум. "
                    f"Поставь стоп дальше (за структурой) и уменьши risk_pct")
        take = a.get('take')
        if take is not None:
            take = float(take)
            if (take - entry) * s <= 0:
                return 'отказ: тейк не с той стороны'
        eq = equity(prices)
        risk_pct = min(float(a.get('risk_pct', 1)), L['max_risk_pct'])
        qty = eq * risk_pct / 100 / abs(entry - stop)
        used = sum(abs(p['qty'] * prices.get(p['symbol'], p['entry'])) for p in db.rows('SELECT * FROM positions'))
        used += sum(abs(o['qty'] * o['price']) for o in db.rows('SELECT * FROM orders'))
        room = eq * L['max_leverage'] - used
        note = ''
        if qty * entry > room:
            qty = room / entry
            note = ' (объём урезан по лимиту плеча)'
        if qty * entry < 5:
            return 'отказ: объём < $5 (нет места по плечу)'
        hold = max(0.25, min(float(a.get('hold_hours', 24)), 24 * 21))
        o = dict(symbol=sym, side=side, qty=qty, stop=stop, take=take, hold_hours=hold, reason=a.get('reason', '')[:500])
        if limit:
            ttl = max(0.25, min(float(a.get('order_ttl_hours', 4)), 72))
            db.exe('INSERT INTO orders(symbol,side,qty,price,stop,take,leverage,created,expires,hold_hours,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                   (sym, side, qty, entry, stop, take, 0, time.time(), time.time() + ttl * 3600, hold, o['reason']))
            return f'лимитка {sym} {side} @ {entry}, объём ${qty*entry:.0f}{note}'
        fill = px * (1 + s * SLIP)
        o['qty'] = qty * entry / fill
        pid = _open(o, fill)
        return f'открыта #{pid} {sym} {side} @ {fill:.6g}, объём ${qty*entry:.0f}, риск {risk_pct}%{note}'
    if t == 'close':
        p = db.rows('SELECT * FROM positions WHERE id=?', (a.get('position_id'),))
        if not p:
            return 'отказ: нет такой позиции'
        p = p[0]
        px = prices[p['symbol']] * (1 - sign(p['side']) * SLIP)
        return f"закрыта #{p['id']} {p['symbol']}: {_close(p, px, 'manual'):+.2f}$"
    if t == 'modify':
        p = db.rows('SELECT * FROM positions WHERE id=?', (a.get('position_id'),))
        if not p:
            return 'отказ: нет такой позиции'
        p = p[0]
        s, px = sign(p['side']), prices[p['symbol']]
        out = []
        if a.get('stop') is not None:
            st = float(a['stop'])
            r_now = s * (px - p['entry']) / abs(p['entry'] - (p.get('stop0') or p['stop'])) if (p.get('stop0') or p['stop']) != p['entry'] else 0
            if (px - st) * s <= 0:
                out.append('стоп не изменён: цена уже за ним')
            elif (st - p['stop']) * s > 0 and r_now < 1:
                out.append(f'стоп не изменён: подтягивать стоп можно только после +1R (сейчас {r_now:+.2f}R)')
            else:
                db.exe('UPDATE positions SET stop=? WHERE id=?', (st, p['id'])); out.append(f'стоп {st}')
        if 'take' in a:
            tk = a['take']
            if tk is not None and (float(tk) - px) * s <= 0:
                out.append('тейк не изменён: не с той стороны')
            else:
                db.exe('UPDATE positions SET take=? WHERE id=?', (tk, p['id'])); out.append(f'тейк {tk}')
        if a.get('hold_hours') is not None:
            h = max(0.25, min(float(a['hold_hours']), 24 * 21))
            db.exe('UPDATE positions SET expires=? WHERE id=?', (time.time() + h * 3600, p['id'])); out.append(f'держать ещё {h}ч')
        return f"#{p['id']}: " + ', '.join(out or ['ничего'])
    if t == 'cancel':
        db.exe('DELETE FROM orders WHERE id=?', (a.get('order_id'),))
        return f"лимитка #{a.get('order_id')} отменена"
    return f'неизвестное действие {t}'
