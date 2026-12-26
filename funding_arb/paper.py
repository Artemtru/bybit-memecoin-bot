"""
Бумажная торговля: виртуально открывает лучшие связки и считает реальный итог —
выплаты фандинга по фактическим ставкам, комиссии, проскальзывание и изменение
цен обеих ног. Ни одного ордера на биржу не отправляется.

Расчёты фандинга на всех шести биржах идут в моменты, кратные интервалу от
00:00 UTC (1ч, 4ч, 8ч…), поэтому начисление считается по этой сетке и по ставке,
увиденной на последнем скане перед расчётом.
"""

from __future__ import annotations

import math

from . import config
from .scanner import DEFAULT_SLIP, HOURS_YEAR, Opp
from .store import Store
from .venues import Quote

LIQ_WARN = 0.8  # доля от 1/плечо: ход цены против ноги, после которого её бы ликвидировало


def settlements_between(t0: int, t1: int, interval_h: float) -> int:
    """Сколько расчётов (кратных interval_h от 00:00 UTC) прошло в (t0, t1]."""
    step = interval_h * 3600
    return max(0, math.floor(t1 / step) - math.floor(t0 / step))


def _taker(v: str) -> float:
    return config.TAKER_FEE.get(v, 0.0006)


class PaperTrader:
    def __init__(self, store: Store):
        self.s = store

    def step(self, now: int, quotes: list[Quote], opps: list[Opp]) -> list[str]:
        """Один шаг после скана. Возвращает список событий для Telegram."""
        events: list[str] = []
        by_sym = {(q.venue, q.symbol): q for q in quotes}

        for p in self.s.open_positions():
            qs, ql = by_sym.get((p["short_venue"], p["short_symbol"])), by_sym.get((p["long_venue"], p["long_symbol"]))
            if not qs or not ql:
                if now - p["last_ts"] > 2 * 3600:   # нога пропала (делистинг/сбой) → закрываем по последним ценам
                    events.append(self._close(p, now, p["last_short_px"], p["last_long_px"], "нога пропала с биржи"))
                continue

            n_s = settlements_between(p["last_ts"], now, p["short_iv"])
            n_l = settlements_between(p["last_ts"], now, p["long_iv"])
            funding = (p["funding"]
                       + n_s * p["last_short_rate"] * p["qty"] * qs.price     # шорт получает при ставке > 0
                       - n_l * p["last_long_rate"] * p["qty"] * ql.price)     # лонг платит при ставке > 0

            move = max((qs.price - p["entry_short"]) / p["entry_short"],
                       (p["entry_long"] - ql.price) / p["entry_long"])
            worst = max(p["worst_leg_move"], move)
            if worst >= LIQ_WARN / config.LEVERAGE > p["worst_leg_move"]:
                events.append(f"⚠️ Бумага {p['asset']}: ход цены {worst:.1%} против ноги — "
                              f"при плече {config.LEVERAGE:g}x её бы ликвидировало без докидывания маржи")

            # аномалии: в реале по таким ценам/выплатам позицию не закрыть — считаем отдельно
            anomaly = p["anomaly"]
            if not anomaly:
                drift = (qs.price / ql.price - 1) - (p["entry_short"] / p["entry_long"] - 1)
                big_rate = max((abs(p["last_short_rate"]) if n_s else 0.0), (abs(p["last_long_rate"]) if n_l else 0.0))
                if abs(drift) > config.ANOMALY_BASIS:
                    anomaly = f"цены ног разошлись на {drift:+.1%}"
                elif big_rate > config.ANOMALY_RATE:
                    anomaly = f"выплата {big_rate:.2%} за один расчёт"
                if anomaly:
                    events.append(f"⚠️ Бумага {p['asset']}: {anomaly} — похоже на сквиз, делистинг или сбой цены. "
                                  "Позиция исключена из основной статистики и вердикта.")
                    self.s.update_position(p["id"], anomaly=anomaly)

            spread_apr = (qs.rate_h - ql.rate_h) * HOURS_YEAR
            # гистерезис по времени, а не по числу сканов: короткий провал спреда — не повод платить
            # 4 комиссии за выход и вход обратно
            below_since = (p["below_since"] or now) if spread_apr < config.EXIT_APR else None
            neg_since = (p["neg_since"] or now) if spread_apr < 0 else None

            self.s.update_position(p["id"], funding=funding, last_short_rate=qs.rate,
                                   last_long_rate=ql.rate, last_ts=now, worst_leg_move=worst,
                                   below_since=below_since, neg_since=neg_since,
                                   last_short_px=qs.price, last_long_px=ql.price)

            held_days = (now - p["entry_ts"]) / 86400
            min_hold_ok = now >= (p["min_hold_until"] or 0)
            if neg_since and now - neg_since >= config.NEG_EXIT_H * 3600:
                reason = f"спред отрицательный ({spread_apr:.0%} годовых) — мы платим"
            elif below_since and now - below_since >= config.EXIT_CONFIRM_H * 3600 and min_hold_ok:
                reason = f"спред {spread_apr:.0%} годовых ниже порога {config.EXIT_CONFIRM_H:g}ч"
            elif held_days >= config.MAX_HOLD_DAYS:
                reason = f"держали {held_days:.0f} дн. (лимит)"
            else:
                continue
            p = self.s.db.execute("SELECT * FROM positions WHERE id=?", (p["id"],)).fetchone()
            events.append(self._close(p, now, qs.price, ql.price, reason))

        open_assets = {p["asset"] for p in self.s.open_positions()}
        slots = config.PAPER_MAX_POS - len(open_assets)
        for o in opps:
            if slots <= 0:
                break
            if o.asset in open_assets or not o.paper_eligible:
                continue
            last = self.s.last_exit(o.asset)
            if last and now - last < config.REENTRY_COOLDOWN_H * 3600:
                continue                              # не крутим одну монету туда-обратно на комиссиях
            events.append(self._open(o, now))
            open_assets.add(o.asset)
            slots -= 1
        return events

    def _open(self, o: Opp, now: int) -> str:
        n = config.PAPER_NOTIONAL
        qty = n / ((o.short.price + o.long.price) / 2)
        entry_s = o.short.price * (1 - o.slip_short)
        entry_l = o.long.price * (1 + o.slip_long)
        fees = _taker(o.short.venue) * qty * entry_s + _taker(o.long.venue) * qty * entry_l
        self.s.insert_position(
            key=o.key, asset=o.asset, short_venue=o.short.venue, long_venue=o.long.venue,
            short_symbol=o.short.symbol, long_symbol=o.long.symbol,
            short_mult=o.short.mult, long_mult=o.long.mult,
            short_iv=o.short.interval_h, long_iv=o.long.interval_h, qty=qty,
            entry_ts=now, entry_short=entry_s, entry_long=entry_l, fees=fees, funding=0.0,
            last_short_rate=o.short.rate, last_long_rate=o.long.rate, last_ts=now,
            last_short_px=o.short.price, last_long_px=o.long.price,
            min_hold_until=now + int(o.breakeven_h * config.MIN_HOLD_FACTOR * 3600))
        return (f"📝 Бумага: открыта <b>{o.asset}</b> — шорт {o.short.venue}, лонг {o.long.venue}, "
                f"{n:.0f}$ на ногу. Ожидание {o.net_apr:.0%} годовых чистыми")

    def _close(self, p, now: int, px_s: float, px_l: float, reason: str) -> str:
        exit_s = px_s * (1 + DEFAULT_SLIP)        # откупаем шорт чуть дороже
        exit_l = px_l * (1 - DEFAULT_SLIP)        # продаём лонг чуть дешевле
        q = p["qty"]
        fees = p["fees"] + _taker(p["short_venue"]) * q * exit_s + _taker(p["long_venue"]) * q * exit_l
        price_pnl = q * (p["entry_short"] - exit_s) + q * (exit_l - p["entry_long"])
        pnl = price_pnl + p["funding"] - fees
        self.s.update_position(p["id"], status="closed", exit_ts=now, exit_short=exit_s,
                               exit_long=exit_l, exit_reason=reason, fees=fees, pnl=pnl)
        days = (now - p["entry_ts"]) / 86400
        return (f"{'✅' if pnl >= 0 else '❌'} Бумага: закрыта <b>{p['asset']}</b> ({reason}). "
                f"Итог {pnl:+.2f}$ за {days:.1f} дн. (фандинг {p['funding']:+.2f}$, "
                f"комиссии −{fees:.2f}$, цены {price_pnl:+.2f}$)")

    # ── статистика и вердикт ──
    def _value(self, p, by_sym) -> float:
        """Итог позиции: закрытой — фактический, открытой — если закрыть сейчас по рынку."""
        if p["status"] == "closed":
            return p["pnl"]
        qs = by_sym.get((p["short_venue"], p["short_symbol"]))
        ql = by_sym.get((p["long_venue"], p["long_symbol"]))
        px_s = qs.price if qs else p["last_short_px"]
        px_l = ql.price if ql else p["last_long_px"]
        q = p["qty"]
        exit_fees = _taker(p["short_venue"]) * q * px_s + _taker(p["long_venue"]) * q * px_l
        return q * (p["entry_short"] - px_s) + q * (px_l - p["entry_long"]) + p["funding"] - p["fees"] - exit_fees

    def stats(self, now: int, quotes: list[Quote] | None = None) -> dict:
        epoch = self.epoch(now)
        by_sym = {(q.venue, q.symbol): q for q in (quotes or [])}
        all_closed = self.s.closed_positions(epoch)
        all_open = [p for p in self.s.open_positions() if p["entry_ts"] >= epoch]
        anomalous = [p for p in list(all_closed) + all_open if p["anomaly"]]
        closed = [p for p in all_closed if not p["anomaly"]]
        open_ = [p for p in all_open if not p["anomaly"]]
        realized = sum(p["pnl"] for p in closed)
        values = [self._value(p, by_sym) for p in closed + open_]
        unreal = sum(self._value(p, by_sym) for p in open_)
        days = max((now - epoch) / 86400, 1e-9)
        capital = config.PAPER_MAX_POS * 2 * config.PAPER_NOTIONAL / config.LEVERAGE
        total = realized + unreal
        best = max(values) if values else 0.0
        ex_best = total - best if len(values) > 1 else total
        return {
            "days": days, "closed": len(closed), "open": len(open_),
            "wins": sum(1 for p in closed if p["pnl"] > 0),
            "realized": realized, "unrealized": unreal, "total": total,
            "funding": sum(p["funding"] for p in closed + open_),
            "capital": capital, "apr_capital": total / capital / days * 365,
            "best": best, "ex_best": ex_best, "apr_ex_best": ex_best / capital / days * 365,
            "fees": sum(p["fees"] for p in closed),
            "price_pnl": sum(p["pnl"] - p["funding"] + p["fees"] for p in closed),
            "avg_hold_h": (sum(p["exit_ts"] - p["entry_ts"] for p in closed) / len(closed) / 3600) if closed else 0.0,
            "liq_risk": sum(1 for p in closed + open_ if p["worst_leg_move"] >= LIQ_WARN / config.LEVERAGE),
            "anomalies": [(p["asset"], p["anomaly"], self._value(p, by_sym)) for p in anomalous],
        }

    def epoch(self, now: int) -> int:
        """Начало оценки текущей версии правил: при смене MODEL_VERSION отсчёт 14 дней заново."""
        key = f"epoch_v{config.MODEL_VERSION}"
        e = self.s.get(key)
        if e is None:
            e = now
            self.s.set(key, e)
        return int(e)

    def verdict(self, st: dict) -> tuple[bool, str]:
        reasons = []
        if st["apr_capital"] < 0.15:
            reasons.append(f"доходность {st['apr_capital']:.0%} годовых на капитал — ниже 15%")
        elif st["apr_ex_best"] < 0.15:
            reasons.append(f"без одной лучшей позиции доходность {st['apr_ex_best']:.0%} — результат держится на одной удаче")
        if st["closed"] + st["open"] < 3:
            reasons.append(f"слишком мало сделок ({st['closed'] + st['open']})")
        if st["liq_risk"] > 0:
            reasons.append(f"{st['liq_risk']} поз. дошли бы до ликвидации при плече {config.LEVERAGE:g}x")
        if st["funding"] <= 0:
            reasons.append("фандинг в сумме не принёс денег")
        return (not reasons, "; ".join(reasons))
