"""
╔══════════════════════════════════════════════════════════════╗
║  PAPER30.PY — бумажная торговля 4h-пробоя на топ-30 монетах  ║
║                                                              ║
║  Зачем: на 5 монетах ~2 сделки в месяц на монету → до 50     ║
║  сделок для честного вывода ждать полгода+. На 30 монетах    ║
║  статистика набирается за 1–2 месяца. Ордеров НЕТ, ключи     ║
║  не нужны — только публичные свечи Bybit.                    ║
║                                                              ║
║  Правила входа/выхода — ровно как в live_trader.py и         ║
║  backtest_breakout.py (4h, канал 30, EMA50/200, объём ×1.5,  ║
║  стоп 2×ATR, трейлинг 3×ATR). Вход — по цене открытия свечи, ║
║  следующей за сигналом (как в бэктесте).                     ║
║                                                              ║
║  Каждая сделка записывается дважды по смыслу:                ║
║   • «все сигналы» — честная оценка монеты без лимитов;       ║
║   • «портфель» — только сделки, которые прошли общие лимиты: ║
║       ≤ PB_MAX_SAME_DIR позиций в одну сторону,              ║
║       ≤ PB_MAX_OPEN_R открытого риска (в R),                 ║
║       ≤ PB_CORR_MAX_N открытых в ту же сторону монет с       ║
║         корреляцией > PB_CORR (4h-доходности, 30 дней).      ║
║                                                              ║
║  Работает потоком внутри manager.py, как live_trader.        ║
║  Telegram: /paper30 — сводка; по воскресеньям — сама.        ║
║  /bt30 — бэктест тех же правил на тех же монетах за 3 года.  ║
╚══════════════════════════════════════════════════════════════╝
"""

import bisect
import json
import math
import os
import threading
import time
import traceback
from collections import defaultdict
from datetime import datetime, timedelta, timezone

# параметры стратегии — как у live_trader (до импорта модуля)
os.environ.setdefault("BO_INTERVAL", "240")
os.environ.setdefault("BO_DONCH", "30")
os.environ.setdefault("BO_SLIPPAGE", "0.0002")
import requests  # noqa: E402

import backtest_breakout as bb  # noqa: E402

E = lambda k, d: float(os.getenv(k, d))  # noqa: E731
TOP_N           = int(E("PB_TOP_N", 30))
MAX_SAME_DIR    = int(E("PB_MAX_SAME_DIR", 4))
MAX_OPEN_R      = E("PB_MAX_OPEN_R", 6)        # 6R при риске 0.5% = 3% депозита
CORR            = E("PB_CORR", 0.8)
CORR_MAX_N      = int(E("PB_CORR_MAX_N", 2))
CORR_BARS       = int(E("PB_CORR_BARS", 180))  # 180 × 4ч = 30 дней
REFRESH_DAYS    = E("PB_REFRESH_DAYS", 30)     # пересбор списка монет (только вперёд — без подглядывания)
MIN_AGE_DAYS    = E("PB_MIN_AGE_DAYS", 365)    # монета на Bybit не моложе года: без хайповых листингов
UNIVERSE_VER    = 2                            # смена → немедленный пересбор списка
READY_MIN_N     = int(E("PB_READY_MIN_N", 8))  # сделок на бумаге, чтобы судить о монете
READY_MIN_AVG   = E("PB_READY_MIN_AVG", 0.1)   # средний R на бумаге
BT_DAYS         = int(E("PB_BT_DAYS", 1095))
BT_VERSION      = "2026-12-20.1"               # смена версии → авто-прогон бэктеста после деплоя

STABLES = {"USDC", "USDE", "FDUSD", "TUSD", "DAI", "USDD", "PYUSD", "BUSD", "USTC", "USD1", "RLUSD"}
STATE_F   = "logs/paper30_state.json"
TRADES_F  = "logs/paper30_trades.jsonl"
LOG_F     = "logs/paper30.log"
BT_FILE   = "logs/paper30_bt.json"
BT_VER_F  = "logs/paper30_bt_version.txt"
OPT_FILE  = "logs/optimize_report.json"
LIVE_CFG  = "LIVE_BREAKOUT.json"
STEP      = bb.STEP_MS
SETTLE    = 20_000
POLL_S    = 60
MSK       = timezone(timedelta(hours=3))

