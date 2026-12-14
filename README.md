# arch-repo

Arch Linux packages I use, built with GitHub Actions and published as a pacman repository in GitHub Releases
(`repo-x86_64`, `repo-aarch64`). The recipes are in `packages/`: some vendored from the AUR, some my own.

## Using the repository

Add to `/etc/pacman.conf`:

```ini
[nikarh]
Server = https://github.com/nikarh/arch-repo/releases/download/repo-$arch
```

Packages and the database are signed. Trust the key:

```bash
curl -fsSL https://raw.githubusercontent.com/nikarh/arch-repo/main/repo-signing.pub.asc | sudo pacman-key --add -
sudo pacman-key --lsign-key BA62FFDA500B760F
```

## `packages.toml`

```toml
[repo]
name = "nikarh"     # the pacman repo: nikarh.db
arch = ["x86_64"]   # default architectures

[packages]
joystickwake = {}                                # the recipe is packages/joystickwake
openscad-git = { prune = true, heavy = true }
downgrade = { arch = ["x86_64", "aarch64"] }
```

Options:
- `arch`: architectures to build for, instead of `repo.arch`. An architecture the PKGBUILD's `arch=()` excludes is
  skipped.
- `prune`: publishing a new version deletes the package's older files from the release.
- `heavy`: a long compile; in CI it gets a job of its own.
- `debug`: keep makepkg's `-debug` split packages.

Recipes may not depend on or run `bun`, `node`, `npm`, `pnpm` or `yarn`.

## `archrepo`

Builds and publishes the repository, locally and in CI. Needs Python 3.11+ and Docker or Podman; each package builds
in a clean Arch container.

```bash
./archrepo plan                      # what needs building
./archrepo build -j 4                # build it, four packages at once, into dist/<arch>/
./archrepo build --rebuild cursor    # build cursor even though its version is published
./archrepo validate --srcinfo        # check packages.toml and the recipes
./archrepo publish --dry-run         # what publishing dist/ would change
./archrepo remove foo                # take a package out of the releases
```

- A package builds when the release lacks the version in its `.SRCINFO`. A VCS package (`pkgver()`) builds when its
  git sources moved past the commits its published version was built from.
- Local dependencies (other packages here) are built first when they need it, otherwise installed from the release.
- A published version is not replaced: a rebuild needs a new `pkgrel` (or `publish --replace`).
- Signed sources are verified against the recipe's `validpgpkeys`.
- Building the other architecture locally runs under qemu (`qemu-user-static-binfmt`).

## Workflows

- `Build and Publish Pacman Repo`: nightly, or by hand for chosen packages (`rebuild`, `replace`, `publish`,
  `max_jobs`). Builds run in parallel jobs, at most 18 by default, with a compiler cache per job.
- `Remove Packages From Repo Releases`: `./archrepo remove`.
- `CI`: unit tests and `./archrepo validate --srcinfo`.
- Dependabot PRs are merged once their checks pass. If GitHub refuses `GITHUB_TOKEN` for one touching workflow files,
  add a fine-grained PAT (Contents, Pull requests and Workflows write) as the `DEPENDABOT_MERGE_TOKEN` secret.

## Your own repository

Fork this repository, replace `packages/` and `packages.toml`, and run the build workflow. To sign, set the
repository secrets `PACMAN_GPG_PRIVATE_KEY_B64` (`gpg --export-secret-keys --armor <KEY_ID> | base64 -w0`),
`PACMAN_GPG_KEY_ID` and, if the key has one, `PACMAN_GPG_PASSPHRASE`.

## License

GPL-3.0, see [LICENSE](./LICENSE).
