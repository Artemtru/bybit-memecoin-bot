"""
Настройки межбиржевого фандинг-арбитража. Всё берётся из .env, у всего есть
безопасные значения по умолчанию — для фаз 0–1 в .env ничего добавлять не нужно.
"""

from __future__ import annotations

import os

from dotenv import load_dotenv

load_dotenv()


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _i(name: str, default: int) -> int:
    return int(_f(name, default))


# ── Биржи ──────────────────────────────────────────────────────────────
# id в ccxt: bybit, binance (USDT-M), okx, kucoin (фьючерсы), gate, htx
VENUES = [v.strip() for v in os.getenv(
    "ARB_VENUES", "bybit,binance,okx,kucoin,gate,htx").split(",") if v.strip()]

# Комиссия taker на фьючерсах (базовый уровень, доля). Переопределение:
# ARB_FEE_BYBIT=0.0004 и т.п. — если у вас VIP-уровень или скидка за токен биржи.
DEFAULT_TAKER = {
    "bybit": 0.00055, "binance": 0.0005, "okx": 0.0005,
    "kucoin": 0.0006, "gate": 0.0005, "htx": 0.0005,
}
TAKER_FEE = {v: _f(f"ARB_FEE_{v.upper()}", DEFAULT_TAKER.get(v, 0.0006)) for v in VENUES}

# ── Сканер ─────────────────────────────────────────────────────────────
SCAN_EVERY_SEC   = _i("ARB_SCAN_EVERY_SEC", 300)      # цикл сбора данных
MIN_VOLUME_USD   = _f("ARB_MIN_VOLUME_USD", 3_000_000) # мин. оборот 24ч на КАЖДОЙ ноге
MIN_GROSS_APR    = _f("ARB_MIN_GROSS_APR", 0.15)       # отсев шума до расчёта комиссий
HOLD_HOURS       = _f("ARB_HOLD_HOURS", 72)            # горизонт, на который считаем окупаемость
PRICE_SANITY     = _f("ARB_PRICE_SANITY", 0.03)        # цена на площадке дальше 3% от медианы → другой токен
TEST_NOTIONAL    = _f("ARB_TEST_NOTIONAL", 1000)       # объём одной ноги для оценки проскальзывания, $
DEPTH_TOP_N      = _i("ARB_DEPTH_TOP_N", 15)           # сколько лучших связок проверять по стакану
HISTORY_DAYS     = _i("ARB_HISTORY_DAYS", 7)           # история фандинга для проверки устойчивости
LEVERAGE         = _f("ARB_LEVERAGE", 3)               # плечо на каждой ноге (для доходности на капитал)

# ── Бумажная торговля ──────────────────────────────────────────────────
PAPER_ENABLED      = os.getenv("ARB_PAPER", "1") == "1"
PAPER_NOTIONAL     = _f("ARB_PAPER_NOTIONAL", 500)     # $ на одну ногу
PAPER_MAX_POS      = _i("ARB_PAPER_MAX_POS", 5)
ENTER_NET_APR      = _f("ARB_ENTER_NET_APR", 0.30)     # чистая доходность на горизонте HOLD_HOURS
ENTER_HIST_APR     = _f("ARB_ENTER_HIST_APR", 0.20)    # средний спред за HISTORY_DAYS
ENTER_PERSIST      = _f("ARB_ENTER_PERSIST", 0.9)      # доля сканов за последний час, где связка была в плюсе
ENTER_MAX_BE_H     = _f("ARB_ENTER_MAX_BE_H", 24)      # окупаемость входа не дольше суток
ENTER_MAX_MOVE_24H = _f("ARB_ENTER_MAX_MOVE_24H", 0.15) # монета не ходила >15% за сутки (риск ликвидации ноги)
REENTRY_COOLDOWN_H = _f("ARB_REENTRY_COOLDOWN_H", 12)  # после выхода та же монета не раньше чем через 12ч
EXIT_APR           = _f("ARB_EXIT_APR", 0.05)          # спред ниже порога…
EXIT_CONFIRM_H     = _f("ARB_EXIT_CONFIRM_H", 2)       # …непрерывно 2ч → выходим (но не раньше мин. удержания)
NEG_EXIT_H         = _f("ARB_NEG_EXIT_H", 1)           # спред отрицательный (платим) 1ч → выходим сразу
MIN_HOLD_FACTOR    = _f("ARB_MIN_HOLD_FACTOR", 1.5)    # держим минимум окупаемость×1.5
ENTER_MAX_RATE     = _f("ARB_ENTER_MAX_RATE", 0.005)   # ставка ≥0.5% за расчёт на любой ноге = сквиз/делистинг → не входим
ANOMALY_BASIS      = _f("ARB_ANOMALY_BASIS", 0.03)     # цены ног разошлись >3% от входа → позиция аномальная
ANOMALY_RATE       = _f("ARB_ANOMALY_RATE", 0.01)      # выплата >1% за один расчёт → позиция аномальная
MODEL_VERSION      = 2                                 # смена правил → новый отсчёт 14 дней
MAX_HOLD_DAYS      = _f("ARB_MAX_HOLD_DAYS", 14)
EVAL_DAYS          = _f("ARB_EVAL_DAYS", 14)           # через сколько дней выносить вердикт

# ── Отчёты ─────────────────────────────────────────────────────────────
DIGEST_EVERY_H     = _f("ARB_DIGEST_EVERY_H", 4)       # сводка в Telegram
ALERT_NET_APR      = _f("ARB_ALERT_NET_APR", 1.0)      # мгновенный алерт при ≥100% годовых
ALERT_COOLDOWN_H   = _f("ARB_ALERT_COOLDOWN_H", 6)

# ── Файлы ──────────────────────────────────────────────────────────────
DB_PATH    = os.getenv("ARB_DB", "logs/funding_arb.sqlite")
STATE_FILE = os.getenv("ARB_STATE", "logs/arb_state.json")
LOG_FILE   = os.getenv("ARB_LOG", "logs/funding_arb.log")
