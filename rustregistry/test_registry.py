# SPDX-FileCopyrightText: 2026 Canonique <contact@canonique.co>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests of registry.py on folders in a temporary directory; no network, no server.

    python3 -B -m unittest discover -s rustregistry
"""

import contextlib
import errno
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

import registry

HERE = pathlib.Path(__file__).resolve().parent
OWN = registry.INDEX_URL


def archive(entries):
    """A .crate from (name, content or None, tar type) entries."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name, content, kind in entries:
            member = tarfile.TarInfo(name)
            member.type = kind
            if kind == tarfile.REGTYPE:
                member.size = len(content)
                tar.addfile(member, io.BytesIO(content))
            else:
                member.linkname = (content or b"").decode()
                tar.addfile(member)
    return gzip.compress(buffer.getvalue(), mtime=0)


def manifest(name="demo", version="1.0.0", package="", rest="", publish='["canonique"]'):
    publish = f"publish = {publish}\n" if publish else ""
    return f'[package]\nname = "{name}"\nversion = "{version}"\n{publish}{package}\n{rest}\n'


def crate(name="demo", version="1.0.0", extra=(), **fields):
    text = manifest(name, version, **fields).encode()
    folder = f"{name}-{version}"
    entries = [(f"{folder}/Cargo.toml", text, tarfile.REGTYPE), (f"{folder}/src/lib.rs", b"", tarfile.REGTYPE)]
    return archive([*entries, *extra])


def own(name, requirement, more=""):
    """A dependency on this registry, as `cargo package` writes it."""
    return f'[dependencies.{name}]\nversion = "{requirement}"\nregistry-index = "{OWN}"\n{more}'


