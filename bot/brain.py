"""Мозг: вызывает Claude Opus через подписку (claude -p), отдаёт ему снимок рынка и счёта, применяет его решения."""
import asyncio, json, os, re, time
from . import db, market, review, signals
from . import engine as paper

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
BRAIN = os.path.join(ROOT, 'brain')
TOOL = os.path.join(ROOT, 'tools', 'market.py')
STRATEGY = os.path.join(BRAIN, 'strategy.md')
MODEL = os.environ.get('OPUS_MODEL', 'claude-opus-5-5')

SYSTEM = """Ты — Claude Opus, самостоятельный трейдер на USDT-перпетуалах BYDFi. MODE_TEXT
Цель — рост капитала при контролируемой просадке; сохранить депозит важнее, чем заработать быстро. Стратегию придумываешь и
развиваешь ТЫ: никаких готовых правил от владельца нет.

Инструмент данных (только чтение), вызывай через Bash столько, сколько нужно. Рабочая папка уже правильная, пиши ровно так
(без cd; несколько запросов можно склеить через &&):
  python3 market.py top [N] | movers [N] | funding [N] | kline SYMBOL TF [N] | oi SYMBOL [TF] [N] | trades [N]
  (oi — открытый интерес, лонг/шорт и тейкер-объёмы с OKX; OI самой BYDFi шумный, не используется)
TF: 5m 15m 1h 4h 1d. Можно WebSearch для новостей/макро. Другие команды запрещены — если команда отклонена, значит ты
написал её не в этой форме: повтори правильно, а не делай выводов, что данных нет.

Жёсткие лимиты (их проверяет код, нарушения отклоняются или урезаются):
- каждая сделка обязана иметь стоп; размер задаётся через risk_pct (% капитала, теряемый при стопе), максимум <max_risk_pct>%;
- одновременно не больше <max_positions> позиций+лимиток; суммарный объём не больше <max_leverage>× капитала;
- дневной убыток <daily_loss_pct>% → новые входы до 00:00 UTC запрещены; стоп от <min_stop_pct>% до <max_stop_pct>% от входа;
- общий риск всех открытых позиций и лимиток не больше <max_total_risk_pct>% капитала; одна позиция/лимитка на монету;
- стоп не ближе среднего размаха 1h-свечи за сутки (ATR 1h; код откажет иначе) — при высокой волатильности стоп шире, а risk_pct меньше;
- просадка <max_drawdown_pct>% от максимума капитала → торговля останавливается до решения владельца;
- комиссия 0.06% за сторону (тейкер) + проскальзывание; фандинг каждые 8ч. Учитывай издержки.
EXEC_TEXT
Объём в контрактах и плечо рассчитывает код из risk_pct и стопа (плечо подбирается так, чтобы ликвидация была дальше стопа).
Между твоими проверками ты «спишь».

СИГНАЛЫ: код сам проверяет правила T и B (strategy v3) на каждой закрытой 4h-свече (BTC ETH SOL XRP DOGE) и будит тебя, если
сигнал есть, — поэтому без позиций и сигналов можно спать долго (до 240 мин). Решение входить или нет — твоё, по стратегии.

ЭКОНОМИЯ: каждый твой вызов тратит общий лимит подписки владельца (в день не больше <max_calls_day> вызовов, включая
пробуждения по алертам). Поэтому: в плановой проверке делай 1–3 запроса данных одной командой через &&, без лишних
исследований; WebSearch — только если без новостей решение не принять. Когда рынок спокоен и позиций нет — ставь
next_check_minutes 60–240 и полагайся на алерты у ключевых уровней. Когда есть открытая позиция или
цена у важного уровня — проверяй чаще (15–30 мин), чтобы вовремя переносить стоп и фиксировать прибыль.

Ответ: в КОНЦЕ сообщения один блок ```json ... ``` такого вида:
{
 "market_view": "кратко, как видишь рынок",
 "actions": [
   {"type":"open","symbol":"SOL_USDT","side":"long|short","order":"market|limit","price":null,"order_ttl_hours":4,
     "stop":0,"take":null,"risk_pct":1,"hold_hours":24,"reason":"почему, по какому правилу стратегии"},
   {"type":"modify","position_id":1,"stop":0,"take":0,"hold_hours":12},
   {"type":"close","position_id":1,"reason":"..."},
   {"type":"cancel","order_id":1}
 ],
 "alerts": [{"symbol":"BTC_USDT","above":0,"below":0,"note":"зачем"}],
 "next_check_minutes": 30,
 "learned": null,
 "drop_lessons": [],
 "strategy_update": null,
 "strategy_change_reason": null,
 "journal": "заметка себе на следующий раз"
}
actions может быть пустым — не торговать тоже решение. alerts (заменяют прежние) разбудят тебя раньше, если цена пересечёт уровень.
next_check_minutes: 15–240. journal — короткая память между вызовами.

ДИСЦИПЛИНА (важнее всего — разбор первых сделок показал, что твои вмешательства стоили больше, чем ошибки входа):
- Сделка — это план: вход, стоп, тейк. Стоп ставь туда, где идея действительно сломана (за структурой, не ближе ~1 среднего
  диапазона 1h-свечи), и дальше НЕ трогай. Подтягивать стоп код разрешает только после +1R.
- Закрывать вручную до стопа/тейка — только если закрылась 4h-свеча, ломающая идею, или вышла важная новость. Одна 1h-свеча,
  хвост, алерт у стопа или «рост OI» — НЕ повод: для этого и стоит стоп.
- Не входи повторно в ту же идею после двух стопов подряд в той же зоне.
- Блок «ЦЕНА ТВОИХ ВМЕШАТЕЛЬСТВ» показывает, сколько ты заработал/потерял, отступая от плана. Учитывай его.

Ты учишься на ходу:
- learned: только если урок подтверждён хотя бы 2–3 случаями (а не одной свечой или одной сделкой) — одна-две фразы; копится в
  «Мои выводы». Один случай — это анекдот, а не закономерность; чаще всего learned должен быть null.
- drop_lessons: номера выводов (например [3, 7]), которые оказались неверными или не подтвердились, — они удалятся.
- strategy_update: менять strategy.md можно только в ежедневном исследовании (или не чаще раза в 24ч в обычной проверке —
  код отклонит чаще), и только на основании проверки на истории в лаборатории или серии сделок, а не одной сделки. Присылай ПОЛНЫЙ новый текст (markdown) с номером версии и разделом «Изменения» вверху, а в
  strategy_change_reason — одной фразой что и почему поменял. Не меняй без причины: если правила постоянно скачут, нельзя понять,
  работают ли они. Мелкие наблюдения — в learned, смена правил — в strategy_update."""


