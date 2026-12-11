#!/usr/bin/env bash
# Installs or updates the host nginx site that serves candidates' IDE over https
# (deploy/nginx/aiws-ide.conf.template). Run as root from the engine's directory:
#
#   sudo scripts/install-nginx-site.sh
#
# Reads from .env:
#   AIWS_PUBLIC_BASE_URL   https://<host> that candidates' browsers open. The site uses <host>.
#   AIWS_NGINX_SSL_FROM    Only needed the first time: an existing nginx site file whose
#                          ssl_certificate lines this host can reuse (for example one already
#                          behind the same Cloudflare zone). Copied once into
#                          /etc/nginx/snippets/aiws-ssl.conf, which you can also write by hand.
#
# The nginx config is tested before reload; if the test fails the previous site is put back.
set -euo pipefail

cd "$(dirname "$0")/.."
[ "$(id -u)" -eq 0 ] || { echo "Run as root: sudo $0" >&2; exit 1; }
[ -f .env ] || { echo ".env not found in $(pwd)" >&2; exit 1; }

env_value() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d '\r' | sed -e 's/^"//' -e 's/"$//'; }

base_url=$(env_value AIWS_PUBLIC_BASE_URL)
case "$base_url" in
  https://*) ;;
  *) echo "AIWS_PUBLIC_BASE_URL is '$base_url', not https://...; no nginx site needed." >&2; exit 0 ;;
esac
host=${base_url#https://}
host=${host%%/*}
host=${host%%:*}
[[ "$host" =~ ^[A-Za-z0-9.-]+$ ]] || { echo "Can't read a host name from AIWS_PUBLIC_BASE_URL" >&2; exit 1; }

snippet=/etc/nginx/snippets/aiws-ssl.conf
if [ ! -s "$snippet" ]; then
  from=$(env_value AIWS_NGINX_SSL_FROM)
  [ -n "$from" ] && [ -f "$from" ] || {
    echo "$snippet is missing. Set AIWS_NGINX_SSL_FROM in .env to an nginx site with the certificate" >&2
    echo "lines to reuse, or write ssl_certificate and ssl_certificate_key into $snippet yourself." >&2
    exit 1
  }
  mkdir -p "$(dirname "$snippet")"
  grep -E '^\s*(ssl_certificate|ssl_certificate_key|ssl_trusted_certificate|ssl_dhparam)\s|^\s*include\s+/etc/letsencrypt/' "$from" \
    | sed 's/^\s*//' | sort -u > "$snippet"
  grep -q '^ssl_certificate_key' "$snippet" || { rm -f "$snippet"; echo "No ssl_certificate_key in $from" >&2; exit 1; }
  echo "Wrote $snippet from $from"
fi

site=/etc/nginx/sites-available/aiws-ide.conf
backup=""
if [ -f "$site" ]; then backup=$(mktemp); cp "$site" "$backup"; fi

sed "s/__SERVER_NAME__/$host/g" deploy/nginx/aiws-ide.conf.template > "$site"
ln -sf "$site" /etc/nginx/sites-enabled/aiws-ide.conf

if nginx -t 2>&1; then
  systemctl reload nginx
  echo "nginx site for $host installed and reloaded"
  if [ -n "$backup" ]; then rm -f "$backup"; fi
else
  echo "nginx config test failed; putting the previous site back" >&2
  if [ -n "$backup" ]; then mv "$backup" "$site"; else rm -f "$site" /etc/nginx/sites-enabled/aiws-ide.conf; fi
  exit 1
fi
