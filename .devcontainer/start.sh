#!/usr/bin/env bash
# Запуск HTTP-сервера при старте Codespace. Порт по умолчанию остаётся закрытым.
set -euo pipefail
export PUBLIC_MODE=1
.venv/bin/gunicorn --daemon --pid /tmp/study-cloud-gunicorn.pid --bind 0.0.0.0:8000 --workers 1 wsgi:app
