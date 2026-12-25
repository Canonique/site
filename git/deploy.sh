#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Canonique <contact@canonique.co>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Installs git.canonique.co on the web server: the program that copies the repositories and its timer, git-http-backend
# behind a socket, and the nginx configuration. It can be run again; the copies are never touched. The certificate has
# to name the host before a client accepts it.
set -euo pipefail

SERVER="${SERVER:-root@91.151.88.130}"
HERE="$(cd "$(dirname "$0")" && pwd)"

python3 -B -m unittest discover -s "$HERE"
tar -C "$HERE" -c mirror.py nginx selinux systemd | ssh "$SERVER" 'set -euo pipefail
  work=$(mktemp -d); trap "rm -rf \"$work\"" EXIT; tar -x --no-same-owner -C "$work"
  for user in canonique-git canonique-git-http; do
    id -u "$user" >/dev/null 2>&1 ||
      useradd --system --shell /sbin/nologin --home-dir /nonexistent --no-create-home "$user"
  done
  label() { semanage fcontext -a -t "$1" "$2" 2>/dev/null || semanage fcontext -m -t "$1" "$2"; }
  label git_sys_content_t "/srv/canonique-git(/.*)?"
  label httpd_var_run_t "/run/canonique-git(/.*)?"
  label bin_t "/usr/local/libexec/canonique-git/mirror.py"
  label httpd_exec_t /usr/bin/fcgiwrap
  label git_script_exec_t /usr/libexec/git-core/git-http-backend
  checkmodule -M -m -o "$work/canonique_githttp.mod" "$work/selinux/canonique_githttp.te"
  semodule_package -o "$work/canonique_githttp.pp" -m "$work/canonique_githttp.mod"
  semodule -i "$work/canonique_githttp.pp"
  install -d -m 755 -o canonique-git -g canonique-git /srv/canonique-git
  install -d -m 755 /usr/local/libexec/canonique-git
  install -m 755 "$work/mirror.py" /usr/local/libexec/canonique-git/mirror.py
  install -m 644 "$work"/systemd/* /etc/systemd/system/
  conf=/etc/nginx/conf.d/git.canonique.co.conf
  [ ! -e "$conf" ] || cp -p "$conf" "$work/before.conf"
  install -m 644 "$work/nginx/git.canonique.co.conf" "$conf"
  restorecon -RF /srv/canonique-git /usr/local/libexec/canonique-git "$conf"
  restorecon -F /usr/sbin/fcgiwrap /usr/libexec/git-core/git-http-backend /etc/systemd/system/canonique-git-*
  systemctl daemon-reload
  systemctl enable --now canonique-git-mirror.timer canonique-git-http.socket
  if ! nginx -t; then
    if [ -e "$work/before.conf" ]; then cp -p "$work/before.conf" "$conf"; else rm "$conf"; fi
    echo "nginx refuses the configuration: the former one is back" >&2
    exit 1
  fi
  systemctl reload nginx'
echo "installed"
