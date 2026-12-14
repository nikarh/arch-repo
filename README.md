# Archlinux Repository hosted in Github Releases

This is an Archlinux Repository hosted with Github Releases, that contains pre-built vendored and custom packages I personally use that are re-built nightly with Github Actions CI.

It includes:
- Vendored PKGBUILDs under `packages/`
- Custom local packages under `packages/`
- Build targets for `x86_64` and `aarch64` (with per-package arch rules)

Artifacts are published to GitHub Releases under:
- `repo-x86_64`
- `repo-aarch64`

## This repository

This repository publishes nightly prebuilt Arch packages that I personally use.
To use this repo from `pacman`, add this to `/etc/pacman.conf`:

```ini
[nikarh]
Server = https://github.com/nikarh/arch-repo/releases/download/repo-$arch
```

Pacman will then fetch:
- `nikarh.db`
- `nikarh.files`
- package files referenced in the db

To trust this repository signing key:

```bash
curl -fsSL https://raw.githubusercontent.com/nikarh/arch-repo/main/repo-signing.pub.asc | sudo pacman-key --add -
sudo pacman-key --lsign-key BA62FFDA500B760F
```

## Use it as a template to have your own Archlinux Repository

1. Fork or clone this repository.
2. Edit `packages.toml`, and replace the recipes in `packages/` with yours.
3. Enable GitHub Actions in your repo.
4. Run the `Build and Publish Pacman Repo` workflow once.
5. Add your own repo URL in `pacman.conf`.

## `archrepo`

`./archrepo` builds and publishes the repo, the same way on your machine and in CI. It needs Python 3.11+ and
Docker or Podman; every package builds in a clean Arch container.

```bash
./archrepo plan                      # what the release lacks, and the independent build units
./archrepo build -j 4                # build that, four packages at once, into dist/<arch>/
./archrepo build --force cursor      # build cursor even though its version is published
./archrepo build --no-deps sunshine  # local dependencies come from the published repo instead
./archrepo validate --srcinfo        # packages.toml, the recipes, and stale .SRCINFO files
./archrepo publish --dry-run         # what publishing dist/ would upload and delete
./archrepo remove foo bar            # take packages out of every release and its database
```

How a build is decided:
- Every package's version comes from its `.SRCINFO`, so planning needs no container. A package builds when the
  `repo-<arch>` release lacks its files, or with `--force`.
- VCS packages (a `pkgver()` function) only know their version after fetching their sources. Publishing records the
  commit of every git source in `state.json`; `plan` compares them with the remotes (`git ls-remote`, a few seconds
  for all) and skips a package whose commits and `pkgrel` are unchanged. A package without a record, or whose
  sources moved, is scheduled: the build fetches it, resolves `pkgver()`, and skips it if that version is published
  (still recording its commits).
- Selecting packages adds their local dependencies (matched by `pkgname` and `provides` in `.SRCINFO`);
  a dependency the release already has is installed from it rather than rebuilt.
- A build whose files differ from what `.SRCINFO` says fails: a stale `.SRCINFO` would break the release check.
- Signed sources are verified: a recipe's `validpgpkeys` are imported from its `keys/pgp/*.asc`, or else from
  keyserver.ubuntu.com or keys.openpgp.org, before `makepkg` runs.

Parallelism: the packages to build split into units, each a package plus the local dependencies built with it.
Units are independent. CI spreads them over at most `--max-jobs N` runners (`plan --format matrix`); locally,
`-j N` runs up to N packages at once, each starting when its dependencies have finished. Logs go to
`dist/logs/<arch>/`, downloaded sources are kept in `~/.cache/archrepo/sources/`, and compiler output in
`~/.cache/archrepo/ccache/<package>/` (`--ccache DIR`, `--no-ccache`).

Building the other architecture locally runs under qemu (`qemu-user-static-binfmt`).

Publishing adds the new files to the release's existing database with `repo-add` and records every package's
version and sha256 in the release's `state.json`. With the GPG secrets set, every package and the database get a
detached `.sig`, which pacman verifies (`nikarh.db.sig` included). A version already published
is not replaced unless `publish --replace` is given; machines that have it installed keep their copy (pacman sees no
new version), so a rebuild meant to reach them needs a new `pkgrel`.

