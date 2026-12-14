"""archrepo: build and publish the pacman repo, locally and in CI."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from . import config as config_mod
from . import publish as publish_mod
from . import srcinfo, validate, vcs
from .build import Builder, Options, Outcome
from .config import ARCHES, Config, ConfigError
from .container import ContainerError, Engine, host_arch
from .github import GitHub, GitHubError, detect_repository, detect_token
from .plan import ArchPlan, PlanError, build_graph, jobs, make_plan

ROOT = Path(__file__).resolve().parents[2]




def _arches(values: list[str] | None, default: list[str]) -> list[str]:
    if not values:
        return default
    out = []
    for value in values:
        for arch in value.split(","):
            arch = arch.strip()
            if arch == "all":
                out.extend(ARCHES)
            elif arch in ARCHES:
                out.append(arch)
            else:
                raise SystemExit(f"unknown arch {arch!r} (one of {', '.join(ARCHES)}, all)")
    return list(dict.fromkeys(out))


def _packages(values: list[str], cfg: Config) -> list[str] | None:
    ids = [i.strip() for v in values for i in v.replace("\n", ",").split(",") if i.strip()]
    for pid in ids:
        cfg.package(pid)  # raises for an unknown id
    return ids or None


def _engine_or_none(preferred: str | None) -> Engine | None:
    try:
        return Engine.detect(preferred)
    except ContainerError:
        return None


def _github(require_token: bool = False) -> GitHub:
    repo = detect_repository(ROOT)
    if repo is None:
        raise SystemExit("cannot tell the GitHub repository: set GITHUB_REPOSITORY=owner/name")
    token = detect_token()
    if require_token and not token:
        raise SystemExit("a GitHub token is needed: set GH_TOKEN, or log in with gh")
    return GitHub(repo, token)


def _plans(args: argparse.Namespace, cfg: Config, arches: list[str]) -> list[tuple[ArchPlan, set[str] | None]]:
    requested = _packages(args.packages, cfg)
    gh = None if args.no_release_check else _github()
    out = []
    for arch in arches:
        published, state = None, None
        if gh is not None:
            rel = publish_mod.Release(gh, arch, create=False)
            published = set(rel.assets)
            with tempfile.TemporaryDirectory(prefix="archrepo-plan-") as tmp:
                state = rel.state(Path(tmp))
        graph = build_graph(cfg, arch)
        out.append((make_plan(graph, requested, published, with_deps=not args.no_deps, force=args.force,
                              state=state, resolver=vcs.resolve_many), published))
    return out


def _print_plan(plan: ArchPlan, file=sys.stdout) -> None:
    print(f"{plan.arch}:", file=file)
    if not plan.items:
        print("  (nothing selected)", file=file)
    width = max((len(i) for i in plan.items), default=0)
    for item in plan.items.values():
        deps = sorted(plan.graph.nodes[item.id].deps)
        suffix = f"  (needs {', '.join(deps)})" if deps else ""
        print(f"  {item.status.value:9} {item.id:{width}}  {item.reason}{suffix}", file=file)
    for pid in plan.graph.unsupported:
        print(f"  {'-':9} {pid:{width}}  PKGBUILD has no {plan.arch} in arch=()", file=file)
    units = plan.units()
    if units:
        print(f"  {len(units)} independent build units:", file=file)
        for unit in units:
            print(f"    {' -> '.join(unit)}", file=file)


def cmd_plan(args: argparse.Namespace, cfg: Config) -> int:
    plans = _plans(args, cfg, _arches(args.arch, [host_arch()]))
    if args.format == "text":
        for plan, _ in plans:
            _print_plan(plan)
        return 0
    if args.format == "json":
        print(json.dumps({plan.arch: {
            "packages": {i.id: {"status": i.status.value, "reason": i.reason,
                                "deps": sorted(plan.graph.nodes[i.id].deps)} for i in plan.items.values()},
            "units": plan.units(),
        } for plan, _ in plans}, indent=2))
        return 0
    # matrix: GitHub Actions jobs, one per build unit or at most --max-jobs
    for plan, _ in plans:
        _print_plan(plan, file=sys.stderr)
    matrix = jobs([plan for plan, _ in plans], args.max_jobs)
    print(f"{len(matrix)} jobs:", file=sys.stderr)
    for job in matrix:
        print(f"  {job.arch} [{job.cache}] {' '.join(job.packages)}", file=sys.stderr)
    include = [{"arch": j.arch, "name": j.name, "packages": " ".join(j.packages), "cache": j.cache} for j in matrix]
    print(json.dumps({"include": include}, separators=(",", ":")))
    return 0


def cmd_build(args: argparse.Namespace, cfg: Config) -> int:
    engine = Engine.detect(args.engine)
    dist = Path(args.out).resolve()
    cache_home = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "archrepo"
    cache = None if args.no_source_cache else cache_home / "sources"
    ccache = None if args.no_ccache else (Path(args.ccache).resolve() if args.ccache else cache_home / "ccache")
    repo = detect_repository(ROOT)
    arches = _arches(args.arch, [host_arch()])
    for arch in arches:
        if arch != host_arch() and not Path(f"/proc/sys/fs/binfmt_misc/qemu-{arch}").exists():
            raise SystemExit(f"building {arch} on {host_arch()} needs qemu's binfmt handler "
                             f"(on Arch: pacman -S qemu-user-static qemu-user-static-binfmt)")
    failed = False
    for plan, published in _plans(args, cfg, arches):
        _print_plan(plan)
        opts = Options(
            engine=engine, dist=dist, work=dist / ".work", logs=dist / "logs", source_cache=cache, ccache=ccache,
            jobs=args.jobs, retries=args.retries, refresh_image=args.refresh_image, keep_work=args.keep_work,
            repo_name=cfg.name,
            repo_url=f"https://github.com/{repo}/releases/download/{publish_mod.tag(plan.arch)}" if repo else None,
        )
        results = Builder(plan, opts, published).run()
        if results:
            print(f"\n{plan.arch} summary:")
            for r in results.values():
                print(f"  {r.outcome.value:8} {r.id}  {r.message}")
        failed |= any(r.outcome in (Outcome.FAILED, Outcome.BLOCKED) for r in results.values())
    return 1 if failed else 0


def _keep_only_latest(cfg: Config, arch: str):
    owner: dict[str, bool] = {}
    for package in cfg.for_arch(arch):
        info = srcinfo.load(package.path)
        for name in info.pkgnames(arch):
            owner[name] = owner[f"{name}-debug"] = package.keep_only_latest

    def lookup(pkgname: str) -> bool:
        if pkgname not in owner:
            raise SystemExit(f"{pkgname}: no package in packages.json builds it for {arch}")
        return owner[pkgname]
    return lookup


def cmd_publish(args: argparse.Namespace, cfg: Config) -> int:
    gh = _github(require_token=not args.dry_run)
    engine = _engine_or_none(args.engine)  # without one, repo-add runs on the host
    dist = Path(args.dist).resolve()
    for arch in _arches(args.arch, [a for a in ARCHES if (dist / a).is_dir()]):
        publish_mod.publish(gh, engine, cfg.name, arch, dist / arch, _keep_only_latest(cfg, arch),
                            dry_run=args.dry_run, reindex=args.reindex, replace=args.replace)
    return 0


def cmd_remove(args: argparse.Namespace, cfg: Config) -> int:
    gh = _github(require_token=not args.dry_run)
    engine = _engine_or_none(args.engine)
    names = [n.strip() for v in args.pkgnames for n in v.replace("\n", ",").split(",") if n.strip()]
    publish_mod.remove(gh, engine, cfg.name, _arches(args.arch, list(ARCHES)), names, dry_run=args.dry_run)
    return 0


def cmd_validate(args: argparse.Namespace, cfg: Config) -> int:
    errors = validate.check(cfg)
    if args.srcinfo and not errors:
        errors = validate.check_srcinfo(cfg, _engine_or_none(args.engine))
    for e in errors:
        print(f"error: {e}", file=sys.stderr)
    if not errors:
        print(f"ok: {len(cfg.packages)} packages")
    return 1 if errors else 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="archrepo", description=__doc__)
    p.add_argument("--config", type=Path, help="packages.json (default: the repo's)")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def selection(sp: argparse.ArgumentParser, arch_help: str) -> None:
        sp.add_argument("packages", nargs="*", metavar="PACKAGE",
                        help="package ids (default: all); commas also separate")
        sp.add_argument("-a", "--arch", action="append", help=arch_help)
        sp.add_argument("--force", action="store_true",
                        help="build the named packages (or all) even when their version is published")
        sp.add_argument("--no-deps", action="store_true",
                        help="do not add local dependencies; they are installed from the published repo")
        sp.add_argument("--no-release-check", action="store_true",
                        help="do not ask GitHub what is published: build everything selected")

    sp = sub.add_parser("validate", help="check packages.json and the recipes")
    sp.add_argument("--srcinfo", action="store_true", help="also check every .SRCINFO is up to date (slow)")
    sp.add_argument("--engine", help="docker or podman (default: whichever is installed)")
    sp.set_defaults(func=cmd_validate)

    sp = sub.add_parser("plan", help="show what would be built, and the parallel build units")
    selection(sp, "x86_64, aarch64 or all; repeat or comma-separate (default: this machine's)")
    sp.add_argument("--format", choices=["text", "json", "matrix"], default="text",
                    help="matrix: a GitHub Actions matrix, one job per build unit")
    sp.add_argument("--max-jobs", type=int, metavar="N",
                    help="matrix: spread the units over at most N jobs (default: one job per unit)")
    sp.set_defaults(func=cmd_plan)

    sp = sub.add_parser("build", help="build packages in containers into --out/<arch>/")
    selection(sp, "x86_64, aarch64 or all (default: this machine's; the other one runs under qemu)")
    sp.add_argument("-j", "--jobs", type=int, default=1, help="packages built at once (default: 1)")
    sp.add_argument("-o", "--out", default="dist", help="output directory (default: dist)")
    sp.add_argument("--retries", type=int, default=1, help="attempts per package (default: 1)")
    sp.add_argument("--engine", help="docker or podman (default: docker if installed, else podman)")
    sp.add_argument("--refresh-image", action="store_true", help="rebuild the builder image")
    sp.add_argument("--no-source-cache", action="store_true",
                    help="do not keep downloaded sources in ~/.cache/archrepo/sources")
    sp.add_argument("--ccache", metavar="DIR",
                    help="compiler cache directory, one subdirectory per package (default: ~/.cache/archrepo/ccache)")
    sp.add_argument("--no-ccache", action="store_true", help="build without a compiler cache")
    sp.add_argument("--keep-work", action="store_true", help="keep each package's build directory")
    sp.set_defaults(func=cmd_build)

    sp = sub.add_parser("publish", help="upload built packages to the repo-<arch> releases")
    sp.add_argument("-a", "--arch", action="append", help="default: every arch with a directory in --dist")
    sp.add_argument("--dist", default="dist", help="directory holding <arch>/ package files (default: dist)")
    sp.add_argument("--dry-run", action="store_true", help="show what would change")
    sp.add_argument("--replace", action="store_true",
                    help="publish a rebuild of an already published version in place of its file "
                         "(machines that have it installed keep their copy: pacman sees no new version)")
    sp.add_argument("--reindex", action="store_true",
                    help="rebuild the database from the files state.json records, instead of adding to it")
    sp.add_argument("--engine", help="docker or podman, for repo-add when pacman is not installed")
    sp.set_defaults(func=cmd_publish)

    sp = sub.add_parser("remove", help="remove packages from the releases and their database")
    sp.add_argument("pkgnames", nargs="+", metavar="PKGNAME", help="package names; commas also separate")
    sp.add_argument("-a", "--arch", action="append", help="default: all")
    sp.add_argument("--dry-run", action="store_true", help="show what would change")
    sp.add_argument("--engine", help="docker or podman, for repo-remove when pacman is not installed")
    sp.set_defaults(func=cmd_remove)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        cfg = config_mod.load(ROOT, args.config)
        if args.command == "build" and args.jobs < 1:
            raise SystemExit("--jobs must be at least 1")
        if args.command == "plan" and args.max_jobs is not None and args.max_jobs < 1:
            raise SystemExit("--max-jobs must be at least 1")
        return args.func(args, cfg)
    except (ConfigError, PlanError, ContainerError, GitHubError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
