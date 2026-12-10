"""Мозг (LLM через freellmapi), Telegram, ночная оптимизация. Секреты живут только в памяти процесса."""
import io, json, time, html, queue, threading, uuid, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone, date
import numpy as np
import MetaTrader5 as mt5
import bot, strategies, winmt
from strategies import STRATEGIES, NAMES, indicators, backtest

CFG = {}; Q = queue.Queue()
STAT = {"llm_ok": None, "llm_err": "", "tg_ok": None, "tg_err": ""}
JSON_H = {"Content-Type": "application/json"}
DEFAULT_MULT = {"breakout": (1.5, 3.0), "meanrev": (2.0, 1.5), "momentum": (1.5, 2.0), "emarsi": (1.5, 2.5)}

def kv_get(k, d=None):
    con = bot.db(); r = con.execute("select v from kv where k=?", (k,)).fetchone(); con.close()
    return json.loads(r[0]) if r else d
def kv_set(k, v):
    con = bot.db(); con.execute("insert or replace into kv(k,v) values(?,?)", (k, json.dumps(v))); con.commit(); con.close()

class BrainError(Exception):
    def __init__(self, kind, code=0, body=""): super().__init__(kind); self.kind, self.code, self.body = kind, code, body

def _http(url, data=None, headers=None, timeout=60):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers or {}), timeout=timeout) as r: return r.read()
    except urllib.error.HTTPError as e: raise BrainError("http", e.code, e.read().decode("utf-8", "ignore")[:200])
    except urllib.error.URLError as e: raise BrainError("net", 0, str(e.reason)[:150])
    except OSError: raise BrainError("net", 0, "timed out")

def explain(e, ctx="chat"):
    if e.kind == "net":
        if "timed out" in e.body: return "Сервис не ответил вовремя", "Проверьте, что freellmapi работает и не перегружен."
        return "Сервис freellmapi не запущен или указан неверный порт", "Запустите freellmapi и проверьте адрес, например http://localhost:3001/v1."
    c = e.code
    if c in (401, 403): return "Неверный API-ключ", "Скопируйте ключ из freellmapi заново."
    if c == 429: return "Достигнут лимит запросов", "Подождите или выберите другую модель."
    if c == 404 and ctx == "models": return "Адрес не найден", "Адрес должен заканчиваться на /v1."
    if c in (400, 404): return "Нет такой модели или неверный адрес", "Нажмите «Загрузить модели» и выберите модель из списка."
    return f"Сервис ответил ошибкой {c}", e.body

def tg_explain(e):
    if e.kind == "net": return "Нет связи с Telegram", "Проверьте интернет (в некоторых сетях нужен VPN)."
    if e.code == 401: return "Неверный токен бота", "Скопируйте токен из @BotFather заново."
    if e.code == 400: return "Неверный chat id", "Откройте своего бота в Telegram и отправьте /start."
    if e.code == 409: return "Бот уже опрашивается другой программой", "Закройте другой запуск этого бота."
    return f"Telegram ответил ошибкой {e.code}", ""

def _fail(msg, hint=""): return {"ok": False, "code": -1, "error": msg, "hint": hint}

# ---------- LLM ----------
def llm_ready(): return bool(CFG.get("llmUrl") and CFG.get("llmModel"))
def _llm(c, path, payload=None):
    base = (c.get("llmUrl") or "").rstrip("/")
    h = dict(JSON_H)
    if c.get("llmKey"): h["Authorization"] = "Bearer " + c["llmKey"]
    return json.loads(_http(base + path, json.dumps(payload).encode() if payload is not None else None, h))
