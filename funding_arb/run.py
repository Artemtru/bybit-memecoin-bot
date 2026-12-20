"""
Главный цикл: сбор → поиск связок → проверка стакана и истории → бумажная
торговля → Telegram. Запуск:

  python -m funding_arb              — постоянный цикл (так работает systemd-сервис)
  python -m funding_arb --once       — один проход, печать в консоль
  python -m funding_arb --selftest   — проверка всех бирж, отчёт в консоль и Telegram
"""

from __future__ import annotations

import argparse
import html
import logging
import os
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import config  # первым: грузит .env до импорта telegram_notifier
from . import report
from .paper import PaperTrader
from .scanner import Opp, find_opportunities, hist_apr, slippage
from .store import Store
from .venues import Quote, Venue

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from telegram_notifier import send_message  # noqa: E402

log = logging.getLogger("funding_arb")

_hist_cache: dict[str, tuple[float, float | None]] = {}   # key → (время, hist_apr)


def setup_logging():
    os.makedirs(os.path.dirname(config.LOG_FILE) or ".", exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(config.LOG_FILE, encoding="utf-8"),
                                  logging.StreamHandler()])
    logging.getLogger("ccxt").setLevel(logging.WARNING)


def collect(venues: dict[str, Venue]) -> tuple[list[Quote], dict]:
    def one(v: Venue):
        try:
            return v.id, v.snapshot(), None
        except Exception as e:  # noqa: BLE001 — одна упавшая биржа не должна ронять цикл
            return v.id, [], f"{type(e).__name__}: {e}"

    quotes, stats = [], {}
    with ThreadPoolExecutor(max_workers=len(venues)) as pool:
        for vid, qs, err in pool.map(one, venues.values()):
            quotes += qs
            stats[vid] = {"ok": err is None, "n": len(qs), "err": err}
            if err:
                log.warning("%s: %s", vid, err)
    return quotes, stats


def enrich(opps: list[Opp], venues: dict[str, Venue], store: Store, now: int) -> list[Opp]:
    """Для лучших N: устойчивость по нашим сканам, стакан, история фандинга за 7 дней."""
    top = opps[:config.DEPTH_TOP_N]

    def depth(o: Opp):
        try:
            vs, vl = venues[o.short.venue], venues[o.long.venue]
            o.slip_short = slippage(vs.order_book(o.short.symbol), "sell",
                                    config.TEST_NOTIONAL, vs.contract_size(o.short.symbol))
            o.slip_long = slippage(vl.order_book(o.long.symbol), "buy",
                                   config.TEST_NOTIONAL, vl.contract_size(o.long.symbol))
        except Exception as e:  # noqa: BLE001
            o.notes.append(f"стакан: {e}")
        cached = _hist_cache.get(o.key)
        if cached and now - cached[0] < 3600:
            o.hist_apr = cached[1]
            return
        try:
            hs = venues[o.short.venue].funding_history(o.short.symbol, config.HISTORY_DAYS)
            hl = venues[o.long.venue].funding_history(o.long.symbol, config.HISTORY_DAYS)
            o.hist_apr = hist_apr(hs, hl, o.short.interval_h, o.long.interval_h)
        except Exception as e:  # noqa: BLE001
            o.notes.append(f"история: {e}")
        _hist_cache[o.key] = (now, o.hist_apr)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(depth, top))
    for o in top:
        o.persist = store.persistence(o.key, now)
    # связки, где стакана не хватило (проскальзывание 1.0), уходят вниз сами за счёт net_apr
    top.sort(key=lambda o: o.net_apr, reverse=True)
    return top + opps[config.DEPTH_TOP_N:]


