"""Торговый движок, этап 1: подключение к MT5, счёт, позиции, тестовый микро-ордер.
Слушает только 127.0.0.1 и требует секретный токен от лаунчера."""
import sys
for _s in (sys.stdout, sys.stderr):
    try: _s.reconfigure(encoding="utf-8", errors="replace")   # чтобы русские сообщения в «Логах» не превращались в «?»
    except Exception: pass
import os, json, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import MetaTrader5 as mt5
import bot
import brain
import winmt
from bot import LOCK, filling

TOKEN = os.environ.get("ENGINE_TOKEN", "")
PORT = int(os.environ.get("ENGINE_PORT", "8765"))
MAGIC = 20260101

HINTS = {
    -6: "Неверный логин, пароль или сервер (или демо-счёт истёк). Проверьте данные в письме брокера; если счёт старый — откройте новый демо-счёт в MT5.",
    -2: "Неверные параметры. Логин — только цифры; путь — к файлу terminal64.exe.",
    -4: "Терминал MT5 не найден. Укажите путь к terminal64.exe (обычно C:\\Program Files\\MetaTrader 5\\terminal64.exe).",
    -10003: "Не удалось запустить MT5. Проверьте путь к terminal64.exe и что MT5 установлен для Windows.",
    -10004: "Нет связи с сервером брокера. Проверьте интернет и название сервера.",
    -10005: "MT5 не ответил вовремя. Запустите MT5 вручную один раз, войдите в счёт и повторите.",
}

def err(code, msg, hint=""):
    return {"ok": False, "code": code, "error": msg, "hint": hint}

def acc(a):
    return {"login": a.login, "server": a.server, "name": a.name, "currency": a.currency,
            "balance": a.balance, "equity": a.equity, "margin": a.margin,
            "margin_level": a.margin_level, "profit": a.profit,
            "demo": a.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO}

def connected():
    t = mt5.terminal_info()
    return bool(t and t.connected and mt5.account_info())

def do_connect(c):
    mt5.shutdown()
    try:
        login = int(str(c.get("login", "")).strip())
    except ValueError:
        return err(-2, "Логин должен состоять только из цифр", HINTS[-2])
    kw = {"login": login, "password": c.get("password", ""), "server": c.get("server", ""), "timeout": 20000}
    if c.get("path"):
        kw["path"] = c["path"]
    try: winmt.begin(c.get("path", ""), brain.CFG.get("hideMt5", True))   # тихий запуск MT5: свёрнуто, без звуков
    except Exception: pass
    if not mt5.initialize(**kw):
        code, msg = mt5.last_error()
        return err(code, msg, HINTS.get(code, "Откройте MT5, войдите в счёт вручную и повторите проверку."))
    a, t = mt5.account_info(), mt5.terminal_info()
    if a is None:
        return err(-1, "Счёт не вернул данные", "Подождите 10 секунд и повторите.")
    try: winmt.LAST = t.path or winmt.LAST
    except Exception: pass
    warn = []
    if not a.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO:
        warn.append("Это НЕ демо-счёт. Тестовые ордера отключены.")
    if not t.trade_allowed:
        warn.append("В MT5 выключена кнопка «Алготрейдинг» (вверху терминала) — включите её.")
    return {"ok": True, "account": acc(a), "warnings": warn}

def positions():
    out = []
    for p in mt5.positions_get() or []:
        out.append({"ticket": p.ticket, "symbol": p.symbol,
                    "type": "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL",
                    "volume": p.volume, "open": p.price_open, "price": p.price_current,
                    "sl": p.sl, "profit": p.profit, "time": p.time})
    return out

def filling(info):
    if info.filling_mode & 1: return mt5.ORDER_FILLING_FOK
    if info.filling_mode & 2: return mt5.ORDER_FILLING_IOC
    return mt5.ORDER_FILLING_RETURN

