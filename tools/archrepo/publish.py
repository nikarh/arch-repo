"""Publishing package files to the repo-<arch> releases, and removing packages.

A release holds the package files, the repo database (<name>.db, .files and
their .tar.gz twins) and state.json, which records the published version and
sha256 of every package. Publishing adds the new files to the existing
database with repo-add, so only the new packages are uploaded and downloaded.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable

from . import srcinfo
from .container import Engine
from .github import GitHub

REPO_TOOLS_IMAGE = "docker.io/library/archlinux:base-devel"


def tag(arch: str) -> str:
    return f"repo-{arch}"


def db_assets(repo: str) -> list[str]:
    return [f"{repo}.db.tar.gz", f"{repo}.db", f"{repo}.files.tar.gz", f"{repo}.files"]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Decision:
    upload: list[Path] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # human-readable lines
    delete: set[str] = field(default_factory=set)  # asset names
    recorded: list[str] = field(default_factory=list)  # pkgnames whose source commits are newly recorded
    replaced: list[str] = field(default_factory=list)  # uploads that replace a file of the same version
    state: dict = field(default_factory=dict)


def decide(files: list[Path], state: dict, assets: set[str],
           keep_only_latest: Callable[[str], bool], sources: dict[str, dict[str, str]] | None = None,
           replace: bool = False) -> Decision:
    """Which built files to upload and which old assets to delete.
    A version already published is skipped; when it was published with
    different contents, it is skipped with a warning (a rebuild needs a new
    pkgrel), or with replace, uploaded in place of the published file. sources: package file name -> the source commits it was built
    from (VCS packages), recorded with the package when the versions match."""
    packages = dict(state.get("packages", {}))
    d = Decision()
    for path in sorted(files):
        f = srcinfo.parse_pkgfile(path.name)
        if f is None:
            raise ValueError(f"not a package file name: {path.name}")
        digest = sha256(path)
        prev = packages.get(f.pkgname)
        # Older state.json files recorded the name before GitHub's ':' -> '.' rename.
        prev_file = srcinfo.asset_name(prev.get("filename", "")) if prev else ""
        if prev and srcinfo.asset_name(prev["version"]) == f.version and prev_file in assets:
            if prev_file != path.name:
                # The same version in another compression (.pkg.tar.xz before
                # PKGEXT was set): publish the new file in place of the old one.
                d.delete |= {prev_file, f"{prev_file}.sig"} & assets
            elif prev["sha256"] == digest:
                d.skipped.append(f"{f.pkgname} {f.version}: unchanged")
                continue
            elif not replace:
                d.skipped.append(f"WARNING {f.pkgname} {f.version}: published with different contents, "
                                 f"not replaced (bump pkgrel, or publish --replace)")
                continue
            d.replaced.append(path.name)
        d.upload.append(path)
        packages[f.pkgname] = {"version": f.version, "sha256": digest, "filename": path.name}
        if keep_only_latest(f.pkgname):
            for name in assets:
                base = name.removesuffix(".sig")
                old = srcinfo.parse_pkgfile(base)
                if old and old.pkgname == f.pkgname and base != path.name:
                    d.delete.add(name)
    for name, commits in (sources or {}).items():
        f = srcinfo.parse_pkgfile(name)
        entry = packages.get(f.pkgname) if f else None
        if entry and srcinfo.asset_name(entry["version"]) == f.version and entry.get("commits") != commits:
            packages[f.pkgname] = {**entry, "commits": commits}
            d.recorded.append(f.pkgname)
    d.state = {**state, "packages": dict(sorted(packages.items()))}
    return d


def read_sources(dist: Path) -> dict[str, dict[str, str]]:
    """The <id>.vcs.json files the build wrote: package file -> commits."""
    out = {}
    for path in sorted(dist.glob("*.vcs.json")):
        data = json.loads(path.read_text())
        for name in data["files"]:
            out[name] = data["commits"]
    return out


class Signer:
    def __init__(self, key_b64: str, key_id: str, passphrase: str, home: Path):
        self.key_id = key_id
        self.passphrase = passphrase
        self.env = {**os.environ, "GNUPGHOME": str(home)}
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        subprocess.run(["gpg", "--batch", "--import"], input=base64.b64decode(key_b64),
                       env=self.env, check=True, capture_output=True)

    @staticmethod
    def from_env(home: Path) -> Signer | None:
        key, key_id = os.environ.get("GPG_PRIVATE_KEY_B64"), os.environ.get("GPG_KEY_ID")
        if not key or not key_id:
            return None
        return Signer(key, key_id, os.environ.get("GPG_PASSPHRASE", ""), home)

    def sign(self, path: Path) -> Path:
        """A binary detached signature, path.sig."""
        subprocess.run(["gpg", "--batch", "--yes", "--pinentry-mode", "loopback", "--passphrase-fd", "0",
                        "--local-user", self.key_id, "--detach-sign", str(path)],
                       input=self.passphrase.encode(), env=self.env, check=True, capture_output=True)
        return path.with_name(path.name + ".sig")


def repo_tool(engine: Engine | None, tool: str, directory: Path, args: list[str]) -> None:
    """Run repo-add or repo-remove on files in directory: on the host when
    pacman's tools are installed, otherwise in an Arch container."""
    if shutil.which(tool):
        subprocess.run([tool, *args], cwd=directory, check=True)
        return
    if engine is None:
        raise RuntimeError(f"{tool} is not installed and there is no container engine")
    cmd = engine.run_args("x86_64", REPO_TOOLS_IMAGE, mounts={directory: "/repo"},
                          env={"HOME": "/tmp"}, as_host_user=True, pull=True)
    subprocess.run([*cmd, "sh", "-c", f'cd /repo && exec {tool} "$@"', tool, *args], check=True)


