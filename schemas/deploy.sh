#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026-2027 Canonique <contact@canonique.co>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Publishes Canonique JSON Schemas to /srv/canonique-schemas on the web server and installs the nginx configuration.
# Swaps the directory atomically and keeps the previous tree as /srv/canonique-schemas.previous for rollback.
set -euo pipefail

SERVER="${SERVER:-root@91.151.88.130}"
HERE="$(cd "$(dirname "$0")" && pwd)"

schemas="$(cd "$HERE/files" && find . -name '*.json' | sort)"
test -n "$schemas"
for name in $schemas; do
  # Each schema says its own address and its license.
  f="$HERE/files/$name"
  test "$(jq -r '."$id"' "$f")" = "https://schemas.canonique.co/${name#./}"
  test "$(jq -r '."$comment"' "$f")" = "SPDX-License-Identifier: 0BSD"
done

rsync -a --delete "$HERE/files/" "$SERVER:/srv/canonique-schemas.next/" </dev/null
scp -q "$HERE/nginx/schemas.canonique.co.conf" "$SERVER:/etc/nginx/conf.d/schemas.canonique.co.conf" </dev/null
ssh "$SERVER" 'set -e
  chown -R root:root /srv/canonique-schemas.next
  find /srv/canonique-schemas.next -type d -exec chmod 755 {} +
  find /srv/canonique-schemas.next -type f -exec chmod 644 {} +
  rm -rf /srv/canonique-schemas.previous
  if [ -d /srv/canonique-schemas ]; then mv -T /srv/canonique-schemas /srv/canonique-schemas.previous; fi
  mv -T /srv/canonique-schemas.next /srv/canonique-schemas
  restorecon -R /srv/canonique-schemas
  restorecon /etc/nginx/conf.d/schemas.canonique.co.conf
  nginx -t && systemctl reload nginx' </dev/null
echo "published $(wc -l <<<"$schemas") schemas"