_lock = threading.Lock()


# ═══════════════ служебное ═══════════════

def log(msg):
    line = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    os.makedirs("logs", exist_ok=True)
    with open(LOG_F, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def tg(text):
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": text[:4000], "parse_mode": "HTML"}, timeout=10)
    except Exception as e:  # noqa: BLE001
        log(f"TG ошибка: {e}")


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def load_state():
    return _read_json(STATE_F, {"symbols": {}, "universe": [], "universe_ts": 0,
                                "started": int(time.time() * 1000), "last_weekly": ""})


def load_trades():
    try:
        with open(TRADES_F, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]
    except FileNotFoundError:
        return []


def live_symbols():
    return _read_json(LIVE_CFG, {}).get("symbols", ["BTCUSDT", "ETHUSDT"])


def short(sym):
    return sym.replace("USDT", "")


# ═══════════════ правила (общие для бумаги и бэктеста) ═══════════════

def signal_at(H, L, C, V, ef, es, at, i):
    """Сигнал на закрытии бара i: 1 лонг, -1 шорт, 0 нет. Ровно как в live_trader/backtest."""
    if at[i] is None or es[i] is None or i < bb.DONCH or i < 20:
        return 0
    hi = max(H[i - bb.DONCH:i]); lo = min(L[i - bb.DONCH:i])
    vol_ok = V[i] > bb.VOL_MULT * (sum(V[i - 20:i]) / 20)
    if C[i] > hi and ef[i] > es[i] and vol_ok:
        return 1
    if C[i] < lo and ef[i] < es[i] and vol_ok:
        return -1
    return 0


def corr(a, b):
    """Корреляция двух рядов доходностей одинаковой длины."""
    n = len(a)
    if n < 20:
        return 0.0
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a); vb = sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return 0.0
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb)


def returns_until(ts, C, t_ms, n=CORR_BARS):
    """{ts: доходность} за n баров, закрытых не позже t_ms."""
    j = bisect.bisect_right(ts, t_ms)
    lo = max(1, j - n)
    return {ts[k]: C[k] / C[k - 1] - 1 for k in range(lo, j)}


def pair_corr(ra, rb):
    keys = sorted(set(ra) & set(rb))
    return corr([ra[k] for k in keys], [rb[k] for k in keys])


def portfolio_block(cand_sym, d, open_acc, rets_of):
    """
    Почему сделку НЕ берём в портфель (None — берём).
    open_acc: открытые принятые позиции [{symbol, d, risk_R}]
    rets_of(sym) → {ts: доходность} на момент сигнала.
    """
    same = [p for p in open_acc if p["d"] == d]
    if MAX_SAME_DIR and len(same) >= MAX_SAME_DIR:
        return f"уже {len(same)} позиций в эту сторону"
    open_r = sum(p.get("risk_R", 1.0) for p in open_acc)
    if open_r + 1.0 > MAX_OPEN_R + 1e-9:
        return f"открытый риск {open_r:.1f}R из {MAX_OPEN_R:g}R"
    if CORR_MAX_N:
        rc = rets_of(cand_sym)
        tied = [p["symbol"] for p in same if pair_corr(rc, rets_of(p["symbol"])) > CORR]
        if len(tied) >= CORR_MAX_N:
            return "коррелирует с " + ", ".join(short(s) for s in tied)
    return None


