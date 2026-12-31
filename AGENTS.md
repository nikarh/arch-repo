# arch-repo

Recipes for the packages I use, built and published by GitHub Actions as a pacman repository in GitHub Releases.
`README.md` is for whoever uses the repository; this is for agents changing it.

## Build the package here before you push

A push to `main` starts CI, and a recipe that only fails there costs a run and a round trip. So build it on this machine
first, in `packages/<id>`:

```sh
makepkg -f                # the real build: it downloads the source, so a moved URL or a wrong checksum shows here
makepkg --printsrcinfo > .SRCINFO
```

`makepkg -f` catches what reading a PKGBUILD does not: a release that moved, a `.deb` whose name changed, a `package()`
that breaks on the files that are really there. Only push once it finishes. The same for a recipe that only packs an
upstream archive — the download and the repack are where those recipes fail.

Then run what CI runs, before pushing:

```sh
archrepo validate --srcinfo
```

`--srcinfo` is the one a version bump usually fails, and it is slow, so run it here rather than learn from CI.

## Version bumps

- Take versions and checksums from upstream, do not guess them: `curl -sL <url> | sha256sum`.
- `PKGBUILD` and `.SRCINFO` change together, and `.SRCINFO` is generated: `makepkg --printsrcinfo > .SRCINFO`. Never
  edit its `pkgver`, `source`, `noextract` or `sha256sums` by hand, and never commit only one of the two files.
- The variables in a PKGBUILD are expanded in `.SRCINFO`: a nightly's tag, a `provides = <pkg>=<version>`. Regenerate
  and read the diff — it shows what the recipe computes, which is how a wrong version scheme is caught.
- Afterwards trigger `Build and Publish Pacman Repo` for the packages that changed (`packages: "paseo,paseo-nightly"`)
  and watch it and `CI` to the end: CI validates on every push, and the build only publishes a version it has not
  published, so a failed validation means no package in the repository.

## Conventions

- One directory per package under `packages/`, its id in `packages.toml`; a directory that is not listed fails
  validation.
- `arch` for more than `x86_64`, `heavy` for a long compile, `prune` when a new version should delete the older files
  from the release. `packages.toml` documents each.
- Actions are pinned to a commit with the version in a comment; Dependabot moves `uses:` only, so a workflow that also
  runs the tool passes the same commit as `tool-ref`.