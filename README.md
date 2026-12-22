# Canonique sites

The web sites of Canonique (canonique.co and its hosts), one directory per host.

| Host | Directory | What it is |
| --- | --- | --- |
| `storage.canonique.co` | [storage/](storage/) | Canonique's published files: license texts today |
| `schemas.canonique.co` | [schemas/](schemas/) | Canonique's JSON Schemas served at the root (such as `/coding-standards-index.json`) |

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
| `/licenses/cqn-stt-1/LICENSE.{txt,md,rst,texi,tex,odt}`, `AVIS-DE-PUBLICATION.md`, `SHA256SUMS` | `Canonique/cqn-stt-1-license` (fr-FR only) |

`<license>` is one of the Elemental Formation Licenses: `ef-hydrogen`, `ef-helium`, `ef-carbon`, `ef-nd-carbon`,
`ef-nc-carbon`, `ef-ndnc-carbon`.

To publish a new file, add or move its repository's commit in `storage/sources.txt`, then run `storage/deploy.sh`.

## License

AGPL-3.0-or-later (see [LICENSE.txt](LICENSE.txt)); Canonique's own code is also covered by the Canonique Patent
Grant 1.0, see [PATENTS.md](PATENTS.md). The published license texts keep their own license, CC BY-ND 4.0.