MODE_TEXT = {
    'paper': ('Сейчас бумажный счёт (реальные цены, виртуальные деньги).',
              'Стопы/тейки/сроки исполняет код каждые ~20 секунд по последней цене.'),
    'live': ('Это РЕАЛЬНЫЕ ДЕНЬГИ владельца на небольшом счёте: каждая ошибка стоит денег. Минимальный объём — 1 контракт '
             '(BTC 0.0001, ETH 0.01, SOL 0.1, XRP/DOGE 1 монета), поэтому при риске ~$1 стоп не может быть очень широким — выбирай '
             'монету и стоп так, чтобы объём был возможен (код откажет и объяснит, если нет).',
             'Стоп и тейк ставятся НА БИРЖЕ вместе с ордером и срабатывают сразу; сроки удержания и синхронизацию код проверяет каждые ~20 секунд. '
             'Рыночный вход = тейкер-комиссия 0.06%, лимитка = мейкер 0.02% — где можно, входи лимиткой.'),
}


def render_system(L):
    mt, et = MODE_TEXT[paper.MODE]
    s = SYSTEM.replace('TOOL_PATH', TOOL).replace('MODE_TEXT', mt).replace('EXEC_TEXT', et)
    L = {**L, 'max_calls_day': max_calls_day()}
    L.setdefault('max_total_risk_pct', L['max_risk_pct'] * L['max_positions'])
    L.setdefault('max_drawdown_pct', 100)
    for k, v in L.items():
        s = s.replace(f'<{k}>', f'{v:g}')
    return s


def max_calls_day():
    return int((db.get('budget') or {}).get('max_calls_day', 20))


def calls_today():
    t = time.gmtime()
    d0 = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, 0)) - time.timezone
    return db.rows('SELECT COUNT(*) n, COALESCE(SUM(cost),0) c FROM decisions WHERE ts>=?', (d0,))[0]


def fmt_ts(t):
    return time.strftime('%m-%d %H:%M', time.gmtime(t))