def llm_models(c): return sorted(m["id"] for m in _llm(c, "/models").get("data", []))
def llm_chat(c, system, user, max_tokens=300):
    d = _llm(c, "/chat/completions", {"model": c["llmModel"], "max_tokens": max_tokens, "temperature": 0.3,
             "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
    return (d["choices"][0]["message"]["content"] or "").strip()

def make_lesson(rid):
    con = bot.db(); r = con.execute("select strategy,side,open_price,sl,tp,spread_cost,reason,features,profit from trades where id=?", (rid,)).fetchone(); con.close()
    if not r: return
    txt = llm_chat(CFG, "Ты помощник трейдера-новичка. Отвечай по-русски, просто, в 1–2 предложениях. Используй только данные из запроса, ничего не выдумывай.",
        f"Сделка закрыта. Стратегия: {NAMES.get(r[0], r[0])}. Сторона: {r[1]}. Вход {r[2]}, стоп {r[3]}, тейк {r[4]}. Причина входа: {r[6]}. Признаки: {r[7]}. "
        f"Спредом заплачено: {(r[5] or 0):.2f}. Итог: {(r[8] or 0):+.2f}. Какой практический урок из этого случая?", 200)
    if txt:
        con = bot.db(); con.execute("update trades set lesson=? where id=?", (txt[:600], rid)); con.commit(); con.close()

def worker():   # отдельный поток: торговлю не блокирует никогда
    while True:
        try: rid = Q.get(timeout=60)
        except queue.Empty:
            con = bot.db(); r = con.execute("select id from trades where status='closed' and lesson is null order by id limit 1").fetchone(); con.close(); rid = r[0] if r else None
        if rid is None or not llm_ready(): continue
        try: make_lesson(rid); STAT.update(llm_ok=True, llm_err="")
        except BrainError as e: STAT.update(llm_ok=False, llm_err=explain(e)[0]); time.sleep(30)
        except Exception: time.sleep(30)

def _apply(sid, I, i, p):
    s = STRATEGIES[sid](I, i)
    return (s[0], p.get("slm", s[1]), p.get("tpm", s[2]), s[3]) if s and p else s

def optimize():
    c = dict(CFG)
    if not llm_ready(): bot.blog("Мозг: оптимизация пропущена — LLM не настроена"); return
    sym = c.get("symbol", "XAUUSD"); tf = bot.TF.get(c.get("timeframe", "M5"), mt5.TIMEFRAME_M5)
    with bot.LOCK:
        if not bot.connected(): bot.blog("Мозг: оптимизация пропущена — MT5 не подключён"); return
        si, e = bot.find_symbol(sym)
        if e: bot.blog("Мозг: " + e["error"]); return
        now = datetime.now(timezone.utc); r = mt5.copy_rates_range(sym, tf, now - timedelta(days=max(int(c.get("days") or 30), 30)), now); inf = bot.info_d(si)
    if r is None or len(r) < 600: bot.blog("Мозг: слишком мало истории для оптимизации"); return
    risk, comm = float(c.get("risk") or 1), float(c.get("commission") or 0); cut = int(len(r) * 0.7)
    tr, ho = r[:cut], r[cut:]; Itr, Iho = indicators(tr), indicators(ho)
    run = lambda rr, I, sid, p: backtest(rr, I, inf, lambda I_, i_: _apply(sid, I_, i_, p), risk, comm)
    summ = {}
    for sid in STRATEGIES:
        b = run(tr, Itr, sid, strategies.PARAMS.get(sid))
        summ[sid] = {"сделок": b["trades"], "прибыльных_%": round(b["win_pct"]), "итог_%": round(b["ret_pct"], 2), "просадка_%": round(b["dd_pct"], 2),
                     "текущие_slm_tpm": strategies.PARAMS.get(sid) or DEFAULT_MULT[sid]}
    try:
        txt = llm_chat(c, "Ты помощник по настройке торговых стратегий. Отвечай только JSON.",
            "Результаты бэктеста на обучающей части истории: " + json.dumps(summ, ensure_ascii=False) +
            ". slm — стоп в ATR (0.8–3), tpm — тейк в ATR (1–5). Предложи до 2 вариантов на стратегию. Формат строго: "
            '{"proposals":[{"strategy":"breakout","slm":1.2,"tpm":2.5}]}. Допустимые strategy: breakout, meanrev, momentum, emarsi.', 700)
        props = json.loads(txt[txt.find("{"):txt.rfind("}") + 1])["proposals"]; STAT.update(llm_ok=True, llm_err="")
    except BrainError as e: STAT.update(llm_ok=False, llm_err=explain(e)[0]); bot.blog("Мозг: оптимизация не удалась — " + explain(e)[0]); return
    except Exception: bot.blog("Мозг: LLM вернула ответ не в формате JSON — вариантов нет"); return
    best, con = {}, bot.db(); base_ho = {}
    for pr in props[:8]:
        try: sid = pr["strategy"]; p = {"slm": min(3.0, max(0.8, float(pr["slm"]))), "tpm": min(5.0, max(1.0, float(pr["tpm"])))}
        except Exception: continue
        if sid not in STRATEGIES: continue
        if sid not in base_ho: base_ho[sid] = run(ho, Iho, sid, strategies.PARAMS.get(sid))
        b, cd = base_ho[sid], run(ho, Iho, sid, p)   # проверка на ОТЛОЖЕННОЙ выборке (последние 30%)
        ok = cd["trades"] >= 10 and cd["net"] > b["net"] and cd["dd_pct"] <= b["dd_pct"] + 5
        if ok and (sid not in best or cd["net"] > best[sid][1]): best[sid] = (p, cd["net"])
        con.execute("insert into experiments(ts,strategy,params,base_net,cand_net,adopted,note) values(?,?,?,?,?,?,?)",
                    (time.time(), sid, json.dumps(p), b["net"], cd["net"], 0, f"сделок {cd['trades']}"))
    for sid, (p, _) in best.items():
        strategies.PARAMS[sid] = p; con.execute("update experiments set adopted=1 where id=(select max(id) from experiments where strategy=? and params=?)", (sid, json.dumps(p)))
    con.commit(); con.close(); kv_set("params", strategies.PARAMS)
    bot.blog(f"Мозг: проверено вариантов {len(props)}, принято в бой {len(best)}" + (": " + ", ".join(NAMES[s] for s in best) if best else " (лучше текущего не нашлось)"))

# ---------- Telegram ----------
def chat_id(): return str(kv_get("tg_chat") or CFG.get("tgChat") or "")
def _tg(method, body=None, headers=None, timeout=35):
    tok = CFG.get("tgToken")
    if not tok: raise BrainError("http", 401)
    return json.loads(_http(f"https://api.telegram.org/bot{tok}/{method}", body, headers or JSON_H, timeout))
def tg_send(text, chat=None):
    _tg("sendMessage", json.dumps({"chat_id": chat or chat_id(), "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}).encode())
def tg_photo(png, chat=None):
    b = uuid.uuid4().hex
    body = (f'--{b}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat or chat_id()}\r\n--{b}\r\n'
            f'Content-Disposition: form-data; name="photo"; filename="equity.png"\r\nContent-Type: image/png\r\n\r\n').encode() + png + f"\r\n--{b}--\r\n".encode()
    _tg("sendPhoto", body, {"Content-Type": f"multipart/form-data; boundary={b}"}, 60)
def notify(text):
    def go():
        try:
            if CFG.get("tgToken") and chat_id(): tg_send(text)
        except Exception: pass
    threading.Thread(target=go, daemon=True).start()

def chart(vals):
    try:
        import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
    except Exception: return None
    fig, ax = plt.subplots(figsize=(8, 3.6), dpi=130); fig.patch.set_facecolor("#0d1220"); ax.set_facecolor("#0d1220")
    if vals:
        y = np.cumsum([0] + list(vals)); ax.plot(y, color="#f2bb5c", lw=2.2); ax.fill_between(range(len(y)), y, 0, color="#f2bb5c", alpha=.15)
    else: ax.text(.5, .5, "Пока нет закрытых сделок", ha="center", va="center", color="#8d99b8", transform=ax.transAxes)
    ax.axhline(0, color="#243050", lw=1); ax.set_title("Накопленный результат бота за 14 дней", color="#e8ecf6", fontsize=11, loc="left")
    ax.tick_params(colors="#8d99b8")
    for s in ax.spines.values(): s.set_visible(False)
    buf = io.BytesIO(); fig.savefig(buf, format="png", facecolor=fig.get_facecolor(), bbox_inches="tight"); plt.close(fig); return buf.getvalue()

def build_report(d):
    t0 = time.mktime(d.timetuple()); t1 = t0 + 86400; con = bot.db()
    cl = con.execute("select strategy,side,profit,lesson from trades where status='closed' and close_time>=? and close_time<?", (t0, t1)).fetchall()
    op = con.execute("select count(*), coalesce(sum(spread_cost),0) from trades where open_time>=? and open_time<?", (t0, t1)).fetchone()
    ser = [x[0] for x in con.execute("select profit from trades where status='closed' and close_time>=? and close_time<? order by close_time", (t1 - 14 * 86400, t1))]; con.close()
    bal, cur = None, kv_get("currency", "")
    try:
        with bot.LOCK: a = mt5.account_info() if bot.connected() else None
        if a: bal, cur = a.balance, a.currency; kv_set("balance", bal); kv_set("currency", cur)
    except Exception: pass
    if bal is None: bal = kv_get("balance")
    pnl = sum(x[2] for x in cl); win = sum(x[2] > 0 for x in cl); L = [f"📊 <b>Отчёт AI Trader · {d.strftime('%d.%m.%Y')}</b>", ""]
    L.append(f"💰 Баланс: <b>{bal:,.2f} {cur}</b>" if bal is not None else "💰 Баланс: нет данных (MT5 не подключён)")
    L += [f"{'🟢' if pnl >= 0 else '🔴'} Итог дня: <b>{pnl:+.2f} {cur}</b>", f"🔢 Сделок открыто: <b>{op[0]}</b>, закрыто: <b>{len(cl)}</b>",
          f"🎯 Прибыльных: <b>{win / len(cl) * 100:.0f}%</b>" if cl else "🎯 Прибыльных: —"]
    if cl:
        bst, wst = max(cl, key=lambda x: x[2]), min(cl, key=lambda x: x[2])
        L += [f"🏆 Лучшая: {NAMES.get(bst[0], bst[0])} {bst[1]} <b>{bst[2]:+.2f}</b>", f"💥 Худшая: {NAMES.get(wst[0], wst[0])} {wst[1]} <b>{wst[2]:+.2f}</b>"]
    L.append(f"💸 Спредом заплачено: <b>{op[1]:.2f} {cur}</b>")
    by = {}
    for s, _, p, _ in cl: by.setdefault(s, []).append(p)
    if by: L += ["", "🧩 <b>По стратегиям</b>"] + [f"  • {NAMES.get(s, s)}: {sum(v):+.2f} ({len(v)} сд.)" for s, v in by.items()]
    pick = [x for x in sorted(cl, key=lambda x: x[2]) if x[3]]
    L += ["", "💡 <b>Главный урок дня</b>", html.escape(pick[0][3]) if pick else "Пока нет разборов: Мозг пишет урок после каждой закрытой сделки (нужна настроенная LLM)."]
    return "\n".join(L), chart(ser)

def send_report(d=None):
    text, png = build_report(d or date.today())
    if png:
        try: tg_photo(png)
        except BrainError: pass
    tg_send(text)

def _handle(chat, text):
    cmd = text.split()[0].split("@")[0].lower(); mine = chat_id()
    if cmd == "/start":
        if not mine: kv_set("tg_chat", chat); tg_send("✅ Готово! Этот чат подключён к AI Trader.\nКоманды: /status /trades /report /stop /resume", chat)
        elif chat == mine: tg_send("Уже подключено ✅\nКоманды: /status /trades /report /stop /resume", chat)
        else: tg_send("Этот бот уже привязан к другому чату.", chat)
        return
    if chat != mine: return
    if cmd == "/status":
        with bot.LOCK:
            a = mt5.account_info() if bot.connected() else None; n = len(mt5.positions_get() or []) if a else 0
        t = bot.today()
        tg_send("📡 <b>Статус</b>\nMT5: " + ("подключён" if a else "нет связи") + "\nТорговля: " + ("включена" if bot.BOT["running"] else "остановлена") +
                (f"\n💰 Баланс {a.balance:.2f} · Средства {a.equity:.2f}\n📂 Открытых позиций: {n}" if a else "") + f"\nСегодня: сделок {t['n']}, итог {t['pnl']:+.2f}")
    elif cmd == "/trades":
        rows = bot.trades()[:5]
        tg_send("🧾 <b>Последние сделки</b>\n" + ("\n".join(f"• {x['strategy']} {x['side']} {x['volume']}: " + ("открыта" if x["status"] == "open" else f"{x['profit']:+.2f}") for x in rows) or "Сделок пока нет"))
    elif cmd == "/report": send_report()
    elif cmd == "/stop": bot.stop(); tg_send("⏸ Торговля остановлена. Открытые позиции остаются в MT5 со стоп-лоссом.")
    elif cmd == "/resume":
        if not bot.BOT.get("cfg"): tg_send("Сначала запустите торговлю в лаунчере один раз.")
        else:
            r = bot.start(bot.BOT["cfg"]); tg_send("▶️ Торговля возобновлена." if r["ok"] else "Не получилось: " + r["error"])

def tg_loop():
    off = 0
    while True:
        if not CFG.get("tgToken"): time.sleep(3); continue
        try:
            d = _tg("getUpdates", json.dumps({"offset": off, "timeout": 25}).encode(), JSON_H, 40); STAT.update(tg_ok=True, tg_err="")
            for u in d.get("result", []):
                off = u["update_id"] + 1; m = u.get("message") or {}
                if m.get("text", "").startswith("/"): _handle(str(m["chat"]["id"]), m["text"])
        except BrainError as e: STAT.update(tg_ok=False, tg_err=tg_explain(e)[0]); time.sleep(10)
        except Exception: time.sleep(5)

def scheduler():
    while True:
        try:
            now = datetime.now(); today = now.date().isoformat(); nh = CFG.get("nightHour"); nh = 3 if nh is None else int(nh)
            if now.hour == nh and kv_get("last_opt") != today and llm_ready():
                with bot.LOCK: ok = bot.connected()
                if ok: kv_set("last_opt", today); threading.Thread(target=optimize, daemon=True).start()
            if CFG.get("tgToken") and chat_id():
                try: hh, mm = map(int, str(CFG.get("reportTime") or "21:50").split(":"))
                except ValueError: hh, mm = 21, 50
                due = now.hour * 60 + now.minute >= hh * 60 + mm; end = now.date() if due else now.date() - timedelta(days=1); last = kv_get("last_report")
                if last is None and not due: kv_set("last_report", end.isoformat()); last = end.isoformat()
                d = max(date.fromisoformat(last) + timedelta(days=1) if last else end, end - timedelta(days=6))   # пропущенные досылаются
                while d <= end: send_report(d); kv_set("last_report", d.isoformat()); d += timedelta(days=1)
        except Exception: pass
        time.sleep(30)

def hider():   # пока MT5 подключён: держим окно скрытым (если стоит галочка) и всегда глушим его звуки
    while True:
        try:
            if winmt.ACTIVE:
                if CFG.get("hideMt5", True): winmt.hide(winmt.LAST)
                winmt.mute()
        except Exception: pass
        time.sleep(2)

def init():
    strategies.PARAMS.update(kv_get("params", {}) or {})
    bot.NOTIFY = notify; bot.HOOK_CLOSED = Q.put
    for f in (worker, tg_loop, scheduler, hider): threading.Thread(target=f, daemon=True).start()

def route_get(path):
    if path == "/bot": return bot.state()
    if path == "/trades": return {"ok": True, "trades": bot.trades()}
    if path == "/brain":
        return {"ok": True, "llm": {"ready": llm_ready(), "ok": STAT["llm_ok"], "err": STAT["llm_err"], "model": CFG.get("llmModel", "")},
                "tg": {"ready": bool(CFG.get("tgToken")), "ok": STAT["tg_ok"], "err": STAT["tg_err"], "chat": chat_id()},
                "params": {s: strategies.PARAMS.get(s) or {"slm": m[0], "tpm": m[1], "default": True} for s, m in DEFAULT_MULT.items()}}
    if path == "/lessons":
        con = bot.db(); rows = con.execute("select strategy,side,profit,lesson,reason from trades where status='closed' order by id desc limit 20").fetchall(); con.close()
        return {"ok": True, "lessons": [dict(strategy=NAMES.get(r[0], r[0]), side=r[1], profit=r[2], lesson=r[3], reason=r[4]) for r in rows]}
    if path == "/experiments":
        con = bot.db(); rows = con.execute("select ts,strategy,params,base_net,cand_net,adopted,note from trades_exp order by id desc limit 20".replace("trades_exp", "experiments")).fetchall(); con.close()
        return {"ok": True, "rows": [dict(ts=r[0], strategy=NAMES.get(r[1], r[1]), params=json.loads(r[2]), base=r[3], cand=r[4], adopted=bool(r[5]), note=r[6]) for r in rows]}

def route(path, b):
    c = {**CFG, **{k: v for k, v in b.items() if v is not None}}
    if path == "/config": CFG.update(b); return {"ok": True}
    if path == "/llm/models":
        try: return {"ok": True, "models": llm_models(c)}
        except BrainError as e: m, h = explain(e, "models"); return _fail(m, h)
    if path == "/llm/check":
        if not c.get("llmModel"): return _fail("Модель не выбрана", "Нажмите «Загрузить модели» и выберите одну из списка.")
        try: llm_chat(c, "Отвечай одним словом.", "Скажи: ok", 8); STAT.update(llm_ok=True, llm_err=""); return {"ok": True}
        except BrainError as e: m, h = explain(e); STAT.update(llm_ok=False, llm_err=m); return _fail(m, h)
    if path == "/tg/test":
        old = CFG.get("tgToken"); CFG["tgToken"] = c.get("tgToken") or old
        try:
            _tg("getMe"); chat = chat_id() or str(c.get("tgChat") or "")
            if not chat: return _fail("Chat ID пока неизвестен", "Откройте своего бота в Telegram и отправьте ему /start — chat id сохранится сам.")
            tg_send("✅ Проверка связи: AI Trader Launcher подключён.", chat); return {"ok": True}
        except BrainError as e: m, h = tg_explain(e); return _fail(m, h)
        finally: CFG["tgToken"] = old
    if path == "/report/send":
        try: send_report(); return {"ok": True}
        except BrainError as e: m, h = tg_explain(e); return _fail(m, h or "Проверьте токен и /start в боте.")
    if path == "/mt5/show":
        CFG["hideMt5"] = False   # до следующего сохранения настроек
        with bot.LOCK: t = mt5.terminal_info() if bot.connected() else None
        if not t: return _fail("MT5 не подключён", "Сначала нажмите «Подключиться».")
        return {"ok": True, "windows": winmt.show(t.path)}
    if path == "/brain/optimize":
        threading.Thread(target=optimize, daemon=True).start(); return {"ok": True}