def close_trade(pos, exit_px, reason, t_close, funding):
    d = pos["d"]
    exit_px = exit_px * (1 - d * bb.SLIP)
    gross = d * (exit_px - pos["entry"]) * pos["qty"]
    fees = (pos["entry"] + exit_px) * pos["qty"] * bb.TAKER
    net = gross - fees + funding
    return dict(symbol=pos["symbol"], side="Buy" if d == 1 else "Sell", reason=reason,
                entry=pos["entry"], exit=exit_px, t_signal=pos["sig_ts"], t_open=pos["entry_ts"],
                t_close=t_close, hours=(t_close - pos["entry_ts"]) / 3_600_000,
                fees=fees, funding=funding, R=net / bb.RISK_USDT, R_gross=gross / bb.RISK_USDT,
                accepted=pos["accepted"], block=pos.get("block"),
                p_ml=pos.get("p_ml"), ml_take=pos.get("ml_take"))


def step_position(pos, ts, O, H, L, at, i):
    """Ведём позицию на закрытом баре i. Возвращает (exit_px, reason) или None."""
    d = pos["d"]
    if ts[i] > pos["entry_ts"] and (O[i] - pos["stop"]) * d <= 0:
        return O[i], "gap"
    if (L[i] if d == 1 else H[i]) * d <= pos["stop"] * d:
        return pos["stop"], ("trail" if pos["trailed"] else "stop")
    pos["ext"] = max(pos["ext"], H[i]) if d == 1 else min(pos["ext"], L[i])
    if at[i] is not None:
        trail = pos["ext"] - d * bb.TRAIL_ATR * at[i]
        if (trail - pos["stop"]) * d > 0:
            pos["stop"], pos["trailed"] = trail, True
    return None


# ═══════════════ список монет ═══════════════

def eligible_symbols(now_ms=None):
    """
    Крипто-перпетуалы USDT, торгуются, на бирже не меньше MIN_AGE_DAYS.
    Отсекаем: TradFi-перпетуалы на акции/ETF (NVDA, EWY…) — у них биржевые часы и гэпы,
    пробой на них не проверялся; свежие листинги — у них нет истории для EMA200 на 4ч
    и цена ходит от новостей, а не от тренда; премаркет.
    """
    now_ms = now_ms or int(time.time() * 1000)
    ok = set()
    for r in bb._get("/v5/market/instruments-info", category="linear", limit=1000):
        sym = r.get("symbol", "")
        if (not sym.endswith("USDT") or sym[:-4] in STABLES
                or r.get("status") != "Trading" or r.get("contractType") != "LinearPerpetual"
                or r.get("isPreListing") or r.get("marketRegion") or r.get("underlyingTicker")):
            continue
        launch = int(r.get("launchTime") or 0)
        if launch and now_ms - launch < MIN_AGE_DAYS * 86_400_000:
            continue
        ok.add(sym)
    return ok


def pick_universe():
    ok = eligible_symbols()
    rows = bb._get("/v5/market/tickers", category="linear")
    cands = sorted(((float(r.get("turnover24h") or 0), r["symbol"]) for r in rows if r["symbol"] in ok),
                   reverse=True)
    uni = list(dict.fromkeys(live_symbols() + [s for _, s in cands]))
    return uni[:max(TOP_N, len(live_symbols()))]


# ═══════════════ бумажный цикл ═══════════════

def _bars(symbol, now_ms):
    rows = bb._get("/v5/market/kline", category="linear", symbol=symbol, interval=bb.INTERVAL, limit=1000)
    bars = sorted((int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])) for x in rows)
    bars = [b for b in bars if b[0] + STEP + SETTLE <= now_ms]
    return [list(c) for c in zip(*bars)] if bars else [[]] * 6


def _funding_since(symbol, start_ms, end_ms, qty, d, price_at):
    try:
        f = bb.fetch_funding(symbol, start_ms)
    except Exception as e:  # noqa: BLE001
        log(f"{symbol}: funding не получен ({e}) — считаю 0")
        return 0.0
    return -d * sum(r * qty * price_at(t) for t, r in f.items() if start_ms < t <= end_ms)


