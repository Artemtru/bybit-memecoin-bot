"""Тексты для Telegram (HTML) и JSON-состояние для команд /arb и /arbpaper."""

from __future__ import annotations

import html
import json
import os
from datetime import datetime, timezone, timedelta

from . import config
from .scanner import Opp

MSK = timezone(timedelta(hours=3))


def _pct(x: float | None, nd: int = 0) -> str:
    return "—" if x is None else f"{x:.{nd}%}"


def _iv(q) -> str:
    return f"{q.interval_h:g}ч" + ("" if q.interval_known else "?")


def opp_line(i: int, o: Opp) -> str:
    flag = "🟢" if o.paper_eligible else "⚪️"
    return (f"{flag} {i}. <b>{o.asset}</b>  шорт {o.short.venue} ({o.short.rate:+.3%}/{_iv(o.short)}) · "
            f"лонг {o.long.venue} ({o.long.rate:+.3%}/{_iv(o.long)})\n"
            f"     чистыми {_pct(o.net_apr)} год. · на капитал {_pct(o.roc_apr)} · "
            f"7д {_pct(o.hist_apr)} · устойч. {_pct(o.persist)} · окупаемость {o.breakeven_h:.0f}ч")


def top_text(opps: list[Opp], n: int = 8, title: str = "🔁 Фандинг-арбитраж: лучшие связки") -> str:
    checked = [o for o in opps if o.slip_short is not None]
    if not checked:
        return f"{title}\n\nСейчас нет связок выше порога {config.MIN_GROSS_APR:.0%} годовых."
    lines = [f"<b>{title}</b>",
             f"<i>горизонт {config.HOLD_HOURS:g}ч, ноги по {config.TEST_NOTIONAL:.0f}$, плечо {config.LEVERAGE:g}x; "
             f"🟢 = проходит все фильтры входа</i>", ""]
    lines += [opp_line(i, o) for i, o in enumerate(checked[:n], 1)]
    return "\n".join(lines)


def paper_text(st: dict, open_rows, verdict: tuple[bool, str] | None = None) -> str:
    lines = [f"<b>📝 Бумажная торговля фандинг-арбитража</b> (правила v{config.MODEL_VERSION})",
             f"Идёт {st['days']:.1f} дн. из {config.EVAL_DAYS:g}. Капитал в модели {st['capital']:.0f}$ "
             f"({config.PAPER_MAX_POS}×2 ноги по {config.PAPER_NOTIONAL:.0f}$, плечо {config.LEVERAGE:g}x)",
             f"Итог: <b>{st['total']:+.2f}$</b> (закрыто {st['realized']:+.2f}$, открыто {st['unrealized']:+.2f}$)",
             f"Годовых на капитал: <b>{st['apr_capital']:.0%}</b> · фандинг {st['funding']:+.2f}$",
             (f"Без лучшей позиции ({st['best']:+.2f}$): {st['ex_best']:+.2f}$, {st['apr_ex_best']:.0%} годовых"
              if st['closed'] + st['open'] > 1 else ""),
             f"Сделок закрыто {st['closed']} (в плюсе {st['wins']}), открыто {st['open']}"
             + (f" · ср. удержание {st['avg_hold_h']:.0f}ч" if st['closed'] else ""),
             (f"Закрытые: фандинг − комиссии {st['fees']:.2f}$ ± цены {st['price_pnl']:+.2f}$" if st['closed'] else "")]
    lines = [x for x in lines if x]
    if st["liq_risk"]:
        lines.append(f"⚠️ Риск ликвидации был у {st['liq_risk']} поз.")
    if st.get("anomalies"):
        lines.append("🚫 Исключены как аномальные (в реале так не закрыть): " + "; ".join(
            f"{a} — {why}, {v:+.2f}$" for a, why, v in st["anomalies"]))
    for p in open_rows:
        days = (datetime.now(timezone.utc).timestamp() - p["entry_ts"]) / 86400
        lines.append(f"• {p['asset']}{' 🚫' if p['anomaly'] else ''}: шорт {p['short_venue']} / лонг {p['long_venue']}, "
                     f"{days:.1f} дн., фандинг {p['funding']:+.2f}$")
    if verdict:
        ok, why = verdict
        lines += ["", "✅ <b>ВЕРДИКТ: стратегия работает — можно готовить фазу 2 (реальные деньги, малый объём)</b>"
                  if ok else f"⛔️ <b>ВЕРДИКТ: не переходим к реальным деньгам</b>\nПричины: {why}"]
    return "\n".join(lines)


def venues_text(venue_stats: dict) -> str:
    parts = []
    for v, s in venue_stats.items():
        parts.append(f"{v}: {s['n']}" if s.get("ok") else f"{v}: ❌ {html.escape((s.get('err') or '')[:60])}")
    return "Биржи: " + " · ".join(parts)


def write_state(opps: list[Opp], venue_stats: dict, paper: str | None) -> None:
    os.makedirs(os.path.dirname(config.STATE_FILE) or ".", exist_ok=True)
    state = {
        "updated": datetime.now(MSK).strftime("%d.%m %H:%M МСК"),
        "top_text": top_text(opps),
        "venues_text": venues_text(venue_stats),
        "paper_text": paper,
    }
    tmp = config.STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, config.STATE_FILE)


def read_state() -> dict | None:
    try:
        with open(config.STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
