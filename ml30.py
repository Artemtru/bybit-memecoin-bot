"""
╔══════════════════════════════════════════════════════════════╗
║  ML30.PY — эксперимент: фильтр качества сигналов 4h-пробоя   ║
║                                                              ║
║  Гипотеза: по обстановке в момент сигнала (сила пробоя,      ║
║  волатильность, тренд BTC, фандинг, «толпа» пробоев…) можно  ║
║  заранее отличить ложные пробои и пропускать их.             ║
║                                                              ║
║  Данные: сделки бэктеста 4h-пробоя за 3 года на тех же       ║
║  монетах, что /bt30 и /paper30. Модель: LightGBM, неглубокая.║
║                                                              ║
║  Проверка только вперёд по времени (walk-forward, 3 окна     ║
║  по полгода) + проверка на чужих монетах. Сравнение с:       ║
║  без фильтра · случайный фильтр того же объёма · лучшее      ║
║  простое правило. Вердикт — по жёстким критериям.            ║
║                                                              ║
║  Если фильтр принят — модель сохраняется в                   ║
║  logs/signal_filter.txt и /paper30 начинает оценивать каждый ║
║  сигнал В ТЕНИ (ничего не блокирует). Реал не трогается.     ║
║                                                              ║
║  Telegram: /ml30. Авто-прогон после деплоя (ML_VERSION).     ║
╚══════════════════════════════════════════════════════════════╝
"""

import bisect
import json
import math
import os
import random
import time
from collections import defaultdict
from datetime import datetime, timezone

os.environ.setdefault("BO_INTERVAL", "240")
os.environ.setdefault("BO_DONCH", "30")
os.environ.setdefault("BO_SLIPPAGE", "0.0002")
import backtest_breakout as bb  # noqa: E402

ML_VERSION  = "2026-12-20.1"
REPORT_F    = "logs/ml30_report.json"
VER_F       = "logs/ml30_version.txt"
MODEL_F     = "logs/signal_filter.txt"
META_F      = "logs/signal_filter.json"
DAYS        = int(os.getenv("ML_DAYS", 1095))
TEST_MONTHS = 6
N_FOLDS     = 3
KEEP_GRID   = (0.6, 0.7, 0.8, 0.9)     # доля сигналов, которую фильтр оставляет
MIN_KEEP    = 0.6
STEP        = bb.STEP_MS
MONTH_MS    = int(30.44 * 86_400_000)
BTC         = "BTCUSDT"
SEED        = 7

FEATURES = [
    "brk_atr",        # насколько закрытие вышло за канал, в ATR
    "vol_ratio",      # объём сигнальной свечи / средний за 20
    "atr_pct",        # ATR в % от цены — волатильность
    "chan_atr",       # ширина канала 30 свечей, в ATR — сжатие перед пробоем
    "ema_gap",        # (EMA50−EMA200)/цена по направлению сделки — сила тренда
    "ema_slope",      # наклон EMA200 за 30 свечей по направлению
    "mom30",          # движение за 30 свечей до сигнала по направлению
    "btc_agree",      # BTC в тренде в ту же сторону (+1) / против (−1)
    "btc_mom30",      # движение BTC за 30 свечей по направлению сделки
    "corr_btc",       # корреляция 4h-доходностей с BTC за 30 дней
    "funding_dir",    # последний фандинг × направление: >0 — мы платим (перегрев в нашу сторону)
    "crowd",          # сколько монет пробилось в ту же сторону на этой же свече
    "coin_recent",    # средний R последних 5 закрытых сделок по монете
    "hour",           # час закрытия сигнальной свечи, UTC
    "side",           # +1 лонг, −1 шорт
]

PLAIN = {
    "brk_atr": "сила выхода за канал", "vol_ratio": "всплеск объёма", "atr_pct": "волатильность",
    "chan_atr": "ширина канала перед пробоем", "ema_gap": "сила тренда (EMA50/200)",
    "ema_slope": "наклон EMA200", "mom30": "движение до сигнала", "btc_agree": "тренд BTC в ту же сторону",
    "btc_mom30": "движение BTC в ту же сторону", "corr_btc": "корреляция с BTC",
    "funding_dir": "фандинг против нас (перегрев)", "crowd": "сколько монет пробились одновременно",
    "coin_recent": "результат последних сделок по монете", "hour": "час сигнала", "side": "лонг/шорт",
}


