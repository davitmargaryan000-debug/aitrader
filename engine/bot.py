"""Торговый цикл по закрытию свечи, расчёт лота от риска, журнал SQLite, сверка с MT5."""
import os, json, time, math, sqlite3, threading
import numpy as np
from datetime import datetime, timedelta, timezone
import MetaTrader5 as mt5
from strategies import STRATEGIES, NAMES, indicators, features, calc_lot, backtest, signal, meta_x, fit_logit, sigm

LOCK = threading.RLock()
MAGIC = 20260101            # у стратегий magic = MAGIC + 1..4 (тестовый ордер использует просто MAGIC)
TF = {"M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5}
DB = os.path.join(os.environ.get("ENGINE_DATA", os.path.dirname(os.path.abspath(__file__))), "journal.sqlite")
BOT = {"running": False, "log": [], "ids": [], "cfg": {}, "bar": {}, "filt": set(), "paused": {}, "meta": {}}
WARM = 40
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

def syms(c):
    return [x for x in str(c.get("symbol", "XAUUSD")).replace(";", ",").replace(" ", ",").split(",") if x] or ["XAUUSD"]

def kv_set(k, v):
    con = db(); con.execute("insert or replace into kv(k,v) values(?,?)", (k, json.dumps(v))); con.commit(); con.close()
def kv_get(k):
    con = db(); r = con.execute("select v from kv where k=?", (k,)).fetchone(); con.close(); return json.loads(r[0]) if r else None

def history(sym, tf, days):
    with LOCK:
        if not connected(): return None, None, err("MT5 не подключён", "Нажмите «Старт» на дашборде.")
        si, e = find_symbol(sym)
        if e: return None, None, e
        now = datetime.now(timezone.utc); r = mt5.copy_rates_range(sym, tf, now - timedelta(days=days), now); inf = info_d(si)
    if r is None or len(r) < 300:
        return None, None, err(f"MT5 не отдал достаточно истории по {sym}", "Откройте график символа в MT5 и прокрутите назад, либо уменьшите число дней.")
    return r, inf, None

def agg(rs):
    n = sum(r["trades"] for r in rs)
    return {"trades": n, "win_pct": sum(r["win_pct"] * r["trades"] for r in rs) / n if n else 0.0,
            "net": sum(r["net"] for r in rs) / len(rs), "ret_pct": sum(r["ret_pct"] for r in rs) / len(rs),
            "dd_pct": max(r["dd_pct"] for r in rs), "per_day": sum(r["per_day"] for r in rs),
            "spread": sum(r["spread"] for r in rs), "skipped": sum(r["skipped"] for r in rs)}

def run_backtests(c):
    tf, days = TF.get(c.get("timeframe", "M5"), mt5.TIMEFRAME_M5), int(c.get("days") or 30)
    risk, comm = float(c.get("risk") or 1), float(c.get("commission") or 0)
    base = {sid: [] for sid in STRATEGIES}; filt = {sid: [] for sid in STRATEGIES}; hold = []; bars = 0
    for sym in syms(c):
        r, inf, e = history(sym, tf, days)
        if e: return e
        I = indicators(r); bars += len(r); hold.append((sym, (float(r["close"][-1]) / float(r["close"][WARM]) - 1) * 100))
        for sid in STRATEGIES:
            base[sid].append(backtest(r, I, inf, (lambda I_, i_, sid=sid: signal(sid, I_, i_)), risk, comm))
            filt[sid].append(backtest(r, I, inf, (lambda I_, i_, sid=sid: signal(sid, I_, i_, True)), risk, comm))
    rows = [{"id": sid, "name": NAMES[sid], **agg(base[sid]), "filt": agg(filt[sid])} for sid in STRATEGIES]
    note = "Если просто держать: " + ", ".join(f"{s_} {h:+.2f}%" for s_, h in hold) + (f". Итоги в таблице усреднены по {len(hold)} символам" if len(hold) > 1 else "")
    return {"ok": True, "rows": rows, "bars": bars, "days": days, "hold_pct": sum(h for _, h in hold) / len(hold), "note": note}

def load_meta():
    BOT["meta"] = {}
    for sid in STRATEGIES:
        m = kv_get("meta:" + sid)
        if m and m.get("adopted"): BOT["meta"][sid] = {"w": np.array(m["w"]), "thr": m["thr"]}

def train_meta(c):
    """Учим по стратегии небольшую модель на сигналах из истории (первые 70% времени), проверяем на последних 30%, которых она не видела.
    В бой берём, только если на проверочной части она реально улучшила результат."""
    tf, days = TF.get(c.get("timeframe", "M5"), mt5.TIMEFRAME_M5), int(c.get("days") or 30)
    risk, comm = float(c.get("risk") or 1), float(c.get("commission") or 0)
    D = {sid: {"tr": [[], [], []], "va": [[], [], []]} for sid in STRATEGIES}
    for sym in syms(c):
        r, inf, e = history(sym, tf, days)
        if e: return e
        I = indicators(r); cut = int(len(r) * 0.7)
        for sid in STRATEGIES:
            rec = []; backtest(r, I, inf, (lambda I_, i_, sid=sid: signal(sid, I_, i_)), risk, comm, rec=rec)
            for i, side, pnl in rec:
                d = D[sid]["tr" if i < cut else "va"]; d[0].append(meta_x(I, i, side)); d[1].append(1.0 if pnl > 0 else 0.0); d[2].append(pnl)
    lines = []; ok_any = False
    for sid in STRATEGIES:
        (Xt, yt, _), (Xv, yv, pv) = D[sid]["tr"], D[sid]["va"]
        if len(yt) < 40 or len(yv) < 15:
            lines.append(f"{NAMES[sid]}: мало сделок для обучения ({len(yt)} + {len(yv)}). Увеличьте число дней."); kv_set("meta:" + sid, {"adopted": False}); continue
        Xt, yt, Xv, yv, pv = np.array(Xt), np.array(yt), np.array(Xv), np.array(yv), np.array(pv)
        w = fit_logit(Xt, yt); thr = float(np.mean(yt)); keep = sigm(Xv @ w) >= thr; nk = int(keep.sum())
        net_all, net_kept = float(pv.sum()), float(pv[keep].sum()) if nk else 0.0
        h = len(pv) // 2; k1, k2 = keep[:h], keep[h:]      # строже: улучшение должно быть в обеих половинах проверки (разные символы/периоды), иначе это похоже на случайность
        sd = float(np.std(pv)) or 1.0; diff = (net_kept / nk - net_all / len(pv)) if nk else 0.0
        good = nk >= 20 and diff > 1.5 * sd / math.sqrt(max(nk, 1)) and pv[:h][k1].sum() > pv[:h].sum() and pv[h:][k2].sum() > pv[h:].sum()   # улучшение должно быть заметно больше случайного разброса
        kv_set("meta:" + sid, {"adopted": bool(good), "w": [float(v) for v in w], "thr": thr}); ok_any |= good
        lines.append(f"{NAMES[sid]}: проверка на новых данных: без фильтра {len(pv)} сд., {net_all:+.1f}$; с фильтром {nk} сд., {net_kept:+.1f}$ → " + ("ПРИНЯТА в работу" if good else "не помогла, не используется"))
    load_meta()
    text = "\n".join(lines) + "\n\n" + ("Принятые модели будут отсеивать слабые сигналы. " if ok_any else "Ни одна модель не прошла проверку, это нормально, значит, на этой истории она бы не помогла. ") + "Результат на прошлом не гарантирует будущее."
    return {"ok": True, "text": text}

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

def blocked(sym, tfm, c, sid):
    """Защита от серий: пауза после убыточной сделки стратегии и пауза на 2 часа после серии убытков по символу."""
    now = time.time(); con = db(); why = None
    cd = int(c.get("cooldown", 12) or 0)
    if cd > 0:
        r = con.execute("select close_time,profit from trades where strategy=? and symbol=? and status='closed' and close_time is not null order by close_time desc limit 1", (sid, sym)).fetchone()
        if r and r[1] is not None and r[1] < 0 and now - r[0] < cd * tfm * 60: why = f"пауза после убыточной сделки ещё ~{int((cd * tfm * 60 - (now - r[0])) / 60) + 1} мин"
    ls = int(c.get("lossStreak", 3) or 0)
    if not why and ls > 0:
        rows = con.execute("select close_time,profit from trades where symbol=? and status='closed' and close_time is not null order by close_time desc limit ?", (sym, ls)).fetchall()
        if len(rows) == ls and all(p is not None and p < 0 for _, p in rows) and now - rows[0][0] < 2 * 3600:
            why = f"{ls} убытка подряд по {sym}, пауза до {time.strftime('%H:%M', time.localtime(rows[0][0] + 2 * 3600))}"
    con.close(); return why

def tick():
    c = BOT["cfg"]; tf = TF.get(c.get("timeframe", "M5"), mt5.TIMEFRAME_M5)
    with LOCK:
        if not connected():
            blog("MT5 недоступен или вход не удался — торговля остановлена. Проверьте счёт (демо мог истечь)."); BOT["running"] = False; STOP.set()
            if NOTIFY: NOTIFY("🛑 MT5 недоступен или вход не удался — торговля остановлена. Проверьте счёт: демо мог истечь. Введите новый счёт в лаунчере.")
            return
        reconcile()
        for sym in syms(c): tick_symbol(sym, c, tf)

def tick_symbol(sym, c, tf):
    tfm = 1 if c.get("timeframe") == "M1" else 5
    r = mt5.copy_rates_from_pos(sym, tf, 0, 1000)
    if r is None or len(r) < 100: return
    r = r[:-1]; bar = int(r[-1]["time"])             # последняя ЗАКРЫТАЯ свеча
    if bar == BOT["bar"].get(sym): return
    BOT["bar"][sym] = bar
    a, si, tk = mt5.account_info(), mt5.symbol_info(sym), mt5.symbol_info_tick(sym)
    if not (a and si and tk): return
    poss = [p for p in mt5.positions_get() or [] if MAGIC < p.magic <= MAGIC + 10]
    if int(c.get("maxPos") or 0) and len(poss) >= int(c["maxPos"]): blog("Достигнут максимум позиций — пропуск"); return
    dl = float(c.get("dailyLoss") or 0)
    if dl > 0 and today()["pnl"] + a.profit <= -a.balance * dl / 100: blog("Дневной лимит убытка достигнут — пауза до завтра"); return
    ml = float(c.get("minMargin") or 0)
    if ml > 0 and a.margin > 0 and a.margin_level < ml: blog("Уровень маржи ниже заданного — пропуск"); return
    I = indicators(r); i = len(r) - 1; inf = info_d(si); ids = list(STRATEGIES); n_sig = 0
    blog(f"{sym}: свеча закрылась — проверяю стратегии")
    for sid in BOT["ids"]:
        magic = MAGIC + ids.index(sid) + 1
        if any(p.magic == magic and p.symbol == sym for p in poss): continue
        if c.get("autoPause", True) and weak(sid): continue
        s = signal(sid, I, i, sid in BOT["filt"])
        if not s: continue
        n_sig += 1
        side, slm, tpm, why = s; atr = I["atr"][i]; mins = si.trade_stops_level * si.point * 1.1
        bl = blocked(sym, tfm, c, sid)
        if bl: blog(f"{sym} {NAMES[sid]}: сигнал пропущен — {bl}"); continue
        if any(p.symbol == sym and (p.type == 0) != (side == 1) for p in poss): blog(f"{sym} {NAMES[sid]}: сигнал пропущен — уже открыта сделка в обратную сторону"); continue
        m = BOT["meta"].get(sid)
        if m and c.get("useMeta", True):
            pr = float(sigm(meta_x(I, i, side) @ m["w"]))
            if pr < m["thr"]: blog(f"{sym} {NAMES[sid]}: сигнал пропущен нейросетью-фильтром (шанс {pr * 100:.0f}% при пороге {m['thr'] * 100:.0f}%)"); continue
        d_sl, d_tp = max(slm * atr, mins), max(tpm * atr, mins)
        n_sim, wr_sim = similar(sid, "BUY" if side == 1 else "SELL", features(I, i))
        if n_sim >= 5 and wr_sim <= 25: blog(f"{sym} {NAMES[sid]}: пропуск — в библиотеке {n_sim} похожих случаев, прибыльных лишь {wr_sim:.0f}%"); continue
        if n_sim >= 3: why += f" (похожих случаев: {n_sim}, прибыльных {wr_sim:.0f}%)"
        spr = tk.ask - tk.bid
        if spr > 0.3 * d_tp: blog(f"{sym} {NAMES[sid]}: сигнал пропущен — спред {spr:.5f} съедает слишком много прибыли"); continue
        lot = calc_lot(inf, a.balance, float(c.get("risk") or 1), d_sl)
        if lot is None: blog(f"{sym} {NAMES[sid]}: сигнал пропущен — минимальный лот рискованнее {c.get('risk', 1)}% баланса"); continue
        price = tk.ask if side == 1 else tk.bid; dg = si.digits
        req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": sym, "volume": lot, "type": mt5.ORDER_TYPE_BUY if side == 1 else mt5.ORDER_TYPE_SELL,
               "price": price, "sl": round(price - side * d_sl, dg), "tp": round(price + side * d_tp, dg), "deviation": 20, "magic": magic,
               "comment": "AI Trader " + sid, "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling(si)}
        chk = mt5.order_check(req)
        if chk is None or chk.retcode != 0: blog(f"{sym} {NAMES[sid]}: проверка ордера не пройдена: {chk.comment if chk else mt5.last_error()}"); continue
        res = mt5.order_send(req)
        if res is None or res.retcode != mt5.TRADE_RETCODE_DONE: blog(f"{sym} {NAMES[sid]}: брокер отклонил: {res.comment if res else mt5.last_error()}"); continue
        mine = [p for p in mt5.positions_get(symbol=sym) or [] if p.magic == magic]
        ticket = max(mine, key=lambda p: p.time).ticket if mine else res.order
        cost = spr / inf["tick_size"] * inf["tick_value"] * lot
        con = db()
        con.execute("insert into trades(ticket,strategy,symbol,side,volume,open_time,open_price,sl,tp,spread_cost,reason,features) values(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ticket, sid, sym, "BUY" if side == 1 else "SELL", lot, time.time(), res.price, req["sl"], req["tp"], cost, why, json.dumps(features(I, i))))
        con.commit(); con.close()
        poss.append(type("P", (), {"magic": magic, "symbol": sym, "type": 0 if side == 1 else 1})())
        blog(f"{sym} {NAMES[sid]}: {'BUY' if side == 1 else 'SELL'} {lot} лот, вход {res.price}, SL {req['sl']}, TP {req['tp']}, спред ≈ {cost:.2f}. Причина: {why}")
    if n_sig == 0: blog(f"{sym}: сигналов нет — это нормально, жду следующую свечу")

def loop():
    while not STOP.is_set():
        try: tick()
        except Exception as e: blog("Ошибка цикла: " + type(e).__name__ + ": " + str(e)[:120])
        STOP.wait(5)

def start(c):
    if BOT["running"]: return err("Торговля уже запущена")
    with LOCK:
        if not connected(): return err("MT5 не подключён", "Сначала нажмите «Старт».")
        for sym in syms(c):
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
    load_meta()
    with LOCK:
        tf = TF.get(c.get("timeframe", "M5"), mt5.TIMEFRAME_M5); BOT["bar"] = {}
        for sym in syms(c):
            r = mt5.copy_rates_from_pos(sym, tf, 1, 1)
            if r is not None and len(r): BOT["bar"][sym] = int(r[0]["time"])   # старые сигналы не торгуем
    BOT.update(cfg=c, ids=ids, running=True); STOP.clear()
    threading.Thread(target=loop, daemon=True).start()
    blog("Торговля запущена: " + ", ".join(NAMES[s] for s in ids) + f". Символы: {', '.join(syms(c))}. Решения: по закрытию свечи {c.get('timeframe', 'M5')}." + (f" Нейросеть-фильтр: {', '.join(NAMES[k] for k in BOT['meta'])}." if BOT["meta"] else ""))
    tfm = 1 if c.get("timeframe") == "M1" else 5; left = tfm * 60 - time.time() % (tfm * 60)
    blog(f"Жду закрытия ближайшей свечи (~{int(left // 60) + 1} мин). Сделка открывается, только когда стратегия даёт сигнал, на каждой свече сигналов не бывает.")
    return {"ok": True}

def stop():
    if BOT["running"]: blog("Торговля остановлена. Уже открытые позиции остаются в MT5 со стоп-лоссом.")
    BOT["running"] = False; STOP.set(); return {"ok": True}
