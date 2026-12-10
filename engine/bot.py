"""Торговый цикл по закрытию свечи, расчёт лота от риска, журнал SQLite, сверка с MT5."""
import os, json, time, sqlite3, threading
from datetime import datetime, timedelta, timezone
import MetaTrader5 as mt5
from strategies import STRATEGIES, NAMES, indicators, features, calc_lot, backtest, signal

LOCK = threading.RLock()
MAGIC = 20260101            # у стратегий magic = MAGIC + 1..4 (тестовый ордер использует просто MAGIC)
TF = {"M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5}
DB = os.path.join(os.environ.get("ENGINE_DATA", os.path.dirname(os.path.abspath(__file__))), "journal.sqlite")
BOT = {"running": False, "log": [], "ids": [], "cfg": {}, "bar": None, "filt": set(), "paused": {}}
STOP = threading.Event()
NOTIFY = None; HOOK_CLOSED = None   # подключает brain.init()

def err(msg, hint="", code=-1): return {"ok": False, "code": code, "error": msg, "hint": hint}
def blog(m):
    BOT["log"] = (BOT["log"] + [time.strftime("%H:%M:%S ") + m])[-100:]; print(m, flush=True)
def connected():
    t = mt5.terminal_info(); return bool(t and t.connected and mt5.account_info())
def filling(si):
    if si.filling_mode & 1: return mt5.ORDER_FILLING_FOK
    if si.filling_mode & 2: return mt5.ORDER_FILLING_IOC
    return mt5.ORDER_FILLING_RETURN
def info_d(si):
    return dict(point=si.point, tick_size=si.trade_tick_size, tick_value=si.trade_tick_value,
                volume_min=si.volume_min, volume_step=si.volume_step, volume_max=si.volume_max)

def find_symbol(sym):
    """Добавляет символ в Market Watch и отдаёт (инфо, ошибка). Если имя неверное, подсказывает похожие у брокера."""
    mt5.symbol_select(sym, True)
    si = mt5.symbol_info(sym)
    if si: return si, None
    key = sym.upper().replace("USD", "")[:3] or sym.upper()
    like = [x.name for x in (mt5.symbols_get() or []) if key in x.name.upper()][:8]
    return None, err(f"Символ {sym} не найден у брокера", "Похожие названия у вашего брокера: " + (", ".join(like) or "нет") + ". Впишите точное имя в Настройки → Торговля.")

def db():
    con = sqlite3.connect(DB)
    con.execute("""create table if not exists trades(id integer primary key, ticket integer unique, strategy text,
      symbol text, side text, volume real, open_time real, open_price real, sl real, tp real, spread_cost real,
      reason text, features text, status text default 'open', close_time real, profit real, lesson text)""")
    con.execute("create table if not exists kv(k text primary key, v text)")
    con.execute("create table if not exists experiments(id integer primary key, ts real, strategy text, params text, base_net real, cand_net real, adopted integer, note text)")
    return con

def reconcile():
    """Источник истины — MT5: закрываем в журнале то, чего уже нет среди позиций, и подхватываем чужие."""
    pos = {p.ticket: p for p in mt5.positions_get() or []}; con = db(); newly = []
    for tid, rid in con.execute("select ticket,id from trades where status='open'").fetchall():
        if tid in pos: continue
        ds = mt5.history_deals_get(position=tid) or []
        if not any(d.entry == mt5.DEAL_ENTRY_OUT for d in ds): continue
        con.execute("update trades set status='closed',close_time=?,profit=? where id=?",
                    (time.time(), sum(d.profit + d.commission + d.swap for d in ds), rid))
        newly.append(rid)
    for p in pos.values():
        if MAGIC < p.magic <= MAGIC + 10 and not con.execute("select 1 from trades where ticket=?", (p.ticket,)).fetchone():
            con.execute("insert into trades(ticket,strategy,symbol,side,volume,open_time,open_price,sl,tp,reason) values(?,?,?,?,?,?,?,?,?,?)",
                        (p.ticket, list(STRATEGIES)[p.magic - MAGIC - 1], p.symbol, "BUY" if p.type == 0 else "SELL",
                         p.volume, time.time(), p.price_open, p.sl, p.tp, "Восстановлено из MT5 после перезапуска"))
    con.commit(); con.close()
    for rid in newly:
        if HOOK_CLOSED: HOOK_CLOSED(rid)

def today():
    m = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1)); con = db()
    rows = con.execute("select status,profit,open_time,close_time from trades where open_time>=? or close_time>=?", (m, m)).fetchall(); con.close()
    cl = [p for st, p, o, ct in rows if st == "closed" and ct and ct >= m]
    return {"n": sum(1 for r in rows if r[2] >= m), "closed": len(cl),
            "win_pct": sum(p > 0 for p in cl) / len(cl) * 100 if cl else None, "pnl": sum(cl)}