# ═══════════════ признаки (общие для обучения и теневого режима) ═══════════════

class Series:
    """Свечи одной монеты + индикаторы, посчитанные один раз."""

    def __init__(self, ts, O, H, L, C, V, fund=None):
        self.ts, self.O, self.H, self.L, self.C, self.V = ts, O, H, L, C, V
        self.ef, self.es = bb.ema(C, bb.EMA_FAST), bb.ema(C, bb.EMA_SLOW)
        self.at = bb.atr(H, L, C, bb.ATR_P)
        self.fund = fund or {}
        self.fund_keys = sorted(self.fund)

    def idx(self, t):
        """Индекс бара с отметкой t (или последнего до него)."""
        return bisect.bisect_right(self.ts, t) - 1

    def last_funding(self, t):
        j = bisect.bisect_right(self.fund_keys, t) - 1
        return self.fund[self.fund_keys[j]] if j >= 0 else 0.0


def _corr(a, b):
    n = len(a)
    if n < 20:
        return 0.0
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a); vb = sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return 0.0
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb)


def features_at(s: Series, i: int, d: int, btc: Series | None, crowd: int, coin_recent: float) -> dict | None:
    """Признаки сигнала на закрытии бара i. Только данные ≤ i — без заглядывания вперёд."""
    if i < max(bb.DONCH, 30, 180) or s.at[i] is None or s.es[i] is None or s.es[i - 30] is None:
        return None
    C, at = s.C, s.at[i]
    hi, lo = max(s.H[i - bb.DONCH:i]), min(s.L[i - bb.DONCH:i])
    edge = hi if d == 1 else lo
    f = dict(
        brk_atr=d * (C[i] - edge) / at,
        vol_ratio=s.V[i] / max(sum(s.V[i - 20:i]) / 20, 1e-12),
        atr_pct=at / C[i],
        chan_atr=(hi - lo) / at,
        ema_gap=d * (s.ef[i] - s.es[i]) / C[i],
        ema_slope=d * (s.es[i] / s.es[i - 30] - 1),
        mom30=d * (C[i] / C[i - 30] - 1),
        funding_dir=d * s.last_funding(s.ts[i]),
        crowd=crowd, coin_recent=coin_recent,
        hour=datetime.fromtimestamp((s.ts[i] + STEP) / 1000, timezone.utc).hour,
        side=d, btc_agree=0.0, btc_mom30=0.0, corr_btc=0.0,
    )
    if btc is not None:
        j = btc.idx(s.ts[i])
        if j >= 180 and btc.es[j] is not None and btc.ts[j] == s.ts[i]:
            f["btc_agree"] = d * (1.0 if btc.ef[j] > btc.es[j] else -1.0)
            f["btc_mom30"] = d * (btc.C[j] / btc.C[j - 30] - 1)
            ra = {s.ts[k]: C[k] / C[k - 1] - 1 for k in range(i - 179, i + 1)}
            rb = {btc.ts[k]: btc.C[k] / btc.C[k - 1] - 1 for k in range(j - 179, j + 1)}
            keys = sorted(set(ra) & set(rb))
            f["corr_btc"] = _corr([ra[k] for k in keys], [rb[k] for k in keys])
    return f


def build_dataset(series: dict, trades: list) -> list:
    """Сделки бэктеста → строки (признаки + итог). Сигнальный бар = бар перед входом."""
    sig_count = defaultdict(int)
    for t in trades:
        sig_count[(t["t_open"] - STEP, t["side"])] += 1
    by_coin = defaultdict(list)
    for t in sorted(trades, key=lambda x: x["t_close"]):
        by_coin[t["symbol"]].append(t)
    btc = series.get(BTC)
    rows = []
    for t in trades:
        s = series[t["symbol"]]
        t_sig = t["t_open"] - STEP
        i = s.idx(t_sig)
        if i < 0 or s.ts[i] != t_sig:
            continue
        d = 1 if t["side"] == "Buy" else -1
        hist = [x["R"] for x in by_coin[t["symbol"]] if x["t_close"] <= t_sig + STEP][-5:]
        f = features_at(s, i, d, None if t["symbol"] == BTC else btc,
                        sig_count[(t_sig, t["side"])] - 1, sum(hist) / len(hist) if hist else 0.0)
        if f is None:
            continue
        rows.append(dict(f, symbol=t["symbol"], t_sig=t_sig, t_close=t["t_close"], R=t["R"]))
    rows.sort(key=lambda r: r["t_sig"])
    return rows


