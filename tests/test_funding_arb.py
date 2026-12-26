"""Офлайн-тесты фандинг-арбитража: математика, фильтры, полный цикл с бумажной торговлей.
Запуск: python -m pytest tests/test_funding_arb.py -q   (сеть не нужна)"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("TELEGRAM_TOKEN", "")

import pytest

from funding_arb import config, run
from funding_arb.paper import PaperTrader, settlements_between
from funding_arb.scanner import Opp, find_opportunities, group_assets, hist_apr, slippage
from funding_arb.store import Store
from funding_arb.venues import Quote, split_multiplier


def q(venue, asset, rate, iv=8.0, price=1.0, vol=1e8, mult=1.0, known=True, sym=None):
    return Quote(venue=venue, symbol=sym or f"{asset}/USDT:USDT", asset=asset, mult=mult,
                 rate=rate, interval_h=iv, interval_known=known, next_ts=None,
                 price=price, volume_usd=vol)


def test_split_multiplier():
    assert split_multiplier("1000PEPE") == ("PEPE", 1000.0)
    assert split_multiplier("1000000MOG") == ("MOG", 1e6)
    assert split_multiplier("1MBABYDOGE") == ("BABYDOGE", 1e6)
    assert split_multiplier("1INCH") == ("1INCH", 1.0)
    assert split_multiplier("BTC") == ("BTC", 1.0)


def test_interval_normalization_matters():
    # 0.01% каждый час выгоднее, чем 0.05% раз в 8 часов: 0.0001 > 0.0000625 в час
    o = find_opportunities([q("bybit", "X", 0.0001, iv=1), q("gate", "X", 0.0005, iv=8),
                            q("okx", "X", -0.0002, iv=4)])[0]
    assert o.short.venue == "bybit" and o.long.venue == "okx"
    assert o.spread_h == pytest.approx(0.0001 + 0.00005)
    assert o.gross_apr == pytest.approx(0.00015 * 8760)


def test_filters_liquidity_and_fake_token():
    quotes = [q("bybit", "ABC", 0.001, price=1.0), q("gate", "ABC", -0.001, price=1.5),   # другой токен
              q("okx", "ABC", 0.0, price=1.01, vol=10)]                                   # неликвид
    assert group_assets(quotes) == {}


def test_costs_and_basis():
    o = Opp("X", q("bybit", "X", 0.001, price=0.99), q("binance", "X", 0.0, price=1.0))
    o.slip_short = o.slip_long = 0.0005
    fees = 2 * (config.TAKER_FEE["bybit"] + config.TAKER_FEE["binance"])
    assert o.costs == pytest.approx(fees + 0.002 + 0.01)       # базис −1% — это расход
    assert o.breakeven_h == pytest.approx(o.costs / (0.001 / 8))


def test_slippage_uses_contract_size():
    book = {"bids": [[100, 1], [99, 10]], "asks": [[101, 1], [102, 10]]}
    # contract_size 10: первый уровень = 1000$, второй = 9900$
    assert slippage(book, "sell", 1000, 10) == pytest.approx(abs(100 - 100.5) / 100.5)
    assert slippage(book, "buy", 1_000_000, 10) == 1.0
    assert slippage({"bids": [], "asks": []}, "buy", 10, 1) is None


def test_hist_apr():
    hs = [{"fundingRate": 0.0003}] * 21
    hl = [{"fundingRate": 0.0001}] * 21
    assert hist_apr(hs, hl, 8, 8) == pytest.approx(0.0002 / 8 * 8760)
    assert hist_apr(hs[:2], hl, 8, 8) is None


def test_settlement_grid():
    h = 3600
    assert settlements_between(8 * h - 10, 8 * h + 10, 8) == 1
    assert settlements_between(8 * h + 10, 16 * h - 10, 8) == 0
    assert settlements_between(0, 24 * h, 1) == 24


class FakeVenue:
    def __init__(self, vid, quotes):
        self.id, self.quotes = vid, quotes

    def snapshot(self):
        return list(self.quotes)

    def order_book(self, symbol, limit=50):
        p = next(x.price for x in self.quotes if x.symbol == symbol)
        return {"bids": [[p * 0.9999, 1e7]], "asks": [[p * 1.0001, 1e7]]}

    def contract_size(self, symbol):
        return 1.0

    def funding_history(self, symbol, days):
        r = next(x.rate for x in self.quotes if x.symbol == symbol)
        return [{"fundingRate": r}] * 21


def test_full_cycle_paper(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(run, "send_message", lambda t: sent.append(t))
    monkeypatch.setattr(config, "STATE_FILE", str(tmp_path / "state.json"))
    venues = {
        "bybit": FakeVenue("bybit", [q("bybit", "WIF", 0.001, price=2.0)]),       # шорт: +0.1%/8ч
        "binance": FakeVenue("binance", [q("binance", "WIF", -0.0005, price=2.0)]),  # лонг: −0.05%/8ч
    }
    store = Store(str(tmp_path / "db.sqlite"))
    paper = PaperTrader(store)

    clock = [8 * 3600 + 600]             # чуть после расчёта 08:00 UTC
    monkeypatch.setattr(Store, "now", staticmethod(lambda: clock[0]))
    for _ in range(13):                         # час сканов каждые 5 минут → устойчивость
        run.cycle(venues, store, paper)
        clock[0] += 300
    assert len(store.open_positions()) == 1, sent
    p = store.open_positions()[0]
    assert (p["short_venue"], p["long_venue"]) == ("bybit", "binance")

    clock[0] = (clock[0] // 28800 + 3) * 28800 + 60   # прошли ровно 3 расчёта по 8ч
    run.cycle(venues, store, paper)
    p = store.open_positions()[0]
    qty = p["qty"]
    assert p["funding"] == pytest.approx(3 * (0.001 + 0.0005) * qty * 2.0)

    # спред схлопнулся на 1ч — это ещё не повод выходить (гистерезис 2ч)
    venues["bybit"].quotes = [q("bybit", "WIF", 0.0001, price=2.0)]
    venues["binance"].quotes = [q("binance", "WIF", 0.0001, price=2.0)]
    for _ in range(12):
        clock[0] += 300
        run.cycle(venues, store, paper)
    assert len(store.open_positions()) == 1
    for _ in range(14):                         # ещё >1ч ниже порога → выход
        clock[0] += 300
        run.cycle(venues, store, paper)
    closed = store.closed_positions()
    assert len(closed) == 1 and closed[0]["pnl"] > 0
    st = paper.stats(clock[0])
    assert st["closed"] == 1 and st["funding"] > 0
    assert os.path.exists(config.STATE_FILE)
    # входы/выходы не спамят чат — только в /arbpaper и лог
    assert not any("открыта" in s for s in sent if not s.startswith("<b>"))
    # после выхода повторный вход по той же монете — не раньше кулдауна
    venues["bybit"].quotes = [q("bybit", "WIF", 0.001, price=2.0)]
    venues["binance"].quotes = [q("binance", "WIF", -0.0005, price=2.0)]
    for _ in range(13):
        clock[0] += 300
        run.cycle(venues, store, paper)
    assert len(store.open_positions()) == 0
    clock[0] += int(config.REENTRY_COOLDOWN_H * 3600)
    for _ in range(13):
        clock[0] += 300
        run.cycle(venues, store, paper)
    assert len(store.open_positions()) == 1
    # отрицательный спред (платим) → выход через 1ч, не дожидаясь мин. удержания
    venues["bybit"].quotes = [q("bybit", "WIF", -0.001, price=2.0)]
    for _ in range(13):
        clock[0] += 300
        run.cycle(venues, store, paper)
    assert len(store.open_positions()) == 0 and "отрицательный" in store.closed_positions()[-1]["exit_reason"]


def test_venue_snapshot_normalizes(monkeypatch):
    from funding_arb.venues import Venue
    v = Venue("bybit")
    v.ex.markets = {
        "1000PEPE/USDT:USDT": {"swap": True, "linear": True, "quote": "USDT", "settle": "USDT",
                               "base": "1000PEPE", "active": True, "contractSize": 1},
        "BTC/USDT": {"swap": False, "linear": None, "quote": "USDT", "base": "BTC"},
    }
    monkeypatch.setattr(v.ex, "load_markets", lambda reload=False: v.ex.markets)
    monkeypatch.setattr(v.ex, "fetch_funding_rates", lambda: {
        "1000PEPE/USDT:USDT": {"fundingRate": 0.0004, "interval": "4h", "markPrice": 0.012,
                               "fundingTimestamp": None}})
    monkeypatch.setattr(v.ex, "fetch_tickers", lambda: {
        "1000PEPE/USDT:USDT": {"last": 0.012, "quoteVolume": 5e7}})
    (x,) = v.snapshot()
    assert x.asset == "PEPE" and x.mult == 1000 and x.interval_h == 4 and x.interval_known
    assert x.price == pytest.approx(0.000012) and x.rate_h == pytest.approx(0.0001)


def test_htx_linear_funding_parser(monkeypatch):
    from funding_arb.venues import Venue
    v = Venue("htx")
    v.ex.markets_by_id = {"BTC-USDT": [{"symbol": "BTC/USDT:USDT"}]}
    monkeypatch.setattr(v.ex, "request", lambda *a, **k: {"data": [
        {"contract_code": "BTC-USDT", "funding_rate": "0.0001",
         "funding_time": "1700000000000", "next_funding_time": "1700014400000"},
        {"contract_code": "ZZZ-USDT", "funding_rate": "0.1"}]})
    out = v._htx_linear_funding()
    assert out == {"BTC/USDT:USDT": {"fundingRate": 0.0001, "fundingTimestamp": 1700000000000,
                                     "interval": "4h"}}


def test_okx_volume_from_volccy(monkeypatch):
    from funding_arb.venues import Venue
    v = Venue("okx")
    v.ex.markets = {"BTC/USDT:USDT": {"swap": True, "linear": True, "quote": "USDT", "settle": "USDT",
                                      "base": "BTC", "active": True, "contractSize": 0.01}}
    monkeypatch.setattr(v.ex, "load_markets", lambda reload=False: v.ex.markets)
    monkeypatch.setattr(v.ex, "fetch_funding_rates", lambda: {
        "BTC/USDT:USDT": {"fundingRate": 0.0001, "interval": "8h"}})
    monkeypatch.setattr(v.ex, "fetch_tickers", lambda: {
        "BTC/USDT:USDT": {"last": 90000, "baseVolume": 1_000_000, "quoteVolume": None,
                          "info": {"volCcy24h": "10000"}}})
    (x,) = v.snapshot()
    assert x.volume_usd == pytest.approx(9e8)


def _open_one(tmp_path, monkeypatch, short_rate=0.001, long_rate=-0.0005):
    sent = []
    monkeypatch.setattr(run, "send_message", lambda t: sent.append(t))
    monkeypatch.setattr(config, "STATE_FILE", str(tmp_path / "state.json"))
    venues = {"bybit": FakeVenue("bybit", [q("bybit", "WIF", short_rate, price=2.0)]),
              "binance": FakeVenue("binance", [q("binance", "WIF", long_rate, price=2.0)])}
    store = Store(str(tmp_path / "db.sqlite"))
    paper = PaperTrader(store)
    clock = [8 * 3600 + 600]
    monkeypatch.setattr(Store, "now", staticmethod(lambda: clock[0]))
    for _ in range(13):
        run.cycle(venues, store, paper)
        clock[0] += 300
    return venues, store, paper, clock, sent


def test_price_drift_marks_anomaly_and_excludes_from_stats(tmp_path, monkeypatch):
    venues, store, paper, clock, sent = _open_one(tmp_path, monkeypatch)
    assert len(store.open_positions()) == 1
    venues["bybit"].quotes = [q("bybit", "WIF", 0.001, price=1.7)]      # цена шорт-ноги «уехала» на 15%
    clock[0] += 300
    run.cycle(venues, store, paper)
    p = store.open_positions()[0]
    assert p["anomaly"] and "разошлись" in p["anomaly"]
    assert any("исключена из основной статистики" in s for s in sent)
    st = paper.stats(clock[0])
    assert st["open"] == 0 and st["total"] == 0 and len(st["anomalies"]) == 1


def test_huge_settlement_marks_anomaly(tmp_path, monkeypatch):
    venues, store, paper, clock, sent = _open_one(tmp_path, monkeypatch)
    venues["bybit"].quotes = [q("bybit", "WIF", 0.02, price=2.0)]       # 2% за расчёт
    clock[0] += 300
    run.cycle(venues, store, paper)                                     # запомнили ставку
    clock[0] = (clock[0] // 28800 + 1) * 28800 + 60                     # прошёл расчёт
    run.cycle(venues, store, paper)
    assert "выплата" in (store.open_positions()[0]["anomaly"] or "")


def test_squeeze_rate_blocks_entry(tmp_path, monkeypatch):
    _, store, _, _, _ = _open_one(tmp_path, monkeypatch, short_rate=0.008, long_rate=0.0)   # 0.8% за расчёт
    assert store.open_positions() == []


def test_verdict_rejects_single_lucky_position(tmp_path):
    paper = PaperTrader(Store(str(tmp_path / "db.sqlite")))
    st = dict(apr_capital=1.0, apr_ex_best=-0.05, closed=10, open=0, liq_risk=0, funding=10.0)
    ok, why = paper.verdict(st)
    assert not ok and "одной удаче" in why