class Case(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temporary = pathlib.Path(temporary.name)
        self.root = self.temporary / "registry"
        self.run_ok("init")

    def request(self, operation, data=b"", **fields):
        return registry.execute(self.root, {"operation": operation, **fields}, data)

    def run_ok(self, operation, data=b"", **fields):
        success, lines = self.request(operation, data, **fields)
        self.assertTrue(success, lines)
        return lines

    def refused(self, data, reason, operation="publish", **fields):
        before = self.snapshot()
        success, lines = self.request(operation, data, **fields)
        self.assertFalse(success, lines)
        self.assertRegex("\n".join(lines), reason)
        self.assertEqual(self.snapshot(), before, "a refused request changed the registry")

    def snapshot(self):
        return {
            path.relative_to(self.root).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def lines(self, name):
        path = self.root / "index" / registry.index_path(name)
        return [json.loads(line) for line in path.read_text().splitlines()]

    def assert_sound(self):
        self.run_ok("check")


class Versions(unittest.TestCase):
    def test_versions_cargo_accepts(self):
        for version in ("0.0.0", "1.2.3", "1.0.0-alpha.1", "1.0.0-0.3.7", "0.1.0+libfyaml.1.0.0-rc2", "1.0.0+001"):
            registry.parse_version(version)

    def test_versions_cargo_refuses(self):
        bad = ["1", "1.2", "01.2.3", "1.02.3", "1.2.3-01", "1.2.3-", "1.2.3+", "1.2.3+a_b", "v1.2.3", "1.2.3 ",
               "1.2.3\n", "18446744073709551616.0.0", "1.2.3-a..b", "١.2.3", "1.0.0-" + "a" * 200]
        for version in bad:
            with self.subTest(version=version), self.assertRaises(registry.Refused):
                registry.parse_version(version)

    def test_requirements(self):
        table = [
            ("1.2.3", ["1.2.3", "1.9.0", "1.2.3+build"], ["1.2.2", "2.0.0", "1.3.0-alpha"]),
            ("^1.2", ["1.2.0", "1.5.0"], ["1.1.9", "2.0.0"]),
            ("0.1.0", ["0.1.0+umka.2.0.0", "0.1.9"], ["0.2.0", "0.0.9"]),
            ("^0.0.3", ["0.0.3"], ["0.0.4", "0.0.2"]),
            ("^0.0", ["0.0.9"], ["0.1.0"]),
            ("^0", ["0.9.9"], ["1.0.0"]),
            ("~1.2.3", ["1.2.3", "1.2.9"], ["1.3.0", "1.2.2"]),
            ("~1", ["1.9.0"], ["2.0.0"]),
            ("=1.2.3", ["1.2.3"], ["1.2.4"]),
            (">=1.2, <2", ["1.2.0", "1.99.0"], ["2.0.0", "1.1.0"]),
            (">1", ["2.0.0"], ["1.9.9"]),
            ("<=1.2", ["1.2.9", "0.1.0"], ["1.3.0"]),
            ("1.*", ["1.0.0", "1.9.0"], ["2.0.0"]),
            ("*", ["0.0.1", "9.0.0"], ["1.0.0-rc.1"]),
            ("1.0.0-alpha.2", ["1.0.0-alpha.2", "1.0.0-alpha.11", "1.0.0-beta", "1.0.0", "1.4.0"],
             ["1.0.0-alpha.1", "1.4.0-alpha.9"]),
        ]
        for requirement, matching, other in table:
            for version in matching:
                with self.subTest(requirement=requirement, version=version):
                    self.assertTrue(registry.requirement_matches(requirement, version))
            for version in other:
                with self.subTest(requirement=requirement, not_version=version):
                    self.assertFalse(registry.requirement_matches(requirement, version))

    def test_requirements_that_cannot_be_read(self):
        for requirement in ("", "latest", "1.2.3 || 2", ">=", "1.*.3", ">=1,", None):
            with self.subTest(requirement=requirement), self.assertRaises(registry.Refused):
                registry.parse_requirement(requirement)


class Publish(Case):
    def test_index_paths(self):
        for name, path in (("a", "1/a"), ("Ab", "2/ab"), ("abc", "3/a/abc"), ("Cargo", "ca/rg/cargo"),
                           ("fyamloxide-sys", "fy/am/fyamloxide-sys")):
            self.assertEqual(registry.index_path(name), path)

    def test_publishes_the_crate_and_its_line(self):
        data = crate("fyamloxide-sys", "0.1.0+libfyaml.1.0.0-rc2", package='links = "fyaml"\nrust-version = "1.85"')
        self.run_ok("publish", data)
        stored = self.root / "crates/fyamloxide-sys/fyamloxide-sys-0.1.0+libfyaml.1.0.0-rc2.crate"
        self.assertEqual(stored.read_bytes(), data)
        [line] = self.lines("fyamloxide-sys")
        self.assertRegex(line.pop("pubtime"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(
            line,
            {
                "name": "fyamloxide-sys",
                "vers": "0.1.0+libfyaml.1.0.0-rc2",
                "deps": [],
                "cksum": hashlib.sha256(data).hexdigest(),
                "features": {},
                "yanked": False,
                "links": "fyaml",
                "rust_version": "1.85",
                "v": 1,
            },
        )
        self.assert_sound()

    def test_dependencies_and_features(self):
        self.run_ok("publish", crate("helper", "0.2.1"))
        rest = f"""
[features]
default = ["std"]
std = []
serde = ["dep:serde"]
weak = ["serde?/derive"]

[dependencies.helper-alias]
version = "^0.2"
package = "helper"
registry-index = "{OWN}"

[dependencies.serde]
version = "1.0"
optional = true
default-features = false
features = ["std"]

[dependencies.elsewhere]
version = "2"
registry-index = "sparse+https://example.org/index/"

[build-dependencies]
cc = "1.2"

[dev-dependencies.proptest]
version = "1"
registry-index = "sparse+https://index.crates.io/"

[target.'cfg(windows)'.dependencies.winapi]
version = "0.3"

[target.x86_64-unknown-linux-gnu.build-dependencies.pkg-config]
version = "0.3"
"""
        self.run_ok("publish", crate(rest=rest))
        [line] = self.lines("demo")
        self.assertEqual(line["v"], 2)
        self.assertEqual(line["features"], {"default": ["std"], "std": []})
        self.assertEqual(line["features2"], {"serde": ["dep:serde"], "weak": ["serde?/derive"]})
        found = {entry["name"]: entry for entry in line["deps"]}
        self.assertIsNone(found["helper-alias"]["registry"])
        self.assertEqual(found["helper-alias"]["package"], "helper")
        self.assertEqual(found["serde"]["registry"], registry.CRATES_IO)
        self.assertEqual(found["proptest"]["registry"], registry.CRATES_IO)
        self.assertEqual(found["elsewhere"]["registry"], "sparse+https://example.org/index/")
        self.assertEqual(
            [found["serde"][key] for key in ("optional", "default_features", "features", "kind", "target")],
            [True, False, ["std"], "normal", None],
        )
        self.assertEqual(found["cc"]["kind"], "build")
        self.assertEqual(found["proptest"]["kind"], "dev")
        self.assertEqual(found["winapi"]["target"], "cfg(windows)")
        self.assertEqual((found["pkg-config"]["target"], found["pkg-config"]["kind"]),
                         ("x86_64-unknown-linux-gnu", "build"))
        self.assertNotIn("package", found["serde"])
        self.assert_sound()

    def test_readable_by_nginx_whatever_the_umask(self):
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        self.root = self.temporary / "strict" / "registry"
        self.run_ok("init")
        self.run_ok("publish", crate())
        for path in [self.root, *self.root.rglob("*")]:
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode, 0o755 if path.is_dir() else 0o644, path)
        self.assert_sound()

    def test_the_crate_is_in_place_before_its_line(self):
        written = []
        real = registry.atomic_write

        def record(root, path, data):
            written.append(path.relative_to(root).parts[0])
            real(root, path, data)

        with mock.patch.object(registry, "atomic_write", record):
            self.run_ok("publish", crate())
        self.assertEqual(written, ["crates", "index"])

    def test_dry_run_changes_nothing(self):
        before = sorted(self.root.rglob("*")), self.snapshot()
        lines = self.run_ok("publish", crate(), dry_run=True)
        self.assertEqual((sorted(self.root.rglob("*")), self.snapshot()), before)
        self.assertIn("would write crates/demo/demo-1.0.0.crate", "\n".join(lines))
        self.assertIn('would write index/de/mo/demo: {"name":"demo"', "\n".join(lines))

    def test_needs_an_initialized_registry(self):
        self.root = self.temporary / "typo"
        success, lines = self.request("publish", crate())
        self.assertFalse(success)
        self.assertIn("run `init`", lines[0])
        self.assertFalse(self.root.exists())

    def test_init_is_repeatable_and_has_only_dl(self):
        self.assertIn("nothing changed", self.run_ok("init")[0])
        config = json.loads((self.root / "index/config.json").read_text())
        self.assertEqual(list(config), ["dl"])
        self.assertEqual(config["dl"], "https://rustregistry.canonique.co/crates/{crate}/{crate}-{version}.crate")


class Refusals(Case):
    def test_a_version_that_exists(self):
        self.run_ok("publish", crate())
        self.refused(crate(), "published already, with this content")
        self.refused(crate(package='description = "other"'), "published already, with other content")

    def test_a_version_that_differs_only_in_build_metadata(self):
        self.run_ok("publish", crate(version="0.1.0+umka.2.0.0"))
        for version in ("0.1.0+umka.2.0.1", "0.1.0"):
            self.refused(crate(version=version), "the same version")
        self.run_ok("publish", crate(version="0.1.0-rc.1"))
        self.run_ok("publish", crate(version="0.1.1+umka.2.0.0"))
        self.assert_sound()

    def test_a_name_that_differs_only_in_case_or_separator(self):
        self.run_ok("publish", crate("my-crate"))
        for name in ("my_crate", "My-Crate", "MY_CRATE"):
            self.refused(crate(name, "2.0.0"), "differs only in")
        self.run_ok("publish", crate("mycrate"))

    def test_publish_has_to_name_this_registry(self):
        for publish in (None, "false", "[]", '["crates-io"]', "true"):
            with self.subTest(publish=publish):
                self.refused(crate(publish=publish), "does not name the registry")

    def test_a_dependency_on_this_registry_has_to_be_published(self):
        data = crate(rest=own("base", "^0.2"))
        self.refused(data, "not published yet")
        self.run_ok("publish", crate("base", "0.1.0"))
        self.refused(data, "not published yet")
        self.run_ok("publish", crate("base", "0.2.0"))
        self.run_ok("yank", name="base", version="0.2.0")
        self.refused(data, "not published yet")
        self.run_ok("unyank", name="base", version="0.2.0")
        self.run_ok("publish", data)
        self.refused(crate("other", rest=own("Base", "0.2")), "not published yet")

    def test_path_and_git_dependencies(self):
        self.refused(crate(rest='[dependencies.x]\nversion = "1"\npath = "../x"'), "comes from a path")
        self.refused(crate(rest='[dependencies.x]\ngit = "https://example.org/x"'), "comes from a Git repository")
        self.refused(crate(rest='[dependencies.x]\nworkspace = true'), "keys the index cannot describe")
        self.refused(crate(rest='[dependencies.x]\nversion = "1"\nregistry = "canonique"'), "keys the index")
        self.refused(crate(rest='[dependencies.x]\nfeatures = []'), "has no version")
        self.refused(crate(rest='[dev_dependencies]\nx = "1"'), "not the one `cargo package` writes")

    def test_names_cargo_would_refuse(self):
        for name in ("1abc", "-abc", "_abc", "ab.c", "ab c", "abç", "nul", "CON", "std", "test", "fn", "a" * 65):
            with self.subTest(name=name):
                self.refused(crate(name), "not an accepted crate name")

    def test_versions_cargo_would_refuse(self):
        for version in ("1.0", "01.0.0", "1.0.0+a_b"):
            with self.subTest(version=version):
                self.refused(crate(version=version), "not a version")

    def test_archive_entries_that_leave_the_folder(self):
        for name in ("demo-1.0.0/../evil", "/etc/evil", "other/evil", "evil", "demo-1.0.0/./x", "demo-1.0.0//x",
                     "demo-1.0.0/a\\..\\b"):
            with self.subTest(name=name):
                self.refused(crate(extra=[(name, b"x", tarfile.REGTYPE)]), "folder")

    def test_archive_links_and_special_files(self):
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE):
            with self.subTest(kind=kind):
                self.refused(crate(extra=[("demo-1.0.0/link", b"/etc/passwd", kind)]), "link or a special file")

    def test_damaged_archives(self):
        good = crate()
        tar = bytearray(gzip.decompress(good))
        self.refused(crate(extra=[("demo-1.0.0/Cargo.toml", b"", tarfile.REGTYPE)]), "entry twice")
        self.refused(b"not a crate", "not a gzip")
        self.refused(b"", "cut short")
        self.refused(good[:-10], "cut short")
        self.refused(good + gzip.compress(b"more"), "data after its end")
        # The second header cannot be read: tarfile alone would stop there without a word.
        second = tar.index(b"demo-1.0.0/src/lib.rs")
        tar[second + 148 : second + 156] = b"garbage!"
        self.refused(gzip.compress(bytes(tar)), "damaged")
        self.refused(archive([("demo-1.0.0/src/lib.rs", b"", tarfile.REGTYPE)]), "no Cargo.toml")
        self.refused(archive([("demo-9.9.9/Cargo.toml", manifest().encode(), tarfile.REGTYPE)]), "top folder")

    def test_a_crate_that_is_too_large(self):
        with mock.patch.object(registry, "MAX_CRATE", 100):
            self.refused(crate(), "larger than")
        with mock.patch.object(registry, "MAX_UNPACKED", 1000):
            self.refused(crate(), "unpacks to more")


class Yank(Case):
    def setUp(self):
        super().setUp()
        for version in ("1.0.0", "1.1.0+umka.2.0.0"):
            self.run_ok("publish", crate(version=version))
        self.entry = self.root / "index/de/mo/demo"

    def test_changes_only_the_flag(self):
        before = self.entry.read_bytes().splitlines()
        self.run_ok("yank", name="demo", version="1.1.0+umka.2.0.0")
        after = self.entry.read_bytes().splitlines()
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[1], before[1].replace(b'"yanked":false', b'"yanked":true'))
        self.run_ok("unyank", name="demo", version="1.1.0")
        self.assertEqual(self.entry.read_bytes().splitlines(), before)
        self.assert_sound()

    def test_every_rewrite_gets_a_later_modification_time(self):
        # nginx's ETag is the size and the whole seconds of this time.
        seen = [int(self.entry.stat().st_mtime)]
        for operation in ("yank", "unyank", "yank", "unyank"):
            self.run_ok(operation, name="demo", version="1.0.0")
            seen.append(int(self.entry.stat().st_mtime))
        self.assertEqual(seen, sorted(set(seen)))

    def test_repeating_and_dry_run(self):
        before = self.snapshot()
        self.assertIn("would mark demo 1.0.0 yanked", self.run_ok("yank", name="demo", version="1.0.0", dry_run=True))
        self.assertEqual(self.snapshot(), before)
        self.assertIn("nothing changed", self.run_ok("unyank", name="demo", version="1.0.0")[0])
        self.assertEqual(self.snapshot(), before)

    def test_what_is_not_published(self):
        for name, version in (("demo", "2.0.0"), ("demo", "1.1.0+umka.9"), ("other", "1.0.0"), ("Demo", "1.0.0")):
            with self.subTest(name=name, version=version):
                self.refused(b"", "not published", operation="yank", name=name, version=version)
        self.refused(b"", "crate name", operation="yank", name="../../etc", version="1.0.0")


class Failures(Case):
    def setUp(self):
        super().setUp()
        self.run_ok("publish", crate())

    def test_full_disk_at_each_write(self):
        real = os.fsync
        for failing in (1, 3):  # The crate file, then the index file (the second call syncs a directory).
            with self.subTest(failing=failing):
                calls = []

                def full(descriptor, calls=calls, failing=failing):
                    calls.append(descriptor)
                    if len(calls) == failing:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    real(descriptor)

                before = self.snapshot()
                with mock.patch.object(os, "fsync", full):
                    success, lines = self.request("publish", crate(version="2.0.0"))
                self.assertFalse(success)
                self.assertIn("the disk is full", lines[0])
                self.assertEqual(self.snapshot(), before)
                self.assert_sound()
        self.run_ok("publish", crate(version="2.0.0"))

    def test_full_disk_while_yanking(self):
        before = self.snapshot()
        with mock.patch.object(os, "fsync", side_effect=OSError(errno.ENOSPC, "full")):
            success, _ = self.request("yank", name="demo", version="1.0.0")
        self.assertFalse(success)
        self.assertEqual(self.snapshot(), before)

    def test_a_failed_directory_sync_after_the_line_keeps_the_crate(self):
        real = os.fsync
        calls = []

        def fail_last(descriptor):
            calls.append(descriptor)
            if len(calls) == 4:  # The directory of the index file, after its rename.
                raise OSError(errno.EIO, "error")
            real(descriptor)

        with mock.patch.object(os, "fsync", fail_last):
            success, _ = self.request("publish", crate(version="2.0.0"))
        self.assertFalse(success)
        self.assertEqual([line["vers"] for line in self.lines("demo")], ["1.0.0", "2.0.0"])
        self.assert_sound()

    def test_a_process_killed_between_the_crate_and_the_line(self):
        data = crate(version="2.0.0")
        script = """
import os, pathlib, sys, registry
real = registry.atomic_write
def die(root, path, content):
    if path.parts[-4] == "index":
        (root / "tmp" / "half-written").write_bytes(content[:10])
        os._exit(9)
    real(root, path, content)
registry.atomic_write = die
registry.execute(sys.argv[1], {"operation": "publish"}, pathlib.Path(sys.argv[2]).read_bytes())
"""
        file = self.temporary / "demo.crate"
        file.write_bytes(data)
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.root), str(file)], cwd=HERE, timeout=60)
        self.assertEqual(result.returncode, 9)
        self.assertEqual([line["vers"] for line in self.lines("demo")], ["1.0.0"])
        success, lines = self.request("check")
        self.assertFalse(success)
        self.assertIn("demo-2.0.0.crate: no index line names it", "\n".join(lines))
        self.assertIn("tmp/half-written: left by an interrupted run", "\n".join(lines))
        # The lock went with the process, and publishing again repairs the tree.
        self.assertIn("replaces a crate file", self.run_ok("publish", data)[0])
        self.assertEqual(list((self.root / "tmp").iterdir()), [])
        self.assert_sound()

    def test_many_publishers_at_once(self):
        files = []
        for number in range(8):
            path = self.temporary / f"{number}.crate"
            # Six different versions, and the same one twice more.
            path.write_bytes(crate("busy", f"1.0.{min(number, 5)}", package=f'description = "{number}"'))
            files.append(path)
        processes = [
            subprocess.Popen(
                [sys.executable, "-B", str(HERE / "registry.py"), "publish", "--dir", str(self.root), str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for path in files
        ]
        codes = [process.wait(timeout=120) for process in processes]
        self.assertEqual(sorted(codes), [0] * 6 + [1] * 2)
        self.assertEqual(sorted(line["vers"] for line in self.lines("busy")), [f"1.0.{n}" for n in range(6)])
        self.assert_sound()

    def test_a_held_lock_is_waited_for_only_so_long(self):
        with registry.locked(self.root, exclusive=True), mock.patch.object(registry, "LOCK_WAIT_SECONDS", 0.2):
            self.refused(crate(version="2.0.0"), "holds the lock")


class Check(Case):
    def setUp(self):
        super().setUp()
        self.run_ok("publish", crate("base"))
        self.run_ok("publish", crate(rest=own("base", "1")))
        self.entry = self.root / "index/de/mo/demo"
        self.stored = self.root / "crates/demo/demo-1.0.0.crate"
        self.assert_sound()

    def problem(self, pattern):
        success, lines = self.request("check")
        self.assertFalse(success, lines)
        self.assertRegex("\n".join(lines), pattern)

    def rewrite(self, **changes):
        line = {**json.loads(self.entry.read_text()), **changes}
        self.entry.write_text(json.dumps(line) + "\n")

    def test_checksum(self):
        self.stored.write_bytes(self.stored.read_bytes() + b"x")
        self.problem("does not fit the checksum")

    def test_line_without_file(self):
        self.stored.unlink()
        self.problem("demo-1.0.0.crate is not there")

    def test_file_without_line(self):
        (self.root / "crates/demo/demo-2.0.0.crate").write_bytes(b"")
        self.problem("demo-2.0.0.crate: (mode|no index line)")

    def test_unparsable_line(self):
        self.entry.write_text(self.entry.read_text() + "{broken\n")
        self.problem("line 2: not a JSON object")
        self.refused(crate(version="3.0.0"), "is damaged: run `check`")

    def test_a_line_without_its_fields(self):
        for content in ('{"vers":"1.0.0"}\n', "[]\n"):
            with self.subTest(content=content):
                self.entry.write_text(content)
                self.refused(crate(version="3.0.0"), "is damaged: run `check`")
                self.refused(b"", "is damaged", operation="yank", name="demo", version="1.0.0")

    def test_cut_line(self):
        self.entry.write_bytes(self.entry.read_bytes()[:-1])
        self.problem("does not end with a whole line")

    def test_wrong_fields(self):
        for changes, pattern in (
            ({"cksum": "0"}, "not a SHA-256"),
            ({"yanked": "no"}, "`yanked` is missing or has the wrong type"),
            ({"v": 3}, "`v` does not fit"),
            ({"vers": "1"}, "not a version"),
            ({"name": "elsewhere"}, "does not fit the file"),
        ):
            with self.subTest(changes=changes):
                original = self.entry.read_text()
                self.rewrite(**changes)
                self.problem(pattern)
                self.entry.write_text(original)

    def test_version_twice(self):
        line = self.entry.read_text()
        self.entry.write_text(line + line.replace('"1.0.0"', '"1.0.0+again"'))
        self.problem("is there twice")

    def test_dependency_that_is_gone(self):
        (self.root / "index/ba/se/base").unlink()
        (self.root / "crates/base/base-1.0.0.crate").unlink()
        self.problem("depends on base 1, which is not there")

    def test_permissions(self):
        self.stored.chmod(0o600)
        self.problem("demo-1.0.0.crate: mode 600, not 644")
        self.stored.chmod(0o644)
        (self.root / "index/de").chmod(0o700)
        self.problem("index/de: mode 700, not 755")

    def test_links_and_strays(self):
        (self.root / "index/2").mkdir(mode=0o755)
        (self.root / "index/2/zz").symlink_to("/etc/passwd")
        self.problem("index/2/zz: neither a file nor a directory")
        (self.root / "index/2/zz").unlink()
        (self.root / "index/de/mo/demo.bak").write_text("")
        self.problem("demo.bak: (mode|does not belong)")

    def test_two_names_that_collide(self):
        self.run_ok("publish", crate("a-b"))
        clash = self.root / "index/3/a/a_b"
        clash.write_text((self.root / "index/3/a/a-b").read_text())
        self.problem("differ only in `-`/`_`")


class Nginx(unittest.TestCase):
    """The paths the tool writes and Cargo requests are the ones the server answers."""

    def setUp(self):
        text = (HERE / "nginx/rustregistry.canonique.co.conf").read_text()
        self.index, self.crates = (re.compile(pattern) for pattern in re.findall(r'location ~ "([^"]+)"', text))

    def test_index_and_crate_paths_are_served(self):
        for name in ("a", "ab", "abc", "Cargo", "fyamloxide", "fyamloxide-sys", "rumka_sys", "a-1", "x" * 64):
            self.assertRegex("/index/" + registry.index_path(name), self.index)
            self.assertRegex("/" + registry.crate_path(name, "0.1.0+libfyaml.1.0.0-rc2"), self.crates)

    def test_nothing_else_is(self):
        for path in ("/index/", "/index/fy", "/index/fy/am", "/index/fy/am/", "/index/3/a", "/index/.lock",
                     "/index/de/mo/demo.bak", "/tmp/x", "/.lock", "/crates/", "/crates/demo",
                     "/crates/demo/.hidden-1.0.0.crate"):
            self.assertFalse(self.index.search(path) or self.crates.search(path), path)


class OverSsh(Case):
    """The server side, reached through a stand-in `ssh` that runs the command it is given on this computer."""

    def setUp(self):
        super().setUp()
        self.calls = self.temporary / "calls"
        ssh = self.temporary / "bin" / "ssh"
        ssh.parent.mkdir()
        ssh.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{self.calls}"\n'
            'while [ "$1" != "--" ]; do shift; done\n'
            'echo "a login banner"\n'
            f'PATH="{self.temporary}/remote:$PATH" exec sh -c "$3"\n'
        )
        ssh.chmod(0o755)
        python = self.temporary / "remote" / "python3"
        python.parent.mkdir()
        python.symlink_to(sys.executable)
        patch = mock.patch.dict(os.environ, {"PATH": f"{ssh.parent}{os.pathsep}{os.environ['PATH']}"})
        patch.start()
        self.addCleanup(patch.stop)

    def cli(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = registry.main([*arguments, "--host", "server", "--root", str(self.root)])
        return code, output.getvalue() + errors.getvalue()

    def file(self, data):
        path = self.temporary / "upload.crate"
        path.write_bytes(data)
        return str(path)

    def test_publish_yank_and_check(self):
        path = self.file(crate(package='description = "\'; touch /tmp/never; $(false) `false` \\""'))
        code, output = self.cli("publish", path, "--dry-run")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.snapshot().keys(), {".lock", "index/config.json"})
        for arguments in (["publish", path], ["yank", "demo", "1.0.0"], ["unyank", "demo", "1.0.0"], ["check"]):
            code, output = self.cli(*arguments)
            self.assertEqual(code, 0, output)
        self.assertEqual(self.cli("publish", path)[0], 1)
        # Whatever the request holds, the command line of the remote shell is the same.
        commands = [line for line in self.calls.read_text().splitlines() if line.startswith("python3")]
        self.assertEqual(set(commands), {"python3 -I -"})

    def test_a_bad_crate_is_not_sent(self):
        code, output = self.cli("publish", self.file(crate(publish=None)))
        self.assertEqual(code, 1, output)
        self.assertFalse(self.calls.exists())

    def test_a_transfer_that_is_cut_short_runs_nothing(self):
        data = crate()
        request = {"operation": "publish", "root": str(self.root)}
        program = registry.remote_program(request, data)
        before = self.snapshot()
        last = program.rstrip(b"\n").rindex(b"\n") + 1
        for length in (0, 100, len(program) // 2, last, last + 3, last + 40, len(program) - 30, len(program) - 2):
            with self.subTest(length=length):
                result = subprocess.run(
                    [sys.executable, "-I", "-"], input=program[:length], capture_output=True, timeout=60
                )
                self.assertNotIn(registry.ANSWER.encode(), result.stdout)
                self.assertEqual(self.snapshot(), before)

    def test_damaged_data_is_refused(self):
        program = registry.remote_program({"operation": "publish", "root": str(self.root)}, crate())
        head, _, tail = program.rpartition(b', "')
        damaged = head + b', "' + (b"A" if tail[:1] != b"A" else b"B") + tail[1:]
        result = subprocess.run([sys.executable, "-I", "-"], input=damaged, capture_output=True, timeout=60)
        self.assertIn(b"arrived damaged", result.stdout)

    def test_no_answer_is_not_success(self):
        reset = "#!/bin/sh\ncat >/dev/null\necho 'Connection reset' >&2\nexit 255\n"
        (self.temporary / "bin" / "ssh").write_text(reset)
        code, output = self.cli("publish", self.file(crate()))
        self.assertEqual(code, 3)
        self.assertIn("Connection reset", output)
        self.assertIn("either complete or not made", output)

    def test_an_error_from_the_server_does_not_flood_the_terminal(self):
        (self.temporary / "bin" / "ssh").write_text(
            '#!/bin/sh\ncat >/dev/null\n'
            'head -c 100000 /dev/zero | tr "\\0" x >&2\necho >&2\necho SyntaxError >&2\nexit 1\n'
        )
        code, output = self.cli("publish", self.file(crate()))
        self.assertEqual(code, 3)
        self.assertIn("SyntaxError", output)
        self.assertLess(len(output), 1000)

    def test_a_host_cannot_be_an_option(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(registry.main(["check", "--host=-oProxyCommand=false"]), 1)
        self.assertIn("not a host", errors.getvalue())
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