def cycle(st, now_ms):
    """Один проход по всем монетам. Возвращает список закрытых сделок."""
    if (not st["universe"] or now_ms - st["universe_ts"] > REFRESH_DAYS * 86_400_000
            or st.get("universe_ver") != UNIVERSE_VER):
        new = pick_universe()
        keep = [s for s, v in st["symbols"].items() if v.get("pos")]   # открытые доводим до выхода
        st["universe"] = list(dict.fromkeys(new + keep))
        st["universe_ts"] = now_ms
        st["universe_ver"] = UNIVERSE_VER
        log(f"Список монет: {', '.join(short(s) for s in st['universe'])}")

    latest_closed = (now_ms - SETTLE) // STEP * STEP - STEP
    todo = [s for s in st["universe"]
            if st["symbols"].get(s, {}).get("last_ts") is None or st["symbols"][s]["last_ts"] < latest_closed]
    if not todo:
        return []

    data = {}
    for s in st["universe"]:          # свечи всех монет нужны и для корреляции
        try:
            ts, O, H, L, C, V = _bars(s, now_ms)
            if len(C) >= bb.WARMUP + 2:
                data[s] = (ts, O, H, L, C, V)
        except Exception as e:  # noqa: BLE001
            log(f"{s}: свечи не получены — {e}")
        time.sleep(0.05)

    closed_trades, signals = [], []
    for s in todo:
        if s not in data:
            continue
        ts, O, H, L, C, V = data[s]
        ss = st["symbols"].setdefault(s, {"last_ts": None, "pos": None})
        if ss["last_ts"] is None:                    # первый раз — просто запоминаем, где начали
            ss["last_ts"] = ts[-1]
            continue
        ef, es, at = bb.ema(C, bb.EMA_FAST), bb.ema(C, bb.EMA_SLOW), bb.atr(H, L, C, bb.ATR_P)
        start = bisect.bisect_right(ts, ss["last_ts"])
        for i in range(start, len(ts)):
            p = ss["pos"]
            if p and p.get("pending"):               # вход по открытию свечи после сигнала
                if ts[i] != p["entry_ts"]:           # пропуск свечи (сбой данных) — отменяем
                    ss["pos"] = None; p = None
                else:
                    entry = O[i] * (1 + p["d"] * bb.SLIP)
                    stop = entry - p["d"] * bb.STOP_ATR * p["atr"]
                    p.update(pending=False, entry=entry, stop=stop, init_stop=stop, ext=entry,
                             qty=bb.RISK_USDT / abs(entry - stop))
            if p and not p.get("pending"):
                ex = step_position(p, ts, O, H, L, at, i)
                if ex:
                    px_at = lambda t: C[min(bisect.bisect_left(ts, t), len(C) - 1)]  # noqa: E731
                    fund = _funding_since(s, p["entry_ts"], ts[i] + STEP, p["qty"], p["d"], px_at)
                    tr = close_trade(p, ex[0], ex[1], ts[i] + STEP, fund)
                    closed_trades.append(tr)
                    ss["pos"] = None                 # как в бэктесте: сигнал на баре выхода допустим
            if ss["pos"] is None and i == len(ts) - 1:
                d = signal_at(H, L, C, V, ef, es, at, i)
                if d:
                    signals.append((s, d, ts[i], at[i]))
        ss["last_ts"] = ts[-1]

    # решения портфеля — после того как все позиции обновлены на этом баре
    # каждая открытая принятая позиция = 1R (консервативно и одинаково с бэктестом /bt30)
    open_acc = [dict(symbol=s, d=v["pos"]["d"], risk_R=1.0)
                for s, v in st["symbols"].items() if v.get("pos") and v["pos"]["accepted"]]
    rets_cache = {}

    def rets_of(sym):
        if sym not in rets_cache:
            ts, _, _, _, C, _ = data.get(sym, ([], [], [], [], [], []))
            rets_cache[sym] = returns_until(ts, C, now_ms) if ts else {}
        return rets_cache[sym]

    shadow = _shadow_scores(signals, data) if signals else {}
    for s, d, sig_ts, atr_v in signals:
        block = portfolio_block(s, d, open_acc, rets_of)
        p_ml, ml_take = shadow.get(s, (None, None))
        st["symbols"][s]["pos"] = dict(symbol=s, d=d, pending=True, sig_ts=sig_ts, entry_ts=sig_ts + STEP,
                                       atr=atr_v, trailed=False, accepted=block is None, block=block,
                                       p_ml=p_ml, ml_take=ml_take)
        if block is None:
            open_acc.append(dict(symbol=s, d=d, risk_R=1.0))
        log(f"Сигнал {'ЛОНГ' if d == 1 else 'ШОРТ'} {s}: " + ("в портфель" if block is None else f"вне портфеля — {block}"))

    if closed_trades:
        with open(TRADES_F, "a", encoding="utf-8") as f:
            for t in closed_trades:
                f.write(json.dumps(t) + "\n")
    return closed_trades