### `packages.toml`

```toml
[repo]
name = "nikarh"
arches = ["x86_64"]

[packages]
joystickwake = {}
openscad-git = { keep_only_latest = true, heavy = true }  # comments are fine
downgrade = { arches = ["x86_64", "aarch64"] }
"openssl-1.0" = {}  # a name with a dot is quoted
```

- `repo.name`: the pacman repo name (`<name>.db`); `repo.arches`: architectures a package builds for by default
  (`x86_64`, `aarch64`).
- Every package is a key of `[packages]` (the recipe is `packages/<id>`), with a table of options, `{}` for none:
  - `arches`: overrides `repo.arches`. A package whose PKGBUILD `arch=()` excludes an architecture is skipped there.
  - `path`: the recipe directory, instead of `packages/<id>`.
  - `keep_only_latest`: publishing a new version deletes the older files of the package from the release.
  - `debug_packages`: keep makepkg's automatic `-debug` split packages (dropped by default).
  - `heavy`: a long compile. In CI its unit (it plus the local dependencies built with it) gets a job of its own; the
    other units share the remaining jobs.
  - `extra_build_deps`: packages installed before `makepkg`, for recipes missing a `makedepends`.
- Recipes may not depend on or run `bun`, `node`, `npm`, `pnpm` or `yarn`; `validate` rejects them.

### Workflows

- `Build and Publish Pacman Repo`, nightly and by hand: plan, spread the build units over at most `max_jobs` jobs
  (input, else the `MAX_BUILD_JOBS` repository variable, else 18, under the free plan's 20 concurrent jobs), then publish everything that built (also when some
  units failed). By hand it also takes `packages`, `force`, `replace` (force, then publish in place of the published files
  of the same version: `publish --replace`) and `publish` (off: the publish job is a dry run). Each job keeps a compiler cache (ccache) in
  the Actions cache; a unit lands in the same job every run, so its cache follows it.
- `Remove Packages From Repo Releases`: runs `./archrepo remove`.
- `CI`: unit tests (`tools/tests`) and `./archrepo validate --srcinfo` on every push and pull request.

### Dependabot auto-merge

`.github/workflows/dependabot-auto-merge.yml` squash-merges open Dependabot PRs once every check on the head commit (at least `Validate` and `analyze (actions)`) is green. It runs after `CI`/`CodeQL` complete and every 6 hours. Conflicting PRs are left to Dependabot, which rebases them automatically.

It uses `GITHUB_TOKEN` by default. If GitHub refuses that token for PRs touching workflow files, add a fine-grained PAT with Contents, Pull requests and Workflows write access as the `DEPENDABOT_MERGE_TOKEN` repo secret.

### Optional signing

If you want signed repo metadata, add these repo secrets:
- `PACMAN_GPG_PRIVATE_KEY_B64`
- `PACMAN_GPG_KEY_ID`
- `PACMAN_GPG_PASSPHRASE` (optional)

For consumers of your repo, they can trust your public key with:

```bash
curl -fsSL <PUBLIC_KEY_URL> | sudo pacman-key --add -
sudo pacman-key --lsign-key <KEY_ID>
```

### GPG key generation and export

Generate a dedicated key for repo signing:

```bash
gpg --full-generate-key
```

Get the key ID (long format):

```bash
gpg --list-secret-keys --keyid-format=long
```

Export secret key in base64 form for GitHub Secrets:

```bash
gpg --export-secret-keys --armor <KEY_ID> | base64 -w0
```

Set these repository secrets:
- `PACMAN_GPG_PRIVATE_KEY_B64`: output of the export command above
- `PACMAN_GPG_KEY_ID`: your key ID (example: `ABCDEF1234567890`)
- `PACMAN_GPG_PASSPHRASE`: passphrase used for the key (omit only if key has no passphrase)

### License

This project is licensed under GNU GPL v3.0. See [LICENSE](./LICENSE).
