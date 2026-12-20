"""Офлайн-тесты paper30: бумага повторяет бэктест сделка в сделку, лимиты портфеля работают.
Запуск: python -m pytest tests/test_paper30.py -q   (сеть не нужна)"""
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("TELEGRAM_TOKEN", "")

import pytest  # noqa: E402

import paper30 as pb  # noqa: E402
import backtest_breakout as bb  # noqa: E402

STEP = bb.STEP_MS
T0 = 1_600_000_000_000 // STEP * STEP


def synth(seed, n=1400):
    """Случайное блуждание с режимами тренда — даёт пробои в обе стороны."""
    rnd = random.Random(seed)
    ts, O, H, L, C, V = [], [], [], [], [], []
    px, drift = 100.0, 0.0
    for k in range(n):
        if k % 150 == 0:
            drift = rnd.choice([-0.004, 0.0, 0.004])
        o = px
        c = max(1.0, o * (1 + drift + rnd.gauss(0, 0.012)))
        h = max(o, c) * (1 + abs(rnd.gauss(0, 0.006)))
        lo = min(o, c) * (1 - abs(rnd.gauss(0, 0.006)))
        ts.append(T0 + k * STEP); O.append(o); H.append(h); L.append(lo); C.append(c)
        V.append(1000 * (1 + abs(rnd.gauss(0, 1)) * (3 if rnd.random() < 0.15 else 1)))
        px = c
    return ts, O, H, L, C, V


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "STATE_F", str(tmp_path / "st.json"))
    monkeypatch.setattr(pb, "TRADES_F", str(tmp_path / "tr.jsonl"))
    monkeypatch.setattr(pb, "LOG_F", str(tmp_path / "log.txt"))
    monkeypatch.setattr(pb.time, "sleep", lambda s: None)
    monkeypatch.setattr(pb, "_funding_since", lambda *a, **k: 0.0)
    return tmp_path


def drive(monkeypatch, series, start_bar, end_bar):
    """Гоняем бумагу по барам: на каждом шаге «сейчас» = закрытие очередного бара."""
    syms = list(series)
    monkeypatch.setattr(pb, "pick_universe", lambda: syms)
    cur = {"k": start_bar}

    def bars(sym, now_ms):
        ts, O, H, L, C, V = series[sym]
        k = cur["k"] + 1
        return [ts[:k], O[:k], H[:k], L[:k], C[:k], V[:k]]
    monkeypatch.setattr(pb, "_bars", bars)
    st = pb.load_state()
    trades = []
    for k in range(start_bar, end_bar):
        cur["k"] = k
        now = series[syms[0]][0][k] + STEP + pb.SETTLE + 1
        trades += pb.cycle(st, now)
    return st, trades


def test_paper_matches_backtest_trade_for_trade(env, monkeypatch):
    ts, O, H, L, C, V = synth(7)
    start = 700
    _, paper = drive(monkeypatch, {"AAAUSDT": (ts, O, H, L, C, V)}, start, len(ts))
    bt = bb.run("AAAUSDT", ts, O, H, L, C, V, {}, ts[start + 2])
    bt = [t for t in bt if t["t_close"] <= ts[-1]]
    assert len(bt) >= 5, "синтетика должна давать сделки"
    paper_by_open = {t["t_open"]: t for t in paper}
    for t in bt:
        p = paper_by_open.get(t["t_open"])
        assert p is not None, f"бумага пропустила сделку {t['t_open']}"
        assert p["side"] == t["side"] and p["reason"] == t["reason"]
        assert p["R"] == pytest.approx(t["R"], rel=1e-9, abs=1e-9)
    # бумага может закрыть сделку на последнем баре раньше, чем бэктест — но не лишние
    assert len(paper) == len(bt)


def test_portfolio_limits(monkeypatch):
    monkeypatch.setattr(pb, "MAX_SAME_DIR", 2)
    monkeypatch.setattr(pb, "MAX_OPEN_R", 3)
    monkeypatch.setattr(pb, "CORR_MAX_N", 1)
    same = {k: 0.01 * ((k * 7) % 5 - 2) for k in range(100)}
    other = {k: 0.01 * ((k * 3) % 7 - 3) for k in range(100)}
    rets = {"A": same, "B": same, "C": other, "D": other}
    r = lambda s: rets[s]  # noqa: E731
    assert pb.portfolio_block("B", 1, [dict(symbol="A", d=1)], r).startswith("коррелирует")
    assert pb.portfolio_block("B", -1, [dict(symbol="A", d=1)], r) is None        # другая сторона
    assert pb.portfolio_block("C", 1, [dict(symbol="A", d=1)], r) is None
    assert pb.portfolio_block("D", 1, [dict(symbol="A", d=1), dict(symbol="C", d=1)], r).startswith("уже")
    assert pb.portfolio_block("D", -1, [dict(symbol="A", d=1), dict(symbol="C", d=1),
                                        dict(symbol="B", d=-1)], r).startswith("открытый")


def test_multi_symbol_cycle_and_reports(env, monkeypatch):
    series = {f"S{i}USDT": synth(i) for i in range(6)}
    st, trades = drive(monkeypatch, series, 700, 1400)
    assert trades and any(t["accepted"] for t in trades)
    assert all(t["accepted"] or t["block"] for t in trades)
    txt = pb.status_text()
    assert "Бумага-30" in txt and "Портфель" in txt


def test_backtest_report(env, monkeypatch, tmp_path):
    monkeypatch.setattr(pb, "BT_FILE", str(tmp_path / "bt.json"))
    monkeypatch.setattr(pb, "BT_VER_F", str(tmp_path / "btv.txt"))
    monkeypatch.setattr(pb, "BT_DAYS", 200)
    monkeypatch.setattr(pb.time, "time", lambda: (T0 + 1400 * STEP) / 1000)
    series = {f"S{i}USDT": synth(i) for i in range(6)}
    monkeypatch.setattr(pb, "live_symbols", lambda: ["S0USDT", "S1USDT"])

    def loader(s):
        return list(series) if s == "__universe__" else (*series[s], {})
    rep = pb.run(loader=loader)
    txt = pb.format_report(rep)
    assert "Бэктест" in txt and rep["all_signals"]["n"] >= rep["portfolio"]["n"] > 0
    assert not pb.needs_auto_run()


def test_universe_excludes_tradfi_and_new_listings(monkeypatch):
    now = 1_800_000_000_000
    old, new = str(now - 400 * 86_400_000), str(now - 30 * 86_400_000)
    inst = [
        dict(symbol="BTCUSDT", status="Trading", contractType="LinearPerpetual", launchTime=old),
        dict(symbol="NVDAUSDT", status="Trading", contractType="LinearPerpetual", launchTime=old,
             marketRegion="US", underlyingTicker="NVDA"),
        dict(symbol="EWYUSDT", status="Trading", contractType="LinearPerpetual", launchTime=old,
             marketRegion="KR", underlyingTicker="EWY"),
        dict(symbol="FIGHTUSDT", status="Trading", contractType="LinearPerpetual", launchTime=new),
        dict(symbol="USDCUSDT", status="Trading", contractType="LinearPerpetual", launchTime=old),
        dict(symbol="XUSDT", status="PreLaunch", contractType="LinearPerpetual", launchTime=old),
    ]
    monkeypatch.setattr(pb.bb, "_get", lambda path, **k: inst)
    assert pb.eligible_symbols(now) == {"BTCUSDT"}
