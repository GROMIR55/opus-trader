#!/bin/bash
# Запуск панели и бота. Ключи биржи — в .env (см. .env.example). Режим: data/mode.txt = paper | live (по умолчанию paper).
cd "$(dirname "$0")"
set -a; [ -f .env ] && . ./.env; set +a
exec python3 -m uvicorn bot.app:app --host 0.0.0.0 --port ${PORT:-3030} --log-level warning