def _shadow_scores(signals, data):
    """Теневая оценка сигналов ML-фильтром (/ml30). Ничего не блокирует, только записывает."""
    try:
        import ml30
        if not os.path.exists(ml30.MODEL_F):
            return {}
        btc = ml30.Series(*data[ml30.BTC]) if ml30.BTC in data else None
        recent = defaultdict(list)
        for t in load_trades():
            recent[t["symbol"]].append(t["R"])
        out = {}
        for s, d, sig_ts, _ in signals:
            try:
                rows = bb._get("/v5/market/funding/history", category="linear", symbol=s, limit=1)
                fund = {sig_ts: float(rows[0]["fundingRate"])} if rows else {}
            except Exception:  # noqa: BLE001
                fund = {}
            ser = ml30.Series(*data[s], fund)
            crowd = sum(1 for x in signals if x[1] == d) - 1
            hist = recent[s][-5:]
            f = ml30.features_at(ser, len(ser.ts) - 1, d, None if s == ml30.BTC else btc,
                                 crowd, sum(hist) / len(hist) if hist else 0.0)
            p = ml30.shadow_score(f) if f else None
            thr = ml30.shadow_threshold()
            if p is not None and thr is not None:
                out[s] = (p, p >= thr)
        return out
    except Exception as e:  # noqa: BLE001
        log(f"тень ML: {e}")
        return {}


def loop():
    log(f"Старт бумаги-30: топ-{TOP_N}, лимиты: {MAX_SAME_DIR} в сторону, {MAX_OPEN_R:g}R открытого риска, "
        f"корреляция >{CORR} не больше {CORR_MAX_N}")
    last_err = 0.0
    while True:
        try:
            with _lock:
                st = load_state()
                trades = cycle(st, int(time.time() * 1000))
                _write_json(STATE_F, st)
            for t in trades:
                log(f"Закрыта {t['symbol']} {t['side']} {t['R']:+.2f}R ({t['reason']}), "
                    f"{'портфель' if t['accepted'] else 'вне портфеля'}")
            maybe_weekly()
        except Exception as e:  # noqa: BLE001
            log(f"ошибка цикла: {e}\n{traceback.format_exc()}")
            if time.time() - last_err > 6 * 3600:
                tg(f"⚠️ Бумага-30: ошибка — {e}"); last_err = time.time()
        time.sleep(POLL_S)


def start():
    """Из manager.py. Только публичные данные — живую торговлю не трогает."""
    th = threading.Thread(target=_safe_loop, name="paper30", daemon=True)
    th.start()
    return th


def _safe_loop():
    while True:
        try:
            loop()
        except Exception as e:  # noqa: BLE001
            log(f"paper30 упал: {e}")
            time.sleep(60)


# ═══════════════ отчёты ═══════════════

def _s(tr):
    if not tr:
        return dict(n=0, win=0.0, R=0.0, avg=0.0, pf=0.0)
    w = [t for t in tr if t["R"] > 0]
    gl = -sum(t["R"] for t in tr if t["R"] <= 0)
    return dict(n=len(tr), win=len(w) / len(tr) * 100, R=sum(t["R"] for t in tr),
                avg=sum(t["R"] for t in tr) / len(tr), pf=(sum(t["R"] for t in w) / gl) if gl else float("inf"))


def _pf(x):
    return "∞" if x == float("inf") else f"{x:.2f}"


