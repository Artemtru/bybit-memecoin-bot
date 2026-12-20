#!/usr/bin/env bash
# Ставит Python-пакеты, которых нет в venv бота (идемпотентно). Вызывается из deploy.yml ДО перезапуска,
# чтобы задачи, стартующие после деплоя (/ml30), сразу нашли библиотеки.
set -uo pipefail
cd /root/bybit-memecoin-bot
PY=$(systemctl cat telegram-bot 2>/dev/null | awk -F= '/^ExecStart=/{print $2}' | awk '{print $1}' | tail -1 || true)
[ -x "${PY:-}" ] || PY=$(command -v python3)

dpkg -s libgomp1 >/dev/null 2>&1 || apt-get install -y -q libgomp1 >/dev/null 2>&1 || true

ensure() {  # ensure <модуль> <pip-пакет>
  "$PY" -c "import $1" 2>/dev/null && return 0
  echo "📦 Ставлю $2..."
  "$PY" -m pip install -q "$2" || "$PY" -m pip install -q --break-system-packages "$2"
}
ensure lightgbm "lightgbm>=4.3"
"$PY" -c "import lightgbm; print('lightgbm', lightgbm.__version__)" || echo "⚠️ lightgbm не установился — /ml30 сообщит об ошибке, торговля не затронута"