class Release:
    """A repo-<arch> release, with its assets and state.json."""

    def __init__(self, gh: GitHub, arch: str, *, create: bool):
        self.gh = gh
        self.arch = arch
        self.tag = tag(arch)
        rel = (gh.ensure_release(self.tag, f"Pacman repo ({arch})", f"Auto-managed pacman repo assets for {arch}.")
               if create else gh.release(self.tag))
        self.exists = rel is not None
        self.release = rel or {}
        self.assets = {a["name"]: a for a in gh.assets(rel)} if rel else {}

    def state(self, tmp: Path) -> dict:
        if "state.json" not in self.assets:
            return {"packages": {}}
        data = json.loads(self.gh.download(self.assets["state.json"], tmp / "state.json").read_text())
        return data if isinstance(data.get("packages"), dict) else {"packages": {}}

    def download(self, name: str, dest_dir: Path) -> Path | None:
        if name not in self.assets:
            return None
        return self.gh.download(self.assets[name], dest_dir / name)

    def upload(self, path: Path, name: str | None = None) -> None:
        name = name or path.name
        print(f"  upload {name}", flush=True)
        self.gh.upload(self.release, path, name, self.assets)

    def delete(self, name: str) -> None:
        print(f"  delete {name}", flush=True)
        self.gh.delete_asset(self.assets.pop(name))


def _write_db_copies(repo: Path, name: str) -> None:
    # pacman downloads <name>.db; repo-add makes it a symlink, a release needs a file.
    for kind in ("db", "files"):
        link = repo / f"{name}.{kind}"
        link.unlink(missing_ok=True)
        shutil.copyfile(repo / f"{name}.{kind}.tar.gz", link)


def _upload_db(rel: Release, repo: Path, name: str, signer: Signer | None) -> None:
    """Upload the database. pacman checks <name>.db.sig, a binary detached
    signature, when the database is signed."""
    _write_db_copies(repo, name)
    for asset in db_assets(name):
        rel.upload(repo / asset)
        if signer:
            rel.upload(signer.sign(repo / asset))
        elif f"{asset}.sig" in rel.assets:
            rel.delete(f"{asset}.sig")  # a signature of the previous database would fail to verify
        if f"{asset}.asc" in rel.assets:
            rel.delete(f"{asset}.asc")  # armored signatures earlier versions uploaded; pacman ignores them


