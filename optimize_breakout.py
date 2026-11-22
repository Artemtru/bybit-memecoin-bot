"""
optimize_breakout.py — поиск улучшений для реальной стратегии «4h пробой».

Проверяет на истории Bybit (4 года, 4h-свечи) три вещи:
  1. Новые монеты: какие ещё монеты дают прибыль по ТЕМ ЖЕ правилам, что BTC/ETH.
  2. Фильтр тренда: текущий EMA50>EMA200 против более быстрого «цена выше/ниже EMA200»
     (лонг/шорт открывается раньше после разворота) и против «без фильтра».
  3. Лимит позиций в одну сторону: 3 против 4 при расширенном списке монет.

Защита от подгонки (walk-forward):
  * отбор делается ТОЛЬКО по первым 2/3 истории (обучение);
  * последние 1/3 (проверка) в отборе не участвуют, по ним только подтверждаем;
  * вариант принимается, только если он лучше текущего И на обучении, И на проверке.

Ордеров нет, ключи не нужны. Результат — отчёт в Telegram, настройки НЕ меняет.
"""
import os
import json
import time
from datetime import datetime, timezone

os.environ.setdefault("BO_INTERVAL", "240")
os.environ.setdefault("BO_DONCH", "30")
os.environ.setdefault("BO_SLIPPAGE", "0.0002")
import backtest_breakout as bb

OPT_VERSION  = "2026-11-22.1"          # смена версии → авто-прогон после деплоя
VERSION_FILE = "logs/optimize_version.txt"
REPORT_FILE  = "logs/optimize_report.json"
DAYS         = 1460
IS_FRAC      = 2 / 3

CURRENT = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "LINKUSDT"]
# Кандидаты — крупные ликвидные монеты, список задан ЗАРАНЕЕ (не по недавнему росту)
CANDIDATES = ["XRPUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LTCUSDT", "DOTUSDT",
              "TRXUSDT", "BCHUSDT", "NEARUSDT", "ATOMUSDT", "UNIUSDT", "AAVEUSDT",
              "ETCUSDT", "SUIUSDT", "TONUSDT", "HBARUSDT", "XLMUSDT", "FILUSDT"]

TREND_MODES = {
    "ema":   "EMA50 выше/ниже EMA200 (сейчас)",
    "price": "цена выше/ниже EMA200 (быстрее)",
    "none":  "без фильтра тренда",
}

# Пороги заданы до получения результатов
COIN_MIN_IS_TRADES  = 15
COIN_MIN_IS_PF      = 1.3
COIN_MIN_OOS_TRADES = 6
COIN_MIN_OOS_PF     = 1.1


def simulate(symbol, ts, O, H, L, C, V, funding, start_eval, mode):
    """Копия bb.run с переключаемым фильтром тренда (правила входа/выхода те же)."""
    n = len(C)
    ef, es, at = bb.ema(C, bb.EMA_FAST), bb.ema(C, bb.EMA_SLOW), bb.atr(H, L, C, bb.ATR_P)
    trades, pos = [], None

    def close(i, px, reason):
        d = pos["d"]
        exit_px = px * (1 - d * bb.SLIP)
        gross = d * (exit_px - pos["entry"]) * pos["qty"]
        fees = (pos["entry"] + exit_px) * pos["qty"] * bb.TAKER
        net = gross - fees + pos["funding"]
        trades.append(dict(symbol=symbol, side="Buy" if d == 1 else "Sell", reason=reason,
                           entry=pos["entry"], exit=exit_px, t_open=ts[pos["i"]], t_close=ts[i],
                           hours=(ts[i] - ts[pos["i"]]) / 3_600_000, fees=fees, funding=pos["funding"],
                           R=net / bb.RISK_USDT, R_gross=gross / bb.RISK_USDT))

    for i in range(bb.WARMUP, n):
        if pos and i >= pos["i"]:
            d = pos["d"]
            if i > pos["i"] and ts[i] in funding:
                pos["funding"] -= d * funding[ts[i]] * pos["qty"] * O[i]
            exited = False
            if i > pos["i"] and (O[i] - pos["stop"]) * d <= 0:
                close(i, O[i], "gap"); exited = True
            elif (L[i] if d == 1 else H[i]) * d <= pos["stop"] * d:
                close(i, pos["stop"], "trail" if pos["trailed"] else "stop"); exited = True
            if exited:
                pos = None
            else:
                pos["ext"] = max(pos["ext"], H[i]) if d == 1 else min(pos["ext"], L[i])
                trail = pos["ext"] - d * bb.TRAIL_ATR * at[i]
                if (trail - pos["stop"]) * d > 0:
                    pos["stop"], pos["trailed"] = trail, True

        if pos or i + 1 >= n or ts[i + 1] < start_eval or at[i] is None or es[i] is None:
            continue
        hi = max(H[i - bb.DONCH:i]); lo = min(L[i - bb.DONCH:i])
        vol_ok = V[i] > bb.VOL_MULT * (sum(V[i - 20:i]) / 20)
        if mode == "ema":
            up, dn = ef[i] > es[i], ef[i] < es[i]
        elif mode == "price":
            up, dn = C[i] > es[i], C[i] < es[i]
        else:
            up = dn = True
        d = 1 if (C[i] > hi and up and vol_ok) else (-1 if (C[i] < lo and dn and vol_ok) else 0)
        if not d:
            continue
        entry = O[i + 1] * (1 + d * bb.SLIP)
        stop = entry - d * bb.STOP_ATR * at[i]
        dist = abs(entry - stop)
        if dist <= 0:
            continue
        pos = dict(d=d, i=i + 1, entry=entry, stop=stop, qty=bb.RISK_USDT / dist,
                   ext=entry, trailed=False, funding=0.0)
    return trades


