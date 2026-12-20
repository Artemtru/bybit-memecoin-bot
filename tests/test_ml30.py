"""Офлайн-тесты ML-эксперимента: нет заглядывания в будущее, полный прогон, теневой режим.
Запуск: python -m pytest tests/test_ml30.py -q   (сеть не нужна)"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("TELEGRAM_TOKEN", "")

import pytest  # noqa: E402

import ml30  # noqa: E402
import paper30 as pb  # noqa: E402
from tests.test_paper30 import synth, STEP, T0  # noqa: E402


def test_features_do_not_look_ahead():
    full = synth(11, n=1200)
    i, d = 900, 1
    s_full = ml30.Series(*full)
    s_cut = ml30.Series(*[c[:i + 1] for c in full])           # будущего нет вообще
    btc_full = ml30.Series(*synth(1, n=1200))
    btc_cut = ml30.Series(*[c[:i + 1] for c in synth(1, n=1200)])
    a = ml30.features_at(s_full, i, d, btc_full, 2, 0.3)
    b = ml30.features_at(s_cut, i, d, btc_cut, 2, 0.3)
    assert a == pytest.approx(b)
    assert set(a) == set(ml30.FEATURES)


@pytest.fixture
def files(tmp_path, monkeypatch):
    for name in ("REPORT_F", "VER_F", "MODEL_F", "META_F"):
        monkeypatch.setattr(ml30, name, str(tmp_path / name))
    return tmp_path


def _loader(n_coins=12, n=7000):
    series = {"BTCUSDT": synth(100, n)}
    series.update({f"S{i}USDT": synth(i, n) for i in range(n_coins)})

    def loader(s):
        return list(series) if s == "__universe__" else (*series[s], {})
    return loader, series


def test_full_run_and_report(files, monkeypatch):
    loader, series = _loader()
    end = series["BTCUSDT"][0][-1] + STEP
    monkeypatch.setattr(ml30.time, "time", lambda: end / 1000)
    monkeypatch.setattr(ml30, "DAYS", 1000)
    rep = ml30.run(loader=loader)
    txt = ml30.format_report(rep)
    assert "ВЕРДИКТ" in txt and len(txt) < 4000
    assert rep["n_rows"] > 300 and len(rep["folds"]) == 3
    # на случайном блуждании преимущества нет — честный эксперимент должен это показать
    assert rep["accepted"] is False
    assert not os.path.exists(ml30.MODEL_F)
    assert not ml30.needs_auto_run()


def test_shadow_scoring_in_paper(files, monkeypatch, tmp_path):
    loader, series = _loader(n_coins=6, n=3000)
    rows = []
    for sym in series:
        s = ml30.Series(*series[sym])
        for i in range(400, 2900, 7):
            f = ml30.features_at(s, i, 1 if i % 2 else -1, None, 0, 0.0)
            if f:
                rows.append(dict(f, R=(1.0 if f["vol_ratio"] > 1.5 else -1.0)))
    model = ml30.fit(rows)
    model.save_model(ml30.MODEL_F)
    json.dump(dict(features=ml30.FEATURES, threshold=0.5), open(ml30.META_F, "w"))

    data = {s: series[s] for s in ("BTCUSDT", "S1USDT")}
    monkeypatch.setattr(pb.bb, "_get", lambda *a, **k: [{"fundingRate": "0.0001"}])
    monkeypatch.setattr(pb, "TRADES_F", str(tmp_path / "tr.jsonl"))
    out = pb._shadow_scores([("S1USDT", 1, data["S1USDT"][0][-1], 1.0)], data)
    p, take = out["S1USDT"]
    assert 0.0 <= p <= 1.0 and take == (p >= 0.5)


def test_shadow_absent_model_is_silent(files):
    assert pb._shadow_scores([("X", 1, T0, 1.0)], {}) == {}


def test_planted_edge_is_accepted(files, monkeypatch):
    """Если преимущество в данных реально есть, эксперимент обязан его найти и сохранить модель."""
    import random
    loader, series = _loader(n_coins=30)
    end = series["BTCUSDT"][0][-1] + STEP
    monkeypatch.setattr(ml30.time, "time", lambda: end / 1000)
    monkeypatch.setattr(ml30, "DAYS", 1000)
    orig = ml30.build_dataset

    def planted(series_, trades):
        rows = orig(series_, trades)
        rnd = random.Random(1)
        for r in rows:   # сильный выход за канал → крупные победы; слабый → ложные пробои
            r["R"] = rnd.choice([3.0, -1, -1, 0.5]) if r["brk_atr"] > 0.3 else rnd.choice([-1, -1, -1, 0.3])
        return rows
    monkeypatch.setattr(ml30, "build_dataset", planted)
    rep = ml30.run(loader=loader)
    assert rep["accepted"], rep["checks"]
    assert os.path.exists(ml30.MODEL_F) and os.path.exists(ml30.META_F)
    assert rep["explain"][0]["feature"] == "brk_atr"