# ═══════════════ модель ═══════════════

PARAMS = dict(objective="binary", learning_rate=0.05, num_leaves=7, max_depth=3, min_data_in_leaf=40,
              feature_fraction=0.8, bagging_fraction=0.8, bagging_freq=1, lambda_l2=5.0,
              verbose=-1, seed=SEED, num_threads=2, deterministic=True)
ROUNDS = 200


def _lgb():
    import lightgbm as lgb  # лениво: telegram-бот не должен падать, если пакета ещё нет
    return lgb


def fit(rows):
    lgb = _lgb()
    import numpy as np
    X = np.asarray([[r[k] for k in FEATURES] for r in rows], dtype=float)
    y = np.asarray([1 if r["R"] > 0 else 0 for r in rows], dtype=float)
    return lgb.train(PARAMS, lgb.Dataset(X, y, feature_name=FEATURES), num_boost_round=ROUNDS)


def predict(model, rows):
    import numpy as np
    return list(model.predict(np.asarray([[r[k] for k in FEATURES] for r in rows], dtype=float))) if rows else []


def _quantile(xs, q):
    xs = sorted(xs)
    if not xs:
        return 0.0
    k = min(len(xs) - 1, max(0, int(q * len(xs))))
    return xs[k]


def choose_threshold(train):
    """Порог выбирается ТОЛЬКО на обучающих данных: внутренняя проверка на последних 25%."""
    cut = int(len(train) * 0.75)
    inner_fit, inner_val = train[:cut], [r for r in train[cut:] if r["t_sig"] > max(x["t_close"] for x in train[:cut])] or train[cut:]
    m = fit(inner_fit)
    pv = predict(m, inner_val)
    best_keep, best_avg = 1.0, sum(r["R"] for r in inner_val) / max(len(inner_val), 1)
    for keep in KEEP_GRID:
        thr = _quantile(pv, 1 - keep)
        kept = [r["R"] for r, p in zip(inner_val, pv) if p >= thr]
        if kept and sum(kept) / len(kept) > best_avg:
            best_keep, best_avg = keep, sum(kept) / len(kept)
    final = fit(train)
    return final, _quantile(predict(final, train), 1 - best_keep), best_keep


SIMPLE_RULES = {
    "только по тренду BTC":           lambda r: r["btc_agree"] >= 0,
    "фандинг не против нас":          lambda r: r["funding_dir"] <= 0.0001,
    "объём ≥ 2× среднего":            lambda r: r["vol_ratio"] >= 2.0,
    "пробой не дальше 1 ATR":         lambda r: r["brk_atr"] <= 1.0,
    "не в одиночку (≥1 соседний)":    lambda r: r["crowd"] >= 1,
}


def best_rule(train):
    base = sum(r["R"] for r in train) / len(train)
    best, best_avg = None, base
    for name, rule in SIMPLE_RULES.items():
        kept = [r["R"] for r in train if rule(r)]
        if len(kept) >= MIN_KEEP * len(train) and sum(kept) / len(kept) > best_avg:
            best, best_avg = name, sum(kept) / len(kept)
    return best


# ═══════════════ статистика ═══════════════

def stats(rs, total_n=None, top_ids=None, ids=None):
    if not rs:
        return dict(n=0, keep=0.0, avg=0.0, R=0.0, pf=0.0, top_lost=0)
    w = sum(x for x in rs if x > 0); lo = -sum(x for x in rs if x <= 0)
    out = dict(n=len(rs), keep=len(rs) / (total_n or len(rs)), avg=sum(rs) / len(rs), R=sum(rs),
               pf=(w / lo) if lo else float("inf"))
    if top_ids is not None:
        out["top_lost"] = len(top_ids - set(ids or []))
    return out


