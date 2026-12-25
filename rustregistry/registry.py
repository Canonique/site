#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Progmasoft <support@progmasoft.com>
# SPDX-FileCopyrightText: 2026 Canonique <contact@canonique.co>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Publishes to Canonique's Cargo registry, rustregistry.canonique.co, and checks it.

The registry is a tree of files that nginx serves as it is: a sparse index under index/ and the crates under
crates/. It has no web API, so this tool writes the files, over SSH on the server or in a local folder.

    python3 registry.py publish FILE.crate [--dry-run]
    python3 registry.py yank NAME VERSION [--dry-run]
    python3 registry.py unyank NAME VERSION [--dry-run]
    python3 registry.py check
    python3 registry.py init [--dry-run]

Every command takes --host (default: $SERVER, or the web server) with --root, or --dir for a local folder.

Over SSH the tool sends its own source and the crate on the standard input of `python3 -I -`. Nothing has to be
installed on the server, the two sides cannot be different versions, and no text of a crate reaches a shell. So this
file has to stay a single module that uses only the standard library of Python 3.12.
"""

import argparse
import base64
import contextlib
import errno
import hashlib
import io
import json
import os
import pathlib
import re
import secrets
import stat
import subprocess
import sys
import tarfile
import time
import tomllib
import zlib

# The name under which a crate's `publish` list and a consumer's configuration know this registry.
REGISTRY_NAME = "canonique"
INDEX_URL = "sparse+https://rustregistry.canonique.co/index/"
DOWNLOAD_URL = "https://rustregistry.canonique.co/crates/{crate}/{crate}-{version}.crate"
# What an index line of another registry has to call crates.io, whichever protocol the manifest named.
CRATES_IO = "https://github.com/rust-lang/crates.io-index"
CRATES_IO_ALIASES = (CRATES_IO, "sparse+https://index.crates.io")

SERVER = "root@91.151.88.130"
ROOT = "/srv/rustregistry"

# crates.io takes 10 MiB; the crates here carry C sources, so they get twice that.
MAX_CRATE = 20 * 1024 * 1024
MAX_UNPACKED = 200 * 1024 * 1024
LOCK_WAIT_SECONDS = 120
SSH_TIMEOUT_SECONDS = 600
# Marks the answer of the server side among whatever a login may print around it.
ANSWER = "rustregistry-answer: "

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
# Other registries have their own rules for names; this is only what Cargo itself asks of one.
DEPENDENCY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
VERSION = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
MAX_VERSION_LENGTH = 128
COMPARATOR = re.compile(
    r"\s*(=|>=|>|<=|<|~|\^)?\s*(0|[1-9][0-9]*|[*xX])"
    r"(?:\.(0|[1-9][0-9]*|[*xX])(?:\.(0|[1-9][0-9]*|[*xX])"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?)?)?\s*"
)

# Names that a file system or the Rust toolchain has already taken.
RESERVED_NAMES = frozenset(
    "con prn aux nul com0 com1 com2 com3 com4 com5 com6 com7 com8 com9 lpt0 lpt1 lpt2 lpt3 lpt4 lpt5 lpt6 lpt7 "
    "lpt8 lpt9 alloc core proc-macro proc_macro std test "
    "abstract as async await become box break const continue crate do dyn else enum extern false final fn for gen "
    "if impl in let loop macro match mod move mut override priv pub ref return self static struct super trait true "
    "try type typeof unsafe unsized use virtual where while yield".split()
)

DEPENDENCY_TABLES = (("dependencies", "normal"), ("build-dependencies", "build"), ("dev-dependencies", "dev"))
# Keys that Cargo still reads but never writes into a packaged manifest. Skipping one would drop dependencies from
# the index without a word.
UNNORMALIZED_TABLES = ("build_dependencies", "dev_dependencies")


class Refused(Exception):
    """A request the registry does not accept; the registry is unchanged."""


# Versions and version requirements, as the `semver` crate that Cargo uses reads them.


def parse_version(text):
    """(major, minor, patch, prerelease, build) of a SemVer 2.0.0 version."""
    match = VERSION.fullmatch(text) if isinstance(text, str) else None
    if not match or len(text) > MAX_VERSION_LENGTH or any(int(part) >= 2**64 for part in match.group(1, 2, 3)):
        raise Refused(f"not a version Cargo accepts: {text!r}")
    major, minor, patch, pre, build = match.groups()
    return int(major), int(minor), int(patch), pre or "", build or ""


def version_identity(text):
    """What makes a version unique in an index: everything but the build metadata."""
    return parse_version(text)[:4]


def prerelease_order(pre):
    """A sort key: a release follows its prereleases, numeric identifiers precede the others."""
    if not pre:
        return (1,)
    return (0, tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in pre.split(".")))


def parse_requirement(text):
    """The comparators of a version requirement, each (operator, major, minor, patch, prerelease)."""
    if not isinstance(text, str):
        raise Refused(f"not a version requirement: {text!r}")
    if text.strip() in ("*", "x", "X"):
        return []
    comparators = []
    for part in text.split(","):
        match = COMPARATOR.fullmatch(part)
        if not match or match.group(2) in "*xX":
            raise Refused(f"not a version requirement: {text!r}")
        operator, numbers, pre = match.group(1), match.group(2, 3, 4), match.group(5)
        wildcard = any(number is not None and number in "*xX" for number in numbers)
        if wildcard:
            if pre or (numbers[1] in ("*", "x", "X") and numbers[2] not in (None, "*", "x", "X")):
                raise Refused(f"not a version requirement: {text!r}")
            operator = operator or "="
        major, minor, patch = (None if number is None or number in "*xX" else int(number) for number in numbers)
        comparators.append((operator or "^", major, minor, patch, pre or ""))
    return comparators


def _equal(comparator, version):
    _, major, minor, patch, pre = comparator
    return (
        version[0] == major
        and (minor is None or version[1] == minor)
        and (patch is None or version[2] == patch)
        and version[3] == pre
    )


def _beyond(comparator, version, sign):
    """Whether the version is greater (sign 1) or less (sign -1) than the comparator."""
    _, major, minor, patch, pre = comparator
    for given, wanted in ((version[0], major), (version[1], minor), (version[2], patch)):
        if wanted is None:
            return False
        if given != wanted:
            return (given - wanted) * sign > 0
    mine, theirs = prerelease_order(version[3]), prerelease_order(pre)
    return mine > theirs if sign > 0 else mine < theirs


def _compatible(comparator, version):
    """The tilde and caret operators."""
    operator, major, minor, patch, pre = comparator
    at_least = prerelease_order(version[3]) >= prerelease_order(pre)
    if version[0] != major:
        return False
    if minor is None:
        return True
    if operator == "~":
        if version[1] != minor:
            return False
        if patch is not None and version[2] != patch:
            return version[2] > patch
        return at_least
    if patch is None:
        return version[1] >= minor if major > 0 else version[1] == minor
    if major > 0:
        if version[1] != minor:
            return version[1] > minor
        if version[2] != patch:
            return version[2] > patch
    elif minor > 0:
        if version[1] != minor:
            return False
        if version[2] != patch:
            return version[2] > patch
    elif (version[1], version[2]) != (minor, patch):
        return False
    return at_least


def requirement_matches(requirement, version_text):
    """Whether Cargo would take this version for this requirement."""
    version = parse_version(version_text)
    comparators = parse_requirement(requirement)
    for comparator in comparators:
        operator = comparator[0]
        if operator == "=":
            met = _equal(comparator, version)
        elif operator in (">", "<"):
            met = _beyond(comparator, version, 1 if operator == ">" else -1)
        elif operator in (">=", "<="):
            met = _equal(comparator, version) or _beyond(comparator, version, 1 if operator == ">=" else -1)
        else:
            met = _compatible(comparator, version)
        if not met:
            return False
    # A prerelease is only chosen when a comparator asks for a prerelease of that very version.
    return not version[3] or any(c[4] and (c[1], c[2], c[3]) == version[:3] for c in comparators)


# Names and paths.


def check_name(name):
    if not isinstance(name, str) or not NAME.fullmatch(name) or name.lower() in RESERVED_NAMES:
        raise Refused(
            f"not an accepted crate name: {name!r} (ASCII letters, digits, `-` and `_`, a letter first, "
            "at most 64 characters, no reserved word)"
        )


def check_dependency_name(name):
    """A name that goes into an index line, and for this registry into a path."""
    if not isinstance(name, str) or not DEPENDENCY_NAME.fullmatch(name):
        raise Refused(f"not a crate name: {name!r}")


def similar_name(name):
    """Names that are equal under this cannot both exist."""
    return name.lower().replace("_", "-")


def index_path(name):
    """The file of a crate in the index, relative to index/, where Cargo looks for it."""
    name = name.lower()
    if len(name) <= 2:
        return f"{len(name)}/{name}"
    if len(name) == 3:
        return f"3/{name[0]}/{name}"
    return f"{name[0:2]}/{name[2:4]}/{name}"


def crate_path(name, version):
    """The file of a crate version, relative to the registry."""
    return f"crates/{name}/{name}-{version}.crate"


def config_json():
    return (json.dumps({"dl": DOWNLOAD_URL}, indent=2) + "\n").encode()


# The .crate file.


def unpack(data):
    """The tar stream of a .crate, which is one gzip member as `cargo package` writes it."""
    if len(data) > MAX_CRATE:
        raise Refused(f"the crate is larger than {MAX_CRATE} bytes")
    gzip = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        tar = gzip.decompress(data, MAX_UNPACKED + 1)
    except zlib.error as error:
        raise Refused(f"not a gzip file: {error}") from None
    if len(tar) > MAX_UNPACKED:
        raise Refused(f"the crate unpacks to more than {MAX_UNPACKED} bytes")
    if not gzip.eof or gzip.unused_data:
        raise Refused("the gzip stream is cut short or has data after its end")
    return tar


def read_manifest(data):
    """The normalized Cargo.toml of a .crate, after checking every entry of the archive."""
    tar = unpack(data)
    folders, seen, manifests = set(), set(), {}
    try:
        with tarfile.open(fileobj=io.BytesIO(tar), mode="r:") as archive:
            for member in archive:
                path = member.name.rstrip("/") if member.isdir() else member.name
                parts = path.split("/")
                if "\\" in path or any(part in ("", ".", "..") for part in parts):
                    raise Refused(f"the archive has an entry that leaves its folder: {member.name!r}")
                if not (member.isdir() or (member.isreg() and not member.issparse())):
                    raise Refused(f"the archive has a link or a special file: {member.name!r}")
                if path in seen:
                    raise Refused(f"the archive has an entry twice: {member.name!r}")
                seen.add(path)
                folders.add(parts[0])
                if len(parts) < 2 and not member.isdir():
                    raise Refused(f"the archive has a file outside its folder: {member.name!r}")
                if parts[1:] == ["Cargo.toml"]:
                    manifests[parts[0]] = archive.extractfile(member).read()
            # tarfile ends quietly at a header it cannot read; Cargo would fail there.
            if tar[archive.offset :].strip(b"\0"):
                raise Refused("the archive is damaged")
    except tarfile.TarError as error:
        raise Refused(f"not a tar archive: {error}") from None
    if len(folders) != 1:
        raise Refused(f"the archive needs exactly one top folder, it has {sorted(folders)}")
    folder = folders.pop()
    if folder not in manifests:
        raise Refused("the archive has no Cargo.toml")
    try:
        manifest = tomllib.loads(manifests[folder].decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise Refused(f"Cargo.toml cannot be read: {error}") from None
    package = manifest.get("package")
    if not isinstance(package, dict):
        raise Refused("Cargo.toml has no [package]")
    name, version = package.get("name"), package.get("version")
    check_name(name)
    parse_version(version)
    if folder != f"{name}-{version}":
        raise Refused(f"the top folder of the archive is {folder!r}, not {name}-{version}")
    publish = package.get("publish")
    if not isinstance(publish, list) or REGISTRY_NAME not in publish:
        raise Refused(f"{name}: `publish` in Cargo.toml does not name the registry {REGISTRY_NAME!r}")
    if "cargo-features" in manifest:
        raise Refused(f"{name} uses unstable Cargo features, which the index cannot describe")
    return manifest


# The index line.


def _strings(value, what):
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise Refused(f"{what} is not a list of strings")
    return value


def dependency(name, spec, kind, target):
    """One dependency of an index line."""
    if isinstance(spec, str):
        spec = {"version": spec}
    if not isinstance(spec, dict):
        raise Refused(f"dependency {name} cannot be read")
    for key, what in (("path", "a path"), ("git", "a Git repository")):
        if key in spec:
            raise Refused(f"dependency {name} comes from {what}")
    unknown = set(spec) - {"version", "registry-index", "package", "features", "optional", "default-features"}
    if unknown:
        # Unstable or unnormalized keys change what the dependency means.
        raise Refused(f"dependency {name} has keys the index cannot describe: {', '.join(sorted(unknown))}")
    requirement = spec.get("version")
    if requirement is None:
        raise Refused(f"dependency {name} has no version")
    parse_requirement(requirement)
    registry = spec.get("registry-index", CRATES_IO)
    if not isinstance(registry, str):
        raise Refused(f"dependency {name} has a registry that is not a URL")
    if registry.rstrip("/") == INDEX_URL.rstrip("/"):
        registry = None
    elif registry.rstrip("/") in CRATES_IO_ALIASES:
        registry = CRATES_IO
    optional, default_features = spec.get("optional", False), spec.get("default-features", True)
    if not isinstance(optional, bool) or not isinstance(default_features, bool):
        raise Refused(f"dependency {name}: `optional` and `default-features` are true or false")
    entry = {
        "name": name,
        "req": requirement,
        "features": _strings(spec.get("features", []), f"the features of dependency {name}"),
        "optional": optional,
        "default_features": default_features,
        "target": target,
        "kind": kind,
        "registry": registry,
    }
    if "package" in spec:
        # A renamed dependency: `name` is what the crate calls it and `package` is the crate it is.
        entry["package"] = spec["package"]
    check_dependency_name(name)
    check_dependency_name(spec.get("package", name))
    return entry


def dependencies(manifest):
    """Every dependency, with its kind and its target."""
    targets = manifest.get("target", {})
    result = []
    for target, table in [(None, manifest), *targets.items()]:
        for key in UNNORMALIZED_TABLES:
            if key in table:
                raise Refused(f"Cargo.toml is not the one `cargo package` writes: it has `{key}`")
        for key, kind in DEPENDENCY_TABLES:
            for name, spec in table.get(key, {}).items():
                result.append(dependency(name, spec, kind, target))
    return sorted(result, key=lambda entry: (entry["name"], entry["kind"], entry["target"] or ""))


def index_line(manifest, checksum, published_at):
    """The line of the index for a version, as a dictionary in the order it is written."""
    package = manifest["package"]
    plain, extended = {}, {}
    for feature, enables in manifest.get("features", {}).items():
        _strings(enables, f"feature {feature}")
        # crates.io keeps the newer syntax apart and marks the line v2, so that an old Cargo skips the line
        # instead of failing on it.
        new_syntax = any(item.startswith("dep:") or "?/" in item for item in enables)
        (extended if new_syntax else plain)[feature] = enables
    line = {
        "name": package["name"],
        "vers": package["version"],
        "deps": dependencies(manifest),
        "cksum": checksum,
        "features": plain,
    }
    if extended:
        line["features2"] = extended
    line["yanked"] = False
    line["links"] = package.get("links")
    if "rust-version" in package:
        line["rust_version"] = package["rust-version"]
    line["v"] = 2 if extended else 1
    line["pubtime"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(published_at))
    return line


def to_json_line(line):
    return json.dumps(line, separators=(",", ":")).encode() + b"\n"


# The tree on disk.


def fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def ensure_directory(path):
    """Creates a directory that nginx can read, whatever the umask is."""
    if path.is_dir():
        return
    ensure_directory(path.parent)
    path.mkdir(exist_ok=True)
    path.chmod(0o755)
    fsync_directory(path.parent)


def atomic_write(root, path, data):
    """Puts a whole file in place with one rename: a reader sees the old file or the new one."""
    temporary = root / "tmp" / f"{os.getpid()}-{secrets.token_hex(8)}"
    try:
        with open(temporary, "xb") as file:
            file.write(data)
            file.flush()
            os.fchmod(file.fileno(), 0o644)
            # nginx makes the ETag from the size and the modification time in seconds. A yank and an unyank within
            # one second can leave both as they were, so the time of a replaced file always moves forward.
            with contextlib.suppress(FileNotFoundError):
                modified = max(int(time.time()), int(os.stat(path).st_mtime) + 1)
                os.utime(file.fileno(), (modified, modified))
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
    fsync_directory(path.parent)


@contextlib.contextmanager
def locked(root, exclusive):
    """One writer at a time; readers of the tool see no half-done change. nginx takes no lock."""
    import fcntl  # Not at the top: the computer that publishes over SSH need not have it.

    descriptor = os.open(root / ".lock", os.O_RDWR)
    try:
        operation = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(descriptor, operation)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise Refused("another publication holds the lock; try again later") from None
                time.sleep(0.1)
        yield
    finally:
        os.close(descriptor)


def require_registry(root):
    """Guards against writing into a folder that a mistyped path points to."""
    config = root / "index" / "config.json"
    if not config.is_file() or not (root / ".lock").is_file() or not (root / "tmp").is_dir():
        raise Refused(f"{root} is not a registry: run `init` first")
    if config.read_bytes() != config_json():
        raise Refused(f"{config} is not the configuration of this registry: run `init`")


def read_entry(root, name):
    """The lines of a crate in the index, each as (bytes, dictionary)."""
    path = root / "index" / index_path(name)
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return []
    try:
        lines = [(raw + b"\n", json.loads(raw)) for raw in content.split(b"\n") if raw]
        fields = {"name", "cksum", "yanked"}
        complete = all(fields <= line.keys() and isinstance(line["vers"], str) for _, line in lines)
        if not content.endswith(b"\n") or not complete:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Refused(f"{path} is damaged: run `check`") from None
    return lines


def check_new_version(root, line):
    """Refuses a version or a name that would clash with what is published."""
    name, version = line["name"], line["vers"]
    for _, _, files in os.walk(root / "index"):
        for file in files:
            if file != "config.json" and file != name.lower() and similar_name(file) == similar_name(name):
                raise Refused(f"{name} differs only in `-`/`_` or case from the published crate {file}")
    for _, published in read_entry(root, name):
        if published["name"] != name:
            raise Refused(f"{name} differs only in case from the published crate {published['name']}")
        if version_identity(published["vers"]) == version_identity(version):
            same = "with this content" if published["cksum"] == line["cksum"] else "with other content"
            raise Refused(
                f"{name} {published['vers']} is published already, {same}"
                + ("" if published["vers"] == version else f": Cargo takes {version} for the same version")
            )


def check_dependencies(root, line):
    """Every dependency on this registry has to be published already, or no consumer can resolve the crate."""
    for entry in line["deps"]:
        if entry["registry"] is not None:
            continue
        name = entry.get("package", entry["name"])
        if not any(
            published["name"] == name
            and not published["yanked"]
            and requirement_matches(entry["req"], published["vers"])
            for _, published in read_entry(root, name)
        ):
            raise Refused(
                f"{line['name']} depends on {name} {entry['req']} of this registry, which is not published yet "
                "(or is yanked): publish it first"
            )


def publish(root, data, dry_run):
    manifest = read_manifest(data)
    checksum = hashlib.sha256(data).hexdigest()
    line = index_line(manifest, checksum, time.time())
    name, version = line["name"], line["vers"]
    entry = root / "index" / index_path(name)
    crate = root / crate_path(name, version)
    require_registry(root)
    with locked(root, exclusive=not dry_run):
        check_new_version(root, line)
        check_dependencies(root, line)
        # A crate file that no line names is what an interrupted publication leaves. Nobody was told about it, so
        # this one replaces it.
        leftover = crate.exists()
        report = [f"replaces a crate file that no index line names: {crate.name}"] if leftover else []
        changes = [
            f"crates/{name}/{crate.name} ({len(data)} bytes, sha256 {checksum})",
            f"index/{index_path(name)}: {to_json_line(line).decode().rstrip()}",
        ]
        if dry_run:
            return [*report, *(f"would write {change}" for change in changes), "dry run: nothing changed"]
        remove_temporaries(root)
        ensure_directory(crate.parent)
        ensure_directory(entry.parent)
        before = b"".join(raw for raw, _ in read_entry(root, name))
        try:
            # The crate first: a line must never name a file that is not there.
            atomic_write(root, crate, data)
            atomic_write(root, entry, before + to_json_line(line))
        except BaseException:
            if not leftover and not any(old["vers"] == version for _, old in read_entry(root, name)):
                crate.unlink(missing_ok=True)
            raise
    return [*report, *(f"wrote {change}" for change in changes), f"published {name} {version}"]


def set_yanked(root, name, version, yanked, dry_run):
    check_name(name)
    wanted = version_identity(version)
    word = "yanked" if yanked else "not yanked"
    require_registry(root)
    with locked(root, exclusive=not dry_run):
        lines = read_entry(root, name)
        for number, (_, line) in enumerate(lines):
            # The version may be given without its build metadata, which is enough to name it.
            if line["name"] == name and (
                line["vers"] == version or ("+" not in version and version_identity(line["vers"]) == wanted)
            ):
                break
        else:
            raise Refused(f"{name} {version} is not published")
        if line["yanked"] == yanked:
            return [f"{name} {line['vers']} is {word} already: nothing changed"]
        if dry_run:
            return [f"would mark {name} {line['vers']} {word}", "dry run: nothing changed"]
        # Only this line is written anew; `yanked` is the one field of a published line that may change.
        lines[number] = (to_json_line({**line, "yanked": yanked}), line)
        remove_temporaries(root)
        atomic_write(root, root / "index" / index_path(name), b"".join(raw for raw, _ in lines))
    return [f"{name} {line['vers']} is now {word}"]


def remove_temporaries(root):
    """Only the holder of the exclusive lock writes here, so anything found is from an interrupted run."""
    for leftover in (root / "tmp").iterdir():
        leftover.unlink()


def initialize(root, dry_run):
    directories = [root, root / "index", root / "crates", root / "tmp"]
    missing = [f"{directory}/" for directory in directories if not directory.is_dir()]
    config = root / "index" / "config.json"
    lock = root / ".lock"
    if not lock.is_file():
        missing.append(str(lock))
    if not config.is_file() or config.read_bytes() != config_json():
        missing.append(str(config))
    if not missing:
        return [f"{root} is a registry already: nothing changed"]
    if dry_run:
        return [*(f"would write {path}" for path in missing), "dry run: nothing changed"]
    for directory in directories:
        ensure_directory(directory)
        directory.chmod(0o755)
    os.close(os.open(lock, os.O_RDWR | os.O_CREAT, 0o644))
    lock.chmod(0o644)
    with locked(root, exclusive=True):
        if not config.is_file() or config.read_bytes() != config_json():
            atomic_write(root, config, config_json())
    return [f"wrote {path}" for path in missing]


# Check.


def _walk(directory):
    """Every path below a directory, with its lstat, not following links."""
    for entry in sorted(os.scandir(directory), key=lambda entry: entry.name):
        status = entry.stat(follow_symlinks=False)
        yield pathlib.Path(entry.path), status
        if stat.S_ISDIR(status.st_mode):
            yield from _walk(entry.path)


def _line_problems(line):
    """What is wrong with the fields of an index line."""
    required = {"name": str, "vers": str, "deps": list, "cksum": str, "features": dict, "yanked": bool}
    for key, kind in required.items():
        if not isinstance(line.get(key), kind):
            return [f"`{key}` is missing or has the wrong type"]
    problems = []
    try:
        check_name(line["name"])
        parse_version(line["vers"])
        for entry in line["deps"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                return ["a dependency cannot be read"]
            check_dependency_name(entry.get("package") or entry["name"])
            parse_requirement(entry.get("req"))
            if entry.get("kind") not in (None, "normal", "build", "dev"):
                problems.append(f"dependency {entry['name']} has an unknown kind")
    except Refused as refusal:
        problems.append(str(refusal))
    if not re.fullmatch("[0-9a-f]{64}", line["cksum"]):
        problems.append("`cksum` is not a SHA-256")
    if line.get("v", 1) not in (1, 2) or ("features2" in line and line.get("v") != 2):
        problems.append("`v` does not fit the line")
    return problems


def check(root):
    """(problems, notes, number of crates, number of versions) of a whole tree."""
    problems, notes, named = [], [], set()
    entries, names = {}, {}
    require_registry(root)
    with locked(root, exclusive=False):
        root_status = os.stat(root)
        files = {}
        for path, status in [(root, root_status), *_walk(root)]:
            relative = path.relative_to(root).as_posix()
            mode = stat.S_IMODE(status.st_mode)
            if relative.startswith("tmp/"):
                notes.append(f"{relative}: left by an interrupted run; the next change removes it")
                continue
            if stat.S_ISDIR(status.st_mode):
                expected = 0o755
            elif stat.S_ISREG(status.st_mode):
                expected = 0o644
                files[relative] = path
            else:
                problems.append(f"{relative}: neither a file nor a directory")
                continue
            if mode != expected:
                problems.append(f"{relative}: mode {mode:o}, not {expected:o}")
            if status.st_uid != root_status.st_uid:
                problems.append(f"{relative}: another owner than the registry")

        for relative, path in files.items():
            top, _, rest = relative.partition("/")
            if relative in (".lock", "index/config.json") or top == "crates":
                continue
            if top != "index" or not NAME.fullmatch(path.name) or rest != index_path(path.name):
                problems.append(f"{relative}: does not belong to a registry")
                continue
            content = path.read_bytes()
            if not content.endswith(b"\n"):
                problems.append(f"{relative}: does not end with a whole line")
            lines, identities = [], set()
            for number, raw in enumerate(content.removesuffix(b"\n").split(b"\n"), 1):
                where = f"{relative}, line {number}"
                try:
                    line = json.loads(raw)
                    if not isinstance(line, dict):
                        raise ValueError
                except ValueError:
                    problems.append(f"{where}: not a JSON object")
                    continue
                wrong = _line_problems(line)
                problems.extend(f"{where}: {problem}" for problem in wrong)
                if wrong:
                    continue
                if line["name"].lower() != path.name or (lines and line["name"] != lines[0]["name"]):
                    problems.append(f"{where}: the name {line['name']} does not fit the file")
                if version_identity(line["vers"]) in identities:
                    problems.append(f"{where}: version {line['vers']} is there twice")
                identities.add(version_identity(line["vers"]))
                lines.append(line)
                crate = crate_path(line["name"], line["vers"])
                named.add(crate)
                if crate not in files:
                    problems.append(f"{where}: {crate} is not there")
                elif hashlib.sha256(files[crate].read_bytes()).hexdigest() != line["cksum"]:
                    problems.append(f"{where}: {crate} does not fit the checksum")
            entries[path.name] = lines
            names.setdefault(similar_name(path.name), []).append(path.name)

        for relative in files:
            if relative.startswith("crates/") and relative not in named:
                problems.append(f"{relative}: no index line names it")
        for clash in names.values():
            if len(clash) > 1:
                problems.append(f"names that differ only in `-`/`_`: {', '.join(clash)}")
        for lines in entries.values():
            for line in lines:
                for entry in line["deps"]:
                    wanted = entry.get("package") or entry["name"]
                    if entry.get("registry") is None and not any(
                        other["name"] == wanted and requirement_matches(entry["req"], other["vers"])
                        for other in entries.get(wanted.lower(), [])
                    ):
                        problems.append(
                            f"{line['name']} {line['vers']}: depends on {wanted} {entry['req']}, which is not there"
                        )
    return problems, notes, len(entries), sum(len(lines) for lines in entries.values())


# Running a request, here or on the server.


def execute(root, request, data):
    """Carries out one request on a tree and returns (success, lines to print)."""
    root = pathlib.Path(root)
    operation, dry_run = request["operation"], request.get("dry_run", False)
    try:
        if operation == "publish":
            return True, publish(root, data, dry_run)
        if operation in ("yank", "unyank"):
            return True, set_yanked(root, request["name"], request["version"], operation == "yank", dry_run)
        if operation == "init":
            return True, initialize(root, dry_run)
        if operation == "check":
            problems, notes, crates, versions = check(root)
            summary = f"{crates} crates, {versions} versions, {len(problems)} problems"
            return not problems, [*notes, *problems, summary]
        raise Refused(f"unknown operation {operation!r}")
    except Refused as refusal:
        return False, [f"refused: {refusal}"]
    except OSError as error:
        what = "the disk is full" if error.errno in (errno.ENOSPC, errno.EDQUOT) else str(error)
        return False, [f"failed: {what}", "run `check`; publishing again is safe"]


def serve(request_json, data_base64):
    """The server side of a request sent over SSH."""
    request = json.loads(request_json)
    data = base64.b64decode(data_base64)
    if hashlib.sha256(data).hexdigest() != request["sha256"]:
        success, lines = False, ["refused: the data arrived damaged"]
    else:
        success, lines = execute(request["root"], request, data)
    # One write at the end: a lost connection cannot stop the work between two of its steps.
    print(ANSWER + json.dumps({"success": success, "lines": lines}), flush=True)


def remote_program(request, data):
    """The program that `python3 -I -` reads on the server.

    Python compiles all of its input before running any of it, and the last line is the only one that does anything:
    a transfer that is cut short runs nothing.
    """
    source = pathlib.Path(__file__).read_text(encoding="utf-8")
    request = {**request, "sha256": hashlib.sha256(data).hexdigest()}
    encoded = base64.b64encode(data).decode("ascii")
    return f'__name__ = "rustregistry_remote"\n{source}\nserve({json.dumps(request)!r}, "{encoded}")\n'.encode()


def execute_over_ssh(host, request, data):
    if host.startswith("-"):
        raise Refused(f"not a host: {host!r}")
    command = [
        "ssh",
        "-o", "ConnectTimeout=20",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
        "--", host,
        # A fixed command: everything that varies travels on the standard input.
        "python3 -I -",
    ]
    try:
        result = subprocess.run(
            command, input=remote_program(request, data), capture_output=True, timeout=SSH_TIMEOUT_SECONDS
        )
        output = result.stdout
        # The end of what ssh said, cut short: a Python error can quote a line that holds the whole crate.
        failure = "\n".join(line[:200] for line in result.stderr.decode(errors="replace").strip().splitlines()[-4:])
    except subprocess.TimeoutExpired:
        output, failure = b"", "ssh took too long"
    for line in output.decode(errors="replace").splitlines():
        if line.startswith(ANSWER):
            answer = json.loads(line.removeprefix(ANSWER))
            return answer["success"], answer["lines"]
    raise ConnectionError(
        f"no answer from {host}: {failure or 'the connection closed'}\n"
        "The change is either complete or not made. Run the same command with --dry-run, or `check`, to see which."
    )


def parse_arguments(argv):
    where = argparse.ArgumentParser(add_help=False)
    target = where.add_mutually_exclusive_group()
    target.add_argument("--host", default=os.environ.get("SERVER") or SERVER, help="SSH destination (%(default)s)")
    target.add_argument("--dir", help="work on a registry in this local folder instead of a server")
    where.add_argument("--root", default=ROOT, help="the registry's folder on the server (%(default)s)")
    changes = argparse.ArgumentParser(add_help=False)
    changes.add_argument("--dry-run", action="store_true", help="show what would change and change nothing")

    parser = argparse.ArgumentParser(description="Publish to rustregistry.canonique.co and check it.")
    commands = parser.add_subparsers(dest="operation", required=True)
    command = commands.add_parser("publish", parents=[where, changes], help="publish a .crate")
    command.add_argument("crate", help="the file that `cargo package` wrote")
    for operation in ("yank", "unyank"):
        command = commands.add_parser(operation, parents=[where, changes], help=f"{operation} a version")
        command.add_argument("name")
        command.add_argument("version")
    commands.add_parser("check", parents=[where], help="check the whole tree")
    commands.add_parser("init", parents=[where, changes], help="create an empty registry or its config.json")
    return parser.parse_args(argv)


def main(argv=None):
    """Exit status: 0 done, 1 refused or problems found, 3 the server gave no answer."""
    arguments = parse_arguments(argv)
    request = {
        key: value
        for key, value in vars(arguments).items()
        if key in ("operation", "dry_run", "name", "version", "root")
    }
    data = b""
    try:
        if arguments.operation == "publish":
            with open(arguments.crate, "rb") as file:
                data = file.read(MAX_CRATE + 1)
        if arguments.dir is not None:
            success, lines = execute(arguments.dir, request, data)
        else:
            if data:
                # What can be judged without the registry is judged before anything is sent.
                index_line(read_manifest(data), hashlib.sha256(data).hexdigest(), time.time())
            success, lines = execute_over_ssh(arguments.host, request, data)
    except Refused as refusal:
        success, lines = False, [f"refused: {refusal}"]
    except ConnectionError as error:
        print(error, file=sys.stderr)
        return 3
    except OSError as error:
        success, lines = False, [f"failed: {error}"]
    print("\n".join(lines), file=sys.stdout if success else sys.stderr)
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