def publish(gh: GitHub, engine: Engine | None, repo_name: str, arch: str, dist: Path,
            keep_only_latest: Callable[[str], bool], *, dry_run: bool, reindex: bool, replace: bool = False) -> None:
    files = sorted(p for p in dist.glob("*.pkg.tar.*") if not p.name.endswith(".sig"))
    print(f"==> {tag(arch)}: {len(files)} package files in {dist}", flush=True)
    with tempfile.TemporaryDirectory(prefix="archrepo-publish-") as tmp_str:
        tmp = Path(tmp_str)
        rel = Release(gh, arch, create=not dry_run)
        state = rel.state(tmp)
        decision = decide(files, state, set(rel.assets), keep_only_latest, read_sources(dist), replace)
        state_changed = decision.state.get("packages") != state.get("packages", {})
        for line in decision.skipped:
            print(f"  skip {line}")
        signer = Signer.from_env(tmp / "gnupg")
        unsigned = [n for n in rel.assets if ".pkg.tar." in n and not n.endswith(".sig")
                    and f"{n}.sig" not in rel.assets and n not in decision.delete]

        if not decision.upload and not reindex and not (signer and unsigned) and not state_changed:
            print("  nothing to publish")
            return
        if dry_run:
            for p in decision.upload:
                print(f"  would {'replace' if p.name in decision.replaced else 'upload'} {p.name}")
            for name in decision.recorded:
                print(f"  would record source commits of {name}")
            for n in sorted(decision.delete):
                print(f"  would delete {n}")
            if reindex:
                print("  would rebuild the database from state.json")
            return

        repo = tmp / "repo"
        repo.mkdir()
        new = []
        for path in decision.upload:
            shutil.copy2(path, repo / path.name)
            new.append(repo / path.name)
            if signer:
                signer.sign(repo / path.name)  # before repo-add, so the db carries the signature

        if decision.upload or reindex:
            db = f"{repo_name}.db.tar.gz"
            if reindex:
                # The current file of every package, as state.json records it.
                current = {srcinfo.asset_name(e["filename"]) for e in decision.state["packages"].values()}
                current -= {p.name for p in new}
                old = [p for n in sorted(current) if (p := rel.download(n, repo))]
                for p in old:
                    rel.download(f"{p.name}.sig", repo)
                to_add = old + new
            else:
                rel.download(db, repo)
                rel.download(f"{repo_name}.files.tar.gz", repo)
                to_add = new
            repo_tool(engine, "repo-add", repo, [db, *(p.name for p in to_add)])

            for path in new:
                rel.upload(path)
                if signer:
                    rel.upload(path.with_name(path.name + ".sig"))
                elif f"{path.name}.sig" in rel.assets:
                    rel.delete(f"{path.name}.sig")  # signed the replaced file
            _upload_db(rel, repo, repo_name, signer)
            state_file = tmp / "state.out.json"
            state_file.write_text(json.dumps(decision.state, indent=2) + "\n")
            rel.upload(state_file, "state.json")
            for name in sorted(decision.delete):
                if name in rel.assets:
                    rel.delete(name)
        elif state_changed:  # only newly recorded source commits
            print(f"  record source commits of {', '.join(decision.recorded)}")
            state_file = tmp / "state.out.json"
            state_file.write_text(json.dumps(decision.state, indent=2) + "\n")
            rel.upload(state_file, "state.json")

        if signer:
            for name in unsigned:
                if name in rel.assets:
                    path = rel.download(name, tmp)
                    assert path is not None
                    rel.upload(signer.sign(path))
                    path.unlink()
    print(f"==> published {tag(arch)}", flush=True)


def remove(gh: GitHub, engine: Engine | None, repo_name: str, arches: list[str], pkgnames: list[str],
           *, dry_run: bool) -> None:
    targets = set(pkgnames)
    for arch in arches:
        rel = Release(gh, arch, create=False)
        if not rel.exists:
            continue
        with tempfile.TemporaryDirectory(prefix="archrepo-remove-") as tmp_str:
            tmp = Path(tmp_str)
            state = rel.state(tmp)
            doomed = sorted(n for n in rel.assets
                            if (f := srcinfo.parse_pkgfile(n.removesuffix(".sig"))) and f.pkgname in targets)
            in_db = sorted(targets & set(state["packages"]))
            if not doomed and not in_db:
                print(f"==> {rel.tag}: none of the packages")
                continue
            print(f"==> {rel.tag}: removing {', '.join(in_db) or '(not in the database)'}")
            if dry_run:
                for n in doomed:
                    print(f"  would delete {n}")
                continue
            if in_db:
                repo = tmp / "repo"
                repo.mkdir()
                rel.download(f"{repo_name}.db.tar.gz", repo)
                rel.download(f"{repo_name}.files.tar.gz", repo)
                repo_tool(engine, "repo-remove", repo, [f"{repo_name}.db.tar.gz", *in_db])
                _upload_db(rel, repo, repo_name, Signer.from_env(tmp / "gnupg"))
                for name in in_db:
                    del state["packages"][name]
                state_file = tmp / "state.out.json"
                state_file.write_text(json.dumps(state, indent=2) + "\n")
                rel.upload(state_file, "state.json")
            for name in doomed:
                rel.delete(name)