def random_baseline(test, keep, n=300):
    rnd = random.Random(SEED)
    k = max(1, round(keep * len(test)))
    avgs = sorted(sum(r["R"] for r in rnd.sample(test, k)) / k for _ in range(n))
    return dict(mean=sum(avgs) / n, p95=avgs[int(0.95 * n) - 1])


def walk_forward(rows, t_end):
    """3 окна проверки по полгода в конце периода; обучение — всё, что раньше (с эмбарго)."""
    folds = []
    for k in range(N_FOLDS, 0, -1):
        t0, t1 = t_end - k * TEST_MONTHS * MONTH_MS, t_end - (k - 1) * TEST_MONTHS * MONTH_MS
        train = [r for r in rows if r["t_close"] < t0]          # эмбарго: сделка закрыта до начала теста
        test = [r for r in rows if t0 <= r["t_sig"] < t1]
        if len(train) < 200 or len(test) < 20:
            continue
        model, thr, keep = choose_threshold(train)
        p = predict(model, test)
        rule = best_rule(train)
        folds.append(dict(t0=t0, t1=t1, n_train=len(train), keep_target=keep, rule=rule,
                          test=test, p=p, thr=thr))
    return folds


def coin_holdout(rows, t_split):
    """Учимся на 2/3 монет в первой части времени, проверяем на остальных монетах во второй."""
    coins = sorted({r["symbol"] for r in rows})
    rnd = random.Random(SEED); rnd.shuffle(coins)
    out = []
    for g in range(3):
        held = set(coins[g::3])
        train = [r for r in rows if r["symbol"] not in held and r["t_close"] < t_split]
        test = [r for r in rows if r["symbol"] in held and r["t_sig"] >= t_split]
        if len(train) < 200 or len(test) < 20:
            continue
        model, thr, _ = choose_threshold(train)
        p = predict(model, test)
        base = sum(r["R"] for r in test) / len(test)
        kept = [r["R"] for r, x in zip(test, p) if x >= thr]
        out.append(dict(n=len(test), base=base, model=sum(kept) / len(kept) if kept else 0.0,
                        keep=len(kept) / len(test)))
    return out


# ═══════════════ главный прогон (/ml30) ═══════════════

def load_data(progress, loader=None):
    import paper30
    uni = loader("__universe__") if loader else paper30.pick_universe()
    if BTC not in uni:
        uni = [BTC] + list(uni)
    series, skipped = {}, []
    for k, s in enumerate(uni, 1):
        try:
            if loader:
                ts, O, H, L, C, V, fund = loader(s)
            else:
                ts, O, H, L, C, V = bb.fetch_klines(s, DAYS)
                if len(C) < bb.WARMUP + 200:
                    skipped.append(s); continue
                fund = bb.fetch_funding(s, ts[0])
            series[s] = Series(ts, O, H, L, C, V, fund)
        except Exception as e:  # noqa: BLE001
            skipped.append(f"{s} ({str(e)[:30]})")
        if k % 10 == 0:
            progress(f"📥 Загружено {k}/{len(uni)} монет...")
    return series, skipped