def _st(tr):
    s = bb.stats(tr)
    return s or dict(n=0, win=0, R=0.0, avg=0.0, pf=0.0, dd=0.0)


def _split(tr, split_ms):
    return [t for t in tr if t["t_open"] < split_ms], [t for t in tr if t["t_open"] >= split_ms]


def _pf(x):
    return "∞" if x == float("inf") else f"{x:.2f}"


def run(progress=None, loader=None):
    progress = progress or (lambda m: None)
    assert bb.INTERVAL == "240" and bb.DONCH == 30, "параметры должны совпадать с live_trader"
    now = int(time.time() * 1000)
    start_eval = now - DAYS * 86_400_000
    split_ms = start_eval + int(DAYS * IS_FRAC) * 86_400_000

    data, skipped = {}, []
    for s in CURRENT + CANDIDATES:
        try:
            if loader:
                data[s] = loader(s)
            else:
                ts, O, H, L, C, V = bb.fetch_klines(s, DAYS)
                if len(C) < bb.WARMUP + 200:
                    skipped.append(f"{s} (мало истории)"); continue
                data[s] = (ts, O, H, L, C, V, bb.fetch_funding(s, ts[0]))
        except Exception as e:
            skipped.append(f"{s} ({str(e)[:40]})")
    progress(f"📥 История загружена: {len(data)} монет. Считаю варианты...")

    # сделки по каждой монете и каждому фильтру
    trades = {m: {s: simulate(s, *data[s][:6], data[s][6], start_eval, m) for s in data}
              for m in TREND_MODES}

    # 1) отбор монет по ТЕКУЩИМ правилам, только по обучающей части
    coins = []
    for s in data:
        is_t, oos_t = _split(trades["ema"][s], split_ms)
        a, b = _st(is_t), _st(oos_t)
        passed_is = a["n"] >= COIN_MIN_IS_TRADES and a["pf"] >= COIN_MIN_IS_PF
        passed_oos = b["n"] >= COIN_MIN_OOS_TRADES and b["pf"] >= COIN_MIN_OOS_PF and b["R"] > 0
        coins.append(dict(symbol=s, current=s in CURRENT, is_n=a["n"], is_pf=a["pf"], is_R=a["R"],
                          oos_n=b["n"], oos_pf=b["pf"], oos_R=b["R"],
                          ok=passed_is and passed_oos, ok_is=passed_is))
    selected = [c["symbol"] for c in coins if c["ok"]]
    new_coins = [s for s in selected if s not in CURRENT]
    weak_current = [c["symbol"] for c in coins if c["current"] and not c["ok"]]

    # 2) портфели: текущий набор / текущий + новые; разные фильтры и лимиты
    def portfolio(syms, mode, cap):
        allt = [t for s in syms for t in trades[mode][s]]
        allt = bb.portfolio_cap(allt, cap) if cap else allt
        is_t, oos_t = _split(allt, split_ms)
        return dict(syms=len(syms), mode=mode, cap=cap, is_=_st(is_t), oos=_st(oos_t),
                    dd1=bb.dd_pct(allt, 0.01))

    cur_syms = [s for s in CURRENT if s in data]
    ext_syms = cur_syms + new_coins
    variants = []
    sets = [(cur_syms, "текущие 5")]
    if new_coins:
        sets.append((ext_syms, f"текущие + {len(new_coins)} новых"))
    for syms, label in sets:
        for mode in TREND_MODES:
            for cap in (3, 4):
                v = portfolio(syms, mode, cap); v["label"] = label
                variants.append(v)
    base = next(v for v in variants if v["label"] == "текущие 5" and v["mode"] == "ema" and v["cap"] == 3)

    def better(v):
        return (v["is_"]["R"] > base["is_"]["R"] and v["oos"]["R"] > base["oos"]["R"]
                and v["is_"]["pf"] >= base["is_"]["pf"] * 0.9 and v["oos"]["pf"] >= base["oos"]["pf"] * 0.9
                and v["dd1"] >= -20)
    winners = [v for v in variants if v is not base and better(v)]
    best = max(winners, key=lambda v: v["oos"]["R"] + v["is_"]["R"]) if winners else None

    rep = dict(version=OPT_VERSION, at=datetime.now(timezone.utc).isoformat(), days=DAYS,
               split=datetime.fromtimestamp(split_ms / 1000, timezone.utc).strftime("%Y-%m-%d"),
               skipped=skipped, coins=coins, selected=selected, new_coins=new_coins,
               weak_current=weak_current, base=base, best=best,
               variants=[{k: v[k] for k in ("label", "mode", "cap", "syms", "is_", "oos", "dd1")} for v in variants])
    os.makedirs("logs", exist_ok=True)
    with open(REPORT_FILE, "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1, default=str)
    with open(VERSION_FILE, "w") as f:
        f.write(OPT_VERSION)
    return rep


def _vline(v):
    a, b = v["is_"], v["oos"]
    return (f"{v['label']}, {TREND_MODES[v['mode']].split(' (')[0]}, лимит {v['cap']}\n"
            f"   обучение: {a['n']} сд., {a['R']:+.1f}R, PF {_pf(a['pf'])} | "
            f"проверка: {b['n']} сд., {b['R']:+.1f}R, PF {_pf(b['pf'])} | просадка при 1%: {v['dd1']:.0f}%")


def format_report(rep):
    L = [f"🔬 <b>Поиск улучшений 4h-пробоя</b> (история {rep['days'] // 365} года, "
         f"обучение до {rep['split']}, дальше проверка)\n",
         "<b>Монеты по текущим правилам</b> (✅ прошла обучение и проверку):"]
    for c in sorted(rep["coins"], key=lambda c: (not c["ok"], -(c["is_R"] + c["oos_R"]))):
        mark = "✅" if c["ok"] else ("🟡" if c["ok_is"] else "❌")
        cur = " [в реале]" if c["current"] else ""
        L.append(f"{mark} {c['symbol'].replace('USDT', '')}{cur}: обуч. {c['is_n']} сд. PF {_pf(c['is_pf'])} "
                 f"{c['is_R']:+.1f}R | пров. {c['oos_n']} сд. PF {_pf(c['oos_pf'])} {c['oos_R']:+.1f}R")
    if rep["skipped"]:
        L.append("Пропущены: " + ", ".join(rep["skipped"]))
    L.append("\n<b>Сейчас в реале:</b>\n" + _vline(rep["base"]))
    if rep["best"]:
        L.append("\n<b>Лучший вариант (лучше и на обучении, и на проверке):</b>\n" + _vline(rep["best"]))
        b = rep["best"]
        changes = []
        if "новых" in b["label"] and rep["new_coins"]:
            changes.append("добавить " + ", ".join(s.replace("USDT", "") for s in rep["new_coins"]))
        if b["mode"] != "ema":
            changes.append("фильтр тренда: " + TREND_MODES[b["mode"]])
        if b["cap"] != 3:
            changes.append(f"лимит позиций в одну сторону: {b['cap']}")
        L.append("➡️ Изменения: " + ("; ".join(changes) or "—"))
    else:
        L.append("\n➡️ Ни один вариант не лучше текущего на обоих отрезках — текущие настройки оптимальны.")
    if rep["weak_current"]:
        L.append("⚠️ Не прошли проверку из реала: " + ", ".join(s.replace("USDT", "") for s in rep["weak_current"]))
    L.append("\nНастройки бота этот отчёт не меняет.")
    return "\n".join(L)


def needs_auto_run() -> bool:
    try:
        with open(VERSION_FILE) as f:
            return f.read().strip() != OPT_VERSION
    except FileNotFoundError:
        return True


if __name__ == "__main__":
    print(format_report(run(progress=print)))
