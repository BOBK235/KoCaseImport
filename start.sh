#!/bin/sh
set -eu
exec gunicorn --no-control-socket --forwarded-allow-ips=127.0.0.1,::1 --bind "0.0.0.0:${PORT:-8000}" --workers "${WEB_CONCURRENCY:-2}" 'kocaseimport.app:create_app()'