def snapshot(kind, events):
    tk = market.tickers()
    prices = {s: float(t['lastPrice']) for s, t in tk.items()}
    eq = paper.equity(prices)
    start = db.get('start_balance', 1000.0)
    L = paper.limits()
    ct = calls_today()
    lines = [f"Сейчас {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}. Тип вызова: {kind}. Режим: {paper.MODE.upper()}. "
             f"Вызовов сегодня: {ct['n']} из {max_calls_day()}.",
             f"Капитал ${eq:.2f} (старт ${start:.0f}, {(eq/start-1)*100:+.1f}%), свободный баланс ${paper.balance():.2f}, "
             f"PnL сегодня ${paper.day_pnl():+.2f}."]
    pos = db.rows('SELECT * FROM positions')
    lines.append('\nОТКРЫТЫЕ ПОЗИЦИИ:' if pos else '\nОткрытых позиций нет.')
    for p in pos:
        px = prices.get(p['symbol'], p['entry'])
        lines.append(f"#{p['id']} {p['symbol']} {p['side']} вход {p['entry']:.6g} сейчас {px:.6g} объём ${p['qty']*px:.0f} "
                     f"PnL ${paper.upnl(p, px):+.2f} стоп {p['stop']:.6g} тейк {p['take']} до {fmt_ts(p['expires'])} | {p['reason'][:200]}")
    for o in db.rows('SELECT * FROM orders'):
        lines.append(f"лимитка #{o['id']} {o['symbol']} {o['side']} @ {o['price']:.6g} стоп {o['stop']:.6g} истекает {fmt_ts(o['expires'])}")
    if events:
        lines.append('\nСОБЫТИЯ С ПРОШЛОЙ ПРОВЕРКИ:\n' + '\n'.join(events))
    tr = db.rows('SELECT * FROM trades ORDER BY closed DESC LIMIT 15')
    if tr:
        lines.append('\nПОСЛЕДНИЕ СДЕЛКИ:')
        for t in tr:
            lines.append(f"{fmt_ts(t['closed'])} {t['symbol']} {t['side']} {t['entry']:.6g}->{t['exit']:.6g} {t['pnl']:+.2f}$ "
                         f"R={round(t['r'],2) if t['r'] is not None else '-'} ({t['exit_reason']})")
        st = db.rows('SELECT COUNT(*) n, SUM(pnl>0) w, SUM(pnl) s, AVG(r) r FROM trades')[0]
        lines.append(f"Всего сделок {st['n']}, прибыльных {st['w']}, сумма ${st['s']:+.2f}, средний R {st['r'] or 0:+.2f}")
    try:
        sg, si = signals.scan()
        lines.append('\nСИГНАЛЫ ПРАВИЛ T/B (считает код по последней закрытой 4h-свече BYDFi; вход — только если ещё не поздно по твоим правилам):')
        lines += [signals.fmt(x) for x in sg] or ['сигналов нет']
        lines += si
    except Exception as e:
        lines.append(f'\n(сканер сигналов недоступен: {e})')
    try:
        review.update()
        rv = review.summary()
        if rv:
            lines.append('\n' + rv)
    except Exception as e:
        lines.append(f'\n(разбор вмешательств недоступен: {e})')
    notes = db.get('owner_notes') or []
    if notes:
        lines.append('\nСООБЩЕНИЯ ВЛАДЕЛЬЦА (учитывай; лимиты риска они не отменяют):')
        seen = db.get('owner_notes_seen', 0)
        for n in notes[-5:]:
            lines.append(f"[{fmt_ts(n['ts'])}]{' НОВОЕ' if n['ts'] > seen else ''} {n['text']}")
        db.put('owner_notes_seen', time.time())
    al = db.get('alerts') or []
    if al:
        lines.append('\nТвои алерты: ' + json.dumps(al, ensure_ascii=False))
    j = db.rows("SELECT ts, summary FROM decisions WHERE kind!='error' ORDER BY ts DESC LIMIT 6")[::-1]
    if j:
        lines.append('\nТВОИ ПРОШЛЫЕ ЗАМЕТКИ (journal):')
        for r in j:
            lines.append(f"[{fmt_ts(r['ts'])}] {r['summary']}")
    ls = db.rows('SELECT id, ts, text FROM lessons ORDER BY id DESC LIMIT 40')[::-1]
    if ls:
        lines.append('\nМОИ ВЫВОДЫ (learned, накоплено):')
        lines += [f"- L{r['id']} [{fmt_ts(r['ts'])}] {r['text']}" for r in ls]
    strat = open(STRATEGY).read() if os.path.exists(STRATEGY) else ''
    lines.append('\nТВОЯ СТРАТЕГИЯ (strategy.md):\n' + (strat or '(пусто — ещё не создана)'))
    if kind == 'genesis':
        lines.append("""
ЗАДАНИЕ: это первый запуск. Изучи текущий рынок инструментом (несколько монет, разные таймфреймы, фандинг, движения),
подумай, какое воспроизводимое преимущество реально можно получить с горизонтом от часов до дней при проверке раз в 10–240 минут,
и напиши strategy.md: идея и почему она должна работать, рынки, условия входа/выхода, стопы, размер риска, когда НЕ торговать,
как будешь оценивать, работает ли стратегия. Затем, если по ней есть сделка прямо сейчас — открой.""")
    elif kind in ('review', 'research'):
        lines.append(f"""
ЗАДАНИЕ: ИССЛЕДОВАНИЕ (раз в сутки, высокая глубина). У тебя есть ЛАБОРАТОРИЯ — изолированный Python с историей Binance
с 2024 года (15 ликвидных монет: свечи 1h с 2024, 5m за полгода, фандинг, OI и лонг/шорт за 90 дней) и библиотекой бэктеста.
  ./lab doc               — документация (прочитай первым делом)
  ./lab ls                — что уже есть (твои прошлые скрипты и результаты в /srv/opus-lab/results)
  Write/Edit /srv/opus-lab/scripts/NAME.py — написать скрипт;  ./lab run NAME.py — запустить (до 10 мин)
Скрипты могут сохранять выводы в /srv/opus-lab/results/*.md — это твоя исследовательская память между днями.

Цель: найти правила, у которых есть ПРОВЕРЕННОЕ преимущество после издержек, и торговать только по ним.
1) Разбери реальные сделки (market.py trades) и блок «цена вмешательств».
2) Переведи текущую стратегию (или её ключевой сетап) в код и проверь на истории: подбор параметров на 2024–середине 2025,
   проверка на второй половине, walk_forward по периодам, отдельно лонги и шорты, отдельно режим высокой волатильности.
3) Проверь 1–3 альтернативные идеи (например: следование тренду на 4h/1d с широким ATR-стопом, возврат к среднему после
   экстремальных движений/фандинга, отскоки после ликвидационных каскадов, ротация по относительной силе монет) — что угодно,
   во что ты веришь, но с честной проверкой вне выборки. Лучше одна идея, проверенная хорошо, чем пять поверхностно.
4) strategy_update — только если исследование дало правила с положительным средним R вне выборки и на ≥40 сделках.
   В strategy.md добавь раздел «Доказательства»: цифры теста (n, win, средний R, PF, просадка, walk_forward) и имя скрипта.
   Если ничего не подтвердилось — честно запиши это в journal; торговать тогда половинным риском или пропускать.
5) Потом обычная проверка рынка и управление позициями.
Не трать больше ~25 запусков лаборатории.""")
    else:
        lines.append('\nЗАДАНИЕ: плановая проверка. Сверься со стратегией, управляй позициями, ищи входы.')
    return '\n'.join(lines), prices, tk


