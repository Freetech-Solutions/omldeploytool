#!/bin/sh
# OMniLeads Redis entrypoint: optional ACL when REDIS_PASSWORD is set.
# Password is written under /data (not argv). Charset: [A-Za-z0-9._~-]
#
# default stays ON: Kamailio db_redis only supports AUTH <password> (default user).
# omnileads: Python clients with REDIS_USERNAME/REDIS_PASSWORD.
set -eu

CONF=/data/redis-oml.conf

if [ -n "${REDIS_PASSWORD:-}" ]; then
  USERNAME="${REDIS_USERNAME:-omnileads}"
  {
    echo "bind 0.0.0.0"
    echo "protected-mode no"
    echo "dir /data"
    printf 'user default on >%s ~* &* +@all\n' "$REDIS_PASSWORD"
    printf 'user %s on >%s ~* &* +@all\n' "$USERNAME" "$REDIS_PASSWORD"
  } > "$CONF"
  export REDISCLI_USER="$USERNAME"
  export REDISCLI_AUTH="$REDIS_PASSWORD"
  exec redis-server "$CONF"
fi

exec redis-server --bind 0.0.0.0 --protected-mode no --dir /data
