#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Canonique <contact@canonique.co>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Installs rustregistry.canonique.co on the web server: the registry's folder with its SELinux label and its
# config.json, then the nginx configuration. It publishes no crate (registry.py does) and never removes one, so it is
# safe to run again. A configuration that nginx refuses is taken back, and the one before is kept as
# /etc/nginx/conf.d/rustregistry.canonique.co.conf.previous.
set -euo pipefail

SERVER="${SERVER:-root@91.151.88.130}"
HERE="$(cd "$(dirname "$0")" && pwd)"
NAME=rustregistry.canonique.co.conf

# The server block uses the zones that storage/deploy.sh installs and the certificate of canonique.co.
ssh "$SERVER" 'test -f /etc/nginx/conf.d/00-canonique-storage-limits.conf &&
  test -f /etc/letsencrypt/live/canonique.co/fullchain.pem' </dev/null || {
  echo "the storage limits or the canonique.co certificate are missing on $SERVER" >&2
  exit 1
}

# The label first, so that every file made afterwards inherits it, those moved out of tmp/ too.
ssh "$SERVER" 'set -e
  install -d -m 0755 /srv/rustregistry
  semanage fcontext -a -t httpd_sys_content_t "/srv/rustregistry(/.*)?" 2>/dev/null ||
    semanage fcontext -m -t httpd_sys_content_t "/srv/rustregistry(/.*)?"
  restorecon -R /srv/rustregistry' </dev/null

python3 -B "$HERE/registry.py" init --host "$SERVER"

scp -q "$HERE/nginx/$NAME" "$SERVER:/etc/nginx/conf.d/$NAME.next" </dev/null
ssh "$SERVER" 'set -e
  restorecon -R /srv/rustregistry
  cd /etc/nginx/conf.d
  name='"$NAME"'
  if [ -f "$name" ]; then cp -p "$name" "$name.previous"; else rm -f "$name.previous"; fi
  mv -T "$name.next" "$name"
  restorecon "$name"
  if ! nginx -t; then
    if [ -f "$name.previous" ]; then cp -p "$name.previous" "$name"; else rm "$name"; fi
    echo "nginx refused the configuration; it is not installed" >&2
    exit 1
  fi
  systemctl reload nginx' </dev/null
echo "rustregistry is installed on $SERVER"