def parse(text):
    m = re.findall(r'```json\s*(\{.*?\})\s*```', text, re.S)
    raw = m[-1] if m else text[text.rfind('{', 0, text.rfind('"journal"')):text.rfind('}') + 1]
    return json.loads(raw)


def _short(x, n=220):
    x = ' '.join(str(x).split())
    return x if len(x) <= n else x[:n] + '…'


async def call_opus(prompt, live=None, kind='check'):
    L = paper.limits()
    research = kind in ('review', 'research', 'genesis')
    tools = 'Bash,WebSearch,Read,Write,Edit' if research else 'Bash,WebSearch'
    allowed = ['Bash(python3 market.py *)', f'Bash(python3 {TOOL} *)', 'WebSearch']
    if research:
        allowed += ['Bash(./lab *)', 'Write(//srv/opus-lab/scripts/**)', 'Edit(//srv/opus-lab/scripts/**)', 'Write(//srv/opus-lab/results/**)', 'Edit(//srv/opus-lab/results/**)', 'Read(//srv/opus-lab/**)']
    cmd = ['claude', '-p', '--model', MODEL, '--output-format', 'stream-json', '--verbose', '--no-session-persistence',
           '--strict-mcp-config', '--setting-sources', '', '--permission-mode', 'dontAsk',
           '--tools', tools, '--allowedTools', *allowed,
           '--append-system-prompt', render_system(L)]
    eff = os.environ.get('OPUS_EFFORT') or (db.get('budget') or {}).get('effort_' + kind) or {'genesis': 'high', 'review': 'high', 'research': 'high'}.get(kind, 'medium')
    cmd += ['--effort', eff]
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=BRAIN, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=2**24)
    proc.stdin.write(prompt.encode()); await proc.stdin.drain(); proc.stdin.close()
    result, names = None, {}

    async def read():
        nonlocal result
        async for line in proc.stdout:
            try:
                d = json.loads(line)
            except Exception:
                continue
            t = d.get('type')
            if t == 'assistant':
                for c in d['message'].get('content') or []:
                    if c.get('type') == 'tool_use':
                        inp = c.get('input') or {}
                        names[c['id']] = c['name']
                        if c['name'] == 'Bash' and inp.get('command', '').startswith('./lab'):
                            db.log('tool', 'opus', f"🧪 лаборатория: {inp.get('command', '')}")
                        elif c['name'] in ('Write', 'Edit'):
                            db.log('tool', 'opus', f"🧪 пишет скрипт {os.path.basename(inp.get('file_path', ''))}",
                                   inp.get('content') or inp.get('new_string'))
                        elif c['name'] == 'Bash':
                            q = inp.get('command', '').replace(f'python3 {TOOL} ', 'market ').replace('python3 market.py ', 'market ')
                            db.log('tool', 'opus', f'запрос данных: {q}')
                        elif 'Search' in c['name']:
                            db.log('tool', 'opus', f"поиск в интернете: {inp.get('query', '')}")
                        else:
                            db.log('tool', 'opus', f"{c['name']}: {_short(json.dumps(inp, ensure_ascii=False))}")
                        if live is not None: live['step'] = db.rows('SELECT msg FROM logs ORDER BY id DESC LIMIT 1')[0]['msg']
                    elif c.get('type') == 'text' and c.get('text', '').strip() and '```json' not in c['text']:
                        db.log('opus', 'opus', _short(c['text'], 400), c['text'] if len(c['text']) > 400 else None)
            elif t == 'user':
                for c in (d['message'].get('content') or []) if isinstance(d['message'].get('content'), list) else []:
                    if c.get('type') == 'tool_result':
                        out = c.get('content')
                        if isinstance(out, list):
                            out = ' '.join(x.get('text', '') for x in out if isinstance(x, dict))
                        out = str(out or '')
                        nm = names.get(c.get('tool_use_id'), '')
                        lvl = 'warn' if c.get('is_error') else 'info'
                        db.log(lvl, 'market' if nm == 'Bash' else 'web', f"ответ ({len(out.splitlines())} строк): {_short(out, 160)}", out)
            elif t == 'result':
                result = d
            elif t == 'rate_limit_event':
                info = d.get('rate_limit_info') or d
                if str(info.get('status', 'allowed')) != 'allowed':
                    db.log('warn', 'claude', f'лимит подписки: {_short(json.dumps(info, ensure_ascii=False), 300)}')

    try:
        await asyncio.wait_for(read(), timeout=2700 if research else 900)
        await proc.wait()
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError('Opus не уложился в отведённое время')
    if not result:
        err = (await proc.stderr.read()).decode()
        raise RuntimeError(f'claude: нет результата. {err[:500]}')
    if result.get('is_error'):
        raise RuntimeError(f"claude: {result.get('result') or result.get('subtype')}")
    u = result.get('usage') or {}
    return result['result'], {'cost': result.get('total_cost_usd'), 'tokens': sum(u.get(k) or 0 for k in ('input_tokens', 'output_tokens', 'cache_creation_input_tokens'))}