def trades():
    con = db(); rows = con.execute("select strategy,side,volume,status,profit,reason,spread_cost from trades order by id desc limit 15").fetchall(); con.close()
    return [dict(strategy=NAMES.get(r[0], r[0]), side=r[1], volume=r[2], status=r[3], profit=r[4], reason=r[5], spread=r[6]) for r in rows]

def similar(sid, side, f):
    """Библиотека: ищем похожие закрытые сделки (по RSI и силе тренда) и смотрим, чем они кончились."""
    con = db(); rows = con.execute("select features,profit from trades where strategy=? and side=? and status='closed' and features is not null order by id desc limit 300", (sid, side)).fetchall(); con.close()
    ed = lambda x: x["ema_diff"] / x["atr"] if x.get("atr") else 0
    best = []
    for fj, p in rows:
        try: g = json.loads(fj); d = abs(g["rsi"] - f["rsi"]) / 25 + abs(ed(g) - ed(f))
        except Exception: continue
        if d < 1 and p is not None: best.append((d, p))
    best = sorted(best)[:10]
    return len(best), (sum(p > 0 for _, p in best) / len(best) * 100 if best else 0)

def state(): return {"ok": True, "running": BOT["running"], "ids": BOT["ids"], "log": BOT["log"][-12:]}

def run_backtests(c):
    sym, tf, days = c.get("symbol", "XAUUSD"), TF.get(c.get("timeframe", "M5"), mt5.TIMEFRAME_M5), int(c.get("days") or 30)
    with LOCK:
        if not connected(): return err("MT5 не подключён", "Нажмите «Старт» на дашборде.")
        si, e = find_symbol(sym)
        if e: return e
        now = datetime.now(timezone.utc); r = mt5.copy_rates_range(sym, tf, now - timedelta(days=days), now); inf = info_d(si)
    if r is None or len(r) < 200:
        return err("MT5 не отдал достаточно истории", "Откройте график символа в MT5 и прокрутите назад, либо уменьшите число дней.")
    I = indicators(r); rows = []
    for sid in STRATEGIES:
        kw = (float(c.get("risk") or 1), float(c.get("commission") or 0))
        rows.append({"id": sid, "name": NAMES[sid], **backtest(r, I, inf, (lambda I_, i_, sid=sid: signal(sid, I_, i_)), *kw),
                     "filt": backtest(r, I, inf, (lambda I_, i_, sid=sid: signal(sid, I_, i_, True)), *kw)})
    return {"ok": True, "rows": rows, "bars": len(r), "days": days, "hold_pct": (float(r["close"][-1]) / float(r["close"][WARM]) - 1) * 100}
WARM = 40

def weak(sid):
    """Авто-пауза: если за последние ≥15 сделок (после последней паузы) отдача меньше 0.85, стратегия отдыхает 6 часов."""
    now = time.time(); p = BOT["paused"].get(sid, {"until": 0, "since": 0})
    if now < p["until"]: return True
    con = db(); rows = con.execute("select profit from trades where strategy=? and status='closed' and close_time>? and profit is not null order by close_time desc limit 40", (sid, p["since"])).fetchall(); con.close()
    pr = [r[0] for r in rows]
    if len(pr) < 15: return False
    gain, loss = sum(x for x in pr if x > 0), -sum(x for x in pr if x < 0)
    if loss > 0 and gain / loss < 0.85:
        BOT["paused"][sid] = {"until": now + 6 * 3600, "since": now + 6 * 3600}
        m = f"{NAMES[sid]}: авто-пауза на 6 часов — за последние {len(pr)} сделок отдача {gain / loss:.2f} (меньше 0.85)"
        blog(m)
        if NOTIFY: NOTIFY("⏸ " + m)
        return True
    return False

