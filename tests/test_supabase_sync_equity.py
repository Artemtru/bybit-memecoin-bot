"""supabase_sync: капитал на дашборде берётся с Bybit (read-only), иначе — расчётный."""
import os
from unittest import mock

import account_reader
import supabase_sync as ss


class FakeClient:
    def __init__(self):
        self.calls = []

    def upsert(self, table, rows, on_conflict, ignore=False):
        self.calls.append((table, rows))

    def delete(self, table, params):
        pass


def _run(tmp_path, monkeypatch, env, balance=None, err=None):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "LIVE_BREAKOUT.json").write_text('{"capital_usdt": 300, "enabled": true}')
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "live_state.json").write_text('{"realized_usdt": 21.0, "symbols": {}}')
    monkeypatch.setattr(ss, "PAPER_DIR", str(tmp_path / "nopaper"))
    ss._acct_err_logged = False
    c = FakeClient()
    with mock.patch.dict(os.environ, env, clear=False), \
         mock.patch.object(account_reader, "_require_readonly_key", side_effect=err), \
         mock.patch.object(account_reader, "get_balance", return_value=balance):
        if not env:
            os.environ.pop("BYBIT_RO_API_KEY", None)
            os.environ.pop("BYBIT_RO_API_SECRET", None)
        ss.sync_once(c)
    eq = next(r for t, r in c.calls if t == "equity_snapshots")[0]
    hb = next(r for t, r in c.calls if t == "heartbeat")[0]["info"]
    return eq, hb


KEYS = {"BYBIT_RO_API_KEY": "k", "BYBIT_RO_API_SECRET": "s"}
BAL = {"total_equity": 140.21, "available": 130.5, "upl": -2.37, "usdt": 43.9,
       "coins": [{"coin": "USDT", "wallet": 43.9, "usd": 43.9}, {"coin": "BTC", "wallet": 0.002, "usd": 92.05},
                 {"coin": "DOGE", "wallet": 0.06, "usd": 0.004}]}


def test_real_balance_used(tmp_path, monkeypatch):
    eq, hb = _run(tmp_path, monkeypatch, KEYS, BAL)
    assert eq["total_equity"] == 140.21 and eq["unrealized_usdt"] == -2.37 and eq["realized_usdt"] == 21.0
    assert hb["equity_source"] == "bybit" and hb["model_equity"] == 321.0
    assert hb["account"]["coins"] == {"USDT": 43.9, "BTC": 92.05}


def test_fallback_without_key(tmp_path, monkeypatch):
    eq, hb = _run(tmp_path, monkeypatch, {})
    assert eq["total_equity"] == 321.0 and hb["equity_source"] == "model" and hb["account"] is None


def test_fallback_on_error(tmp_path, monkeypatch):
    eq, hb = _run(tmp_path, monkeypatch, KEYS, BAL, err=RuntimeError("ключ с правами на торговлю"))
    assert eq["total_equity"] == 321.0 and hb["equity_source"] == "model"
