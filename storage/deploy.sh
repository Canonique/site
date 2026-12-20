#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026-2027 Canonique <contact@canonique.co>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Builds the storage tree and publishes it to /srv/canonique-storage on the web server, then installs the nginx
# configuration. The tree is copied beside the live one and swapped in with one rename, so a reader never sees a
# half-copied tree; the previous tree is kept as /srv/canonique-storage.previous for rollback.
set -euo pipefail

SERVER="${SERVER:-root@91.151.88.130}"
HERE="$(cd "$(dirname "$0")" && pwd)"

python3 -I "$HERE/build.py" "$HERE/dist"
rsync -a --delete "$HERE/dist/" "$SERVER:/srv/canonique-storage.next/" </dev/null
scp -q "$HERE/nginx/00-canonique-storage-limits.conf" "$SERVER:/etc/nginx/conf.d/00-canonique-storage-limits.conf" </dev/null
scp -q "$HERE/nginx/storage.canonique.co.conf" "$SERVER:/etc/nginx/conf.d/storage.canonique.co.conf" </dev/null
scp -q "$HERE/nginx/storage.canoniqueapis.com.conf" "$SERVER:/etc/nginx/conf.d/storage.canoniqueapis.com.conf" </dev/null
ssh "$SERVER" 'set -e
  chown -R root:root /srv/canonique-storage.next
  find /srv/canonique-storage.next -type d -exec chmod 755 {} +
  find /srv/canonique-storage.next -type f -exec chmod 644 {} +
  rm -rf /srv/canonique-storage.previous
  if [ -d /srv/canonique-storage ]; then mv -T /srv/canonique-storage /srv/canonique-storage.previous; fi
  mv -T /srv/canonique-storage.next /srv/canonique-storage
  restorecon -R /srv/canonique-storage
  restorecon /etc/nginx/conf.d/*.conf
  nginx -t && systemctl reload nginx' </dev/null
echo "published $(find "$HERE/dist" -type f | wc -l) files"
