"""Общий лимит открытого риска в live_trader: сигнал сверх лимита пропускается, ордер не уходит."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("TELEGRAM_TOKEN", "")

import live_trader as lt  # noqa: E402
from tests.test_paper30 import synth, STEP  # noqa: E402


class FakeSession:
    def __init__(self):
        self.orders = []

    def get_positions(self, **k):
        return {"result": {"list": []}}

    def place_order(self, **k):
        self.orders.append(k)


def _signal_bar(series):
    ts, O, H, L, C, V = series
    ef, es, at = lt.bb.ema(C, lt.bb.EMA_FAST), lt.bb.ema(C, lt.bb.EMA_SLOW), lt.bb.atr(H, L, C, lt.bb.ATR_P)
    for i in range(len(C) - 1, 700, -1):
        hi = max(H[i - lt.bb.DONCH:i]); lo = min(L[i - lt.bb.DONCH:i])
        vol_ok = V[i] > lt.bb.VOL_MULT * (sum(V[i - 20:i]) / 20)
        if at[i] and es[i] and vol_ok and ((C[i] > hi and ef[i] > es[i]) or (C[i] < lo and ef[i] < es[i])):
            return i
    raise AssertionError("нет сигнала в синтетике")


def run_case(monkeypatch, tmp_path, open_risk_usdt):
    monkeypatch.setattr(lt, "LOG_F", str(tmp_path / "l.log"))
    series = synth(3)
    i = _signal_bar(series)
    ts = series[0]
    bars = list(zip(*[c[:i + 1] for c in series]))
    monkeypatch.setattr(lt, "get_bars", lambda s: bars)
    opened = []
    monkeypatch.setattr(lt, "open_position", lambda *a, **k: opened.append(a[3]))
    cfg = dict(lt.DEFAULT_CFG, enabled=True, capital_usdt=300, risk_pct=1.0, max_open_risk_pct=4.0)
    st = {"symbols": {"XUSDT": {"last_ts": ts[i - 1], "pos": None},
                      "OTHER": {"last_ts": 0, "pos": {"d": 1, "risk_usdt": open_risk_usdt}}}}
    now = ts[i] + STEP + lt.SETTLE + 1
    lt.process(FakeSession(), cfg, st, "XUSDT", now)
    return opened


def test_under_cap_opens(monkeypatch, tmp_path):
    assert run_case(monkeypatch, tmp_path, 6.0)          # 6$ + 3$ ≤ 12$


def test_over_cap_skips(monkeypatch, tmp_path):
    assert not run_case(monkeypatch, tmp_path, 10.0)     # 10$ + 3$ > 12$