def _line(title, s):
    if not s["n"]:
        return f"{title}: сделок нет"
    return f"{title}: {s['n']} сд. | win {s['win']:.0f}% | {s['R']:+.2f}R | ср. {s['avg']:+.2f}R | PF {_pf(s['pf'])}"


def coin_readiness(trades, opt=None):
    """Монета → (статистика бумаги, вердикт). ✅ = бумага в плюсе И прошла /optimize или /bt30."""
    opt_ok = set()
    for rep in (opt or []):
        opt_ok |= {c["symbol"] for c in rep.get("coins", []) if c.get("ok")}
    by = defaultdict(list)
    for t in trades:
        by[t["symbol"]].append(t)
    out = {}
    for sym, tr in by.items():
        s = _s(tr)
        paper_ok = s["n"] >= READY_MIN_N and s["avg"] >= READY_MIN_AVG
        out[sym] = (s, "✅" if paper_ok and sym in opt_ok else ("🟡" if paper_ok else
                                                                ("⏳" if s["n"] < READY_MIN_N else "❌")))
    return out


def status_text():
    st, trades = load_state(), load_trades()
    uni = set(st.get("universe", []))
    dropped = [t for t in trades if uni and t["symbol"] not in uni]
    trades = [t for t in trades if not uni or t["symbol"] in uni]
    days = (time.time() * 1000 - st.get("started", time.time() * 1000)) / 86_400_000
    acc = [t for t in trades if t["accepted"]]
    open_pos = [(s, v["pos"]) for s, v in st.get("symbols", {}).items() if v.get("pos")]
    rate = len(trades) / days * 30 if days >= 1 else 0
    L = [f"📄 <b>Бумага-30: 4h-пробой на {len(st.get('universe', []))} монетах</b>",
         f"Идёт {days:.0f} дн. · сигналов ~{rate:.0f} в месяц",
         _line("Все сигналы", _s(trades)),
         _line("Портфель (с лимитами)", _s(acc)),
         f"Открыто: {sum(1 for _, p in open_pos if p['accepted'])} в портфеле, "
         f"{sum(1 for _, p in open_pos if not p['accepted'])} вне его"]
    if dropped:
        L.append(f"<i>Не учтены {len(dropped)} сд. ({_s(dropped)['R']:+.1f}R) по монетам, исключённым из списка "
                 f"(акции/ETF, листинги моложе {MIN_AGE_DAYS:g} дн.): "
                 + ", ".join(sorted({short(t['symbol']) for t in dropped})) + "</i>")
    live = set(live_symbols())
    ready = coin_readiness(trades, [_read_json(OPT_FILE, {}), _read_json(BT_FILE, {})])
    if ready:
        L += ["", f"<b>Монеты</b> (✅ бумага ≥{READY_MIN_N} сд. и ср. ≥{READY_MIN_AVG:+g}R + прошла бэктест; "
              "🟡 только бумага; ⏳ мало сделок):"]
        for sym, (s, mark) in sorted(ready.items(), key=lambda x: -x[1][0]["R"])[:20]:
            L.append(f"{mark} {short(sym)}{' [реал]' if sym in live else ''}: {s['n']} сд., {s['R']:+.1f}R, ср. {s['avg']:+.2f}R")
        cand = [short(s) for s, (_, m) in ready.items() if m == "✅" and s not in live]
        if cand:
            L.append("➡️ Кандидаты в реальную торговлю: " + ", ".join(cand))
    scored = [t for t in trades if t.get("p_ml") is not None]
    if scored:
        take = [t for t in scored if t.get("ml_take")]
        skip = [t for t in scored if not t.get("ml_take")]
        L += ["", f"<b>🤖 Тень ML-фильтра</b> ({len(scored)} оценённых сигналов, ничего не блокирует):",
              _line("взял бы", _s(take)), _line("отсеял бы", _s(skip))]
        if len(scored) >= 50:
            better = _s(take)["avg"] > _s(scored)["avg"]
            L.append("➡️ Фильтр в тени " + ("помогает — можно обсуждать подключение к реалу"
                                             if better else "не помогает — в реал не подключаем"))
    if len(trades) < 50:
        L.append(f"\nДо 50 сделок осталось {50 - len(trades)} — до этого выводы предварительные.")
    return "\n".join(L)


