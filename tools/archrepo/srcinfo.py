""".SRCINFO parsing, and the facts the planner needs from it."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

PKGEXT = ".pkg.tar.zst"

_DEP_KEYS = ("depends", "makedepends", "checkdepends")
_PKGVER_FUNC = re.compile(r"^\s*(function\s+)?pkgver\s*\(\)", re.MULTILINE)


def dep_name(value: str) -> str | None:
    """The package name in a dependency string (`foo>=1.2` -> `foo`), or None
    for library and path dependencies (`libfoo.so=1-64`, `/usr/bin/sh`)."""
    name = re.split(r"[<>=:]", value, maxsplit=1)[0].strip()
    if not name or ".so" in name or "/" in name:
        return None
    return name


@dataclass
class SrcInfo:
    pkgbase: str
    base: dict[str, list[str]]
    # pkgname -> the fields its section overrides
    packages: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    @property
    def version(self) -> str:
        epoch = self.base.get("epoch", [""])[0]
        ver = f"{self.base['pkgver'][0]}-{self.base['pkgrel'][0]}"
        return f"{epoch}:{ver}" if epoch else ver

    def _field(self, pkgname: str, key: str) -> list[str]:
        section = self.packages.get(pkgname, {})
        return section[key] if key in section else self.base.get(key, [])

    def supports(self, arch: str) -> bool:
        arches = self.base.get("arch", [])
        return "any" in arches or arch in arches

    def pkgnames(self, arch: str) -> list[str]:
        out = []
        for name in self.packages:
            arches = self._field(name, "arch")
            if "any" in arches or arch in arches:
                out.append(name)
        return out

    def provides(self, pkgname: str, arch: str) -> set[str]:
        names = set()
        for key in ("provides", f"provides_{arch}"):
            for value in self._field(pkgname, key):
                if (n := dep_name(value)) is not None:
                    names.add(n)
        return names

    def depends(self, arch: str) -> set[str]:
        """Everything the build needs installed, across all split packages."""
        names = set()
        keys = [k for base in _DEP_KEYS for k in (base, f"{base}_{arch}")]
        sections = [self.base, *self.packages.values()]
        for section in sections:
            for key in keys:
                for value in section.get(key, []):
                    if (n := dep_name(value)) is not None:
                        names.add(n)
        return names

    def filename(self, pkgname: str, arch: str) -> str:
        """The release asset name of a split package's file."""
        file_arch = "any" if "any" in self._field(pkgname, "arch") else arch
        return asset_name(f"{pkgname}-{self.version}-{file_arch}{PKGEXT}")

    def filenames(self, arch: str) -> list[str]:
        return [self.filename(n, arch) for n in self.pkgnames(arch)]


def parse(text: str) -> SrcInfo:
    pkgbase = None
    base: dict[str, list[str]] = {}
    packages: dict[str, dict[str, list[str]]] = {}
    current = base
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition(" = ")
        if not sep:
            raise ValueError(f"malformed .SRCINFO line: {raw!r}")
        if key == "pkgbase":
            pkgbase = value
            current = base
        elif key == "pkgname":
            current = packages.setdefault(value, {})
        else:
            current.setdefault(key, []).append(value)
    if pkgbase is None or not packages:
        raise ValueError(".SRCINFO has no pkgbase or pkgname")
    for key in ("pkgver", "pkgrel"):
        if key not in base:
            raise ValueError(f".SRCINFO has no {key}")
    return SrcInfo(pkgbase=pkgbase, base=base, packages=packages)


def load(package_dir: Path) -> SrcInfo:
    path = package_dir / ".SRCINFO"
    try:
        return parse(path.read_text())
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from None


def has_pkgver_func(package_dir: Path) -> bool:
    """A VCS package: its version is only known after fetching its sources."""
    return bool(_PKGVER_FUNC.search((package_dir / "PKGBUILD").read_text()))


def asset_name(filename: str) -> str:
    """The name a release asset gets: GitHub turns the epoch's `:` into `.`.
    Package files are renamed to it before repo-add, so the database names
    the file pacman can actually download."""
    return filename.replace(":", ".")


_PKGFILE = re.compile(r"^(?P<name>.+)-(?P<ver>[^-]+)-(?P<rel>[^-]+)-(?P<arch>[^-]+)\.pkg\.tar\.[a-z0-9]+$")


@dataclass(frozen=True)
class PkgFile:
    filename: str
    pkgname: str
    version: str  # [epoch:]pkgver-pkgrel
    arch: str


def parse_pkgfile(filename: str) -> PkgFile | None:
    m = _PKGFILE.match(filename)
    if m is None:
        return None
    return PkgFile(filename, m["name"], f"{m['ver']}-{m['rel']}", m["arch"])
