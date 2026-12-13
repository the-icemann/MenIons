#!/usr/bin/env bash
# Railway runs the API and the worker in one service, so both can use the photo volume
# (the API saves and shows photos; the worker's daily clean-up deletes old ones).
# Database migrations run before this, as Railway's pre-deploy command (railway.toml), and again
# here (a no-op when already done) in case Railway was set up without railway.toml.
# If either process stops, the other is stopped too and the script exits, so Railway restarts both.
set -u

alembic upgrade head || { echo "start-railway: database migration failed" >&2; exit 1; }
python -m app.worker &
worker=$!
uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips='*' &
web=$!

stopping=0
stop_both() { kill -TERM "$worker" "$web" 2>/dev/null; }
trap 'stopping=1; stop_both' TERM INT

wait -n "$worker" "$web"
status=$?
if [ "$stopping" = 0 ]; then
    echo "start-railway: a process exited (status $status); stopping the other so Railway restarts both" >&2
    stop_both
fi
wait
[ "$stopping" = 1 ] && exit 0
exit "$status"