def tick():
    c = BOT["cfg"]; sym = c.get("symbol", "XAUUSD"); tf = TF.get(c.get("timeframe", "M5"), mt5.TIMEFRAME_M5)
    with LOCK:
        if not connected():
            blog("MT5 недоступен или вход не удался — торговля остановлена. Проверьте счёт (демо мог истечь)."); BOT["running"] = False; STOP.set()
            if NOTIFY: NOTIFY("🛑 MT5 недоступен или вход не удался — торговля остановлена. Проверьте счёт: демо мог истечь. Введите новый счёт в лаунчере.")
            return
        reconcile()
        r = mt5.copy_rates_from_pos(sym, tf, 0, 1000)
        if r is None or len(r) < 100: return
        r = r[:-1]; bar = int(r[-1]["time"])             # последняя ЗАКРЫТАЯ свеча
        if bar == BOT["bar"]: return
        BOT["bar"] = bar
        a, si, tk = mt5.account_info(), mt5.symbol_info(sym), mt5.symbol_info_tick(sym)
        if not (a and si and tk): return
        poss = [p for p in mt5.positions_get() or [] if MAGIC < p.magic <= MAGIC + 10]
        if int(c.get("maxPos") or 0) and len(poss) >= int(c["maxPos"]): blog("Достигнут максимум позиций — пропуск"); return
        dl = float(c.get("dailyLoss") or 0)
        if dl > 0 and today()["pnl"] + a.profit <= -a.balance * dl / 100: blog("Дневной лимит убытка достигнут — пауза до завтра"); return
        ml = float(c.get("minMargin") or 0)
        if ml > 0 and a.margin > 0 and a.margin_level < ml: blog("Уровень маржи ниже заданного — пропуск"); return
        I = indicators(r); i = len(r) - 1; inf = info_d(si); ids = list(STRATEGIES); n_sig = 0
        blog("Свеча закрылась — проверяю стратегии")
        for sid in BOT["ids"]:
            magic = MAGIC + ids.index(sid) + 1
            if any(p.magic == magic for p in poss): continue
            if c.get("autoPause", True) and weak(sid): continue
            s = signal(sid, I, i, sid in BOT["filt"])
            if not s: continue
            n_sig += 1
            side, slm, tpm, why = s; atr = I["atr"][i]; mins = si.trade_stops_level * si.point * 1.1
            if any(p.symbol == sym and (p.type == 0) != (side == 1) for p in poss): blog(f"{NAMES[sid]}: сигнал пропущен — уже открыта сделка в обратную сторону"); continue
            d_sl, d_tp = max(slm * atr, mins), max(tpm * atr, mins)
            n_sim, wr_sim = similar(sid, "BUY" if side == 1 else "SELL", features(I, i))
            if n_sim >= 5 and wr_sim <= 25: blog(f"{NAMES[sid]}: пропуск — в библиотеке {n_sim} похожих случаев, прибыльных лишь {wr_sim:.0f}%"); continue
            if n_sim >= 3: why += f" (похожих случаев: {n_sim}, прибыльных {wr_sim:.0f}%)"
            spr = tk.ask - tk.bid
            if spr > 0.3 * d_tp: blog(f"{NAMES[sid]}: сигнал пропущен — спред {spr:.2f} съедает слишком много прибыли"); continue
            lot = calc_lot(inf, a.balance, float(c.get("risk") or 1), d_sl)
            if lot is None: blog(f"{NAMES[sid]}: сигнал пропущен — минимальный лот рискованнее {c.get('risk', 1)}% баланса"); continue
            price = tk.ask if side == 1 else tk.bid; dg = si.digits
            req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": sym, "volume": lot, "type": mt5.ORDER_TYPE_BUY if side == 1 else mt5.ORDER_TYPE_SELL,
                   "price": price, "sl": round(price - side * d_sl, dg), "tp": round(price + side * d_tp, dg), "deviation": 20, "magic": magic,
                   "comment": "AI Trader " + sid, "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling(si)}
            chk = mt5.order_check(req)
            if chk is None or chk.retcode != 0: blog(f"{NAMES[sid]}: проверка ордера не пройдена: {chk.comment if chk else mt5.last_error()}"); continue
            res = mt5.order_send(req)
            if res is None or res.retcode != mt5.TRADE_RETCODE_DONE: blog(f"{NAMES[sid]}: брокер отклонил: {res.comment if res else mt5.last_error()}"); continue
            mine = [p for p in mt5.positions_get(symbol=sym) or [] if p.magic == magic]
            ticket = max(mine, key=lambda p: p.time).ticket if mine else res.order
            cost = spr / inf["tick_size"] * inf["tick_value"] * lot
            con = db()
            con.execute("insert into trades(ticket,strategy,symbol,side,volume,open_time,open_price,sl,tp,spread_cost,reason,features) values(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (ticket, sid, sym, "BUY" if side == 1 else "SELL", lot, time.time(), res.price, req["sl"], req["tp"], cost, why, json.dumps(features(I, i))))
            con.commit(); con.close()
            blog(f"{NAMES[sid]}: {'BUY' if side == 1 else 'SELL'} {lot} лот, вход {res.price}, SL {req['sl']}, TP {req['tp']}, спред ≈ {cost:.2f}. Причина: {why}")
        if n_sig == 0: blog("Сигналов нет — это нормально, жду следующую свечу")

def loop():
    while not STOP.is_set():
        try: tick()
        except Exception as e: blog("Ошибка цикла: " + type(e).__name__)
        STOP.wait(5)

def start(c):
    if BOT["running"]: return err("Торговля уже запущена")
    with LOCK:
        if not connected(): return err("MT5 не подключён", "Сначала нажмите «Старт».")
        sym = c.get("symbol", "XAUUSD")
        _, e = find_symbol(sym)
        if e: return e
    ids = [s for s in str(c.get("strategies", "")).split(",") if s in STRATEGIES]
    mode = c.get("trendFilter", "auto"); res = None; BOT["filt"] = set()
    if mode == "on": BOT["filt"] = set(ids)
    if mode == "auto" or c.get("onlyProfitable"):
        res = run_backtests(c)
        if not res["ok"]: return res
    if mode == "auto":
        BOT["filt"] = {x["id"] for x in res["rows"] if x["id"] in ids and x["filt"]["trades"] >= 5 and x["filt"]["net"] > x["net"]}
        blog("Фильтр тренда по бэктесту включён для: " + (", ".join(NAMES[g] for g in BOT["filt"]) or "никого (на истории он не помог)"))
    elif mode == "on": blog("Фильтр тренда включён для всех стратегий")
    if c.get("onlyProfitable"):
        good = {x["id"] for x in res["rows"] if x["net"] > 0}
        blog("Режим «только прибыльные», прошли бэктест: " + (", ".join(NAMES[g] for g in good) or "никто")); ids = [s for s in ids if s in good]
    if not ids: return err("Нет стратегий для торговли", "Включите стратегии на странице «Стратегии» (в режиме «только прибыльные» подходят лишь прибыльные на истории).")
    with LOCK:
        tf = TF.get(c.get("timeframe", "M5"), mt5.TIMEFRAME_M5); r = mt5.copy_rates_from_pos(sym, tf, 1, 1)
        BOT["bar"] = int(r[0]["time"]) if r is not None and len(r) else None   # старые сигналы не торгуем
    BOT.update(cfg=c, ids=ids, running=True); STOP.clear()
    threading.Thread(target=loop, daemon=True).start()
    blog("Торговля запущена: " + ", ".join(NAMES[s] for s in ids) + f". Решения — по закрытию свечи {c.get('timeframe', 'M5')}.")
    tfm = 1 if c.get("timeframe") == "M1" else 5; left = tfm * 60 - time.time() % (tfm * 60)
    blog(f"Жду закрытия ближайшей свечи (~{int(left // 60) + 1} мин). Сделка открывается, только когда стратегия даёт сигнал, на каждой свече сигналов не бывает.")
    return {"ok": True}

def stop():
    if BOT["running"]: blog("Торговля остановлена. Уже открытые позиции остаются в MT5 со стоп-лоссом.")
    BOT["running"] = False; STOP.set(); return {"ok": True}
