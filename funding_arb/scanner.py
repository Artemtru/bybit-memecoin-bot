"""
Поиск связок: шорт перпетуала там, где фандинг выше, лонг там, где ниже.
Чистые функции над списком Quote — легко тестировать без сети.

Экономика связки на ноге 1$:
  доход в час   = ставка_шорта/интервал_шорта − ставка_лонга/интервал_лонга
  расходы       = 2×(taker_шорт + taker_лонг)       — вход и выход по рынку
                + 2×(проскальзывание обеих ног)
                + max(0, −базис)                     — если шорт открыт по цене НИЖЕ лонга
  чистая доходность на горизонте H часов = доход_в_час × H − расходы
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from . import config
from .venues import Quote

HOURS_YEAR = 24 * 365
DEFAULT_SLIP = 0.0003      # оценка проскальзывания на ногу до проверки стакана


@dataclass
class Opp:
    asset: str
    short: Quote
    long: Quote
    slip_short: float | None = None
    slip_long: float | None = None
    hist_apr: float | None = None
    persist: float | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.asset}|{self.short.venue}|{self.long.venue}"

    @property
    def spread_h(self) -> float:
        return self.short.rate_h - self.long.rate_h

    @property
    def gross_apr(self) -> float:
        return self.spread_h * HOURS_YEAR

    @property
    def basis(self) -> float:
        """(цена шорта − цена лонга)/цена лонга. Плюс — выгодно: продаём дороже."""
        return (self.short.price - self.long.price) / self.long.price

    @property
    def fees_rt(self) -> float:
        return 2 * (config.TAKER_FEE.get(self.short.venue, 0.0006)
                    + config.TAKER_FEE.get(self.long.venue, 0.0006))

    @property
    def slip_rt(self) -> float:
        s = DEFAULT_SLIP if self.slip_short is None else self.slip_short
        l = DEFAULT_SLIP if self.slip_long is None else self.slip_long
        return 2 * (s + l)

    @property
    def costs(self) -> float:
        return self.fees_rt + self.slip_rt + max(0.0, -self.basis)

    @property
    def breakeven_h(self) -> float:
        return self.costs / self.spread_h if self.spread_h > 0 else float("inf")

    @property
    def net_apr(self) -> float:
        """Чистая годовая на объём одной ноги при удержании HOLD_HOURS."""
        h = config.HOLD_HOURS
        return (self.spread_h * h - self.costs) / h * HOURS_YEAR

    @property
    def roc_apr(self) -> float:
        """Годовая на вложенный капитал: на 1$ ноги нужно 2/LEVERAGE $ маржи (две ноги)."""
        return self.net_apr * config.LEVERAGE / 2

    @property
    def paper_eligible(self) -> bool:
        return (self.short.interval_known and self.long.interval_known
                and self.slip_short is not None and self.slip_long is not None
                and self.net_apr >= config.ENTER_NET_APR
                and self.breakeven_h <= config.ENTER_MAX_BE_H
                and max(abs(self.short.rate), abs(self.long.rate)) < config.ENTER_MAX_RATE
                and max(abs(self.short.change_24h or 0), abs(self.long.change_24h or 0)) <= config.ENTER_MAX_MOVE_24H
                and (self.hist_apr or 0) >= config.ENTER_HIST_APR
                and (self.persist or 0) >= config.ENTER_PERSIST)


def group_assets(quotes: list[Quote]) -> dict[str, list[Quote]]:
    """Группировка по активу + фильтры ликвидности и «тот же ли это токен»."""
    by_asset: dict[str, dict[str, Quote]] = {}
    for q in quotes:
        if q.volume_usd < config.MIN_VOLUME_USD or q.price <= 0:
            continue
        per_venue = by_asset.setdefault(q.asset, {})
        prev = per_venue.get(q.venue)
        if prev is None or q.volume_usd > prev.volume_usd:   # PEPE и 1000PEPE на одной бирже
            per_venue[q.venue] = q

    out = {}
    for asset, per_venue in by_asset.items():
        qs = list(per_venue.values())
        if len(qs) < 2:
            continue
        med = statistics.median(q.price for q in qs)
        qs = [q for q in qs if abs(q.price / med - 1) <= config.PRICE_SANITY]
        if len(qs) >= 2:
            out[asset] = qs
    return out


def find_opportunities(quotes: list[Quote]) -> list[Opp]:
    opps = []
    for asset, qs in group_assets(quotes).items():
        short = max(qs, key=lambda q: q.rate_h)
        long = min(qs, key=lambda q: q.rate_h)
        if short.venue == long.venue:
            continue
        o = Opp(asset, short, long)
        if o.gross_apr >= config.MIN_GROSS_APR:
            opps.append(o)
    opps.sort(key=lambda o: o.net_apr, reverse=True)
    return opps


# ── проверка стакана ───────────────────────────────────────────────────

def slippage(book: dict, side: str, notional: float, contract_size: float) -> float | None:
    """
    Проскальзывание от середины спреда при рыночной сделке на notional $.
    side='sell' ест биды (шорт), 'buy' — аски (лонг). Объёмы в стакане ccxt для
    деривативов — в контрактах, поэтому умножаем на contract_size.
    None — стакан пустой; 1.0 — глубины не хватает (связка отбрасывается).
    """
    bids, asks = book.get("bids") or [], book.get("asks") or []
    if not bids or not asks:
        return None
    mid = (bids[0][0] + asks[0][0]) / 2
    levels = bids if side == "sell" else asks
    left, cost, qty = notional, 0.0, 0.0
    for price, amount, *_ in levels:
        lvl_notional = price * amount * contract_size
        take = min(left, lvl_notional)
        cost += take
        qty += take / price
        left -= take
        if left <= 1e-9:
            break
    if left > 1e-9:
        return 1.0
    vwap = cost / qty
    return abs(vwap - mid) / mid


def hist_apr(short_hist: list[dict], long_hist: list[dict],
             short_iv: float, long_iv: float) -> float | None:
    """Средний спред фандинга за период истории, в годовых."""
    s = [h["fundingRate"] for h in short_hist if h.get("fundingRate") is not None]
    l = [h["fundingRate"] for h in long_hist if h.get("fundingRate") is not None]
    if len(s) < 3 or len(l) < 3:
        return None
    return (statistics.fmean(s) / short_iv - statistics.fmean(l) / long_iv) * HOURS_YEAR
