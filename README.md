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

## Building

Built and published with [gh-pacman-repo](https://github.com/nikarh/gh-pacman-repo); its README describes
`packages.toml`, how a build is decided and the `archrepo` tool.

```bash
uv tool install git+https://github.com/nikarh/gh-pacman-repo   # or pipx install
archrepo plan                      # what needs building
archrepo build -j 4 cursor         # build it locally, into dist/<arch>/
archrepo validate --srcinfo        # check packages.toml and the recipes
```

## Workflows

- `Build and Publish Pacman Repo`: nightly, or by hand for chosen packages (`rebuild`, `replace`, `publish`,
  `max_jobs`).
- `Update Packages`: weekly, moves the packages `tools/update-packages` knows to upstream's newest release.
- `Remove Packages From Repo Releases`: takes packages out of the releases.
- `CI`: validates `packages.toml` and the recipes.

## License

GPL-3.0, see [LICENSE](./LICENSE).