def maybe_weekly():
    """По воскресеньям в 10:00 МСК — сводка в Telegram."""
    now = datetime.now(MSK)
    if now.weekday() != 6 or now.hour < 10:
        return
    st = load_state()
    key = now.strftime("%Y-%m-%d")
    if st.get("last_weekly") == key:
        return
    tg(status_text())
    with _lock:
        st = load_state(); st["last_weekly"] = key; _write_json(STATE_F, st)


# ═══════════════ бэктест на тех же монетах (/bt30) ═══════════════

def simulate_portfolio(trades, data):
    """Отбор сделок портфельными лимитами в хронологическом порядке (как живая бумага)."""
    acc, out = [], []
    for t in sorted(trades, key=lambda x: (x["t_open"], x["symbol"])):
        open_acc = [dict(symbol=a["symbol"], d=1 if a["side"] == "Buy" else -1, risk_R=1.0)
                    for a in acc if a["t_close"] > t["t_open"]]
        d = 1 if t["side"] == "Buy" else -1

        def rets_of(sym, t_sig=t["t_open"] - STEP):
            ts, C = data[sym][0], data[sym][4]
            return returns_until(ts, C, t_sig)
        block = portfolio_block(t["symbol"], d, open_acc, rets_of)
        t = dict(t, accepted=block is None, block=block)
        out.append(t)
        if block is None:
            acc.append(t)
    return out


def run(progress=None, loader=None):
    progress = progress or (lambda m: None)
    assert bb.INTERVAL == "240" and bb.DONCH == 30, "параметры должны совпадать с live_trader"
    now = int(time.time() * 1000)
    start_eval = now - BT_DAYS * 86_400_000
    split_ms = start_eval + int(BT_DAYS * 2 / 3) * 86_400_000
    uni = loader("__universe__") if loader else pick_universe()
    data, skipped = {}, []
    for s in uni:
        try:
            if loader:
                data[s] = loader(s)
            else:
                ts, O, H, L, C, V = bb.fetch_klines(s, BT_DAYS)
                if len(C) < bb.WARMUP + 200:
                    skipped.append(f"{short(s)} (мало истории)"); continue
                data[s] = (ts, O, H, L, C, V, bb.fetch_funding(s, ts[0]))
        except Exception as e:  # noqa: BLE001
            skipped.append(f"{short(s)} ({str(e)[:40]})")
    progress(f"📥 История загружена: {len(data)} монет. Считаю...")

    allt = []
    for s, (ts, O, H, L, C, V, fund) in data.items():
        allt += bb.run(s, ts, O, H, L, C, V, fund, start_eval)
    allt = simulate_portfolio(allt, data)
    acc = [t for t in allt if t["accepted"]]
    live = [s for s in live_symbols() if s in data]
    base = [t for t in bb.portfolio_cap([t for t in allt if t["symbol"] in live], bb.MAX_SAME_DIR)]

    coins = []
    for s in data:
        tr = [t for t in allt if t["symbol"] == s]
        a = _s([t for t in tr if t["t_open"] < split_ms]); b = _s([t for t in tr if t["t_open"] >= split_ms])
        ok = (a["n"] >= 15 and a["pf"] >= 1.3 and b["n"] >= 6 and b["pf"] >= 1.1 and b["R"] > 0)
        coins.append(dict(symbol=s, live=s in live, is_n=a["n"], is_pf=a["pf"], is_R=a["R"],
                          oos_n=b["n"], oos_pf=b["pf"], oos_R=b["R"], ok=ok))

    months = max(BT_DAYS / 30.44, 1)

    def summ(tr):
        s = _s(tr)
        by_y = defaultdict(float)
        for t in tr:
            by_y[datetime.fromtimestamp(t["t_close"] / 1000, timezone.utc).year] += t["R"]
        return dict(s, per_month=len(tr) / months, dd05=bb.dd_pct(tr, 0.005) if tr else 0.0,
                    years={str(k): v for k, v in sorted(by_y.items())},
                    is_=_s([t for t in tr if t["t_open"] < split_ms]),
                    oos=_s([t for t in tr if t["t_open"] >= split_ms]))

    sel = [c["symbol"] for c in coins if c["ok"]]
    sel_acc = [t for t in simulate_portfolio([t for t in allt if t["symbol"] in sel], data) if t["accepted"]]
    rep = dict(version=BT_VERSION, at=datetime.now(timezone.utc).isoformat(), days=BT_DAYS,
               split=datetime.fromtimestamp(split_ms / 1000, timezone.utc).strftime("%Y-%m-%d"),
               universe=list(data), skipped=skipped, coins=coins, selected=sel,
               base=summ(base), all_signals=summ(allt), portfolio=summ(acc), selected_portfolio=summ(sel_acc),
               blocked={k: sum(1 for t in allt if (t.get("block") or "").startswith(k))
                        for k in ("уже", "открытый", "коррелирует")})
    _write_json(BT_FILE, rep)
    with open(BT_VER_F, "w") as f:
        f.write(BT_VERSION)
    return rep


