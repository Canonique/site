#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2027 Canonique <contact@canonique.co>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Publishes the JSON Schemas of Tazel, schemas/ on the main branch of Canonique/tazel, to /srv/tazel-schemas on the web
# server and installs the nginx configuration. Swaps the directory atomically and keeps the previous tree as
# /srv/tazel-schemas.previous for rollback. TAZEL names a clone of Canonique/tazel.
set -euo pipefail

SERVER="${SERVER:-root@91.151.88.130}"
HERE="$(cd "$(dirname "$0")" && pwd)"
TAZEL="${TAZEL:-$HERE/../../tazel}"

FILES="$(mktemp -d)"
trap 'rm -rf "$FILES"' EXIT
git -C "$TAZEL" fetch -q origin main
git -C "$TAZEL" archive origin/main schemas | tar -x -C "$FILES" --strip-components=1

# Each schema says its own address.
for f in "$FILES"/*.json; do
  test "$(jq -r '."$id"' "$f")" = "https://schemas.tazel.net/$(basename "$f")"
done

rsync -a --delete "$FILES/" "$SERVER:/srv/tazel-schemas.next/" </dev/null
scp -q "$HERE/nginx/schemas.tazel.net.conf" "$SERVER:/etc/nginx/conf.d/schemas.tazel.net.conf" </dev/null
ssh "$SERVER" 'set -e
  chown -R root:root /srv/tazel-schemas.next
  find /srv/tazel-schemas.next -type d -exec chmod 755 {} +
  find /srv/tazel-schemas.next -type f -exec chmod 644 {} +
  rm -rf /srv/tazel-schemas.previous
  if [ -d /srv/tazel-schemas ]; then mv -T /srv/tazel-schemas /srv/tazel-schemas.previous; fi
  mv -T /srv/tazel-schemas.next /srv/tazel-schemas
  restorecon -R /srv/tazel-schemas
  restorecon /etc/nginx/conf.d/schemas.tazel.net.conf
  nginx -t && systemctl reload nginx' </dev/null
echo "published $(find "$FILES" -maxdepth 1 -name '*.json' | wc -l) schemas"