def run(progress=None, loader=None):
    progress = progress or (lambda m: None)
    assert bb.INTERVAL == "240" and bb.DONCH == 30, "параметры должны совпадать с live_trader"
    _lgb()  # сразу понятная ошибка, если lightgbm не установлен
    now = int(time.time() * 1000)
    start_eval = now - DAYS * 86_400_000
    series, skipped = load_data(progress, loader)
    trades = []
    for sym, s in series.items():
        trades += bb.run(sym, s.ts, s.O, s.H, s.L, s.C, s.V, s.fund, start_eval)
    trades = [t for t in trades if t["t_close"] <= now]
    rows = build_dataset(series, trades)
    progress(f"🧮 Сделок для обучения: {len(rows)}. Обучаю и проверяю...")
    t_end = max(r["t_sig"] for r in rows) + STEP

    folds = walk_forward(rows, t_end)
    if not folds:
        raise RuntimeError(f"мало данных для проверки: {len(rows)} сделок")
    test_all = [r for f in folds for r in f["test"]]
    top_ids = {id(r) for r in sorted(test_all, key=lambda r: -r["R"])[:10]}

    kept_model, kept_rule, per_fold, by_year = [], [], [], defaultdict(lambda: defaultdict(list))
    for f in folds:
        km = [r for r, p in zip(f["test"], f["p"]) if p >= f["thr"]]
        kr = [r for r in f["test"] if f["rule"] is None or SIMPLE_RULES[f["rule"]](r)]
        kept_model += km; kept_rule += kr
        base_avg = sum(r["R"] for r in f["test"]) / len(f["test"])
        m_avg = sum(r["R"] for r in km) / len(km) if km else 0.0
        per_fold.append(dict(start=datetime.fromtimestamp(f["t0"] / 1000, timezone.utc).strftime("%Y-%m"),
                             n=len(f["test"]), base=base_avg, model=m_avg, keep=len(km) / len(f["test"]),
                             rule=f["rule"]))
        for r in f["test"]:
            y = datetime.fromtimestamp(r["t_sig"] / 1000, timezone.utc).year
            by_year[y]["base"].append(r["R"])
        for r in km:
            by_year[datetime.fromtimestamp(r["t_sig"] / 1000, timezone.utc).year]["model"].append(r["R"])

    base = stats([r["R"] for r in test_all], len(test_all))
    model = stats([r["R"] for r in kept_model], len(test_all), top_ids, [id(r) for r in kept_model])
    rule = stats([r["R"] for r in kept_rule], len(test_all), top_ids, [id(r) for r in kept_rule])
    rnd = random_baseline(test_all, model["keep"] or 1.0)
    holdout = coin_holdout(rows, t_end - N_FOLDS * TEST_MONTHS * MONTH_MS)

    # важность признаков и их смысл — на модели, обученной на всех данных
    final = fit(rows)
    gain = dict(zip(FEATURES, final.feature_importance("gain")))
    top_feats = sorted(FEATURES, key=lambda k: -gain[k])[:6]
    explain = []
    for k in top_feats:
        vals = sorted(rows, key=lambda r: r[k])
        third = len(vals) // 3
        lo_avg = sum(r["R"] for r in vals[:third]) / third
        hi_avg = sum(r["R"] for r in vals[-third:]) / third
        explain.append(dict(feature=k, plain=PLAIN[k], low=lo_avg, high=hi_avg, share=gain[k] / max(sum(gain.values()), 1e-9)))

    checks = {
        f"средний R выше, чем без фильтра ({model['avg']:+.2f} против {base['avg']:+.2f})": model["avg"] > base["avg"],
        f"лучше случайного фильтра того же объёма (95-й перцентиль {rnd['p95']:+.2f})": model["avg"] > rnd["p95"],
        f"оставлено ≥{MIN_KEEP:.0%} сигналов ({model['keep']:.0%})": model["keep"] >= MIN_KEEP - 1e-9,
        f"из 10 крупнейших прибыльных отсеяно ≤1 ({model.get('top_lost', 0)})": model.get("top_lost", 0) <= 1,
        "улучшение в каждом окне проверки": all(pf["model"] >= pf["base"] for pf in per_fold),
        "работает на чужих монетах": bool(holdout) and sum(h["model"] - h["base"] for h in holdout) > 0,
        f"не хуже простого правила ({rule['avg']:+.2f})": model["avg"] >= rule["avg"],
    }
    accepted = all(checks.values())

    if accepted:
        final.save_model(MODEL_F)
        thr_all, keep_all = choose_threshold(rows)[1:]
        with open(META_F, "w", encoding="utf-8") as fh:
            json.dump(dict(version=ML_VERSION, features=FEATURES, threshold=thr_all, keep=keep_all,
                           trained=datetime.now(timezone.utc).isoformat(), n=len(rows)), fh, ensure_ascii=False)
    else:
        for p in (MODEL_F, META_F):          # отклонённая модель не должна попасть в тень
            if os.path.exists(p):
                os.remove(p)

    rep = dict(version=ML_VERSION, at=datetime.now(timezone.utc).isoformat(), n_rows=len(rows),
               coins=len(series), skipped=skipped, folds=per_fold, base=base, model=model, rule=rule,
               random=rnd, holdout=holdout, explain=explain, checks=checks, accepted=accepted,
               years={str(y): dict(base=sum(v["base"]) / len(v["base"]) if v["base"] else 0.0,
                                   model=sum(v["model"]) / len(v["model"]) if v["model"] else 0.0)
                      for y, v in sorted(by_year.items())})
    os.makedirs("logs", exist_ok=True)
    with open(REPORT_F, "w", encoding="utf-8") as fh:
        json.dump(rep, fh, ensure_ascii=False, indent=1, default=str)
    with open(VER_F, "w") as fh:
        fh.write(ML_VERSION)
    return rep