def format_report(rep):
    def ln(title, s):
        return (f"<b>{title}</b>\n   {s['n']} сд. (~{s['per_month']:.0f} в мес.) | win {s['win']:.0f}% | "
                f"{s['R']:+.1f}R | ср. {s['avg']:+.2f}R | PF {_pf(s['pf'])} | просадка при 0.5%: {s['dd05']:.0f}%\n"
                f"   обучение {s['is_']['R']:+.1f}R (PF {_pf(s['is_']['pf'])}) · проверка {s['oos']['R']:+.1f}R "
                f"(PF {_pf(s['oos']['pf'])}) · по годам: "
                + " ".join(f"{y}: {r:+.0f}R" for y, r in s["years"].items()))
    L = [f"🧪 <b>Бэктест 4h-пробоя на {len(rep['universe'])} монетах</b> ({rep['days'] // 365} года, "
         f"обучение до {rep['split']}, дальше проверка)\n",
         ln("Сейчас в реале (5 монет, лимит 3)", rep["base"]),
         ln("Все 30, все сигналы, без лимитов", rep["all_signals"]),
         ln(f"Все 30 + лимиты портфеля ({MAX_SAME_DIR} в сторону, {MAX_OPEN_R:g}R, корреляция)", rep["portfolio"])]
    if rep["selected"]:
        L.append(ln(f"Только прошедшие отбор ({len(rep['selected'])}) + лимиты", rep["selected_portfolio"]))
    b = rep["blocked"]
    L.append(f"Лимиты отсеяли: по направлению {b.get('уже', 0)}, по риску {b.get('открытый', 0)}, "
             f"по корреляции {b.get('коррелирует', 0)}")
    L.append("\n<b>Монеты</b> (✅ прошла и обучение, и проверку):")
    for c in sorted(rep["coins"], key=lambda c: (not c["ok"], -(c["is_R"] + c["oos_R"]))):
        L.append(f"{'✅' if c['ok'] else '❌'} {short(c['symbol'])}{' [реал]' if c['live'] else ''}: "
                 f"обуч. {c['is_n']} сд. PF {_pf(c['is_pf'])} {c['is_R']:+.1f}R | "
                 f"пров. {c['oos_n']} сд. PF {_pf(c['oos_pf'])} {c['oos_R']:+.1f}R")
    if rep["skipped"]:
        L.append("Пропущены: " + ", ".join(rep["skipped"]))
    L.append("\n⚠️ Монеты взяты по сегодняшнему обороту — те, что выжили и выросли. Это завышает прошлое. "
             "Поэтому решение о реале — только после бумаги (/paper30), а не по одному бэктесту.")
    return "\n".join(L)


def needs_auto_run():
    try:
        with open(BT_VER_F) as f:
            return f.read().strip() != BT_VERSION
    except FileNotFoundError:
        return True