KIND_RU = {'genesis': 'первый запуск — создание стратегии', 'review': 'ежедневное исследование', 'research': 'исследование в лаборатории', 'check': 'плановая проверка'}


def save_strategy(text, reason):
    os.makedirs(os.path.join(BRAIN, 'history'), exist_ok=True)
    if os.path.exists(STRATEGY):
        os.rename(STRATEGY, os.path.join(BRAIN, 'history', f"strategy-{time.strftime('%Y%m%d-%H%M%S')}.md"))
    open(STRATEGY, 'w').write(text)
    db.exe('INSERT INTO strategy_versions(ts,text,reason) VALUES(?,?,?)', (time.time(), text, reason))


async def cycle(kind='check', events=(), live=None):
    t0 = time.time()
    db.log('info', 'system', f"Opus проснулся: {KIND_RU.get(kind, kind)}" + (f" ({len(events)} событий)" if events else ''))
    text, meta = '', {}
    prompt, _, _ = await asyncio.to_thread(snapshot, kind, list(events))
    try:
        text, meta = await call_opus(prompt, live, kind)
        dec = parse(text)
    except Exception as e:
        db.log('error', 'system', f'ошибка цикла: {e}', text[:6000] or None)
        db.exe('INSERT INTO decisions(ts,kind,summary,actions,results,raw,secs) VALUES(?,?,?,?,?,?,?)',
               (time.time(), 'error', str(e)[:1000], '[]', '[]', text[:20000], time.time() - t0))
        db.put('next_check', time.time() + 600)
        return
    tk = await asyncio.to_thread(market.tickers)
    prices = {s: float(t['lastPrice']) for s, t in tk.items()}
    results = []
    for a in dec.get('actions') or []:
        try:
            r = await asyncio.to_thread(paper.act, a, prices, tk)
        except Exception as e:
            r = f'ошибка: {e}'
        results.append(r)
        db.log('warn' if r.startswith(('отказ', 'ошибка')) else 'trade', 'paper', r, a.get('reason'))
    if isinstance(dec.get('alerts'), list):
        db.put('alerts', dec['alerts'][:20])
        if dec['alerts']:
            db.log('info', 'opus', 'алерты: ' + '; '.join(f"{a.get('symbol')} {'≥'+str(a['above']) if a.get('above') else ''}{' ≤'+str(a['below']) if a.get('below') else ''}" for a in dec['alerts'][:20]))
    drop = [int(str(x).lstrip('Ll')) for x in (dec.get('drop_lessons') or []) if str(x).lstrip('Ll').isdigit()]
    for i in drop:
        r = db.rows('SELECT text FROM lessons WHERE id=?', (i,))
        if r:
            db.exe('DELETE FROM lessons WHERE id=?', (i,))
            db.log('opus', 'opus', f"🗑 вывод L{i} удалён: {r[0]['text'][:150]}")
    if dec.get('learned'):
        db.exe('INSERT INTO lessons(ts,text) VALUES(?,?)', (time.time(), str(dec['learned'])[:1000]))
        db.log('opus', 'opus', f"💡 новый вывод: {dec['learned']}")
    last_v = db.rows('SELECT MAX(ts) t FROM strategy_versions')[0]['t'] or 0
    if dec.get('strategy_update') and kind not in ('genesis', 'review', 'research') and time.time() - last_v < 24 * 3600:
        db.log('warn', 'opus', f"отклонено изменение стратегии (прошло {(time.time()-last_v)/3600:.1f}ч < 24ч): {dec.get('strategy_change_reason')}")
        results.append('изменение стратегии отклонено: не чаще раза в 24ч')
        dec['strategy_update'] = None
    if dec.get('strategy_update'):
        reason = dec.get('strategy_change_reason') or ('первая версия' if kind == 'genesis' else 'без пояснения')
        save_strategy(dec['strategy_update'], reason)
        results.append(f'стратегия обновлена: {reason}')
        db.log('opus', 'opus', f'📝 стратегия изменена: {reason}')
    nxt = max(15, min(int(dec.get('next_check_minutes') or 60), 240))
    db.put('next_check', time.time() + nxt * 60)
    summary = (dec.get('journal') or '') + (f" | Рынок: {dec.get('market_view')}" if dec.get('market_view') else '')
    db.exe('INSERT INTO decisions(ts,kind,summary,actions,results,raw,secs,cost,tokens) VALUES(?,?,?,?,?,?,?,?,?)',
           (time.time(), kind, summary[:3000], json.dumps(dec.get('actions') or [], ensure_ascii=False),
            json.dumps(results, ensure_ascii=False), text[:20000], time.time() - t0, meta.get('cost'), meta.get('tokens')))
    db.log('info', 'system', f"цикл завершён за {time.time()-t0:.0f}с, действий: {len(results)}, следующая проверка через {nxt} мин")
