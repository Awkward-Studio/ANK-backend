#!/bin/sh
set -e

cd /app/ANK

export DJANGO_SETTINGS_MODULE=ANK.settings

python manage.py migrate --noinput
python manage.py collectstatic --noinput

python manage.py ensure_superuser || true

# Each replica can drain the inbox queue. The worker locks one receipt at a time.
python manage.py process_whatsapp_inbox --watch &
inbox_worker=$!
daphne -b 0.0.0.0 -p "${PORT:-8000}" ANK.asgi:application &
web_server=$!
trap 'kill "$web_server" "$inbox_worker" 2>/dev/null || true' TERM INT EXIT
wait "$web_server"
