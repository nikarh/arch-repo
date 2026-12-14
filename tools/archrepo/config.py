"""packages.toml: the repository name, its architectures and the packages to build."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

ARCHES = ("x86_64", "aarch64")

_REPO_KEYS = {"name", "arch"}
_FLAGS = ("prune", "debug", "heavy")
_PACKAGE_KEYS = {"arch", *_FLAGS}


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Package:
    id: str
    path: Path  # the recipe: packages/<id>
    arch: tuple[str, ...]
    # Publishing a new version deletes the release's older files of the package.
    prune: bool = False
    # Keep makepkg's automatic -debug split packages.
    debug: bool = False
    # A long compile: in CI it gets a job of its own (with its build tree).
    heavy: bool = False


@dataclass(frozen=True)
class Config:
    root: Path
    name: str
    packages: tuple[Package, ...]

    def package(self, package_id: str) -> Package:
        for package in self.packages:
            if package.id == package_id:
                return package
        raise ConfigError(f"unknown package: {package_id}")

    def for_arch(self, arch: str) -> list[Package]:
        return [p for p in self.packages if arch in p.arch]


def _expect(cond: bool, message: str) -> None:
    if not cond:
        raise ConfigError(message)


def _str_list(value: object, where: str) -> tuple[str, ...]:
    _expect(
        isinstance(value, list) and all(isinstance(v, str) and v for v in value),
        f"{where} must be a list of strings",
    )
    return tuple(value)  # type: ignore[arg-type]


def load(root: Path, file: Path | None = None) -> Config:
    path = file or root / "packages.toml"
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"missing {path}") from None
    except tomllib.TOMLDecodeError as e:  # also a package listed twice
        raise ConfigError(f"{path}: {e}") from None

    _expect(set(data) <= {"repo", "packages"}, f"{path}: unknown keys {sorted(set(data) - {'repo', 'packages'})}")

    repo = data.get("repo")
    _expect(isinstance(repo, dict), "[repo] is missing")
    unknown = set(repo) - _REPO_KEYS
    _expect(not unknown, f"repo: unknown keys {sorted(unknown)}")
    name = repo.get("name")
    _expect(isinstance(name, str) and name != "", "repo.name must be a non-empty string")
    default_arch = _str_list(repo.get("arch", ["x86_64"]), "repo.arch")

    entries = data.get("packages")
    _expect(isinstance(entries, dict), "[packages] is missing")

    packages: list[Package] = []
    for pid, entry in entries.items():
        _expect(isinstance(entry, dict), f"{pid}: must be a table of options, {{}} for none")
        unknown = set(entry) - _PACKAGE_KEYS
        _expect(not unknown, f"{pid}: unknown keys {sorted(unknown)} (known: {', '.join(sorted(_PACKAGE_KEYS))})")

        arch = _str_list(entry.get("arch", list(default_arch)), f"{pid}.arch")
        bad = set(arch) - set(ARCHES)
        _expect(not bad, f"{pid}: unsupported arch {sorted(bad)} (supported: {', '.join(ARCHES)})")

        flags = {}
        for key in _FLAGS:
            value = entry.get(key, False)
            _expect(isinstance(value, bool), f"{pid}.{key} must be true or false")
            flags[key] = value

        packages.append(Package(id=pid, path=root / "packages" / pid, arch=arch, **flags))

    return Config(root=root, name=name, packages=tuple(packages))