def _pf(x):
    return "∞" if x == float("inf") else f"{x:.2f}"


def format_report(rep):
    b, m, r = rep["base"], rep["model"], rep["rule"]
    L = ["🤖 <b>Эксперимент ML-фильтра 4h-пробоя</b>",
         f"{rep['n_rows']} сделок на {rep['coins']} монетах за 3 года. Проверка — только на данных, "
         f"которых модель не видела ({len(rep['folds'])} окна по полгода).", "",
         "<b>Период проверки:</b>",
         f"• Без фильтра: {b['n']} сд. | ср. {b['avg']:+.2f}R | итог {b['R']:+.1f}R | PF {_pf(b['pf'])}",
         f"• ML-фильтр: {m['n']} сд. ({m['keep']:.0%}) | ср. {m['avg']:+.2f}R | итог {m['R']:+.1f}R | PF {_pf(m['pf'])}",
         f"• Случайный фильтр того же объёма: ср. {rep['random']['mean']:+.2f}R (95%: {rep['random']['p95']:+.2f}R)",
         f"• Лучшее простое правило: ср. {r['avg']:+.2f}R, оставлено {r['keep']:.0%}", "",
         "<b>По окнам:</b>"]
    for f in rep["folds"]:
        L.append(f"• с {f['start']}: без фильтра {f['base']:+.2f}R → фильтр {f['model']:+.2f}R "
                 f"(оставлено {f['keep']:.0%}); правило: {f['rule'] or 'нет'}")
    if rep["holdout"]:
        L.append("<b>Чужие монеты:</b> " + " · ".join(f"{h['base']:+.2f}→{h['model']:+.2f}R" for h in rep["holdout"]))
    L += ["", "<b>Что влияет на исход пробоя</b> (средний R: нижняя треть → верхняя треть значений):"]
    for e in rep["explain"]:
        L.append(f"• {e['plain']}: {e['low']:+.2f}R → {e['high']:+.2f}R")
    L += ["", "<b>Критерии:</b>"]
    L += [f"{'✅' if ok else '❌'} {name}" for name, ok in rep["checks"].items()]
    L.append("")
    if rep["accepted"]:
        L.append("✅ <b>ВЕРДИКТ: фильтр принят.</b> Модель сохранена, /paper30 начинает оценивать сигналы "
                 "в теневом режиме (ничего не блокирует). Реал не меняется.")
    else:
        L.append("⛔️ <b>ВЕРДИКТ: фильтр отклонён.</b> Улучшение не подтвердилось на данных, которых модель не видела. "
                 "Бот продолжает торговать без фильтра — это и есть защита от красивой, но бесполезной модели.")
    return "\n".join(L)


def needs_auto_run():
    try:
        with open(VER_F) as fh:
            return fh.read().strip() != ML_VERSION
    except FileNotFoundError:
        return True


# ═══════════════ теневой режим (для paper30) ═══════════════

_shadow = {"mtime": None, "model": None, "meta": None}


def shadow_score(feats: dict) -> float | None:
    """Вероятность успеха сигнала по принятой модели или None, если модели нет."""
    try:
        if not os.path.exists(MODEL_F) or not os.path.exists(META_F):
            return None
        mt = os.path.getmtime(MODEL_F)
        if _shadow["mtime"] != mt:
            lgb = _lgb()
            _shadow.update(mtime=mt, model=lgb.Booster(model_file=MODEL_F),
                           meta=json.load(open(META_F, encoding="utf-8")))
        import numpy as np
        x = np.asarray([[feats[k] for k in _shadow["meta"]["features"]]], dtype=float)
        return float(_shadow["model"].predict(x)[0])
    except Exception:  # noqa: BLE001 — тень никогда не ломает бумагу
        return None


def shadow_threshold() -> float | None:
    return (_shadow["meta"] or {}).get("threshold")
