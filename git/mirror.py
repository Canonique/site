#!/usr/bin/python3 -I
# SPDX-FileCopyrightText: 2026 Canonique <contact@canonique.co>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keeps a copy of every public repository of Canonique, for the day GitHub is not there.

Runs from canonique-git-mirror.service every ten minutes. GitHub's API names the public repositories; one that was pushed
to since the last run is fetched, and all are once a day. Branches and tags are copied, never pull requests.

It is a backup, so nothing here deletes a copy. A repository that GitHub no longer lists as public stops being served,
since it may have become private, but its copy stays on the disk. A branch or tag that was removed or rewritten, with
commits that nothing else has, is kept under refs/kept/, which clients do not see. When GitHub does not answer, all
stays as it is.
"""
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.request

OWNER = "Canonique"
ROOT = pathlib.Path(os.environ.get("MIRROR_ROOT", "/srv/canonique-git"))
FULL_FETCH = 24 * 3600
NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
# git-http-backend serves only repositories with this file.
SERVED = "git-daemon-export-ok"


def git(repository, *arguments, **options):
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True, text=True, stdout=subprocess.PIPE, timeout=900, **options,
    ).stdout


def public_repositories():
    """Name, default branch and time of the last push of each public repository."""
    found = {}
    for page in range(1, 20):
        url = f"https://api.github.com/orgs/{OWNER}/repos?type=public&per_page=100&page={page}"
        request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "canonique-git-mirror"})
        with urllib.request.urlopen(request, timeout=60) as answer:
            repositories = json.load(answer)
        for repository in repositories:
            name = repository["name"]
            if NAME.fullmatch(name) and name not in (".", "..") and not name.endswith(".git") and not repository["private"]:
                found[name] = (repository["default_branch"], repository["pushed_at"])
        if len(repositories) < 100:
            return found
    raise RuntimeError("GitHub's list of repositories does not end")


def create(repository, name):
    new = repository.with_name(repository.name + ".new")
    subprocess.run(["rm", "-rf", "--", str(new)], check=True)
    subprocess.run(["git", "init", "--quiet", "--bare", str(new)], check=True)
    for key, value in (
        ("remote.origin.url", f"https://github.com/{OWNER}/{name}.git"),
        ("remote.origin.fetch", "+refs/heads/*:refs/heads/*"),
        ("remote.origin.fetch", "+refs/tags/*:refs/tags/*"),
        ("remote.origin.tagOpt", "--no-tags"),
        ("http.receivepack", "false"),
        ("uploadpack.hideRefs", "refs/kept"),
        # A clone is served from one pack with a bitmap, so it starts sending at once.
        ("repack.writeBitmaps", "true"),
        ("gc.auto", "0"),
    ):
        git(new, "config", "--add", key, value)
    new.rename(repository)


def references(repository):
    lines = git(repository, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/tags").splitlines()
    return {name: commit for commit, name in (line.split(" ", 1) for line in lines)}


def keep_lost(repository, before, after):
    """Keeps what a removed or rewritten branch or tag had and nothing has now."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for name, commit in before.items():
        if after.get(name) == commit:
            continue
        lost = git(repository, "rev-list", "--max-count=1", commit, "--not", "--branches", "--tags").strip()
        if lost:
            git(repository, "update-ref", f"refs/kept/{stamp}/{name.removeprefix('refs/')}", commit)
            print(f"{repository.stem}: kept the former {name} at {commit[:12]}")


def update(name, branch, pushed):
    repository = ROOT / f"{name}.git"
    if not repository.is_dir():
        create(repository, name)
    state = repository / "mirrored.json"
    try:
        last = json.loads(state.read_text())
    except (OSError, ValueError):
        last = {}
    if last.get("pushed") != pushed or time.time() - last.get("at", 0) > FULL_FETCH:
        before = references(repository)
        # Not the default --prune of refs/*, which would take refs/kept: only what the two refspecs name.
        git(repository, "fetch", "--quiet", "--prune", "origin")
        after = references(repository)
        if before != after:
            keep_lost(repository, before, after)
            git(repository, "repack", "-a", "-d", "-b", "-q")
        if f"refs/heads/{branch}" in after:
            git(repository, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
        temporary = state.with_suffix(".new")
        temporary.write_text(json.dumps({"pushed": pushed, "at": int(time.time())}))
        temporary.replace(state)
    (repository / SERVED).touch()


def main():
    try:
        repositories = public_repositories()
    except Exception as error:  # whatever it is, the copies stay as they are
        sys.exit(f"GitHub's list of repositories could not be read: {error}")
    if not repositories:
        sys.exit("GitHub lists no public repository; nothing is changed")
    failed = 0
    for name, (branch, pushed) in sorted(repositories.items()):
        try:
            update(name, branch, pushed)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"{name}: {error}", file=sys.stderr)
            failed = 1
    for repository in ROOT.glob("*.git"):
        served = repository / SERVED
        if repository.stem not in repositories and served.exists():
            served.unlink()
            print(f"{repository.stem} is not public on GitHub any more: its copy is kept but not served")
    sys.exit(failed)


if __name__ == "__main__":
    main()
