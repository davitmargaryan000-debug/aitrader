"""4 стратегии + честный бэктест (спред, комиссия, стоп и тейк на каждой сделке)."""
import math
import numpy as np

def ema(x, n):
    a = 2 / (n + 1); o = np.empty(len(x)); o[0] = x[0]
    for i in range(1, len(x)): o[i] = a * x[i] + (1 - a) * o[i - 1]
    return o

def wilder(x, n):
    o = np.empty(len(x)); o[0] = x[0]
    for i in range(1, len(x)): o[i] = (o[i - 1] * (n - 1) + x[i]) / n
    return o

def roll(x, n, f, shift=0):
    o = np.full(len(x), np.nan)
    for i in range(n + shift - 1, len(x)):
        o[i] = f(x[i - n - shift + 1:i - shift + 1])
    return o

def indicators(r):
    o, h, l, c, v = [np.asarray(r[k], dtype=float) for k in ("open", "high", "low", "close", "tick_volume")]
    pc = np.roll(c, 1); pc[0] = c[0]
    tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))
    d = np.diff(c, prepend=c[0])
    up, dn = wilder(np.maximum(d, 0), 14), wilder(np.maximum(-d, 0), 14)
    rsi = 100 - 100 / (1 + up / np.where(dn == 0, 1e-12, dn))
    return dict(t=np.asarray(r["time"], dtype=float), o=o, h=h, l=l, c=c, v=v, atr=wilder(tr, 14), e9=ema(c, 9), e21=ema(c, 21), e200=ema(c, 200), rsi=rsi,
                sma=roll(c, 20, np.mean), sd=roll(c, 20, np.std), hh=roll(h, 20, np.max, 1),
                ll=roll(l, 20, np.min, 1), va=roll(v, 20, np.mean, 1))

# Каждая стратегия возвращает (сторона 1/-1, стоп в ATR, тейк в ATR, причина) или None
def s_breakout(I, i):
    c = I["c"][i]
    if c > I["hh"][i]: return 1, 1.5, 3.0, "Пробой максимума последних 20 свечей"
    if c < I["ll"][i]: return -1, 1.5, 3.0, "Пробой минимума последних 20 свечей"

def s_meanrev(I, i):
    sd = I["sd"][i]
    if not sd > 0: return
    z = (I["c"][i] - I["sma"][i]) / sd
    if z < -2: return 1, 2.0, 1.5, f"Цена ниже средней на {abs(z):.1f} σ, ждём возврат"
    if z > 2: return -1, 2.0, 1.5, f"Цена выше средней на {z:.1f} σ, ждём возврат"

def s_momentum(I, i):
    body = I["c"][i] - I["o"][i]; va = I["va"][i]
    ratio = I["v"][i] / va if va > 0 else 0
    if ratio > 1.5 and abs(body) > 0.8 * I["atr"][i]:
        return (1 if body > 0 else -1), 1.5, 2.0, f"Импульс: объём ×{ratio:.1f}, тело свечи {abs(body) / I['atr'][i]:.1f} ATR"

def s_emarsi(I, i):
    a, b = I["e9"], I["e21"]
    if a[i - 1] <= b[i - 1] and a[i] > b[i] and I["rsi"][i] > 50: return 1, 1.5, 2.5, "EMA9 пересекла EMA21 вверх, RSI выше 50"
    if a[i - 1] >= b[i - 1] and a[i] < b[i] and I["rsi"][i] < 50: return -1, 1.5, 2.5, "EMA9 пересекла EMA21 вниз, RSI ниже 50"

STRATEGIES = {"breakout": s_breakout, "meanrev": s_meanrev, "momentum": s_momentum, "emarsi": s_emarsi}
NAMES = {"breakout": "Пробой", "meanrev": "Возврат к среднему", "momentum": "Импульс по объёму", "emarsi": "EMA + RSI"}
WARMUP = 40

def features(I, i):
    va = I["va"][i]
    return {"atr": round(float(I["atr"][i]), 4), "rsi": round(float(I["rsi"][i]), 1),
            "ema_diff": round(float(I["e9"][i] - I["e21"][i]), 4),
            "vol_ratio": round(float(I["v"][i] / va), 2) if va > 0 else None}

def calc_lot(inf, balance, risk_pct, sl_dist):
    """Лот от риска: сколько денег готовы потерять / потеря на 1 лот при стопе."""
    loss = sl_dist / inf["tick_size"] * inf["tick_value"]
    if loss <= 0: return None
    step = inf["volume_step"]
    lot = math.floor(balance * risk_pct / 100 / loss / step) * step
    if lot < inf["volume_min"] - 1e-12: return None
    return round(min(lot, inf["volume_max"]), 4)

