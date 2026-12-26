# SPDX-FileCopyrightText: 2026-2027 Canonique <contact@canonique.co>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Builds the tree that storage.canonique.co serves, from the repositories pinned in sources.txt.

Canonique Storage has no magic: every URL is a file in this tree; nothing is rewritten, redirected or listed, and any
other path is 404. Each license text is copied byte for byte from its repository at the pinned commit, and every
SHA256SUMS file is checked before the tree is written.

    python3 storage/build.py [OUTPUT]   (default: storage/dist)
"""
import hashlib
import pathlib
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
OUT = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "dist"
PATENT_GRANTS = ("1.0", "1.1")


def checkout(repo, commit, into):
    subprocess.run(["git", "clone", "-q", f"https://github.com/Canonique/{repo}", str(into)], check=True)
    subprocess.run(["git", "-C", str(into), "checkout", "-q", commit], check=True)


def verify_sums(directory):
    for line in (directory / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        actual = hashlib.sha256((directory / name).read_bytes()).hexdigest()
        if actual != digest:
            sys.exit(f"{directory / name}: SHA-256 mismatch")


def main():
    if OUT.exists():
        shutil.rmtree(OUT)
    with tempfile.TemporaryDirectory() as tmp:
        for line in (HERE / "sources.txt").read_text().split("\n"):
            if not line.strip():
                continue
            repo, commit = line.split()
            src = pathlib.Path(tmp) / repo
            checkout(repo, commit, src)
            if repo == "patent-grants":
                for version in PATENT_GRANTS:
                    dest = OUT / "licenses/canonique-patent-grant" / version
                    dest.mkdir(parents=True)
                    sums = []
                    for suffix in ("", "_License-PL"):
                        name = f"AdditionRef-Canonique-Patent-Grant-{version}{suffix}.txt"
                        candidate = src / name
                        if not candidate.exists():
                            continue
                        shutil.copy2(candidate, dest / name)
                        digest = hashlib.sha256((dest / name).read_bytes()).hexdigest()
                        sums.append(f"{digest}  {name}")
                    (dest / "SHA256SUMS").write_text("\n".join(sums) + "\n")
                continue
            for version_dir in sorted(p for p in src.iterdir() if p.is_dir() and p.name[0].isdigit()):
                for sub in [version_dir, *sorted(p for p in version_dir.iterdir() if p.is_dir())]:
                    verify_sums(sub)
                shutil.copytree(version_dir, OUT / "licenses" / repo / version_dir.name)
    files = sorted(p for p in OUT.rglob("*") if p.is_file())
    print(f"{len(files)} files in {OUT}")


main()