def test_order(symbol):
    if not connected(): return err(-1, "MT5 не подключён", "Нажмите «Старт» или «Проверить подключение».")
    if mt5.account_info().trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
        return err(-1, "Тестовый ордер разрешён только на демо-счёте", "")
    info = mt5.symbol_info(symbol)
    if info is None:
        like = [s.name for s in (mt5.symbols_get() or []) if symbol[:6].upper() in s.name.upper()][:5]
        return err(-1, f"Символ {symbol} не найден у брокера", "Похожие названия: " + (", ".join(like) or "нет") + ". Впишите точное имя в настройках.")
    if not info.visible and not mt5.symbol_select(symbol, True):
        return err(-1, f"Не удалось добавить {symbol} в Market Watch", "Добавьте символ вручную в MT5 (Ctrl+U).")
    tick = mt5.symbol_info_tick(symbol)
    if tick is None or tick.ask == 0:
        return err(-1, "Нет котировок (рынок закрыт?)", "Золото закрыто на выходных. Попробуйте в рабочие часы.")
    vol = info.volume_min
    dist = max(info.trade_stops_level * 2, 300) * info.point  # стоп-лосс обязателен
    sl = round(tick.ask - dist, info.digits)
    req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": vol,
           "type": mt5.ORDER_TYPE_BUY, "price": tick.ask, "sl": sl, "deviation": 20,
           "magic": MAGIC, "comment": "AI Trader test", "type_time": mt5.ORDER_TIME_GTC,
           "type_filling": filling(info)}
    chk = mt5.order_check(req)
    if chk is None or chk.retcode != 0:
        return err(getattr(chk, "retcode", -1), "Проверка ордера не пройдена: " + (chk.comment if chk else str(mt5.last_error())),
                   "Часто помогает включить «Алготрейдинг» в MT5 или проверить, что рынок открыт.")
    res = mt5.order_send(req)
    if res is None or res.retcode != mt5.TRADE_RETCODE_DONE:
        return err(getattr(res, "retcode", -1), "Брокер отклонил ордер: " + (res.comment if res else str(mt5.last_error())), "")
    spread_cost = (tick.ask - tick.bid) * vol * info.trade_contract_size
    return {"ok": True, "ticket": res.order, "volume": vol, "price": res.price, "sl": sl,
            "spread_paid": round(spread_cost, 4), "currency": mt5.account_info().currency,
            "info": f"Лот {vol}, шаг {info.volume_step}, контракт {info.trade_contract_size}"}

def close_position(ticket):
    ps = mt5.positions_get(ticket=ticket)
    if not ps: return err(-1, "Позиция уже закрыта", "")
    p = ps[0]; info = mt5.symbol_info(p.symbol); tick = mt5.symbol_info_tick(p.symbol)
    buy = p.type == mt5.POSITION_TYPE_BUY
    req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": p.symbol, "volume": p.volume, "position": ticket,
           "type": mt5.ORDER_TYPE_SELL if buy else mt5.ORDER_TYPE_BUY,
           "price": tick.bid if buy else tick.ask, "deviation": 20, "magic": MAGIC,
           "comment": "AI Trader close", "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling(info)}
    res = mt5.order_send(req)
    if res is None or res.retcode != mt5.TRADE_RETCODE_DONE:
        return err(getattr(res, "retcode", -1), "Не удалось закрыть: " + (res.comment if res else str(mt5.last_error())), "")
    return {"ok": True}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, obj, status=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status); self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def auth(self):
        if self.headers.get("X-Token") != TOKEN:
            self.send(err(-1, "Нет доступа", ""), 403); return False
        return True
    def do_GET(self):
        if not self.auth(): return
        r = brain.route_get(self.path)
        if r is not None: return self.send(r)
        with LOCK:
            if self.path == "/health": return self.send({"ok": True})
            if self.path == "/bot": return self.send(bot.state())
            if self.path == "/trades": return self.send({"ok": True, "trades": bot.trades()})
            if self.path == "/status":
                if not connected(): return self.send({"ok": True, "connected": False})
                return self.send({"ok": True, "connected": True, "account": acc(mt5.account_info()), "positions": positions(), "today": (bot.reconcile(), bot.today())[1]})
        self.send(err(-1, "Нет такого адреса", ""), 404)
    def do_POST(self):
        if not self.auth(): return
        n = int(self.headers.get("Content-Length", 0)); body = json.loads(self.rfile.read(n) or b"{}")
        try:
            r = brain.route(self.path, body)
            if r is not None: return self.send(r)
            if self.path == "/backtest": return self.send(bot.run_backtests(body))
            if self.path == "/meta/train": return self.send(bot.train_meta(body))
            if self.path == "/bot/start": return self.send(bot.start(body))
            with LOCK:
                if self.path == "/connect": r = do_connect(body)
                elif self.path == "/bot/stop": r = bot.stop()
                elif self.path == "/disconnect":
                    bot.stop(); mt5.shutdown(); r = {"ok": True}
                    threading.Thread(target=winmt.close_terminal, daemon=True).start()   # заодно закрываем MT5
                elif self.path == "/order/test": r = test_order(bot.syms(body)[0])
                elif self.path == "/position/close": r = close_position(int(body["ticket"]))
                else: r = err(-1, "Нет такого адреса", "")
            self.send(r)
        except Exception as e:
            import traceback; tb = traceback.format_exc()
            print("Ошибка движка:\n" + tb[-1500:], flush=True)
            self.send(err(-1, "Внутренняя ошибка движка: " + type(e).__name__ + ": " + str(e)[:200], "Подробности на вкладке «Логи». Частая причина: файлы папки engine из разных версий. Загрузите все 6 файлов engine из одного архива."), 500)

if __name__ == "__main__":
    print(f"Движок запущен на 127.0.0.1:{PORT}", flush=True)
    brain.init()
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