def backtest(r, I, inf, fn, risk, comm, start=1000.0, rec=None):
    n = len(r); t = r["time"]; sp = np.asarray(r["spread"], dtype=float) * inf["point"]
    bal = peak = start; dd = 0.0; trades = wins = skipped = 0; spread_tot = 0.0; i = WARMUP
    while i < n - 1:
        s = fn(I, i)
        if not s: i += 1; continue
        side, slm, tpm, _ = s; j = i + 1; atr = I["atr"][i]; d_sl, d_tp = slm * atr, tpm * atr
        lot = calc_lot(inf, bal, risk, d_sl)
        if lot is None or sp[j] > 0.3 * d_tp: skipped += 1; i += 1; continue
        entry = I["o"][j] + (sp[j] if side == 1 else 0)   # покупка по ask, продажа по bid
        sl, tp = entry - side * d_sl, entry + side * d_tp
        k, ex = j, None
        while k < n:
            add = 0 if side == 1 else sp[k]               # продажа закрывается по ask
            hi, lo = I["h"][k] + add, I["l"][k] + add
            if (lo <= sl) if side == 1 else (hi >= sl): ex = sl; break   # если в свече и стоп, и тейк — считаем стоп (осторожно)
            if (hi >= tp) if side == 1 else (lo <= tp): ex = tp; break
            k += 1
        if ex is None: k = n - 1; ex = I["c"][k] + (0 if side == 1 else sp[k])
        per = inf["tick_value"] / inf["tick_size"]
        pnl = (ex - entry) * side * per * lot - comm * lot
        spread_tot += sp[j] * per * lot
        bal += pnl; trades += 1; wins += pnl > 0
        if rec is not None: rec.append((i, side, pnl))   # для обучения нейросети-фильтра
        peak = max(peak, bal); dd = max(dd, (peak - bal) / peak * 100)
        i = k
    span = max((t[-1] - t[0]) / 86400, 1e-9)
    return {"trades": trades, "win_pct": wins / trades * 100 if trades else 0.0, "net": bal - start,
            "ret_pct": (bal / start - 1) * 100, "dd_pct": dd, "per_day": trades / span,
            "spread": spread_tot, "skipped": skipped}

def trend_ok(sid, side, I, i):
    """Фильтр тренда по медленной EMA200 (это ~3 часа на M1, ~16 часов на M5).
    Стратегии по тренду (пробой, импульс, EMA+RSI): входим только по направлению тренда.
    Возврат к среднему: входим только когда тренда нет (EMA200 почти плоская). Пороги стартовые, бэктест покажет, помогают ли они."""
    if i < 200: return False
    e, atr = I["e200"], I["atr"][i]
    slope = e[i] - e[i - 30]
    if sid == "meanrev": return abs(slope) < 1.5 * atr
    up, down = I["c"][i] > e[i] and slope > 0, I["c"][i] < e[i] and slope < 0
    return (side == 1 and up) or (side == -1 and down)

PARAMS = {}   # принятые «Мозгом» множители стопа/тейка: {"breakout": {"slm": 1.2, "tpm": 2.5}}
def signal(sid, I, i, filt=False):
    s = STRATEGIES[sid](I, i); p = PARAMS.get(sid)
    if s and filt and not trend_ok(sid, s[0], I, i): return None
    return (s[0], p.get("slm", s[1]), p.get("tpm", s[2]), s[3]) if s and p else s


# ---------- нейросеть-фильтр (логистическая регрессия на цифрах сигнала) ----------
def meta_x(I, i, side):
    """Признаки сигнала: сила тренда, RSI, объём, отклонение от средней, час дня и их связь с направлением сделки."""
    cl = lambda v, m: max(-m, min(m, v))
    atr = I["atr"][i] or 1e-9; c = I["c"][i]; va = I["va"][i]; sd = I["sd"][i]
    vr = min(I["v"][i] / va, 5) if va > 0 else 1
    z = cl((c - I["sma"][i]) / sd, 4) / 2 if sd > 0 else 0
    sl = cl((I["e200"][i] - I["e200"][max(i - 30, 0)]) / atr, 5) / 2.5
    h = (I["t"][i] % 86400) / 86400 * 2 * math.pi; rs = (I["rsi"][i] - 50) / 50
    return np.array([rs, cl((I["e9"][i] - I["e21"][i]) / atr, 3), vr - 1, cl((c - I["e200"][i]) / atr, 10) / 5, sl, z,
                     math.sin(h), math.cos(h), side * sl, side * z, side * rs, 1.0])

def fit_logit(X, y, l2=5.0, it=500, lr=0.3):
    w = np.zeros(X.shape[1])
    for _ in range(it):
        p = 1 / (1 + np.exp(-np.clip(X @ w, -30, 30)))
        w -= lr * (X.T @ (p - y) / len(y) + l2 * w / len(y))
    return w

def sigm(z): return 1 / (1 + np.exp(-np.clip(z, -30, 30)))
