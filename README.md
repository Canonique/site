# Canonique sites

The web sites of Canonique (canonique.co and its hosts), one directory per host.

| Host | Directory | What it is |
| --- | --- | --- |
| `storage.canonique.co` | [storage/](storage/) | Canonique's published files: license texts today |
| `schemas.canonique.co` | [schemas/](schemas/) | Canonique's JSON Schemas served at the root (such as `/coding-standards-index.json`) |
| `schemas.tazel.net` | [schemas-tazel/](schemas-tazel/) | The JSON Schemas of Tazel, taken from `schemas/` of `Canonique/tazel` |
| `rustregistry.canonique.co` | [rustregistry/](rustregistry/) | Canonique's Cargo registry: a sparse index and the crates |
| `git.canonique.co` | [git/](git/) | Read-only copies of the public repositories, for cloning when GitHub is not there |

## storage.canonique.co

Canonique Storage has no magic: every URL is a file on disk. Nothing is listed, rewritten or redirected (plain HTTP
answers ACME challenges and a `308` to HTTPS, nothing else), and any other path is `404`.

- `storage/sources.txt` pins each source repository to a commit.
- `storage/build.py` builds the tree from those commits into `storage/dist/`, copying every file byte for byte and
  checking every `SHA256SUMS`.
- `storage/nginx/storage.canonique.co.conf` is the server configuration.
- `storage/deploy.sh` builds, publishes the tree to `/srv/canonique-storage` with one atomic rename (the previous tree
  stays as `/srv/canonique-storage.previous`) and reloads nginx.

| Path | Source |
| --- | --- |
| `/licenses/<license>/1.0/LICENSE-1.0.{txt,md,rst,texi,tex,odt}`, `SHA256SUMS` | `Canonique/<license>` (en-US, canonical) |
| `/licenses/<license>/1.0/fr-fr/…` | the same repository (fr-FR, official translation) |
| `/licenses/canonique-patent-grant/<version>/AdditionRef-Canonique-Patent-Grant-<version>.txt` (1.0, 1.1), `SHA256SUMS` | `Canonique/patent-grants` |

`<license>` is one of the Elemental Formation Licenses: `ef-hydrogen`, `ef-helium`, `ef-carbon`, `ef-nd-carbon`,
`ef-nc-carbon`, `ef-ndnc-carbon`.

To publish a new file, add or move its repository's commit in `storage/sources.txt`, then run `storage/deploy.sh`.

## rustregistry.canonique.co

Canonique's Cargo registry is a tree of files in `/srv/rustregistry` that nginx serves as it is. There is no web API:
no `cargo publish`, no `cargo login`. Any other path, `/` included, is `404`.

| Path | What it is |
| --- | --- |
| `/index/` | the [sparse index](https://doc.rust-lang.org/cargo/reference/registry-index.html); `config.json` has `dl` only. Clients and Cloudflare revalidate it at every use |
| `/crates/<name>/<name>-<version>.crate` | the crates, cached for ever: a published version never changes |

To depend on a crate of the registry, add it to `.cargo/config.toml` and name it in the dependency:

```toml
[registries.canonique]
index = "sparse+https://rustregistry.canonique.co/index/"
```

```toml
[dependencies]
fyamloxide = { version = "0.1", registry = "canonique" }
```

### Publishing

Publishing takes SSH access to the server. The crate's `Cargo.toml` needs `publish = ["canonique"]`, and each of its
dependencies on this registry has to be published first. Package it, look at what would change, then send it:

```sh
cargo package -p fyamloxide-sys   # writes target/package/<name>-<version>.crate
python3 rustregistry/registry.py publish "target/package/fyamloxide-sys-<version>.crate" --dry-run
python3 rustregistry/registry.py publish "target/package/fyamloxide-sys-<version>.crate"
```

`cargo package` of a crate that depends on another of the same workspace works once that one is published, so
publish `-sys` crates before the crates above them.

| Command | What it does |
| --- | --- |
| `registry.py publish FILE.crate` | checks the crate and adds it: the file first, then the index line |
| `registry.py yank NAME VERSION` | keeps new builds from choosing a version; existing `Cargo.lock` files still work |
| `registry.py unyank NAME VERSION` | takes a yank back |
| `registry.py check` | checks the whole tree: index lines, checksums, files without a line and lines without a file, modes |
| `registry.py init` | creates an empty registry, or writes its `config.json` again |

`--dry-run` shows what `publish`, `yank`, `unyank` and `init` would change. `--host` (default: `$SERVER`, else the web
server) picks the server and `--dir` works on a local folder. The tool sends itself and the crate over the standard
input of `ssh`, so nothing is installed on the server; it needs Python 3.12 or later on both sides. The exit status is
`0` when done, `1` when refused (the registry is unchanged, or `check` found problems) and `3` when the server gave no
answer: the change is then complete or not made, and `check` or `--dry-run` shows which.

There is no command that deletes. A crate that must go is yanked; removing its file and line by hand breaks every
lock file that names it.

### Server

`rustregistry/deploy.sh` creates `/srv/rustregistry` (SELinux type `httpd_sys_content_t`), installs
`rustregistry/nginx/rustregistry.canonique.co.conf` and reloads nginx. It needs the certificate of `canonique.co` to
name the host, and the per-client limits that `storage/deploy.sh` installs.

Tests, which use temporary folders only: `python3 -B -m unittest discover -s rustregistry`.

## git.canonique.co

GitHub is where development happens. This host keeps a copy of every public repository of Canonique:

```sh
git clone https://git.canonique.co/tazel
```

There are no web pages, and nothing can be pushed. `git/mirror.py` runs every ten minutes: it copies branches and tags of
what was pushed to, and everything once a day. It deletes no copy. A repository that is no longer public on GitHub is not
served any more, but its copy stays on the server, and so do commits that a removed or rewritten branch had
(`refs/kept/`, which clients do not see). To delete a copy, remove its directory in `/srv/canonique-git`.

`git/deploy.sh` runs the tests and installs all of it. The host is not behind Cloudflare's proxy: large clones do not
get through it.

## License

AGPL-3.0-or-later (see [LICENSE.txt](LICENSE.txt)); Canonique's own code is also covered by the Canonique Patent
Grant 1.0, see [PATENTS.md](PATENTS.md). The JSON Schemas are licensed under
[0BSD](LICENSES/0BSD.txt), and the published license texts keep their own license, CC BY-ND 4.0.