def cycle(venues, store: Store, paper: PaperTrader | None, notify: bool = True) -> list[Opp]:
    now = Store.now()
    quotes, vstats = collect(venues)
    if not quotes:
        raise RuntimeError("ни одна биржа не ответила")
    opps = find_opportunities(quotes)
    store.save_scan(now, len(quotes), vstats, opps[:200])
    opps = enrich(opps, venues, store, now)

    paper_txt = None
    if paper:
        events = paper.step(now, quotes, opps)
        for e in events:
            log.info("paper: %s", e)
            if notify and e.startswith("⚠️"):        # входы/выходы — в лог и в /arbpaper, не в чат
                send_message(e)
        st = paper.stats(now, quotes)
        verdict = paper.verdict(st) if st["days"] >= config.EVAL_DAYS else None
        paper_txt = report.paper_text(st, store.open_positions(), verdict)
        vkey = f"verdict_sent_v{config.MODEL_VERSION}"
        if verdict and notify and not store.get(vkey):
            send_message(paper_txt)
            store.set(vkey, now)

    report.write_state(opps, vstats, paper_txt)
    if notify:
        _alerts(opps, store, now)
        _digest(opps, vstats, store, now, paper_txt)
    log.info("скан: %d котировок, %d связок, лучшая %s", len(quotes), len(opps),
             f"{opps[0].asset} {opps[0].net_apr:.0%}" if opps else "—")
    return opps


def _alerts(opps: list[Opp], store: Store, now: int):
    sent = store.get("alerts", {})
    for o in opps[:config.DEPTH_TOP_N]:
        if o.paper_eligible and o.net_apr >= config.ALERT_NET_APR \
                and now - sent.get(o.key, 0) > config.ALERT_COOLDOWN_H * 3600:
            send_message("🚨 <b>Сильная связка</b>\n" + report.opp_line(1, o))
            sent[o.key] = now
    store.set("alerts", {k: t for k, t in sent.items() if now - t < 86400})


def _digest(opps, vstats, store: Store, now: int, paper_txt: str | None):
    last = store.get("last_digest", 0)
    if now - last < config.DIGEST_EVERY_H * 3600:
        return
    msg = report.top_text(opps, n=5) + "\n\n" + report.venues_text(vstats)
    if paper_txt:
        msg += "\n\n" + paper_txt
    send_message(msg[:4000])
    store.set("last_digest", now)


def selftest(venues: dict[str, Venue]) -> str:
    """Проверка каждой биржи: сколько рынков, известны ли интервалы, адекватны ли цены."""
    quotes, vstats = collect(venues)
    lines = ["<b>🔧 Самопроверка фандинг-арбитража</b>"]
    for vid, s in vstats.items():
        qs = [q for q in quotes if q.venue == vid]
        if not s["ok"]:
            lines.append(f"❌ {vid}: {html.escape(s['err'][:150])}")
            continue
        ivs = Counter(f"{q.interval_h:g}ч" for q in qs)
        known = sum(q.interval_known for q in qs)
        liquid = sum(q.volume_usd >= config.MIN_VOLUME_USD for q in qs)
        btc = next((q for q in qs if q.asset == "BTC"), None)
        lines.append(f"✅ {vid}: {len(qs)} рынков, ликвидных {liquid}, интервал известен у {known}; "
                     f"{dict(ivs.most_common(4))}"
                     + (f"; BTC {btc.price:,.0f}$ ставка {btc.rate:+.4%}" if btc else "; BTC не найден"))
    store = Store(":memory:")
    opps = enrich(find_opportunities(quotes), venues, store, Store.now())
    lines += ["", report.top_text(opps, n=5, title="Связки прямо сейчас (без фильтра устойчивости)")]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    setup_logging()
    venues = {v: Venue(v) for v in config.VENUES}

    if args.selftest:
        txt = selftest(venues)
        print(txt)
        send_message(txt[:4000])
        return

    store = Store()
    paper = PaperTrader(store) if config.PAPER_ENABLED else None
    if args.once:
        opps = cycle(venues, store, paper, notify=False)
        print(report.top_text(opps, n=10))
        return

    send_message("🔁 Фандинг-арбитраж запущен: сканирую "
                 f"{', '.join(config.VENUES)} каждые {config.SCAN_EVERY_SEC // 60} мин, бумажная торговля "
                 + ("включена" if paper else "выключена"))
    fails = 0
    while True:
        t0 = time.time()
        try:
            cycle(venues, store, paper)
            fails = 0
        except Exception as e:  # noqa: BLE001
            fails += 1
            log.exception("цикл упал")
            if fails == 3:
                send_message(f"⚠️ Фандинг-арбитраж: 3 цикла подряд с ошибкой — {html.escape(str(e))[:300]}")
        time.sleep(max(10, config.SCAN_EVERY_SEC - (time.time() - t0)))


if __name__ == "__main__":
    main()
