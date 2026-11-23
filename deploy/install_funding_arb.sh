#!/usr/bin/env bash
# Установка/обновление сервиса funding-arb на VPS. Идемпотентно: можно запускать сколько угодно раз.
# Вызывается автоматически из deploy.yml. Вручную: bash deploy/install_funding_arb.sh
set -euo pipefail
cd /root/bybit-memecoin-bot

# тот же Python, что у telegram-bot (venv или системный)
PY=$(systemctl cat telegram-bot 2>/dev/null | awk -F= '/^ExecStart=/{print $2}' | awk '{print $1}' | tail -1 || true)
[ -x "${PY:-}" ] || PY=$(command -v python3)
echo "🐍 Python: $PY"

if ! "$PY" -c "import ccxt" 2>/dev/null; then
  echo "📦 Ставлю ccxt..."
  "$PY" -m pip install -q "ccxt>=4.5" || "$PY" -m pip install -q --break-system-packages "ccxt>=4.5"
fi
"$PY" -c "import ccxt; print('ccxt', ccxt.__version__)"

sed "s#__PYTHON__#$PY#" deploy/funding-arb.service > /etc/systemd/system/funding-arb.service
systemctl daemon-reload

FIRST=0
systemctl is-enabled --quiet funding-arb 2>/dev/null || FIRST=1
systemctl enable funding-arb >/dev/null 2>&1

if [ "$FIRST" = 1 ]; then
  echo "🔧 Первый запуск — самопроверка бирж (отчёт уйдёт в Telegram)..."
  timeout 300 "$PY" -m funding_arb --selftest || echo "⚠️ самопроверка завершилась с ошибкой — смотри вывод выше"
fi
systemctl restart funding-arb
sleep 3
systemctl --no-pager -l status funding-arb | head -8
