"""
Сбор данных с бирж через ccxt: ставки фандинга, интервалы, цены, обороты.
Только публичные эндпоинты — API-ключи не нужны.

Каждая биржа возвращает список Quote — котировку одного USDT-перпетуала,
приведённую к общему виду (актив без множителя, ставка за час, цена за 1 монету).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

import ccxt


log = logging.getLogger("funding_arb")

# ccxt-классы и опции. binanceusdm = фьючерсы USDT-M, kucoinfutures = фьючерсы KuCoin.
_FACTORY = {
    "bybit":   (ccxt.bybit,         {"defaultType": "swap"}),
    "binance": (ccxt.binanceusdm,   {}),
    "okx":     (ccxt.okx,           {"defaultType": "swap"}),
    "kucoin":  (ccxt.kucoinfutures, {}),
    "gate":    (ccxt.gate,          {"defaultType": "swap"}),
    "htx":     (ccxt.htx,           {"defaultType": "swap", "defaultSubType": "linear"}),
}

MARKETS_TTL_SEC = 6 * 3600


@dataclass
class Quote:
    venue: str
    symbol: str          # унифицированный символ ccxt, напр. "1000PEPE/USDT:USDT"
    asset: str           # актив без множителя: "PEPE"
    mult: float          # 1000 для 1000PEPE: в одном «юните» контракта 1000 монет
    rate: float          # ставка за ближайший расчёт (доля, 0.0001 = 0.01%)
    interval_h: float    # период расчёта, часы
    interval_known: bool # False → интервал угадан (8ч), в бумажную торговлю не берём
    next_ts: int | None  # время ближайшего расчёта, мс
    price: float         # цена за 1 монету актива (уже делённая на mult)
    volume_usd: float    # оборот 24ч, $
    change_24h: float | None = None  # изменение цены за 24ч, доля

    @property
    def rate_h(self) -> float:
        return self.rate / self.interval_h


_MULT_RE = re.compile(r"^(10|100|1000|10000|100000|1000000|10000000|1M)([A-Z][A-Z0-9]*)$")


def split_multiplier(base: str) -> tuple[str, float]:
    """1000PEPE → (PEPE, 1000); 1MBABYDOGE → (BABYDOGE, 1e6); 1INCH → (1INCH, 1)."""
    m = _MULT_RE.match(base.upper())
    if not m:
        return base.upper(), 1.0
    prefix, asset = m.groups()
    mult = 1_000_000.0 if prefix == "1M" else float(prefix)
    return asset, mult


def _parse_interval(s) -> float | None:
    if s is None:
        return None
    s = str(s).strip().lower()
    try:
        if s.endswith("h"):
            v = float(s[:-1])
        elif s.endswith("m"):
            v = float(s[:-1]) / 60
        else:
            v = float(s)
    except ValueError:
        return None
    return v if 0 < v <= 24 else None


class Venue:
    def __init__(self, vid: str):
        cls, opts = _FACTORY[vid]
        self.id = vid
        self.ex: ccxt.Exchange = cls({"enableRateLimit": True, "timeout": 20000, "options": opts})
        self._markets_at = 0.0
        self.symbols: list[str] = []
        self.intervals: dict[str, float] = {}   # переопределения интервала (Binance fundingInfo)

    # ── рынки ──
    def ensure_markets(self):
        if time.time() - self._markets_at < MARKETS_TTL_SEC and self.symbols:
            return
        self.ex.load_markets(reload=True)
        self.symbols = [
            s for s, m in self.ex.markets.items()
            if m.get("swap") and m.get("linear") and m.get("quote") == "USDT"
            and m.get("settle") == "USDT" and m.get("active") is not False
        ]
        if self.id == "binance":
            # fundingInfo отдаёт только символы с нестандартным интервалом, остальные — 8ч
            try:
                for sym, fr in self.ex.fetch_funding_intervals().items():
                    iv = _parse_interval(fr.get("interval"))
                    if iv:
                        self.intervals[sym] = iv
            except Exception as e:  # noqa: BLE001
                log.warning("binance fundingInfo: %s", e)
        self._markets_at = time.time()

    # ── фандинг ──
    def _funding(self) -> dict[str, dict]:
        if self.id == "htx":
            return self._htx_linear_funding()
        return self.ex.fetch_funding_rates()

    def _htx_linear_funding(self) -> dict[str, dict]:
        """ccxt не умеет пакетный фандинг для USDT-перпетуалов HTX — зовём эндпоинт сами."""
        resp = self.ex.request("linear-swap-api/v1/swap_batch_funding_rate",
                               ["contract", "public"], "GET", {})
        out = {}
        for row in resp.get("data", []) or []:
            code = row.get("contract_code")  # "BTC-USDT"
            m = self.ex.markets_by_id.get(code)
            if not m:
                continue
            sym = m[0]["symbol"] if isinstance(m, list) else m["symbol"]
            ft = _to_int(row.get("funding_time"))
            nft = _to_int(row.get("next_funding_time"))
            iv = f"{(nft - ft) / 3_600_000:g}h" if ft and nft and nft > ft else None
            out[sym] = {"fundingRate": _to_float(row.get("funding_rate")),
                        "fundingTimestamp": ft, "interval": iv}
        return out

    # ── снимок ──
    def snapshot(self) -> list[Quote]:
        self.ensure_markets()
        funding = self._funding()
        tickers = self.ex.fetch_tickers()          # все свопы разом, фильтруем ниже
        now = time.time() * 1000
        out: list[Quote] = []
        for sym in self.symbols:
            fr, tk = funding.get(sym), tickers.get(sym)
            if not fr or not tk or fr.get("fundingRate") is None:
                continue
            m = self.ex.markets[sym]
            asset, mult = split_multiplier(m["base"])

            iv = self.intervals.get(sym) or _parse_interval(fr.get("interval"))
            known = iv is not None
            if self.id == "binance" and not iv:
                iv, known = 8.0, True                      # дефолт Binance, задокументирован
            if not iv:
                iv = 8.0

            unit_price = fr.get("markPrice") or tk.get("last") or tk.get("close")
            if not unit_price:
                continue
            vol = tk.get("quoteVolume")
            if not vol:
                info = tk.get("info") or {}
                if info.get("volCcy24h"):                  # OKX: объём свопа в монетах
                    vol = float(info["volCcy24h"]) * unit_price
                elif tk.get("baseVolume"):                 # иначе считаем, что объём в контрактах
                    vol = tk["baseVolume"] * float(m.get("contractSize") or 1) * unit_price
            nts = fr.get("fundingTimestamp")
            if nts and nts < now - 60_000:                 # некоторые биржи отдают прошлый расчёт
                nts = None
            out.append(Quote(
                venue=self.id, symbol=sym, asset=asset, mult=mult,
                rate=float(fr["fundingRate"]), interval_h=iv, interval_known=known,
                next_ts=nts, price=float(unit_price) / mult, volume_usd=float(vol or 0),
                change_24h=(tk["percentage"] / 100) if tk.get("percentage") is not None else None,
            ))
        return out

    # ── стакан и история (только для финалистов) ──
    def order_book(self, symbol: str, limit: int = 50) -> dict:
        return self.ex.fetch_order_book(symbol, limit)

    def contract_size(self, symbol: str) -> float:
        return float(self.ex.markets[symbol].get("contractSize") or 1)

    def funding_history(self, symbol: str, days: int) -> list[dict]:
        since = int((time.time() - days * 86400) * 1000)
        return self.ex.fetch_funding_rate_history(symbol, since=since, limit=200)


def _to_int(v):
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
