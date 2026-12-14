"""Building the planned packages in containers, several at once."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from . import srcinfo
from .container import Engine
from .plan import ArchPlan, Node, Status

BUILD_SCRIPT = Path(__file__).parent / "container" / "build.sh"
SKIPPED_EXIT = 99
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"


class Outcome(StrEnum):
    BUILT = "built"
    SKIPPED = "skipped"  # a VCS package whose fetched version is already published
    FAILED = "failed"
    BLOCKED = "blocked"  # a dependency built in this run failed


@dataclass
class Result:
    id: str
    outcome: Outcome
    seconds: float = 0
    files: list[Path] = field(default_factory=list)
    message: str = ""


@dataclass
class Options:
    engine: Engine
    dist: Path  # package files go to dist/<arch>/
    work: Path  # scratch space, one directory per package
    logs: Path  # one log per package: logs/<arch>/<id>.log
    source_cache: Path | None  # SRCDEST, one directory per package
    ccache: Path | None = None  # compiler cache, one directory per package
    jobs: int = 1
    retries: int = 1
    refresh_image: bool = False
    keep_work: bool = False
    repo_name: str = ""
    repo_url: str | None = None  # the published repo for this arch


def _ccache_hits(log_path: Path) -> str:
    """ccache's hit count from a build log, as build.sh prints it."""
    hits = [line.split(":", 1)[1].split("(")[0].strip()
            for line in log_path.read_text(errors="replace").splitlines() if line.strip().startswith("Hits:")]
    return f" (ccache hits {' '.join(hits[-1].split())})" if hits else ""


def _say(message: str) -> None:
    print(message, flush=True)


def _copy_recipe(src: Path, dest: Path) -> None:
    shutil.copytree(src, dest, symlinks=True,
                    ignore=shutil.ignore_patterns("src", "pkg", "*.pkg.tar*", "*.log"))


def _link_or_copy(src: Path, dest: Path) -> None:
    try:
        os.link(src, dest)
    except OSError:
        shutil.copy2(src, dest)


class Builder:
    def __init__(self, plan: ArchPlan, opts: Options, published: set[str] | None):
        self.plan = plan
        self.opts = opts
        self.published = published
        self.arch = plan.arch
        self.out = opts.dist / self.arch
        self.results: dict[str, Result] = {}

    def _dep_files(self, pid: str) -> list[Path]:
        """Files of the local dependencies built in this run that pid needs,
        including what those need in turn."""
        needed: dict[str, set[str]] = {}
        stack = [pid]
        while stack:
            for dep, pkgnames in self.plan.graph.nodes[stack.pop()].deps.items():
                result = self.results.get(dep)
                if result is None or result.outcome != Outcome.BUILT:
                    continue  # installed from the published repo instead
                if dep not in needed:
                    stack.append(dep)
                needed.setdefault(dep, set()).update(pkgnames)
        files = []
        for dep, pkgnames in needed.items():
            for f in self.results[dep].files:
                parsed = srcinfo.parse_pkgfile(f.name)
                if parsed and parsed.pkgname in pkgnames:
                    files.append(f)
        return files

    def _run_container(self, node: Node, image: str, work: Path, log_path: Path) -> int:
        recipe, out, deps = work / "recipe", work / "out", work / "deps"
        mounts = {recipe: "/work", out: "/out", BUILD_SCRIPT: "/build.sh:ro"}
        if any(deps.iterdir()):
            mounts[deps] = "/deps:ro"
        if self.opts.source_cache:
            cache = self.opts.source_cache / node.id
            cache.mkdir(parents=True, exist_ok=True)
            mounts[cache] = "/srcdest"
        if self.opts.ccache:
            ccache = self.opts.ccache / node.id
            ccache.mkdir(parents=True, exist_ok=True)
            mounts[ccache] = "/ccache"
        if self.published is not None and self.plan.items[node.id].status == Status.CHECK:
            (work / "published").write_text("".join(f"{n}\n" for n in sorted(self.published)))
            mounts[work / "published"] = "/published:ro"
        env = {"DEBUG_PACKAGES": str(node.package.debug_packages).lower(),
               "EXTRA_DEPS": " ".join(node.package.extra_build_deps)}
        if self.opts.repo_url:
            env |= {"REPO_NAME": self.opts.repo_name, "REPO_URL": self.opts.repo_url}

        cmd = self.opts.engine.run_args(self.arch, image, mounts=mounts, env=env, as_host_user=False)
        cmd += ["/bin/bash", "/build.sh"]
        stream = self.opts.jobs == 1
        with open(log_path, "a") as log:
            log.write(f"$ {' '.join(cmd)}\n")
            log.flush()
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, text=True, errors="replace")
            assert proc.stdout is not None
            for line in proc.stdout:
                log.write(line)
                if stream:
                    sys.stdout.write(line)
                    sys.stdout.flush()  # CI timestamps each line as it arrives
            return proc.wait()

    def _check_srcinfo(self, node: Node, built: list[str]) -> str | None:
        """A non-VCS package's files must match its .SRCINFO, or the release
        check that skips published versions cannot be trusted."""
        if node.vcs:
            return None
        expected = set(node.info.filenames(self.arch))
        actual = {n for n in built if not (node.package.debug_packages and "-debug-" in n)}
        if actual != expected:
            return (f".SRCINFO is stale: built {', '.join(sorted(actual))}; "
                    f".SRCINFO says {', '.join(sorted(expected))} (run makepkg --printsrcinfo > .SRCINFO)")
        return None

    def _drop_cached_clones(self, node: Node) -> None:
        """An interrupted git clone stays in the source cache and breaks the
        next build. Downloaded files are safe (makepkg renames them into place
        once complete), so only clones are dropped after a failure."""
        if self.opts.source_cache and (cache := self.opts.source_cache / node.id).is_dir():
            for entry in cache.iterdir():
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)

    def build_one(self, node: Node, image: str) -> Result:
        started = time.monotonic()
        work = self.opts.work / self.arch / node.id
        log_path = self.opts.logs / self.arch / f"{node.id}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("")

        def done(outcome: Outcome, message: str = "", files: list[Path] | None = None) -> Result:
            if not self.opts.keep_work:
                shutil.rmtree(work, ignore_errors=True)
            return Result(node.id, outcome, time.monotonic() - started, files or [], message)

        dep_files = self._dep_files(node.id)
        rc = 1
        for attempt in range(1, self.opts.retries + 1):
            shutil.rmtree(work, ignore_errors=True)
            for d in ("out", "deps"):
                (work / d).mkdir(parents=True)
            _copy_recipe(node.package.path, work / "recipe")
            for f in dep_files:
                _link_or_copy(f, work / "deps" / f.name)
            rc = self._run_container(node, image, work, log_path)
            if rc in (0, SKIPPED_EXIT):
                break
            if attempt < self.opts.retries:
                with open(log_path, "a") as log:
                    log.write(f"\n==> attempt {attempt} failed (exit {rc}), retrying\n")

        recipe = work / "recipe"
        if rc == SKIPPED_EXIT:
            found = (recipe / ".archrepo-files").read_text().split()
            self._write_sources(node, recipe, [srcinfo.asset_name(n) for n in found])
            return done(Outcome.SKIPPED, "already published")
        if rc != 0:
            self._drop_cached_clones(node)
            return done(Outcome.FAILED, f"exit {rc}, log: {log_path}")

        built = sorted(p for p in (work / "out").iterdir() if ".pkg.tar." in p.name)
        if not built:
            return done(Outcome.FAILED, "makepkg produced no package files")
        names = [srcinfo.asset_name(p.name) for p in built]
        if (stale := self._check_srcinfo(node, names)) is not None:
            return done(Outcome.FAILED, stale)
        self.out.mkdir(parents=True, exist_ok=True)
        files = []
        for path, name in zip(built, names, strict=True):
            dest = self.out / name
            shutil.move(path, dest)
            files.append(dest)
        self._write_sources(node, recipe, names)
        return done(Outcome.BUILT, ", ".join(names) + _ccache_hits(log_path), files)

    def _write_sources(self, node: Node, recipe: Path, files: list[str]) -> None:
        """<id>.vcs.json next to the packages: the source commits a VCS
        package's files were built from, which publish records in state.json."""
        commits_file = recipe / ".archrepo-commits"
        if not node.vcs or not commits_file.exists():
            return
        commits = dict(line.split("\t", 1) for line in commits_file.read_text().splitlines() if "\t" in line)
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / f"{node.id}.vcs.json").write_text(
            json.dumps({"files": files, "commits": commits}, indent=2, sort_keys=True) + "\n")

    def run(self) -> dict[str, Result]:
        todo = self.plan.to_build()
        if not todo:
            return {}
        image = self.opts.engine.builder_image(self.arch, refresh=self.opts.refresh_image)
        todo_set = set(todo)
        deps = {pid: [d for d in self.plan.graph.nodes[pid].deps if d in todo_set] for pid in todo}
        running: dict[Future[Result], str] = {}
        started = 0

        with ThreadPoolExecutor(max_workers=self.opts.jobs) as pool:
            while len(self.results) < len(todo):
                for pid in todo:
                    if pid in self.results or pid in running.values():
                        continue
                    states = [self.results.get(d) for d in deps[pid]]
                    failed = [d for d, r in zip(deps[pid], states, strict=True)
                              if r and r.outcome in (Outcome.FAILED, Outcome.BLOCKED)]
                    if failed:
                        self.results[pid] = Result(pid, Outcome.BLOCKED, message=f"{', '.join(failed)} failed")
                        _say(f"  - {pid}: blocked, {', '.join(failed)} failed")
                        continue
                    if all(states):
                        started += 1
                        group = IN_ACTIONS and self.opts.jobs == 1
                        _say(f"{'::group::' if group else '==> '}[{started}/{len(todo)}] {self.arch} {pid}"
                             + ("" if self.opts.jobs == 1 else f" (log: {self.opts.logs / self.arch / pid}.log)"))
                        running[pool.submit(self.build_one, self.plan.graph.nodes[pid], image)] = pid
                if not running:
                    continue
                finished, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in finished:
                    pid = running.pop(future)
                    try:
                        result = future.result()
                    except Exception as e:  # noqa: BLE001 - one package must not stop the rest
                        result = Result(pid, Outcome.FAILED, message=f"{type(e).__name__}: {e}")
                    self.results[pid] = result
                    self._report(result)
        return self.results

    def _report(self, r: Result) -> None:
        if IN_ACTIONS and self.opts.jobs == 1:
            print("::endgroup::", flush=True)
        mark = {"built": "ok", "skipped": "skip", "failed": "FAIL", "blocked": "blocked"}[r.outcome.value]
        _say(f"  {mark:>7} {r.id} ({r.seconds:.0f}s) {r.message}")
        if r.outcome == Outcome.FAILED and self.opts.jobs > 1:
            log = self.opts.logs / self.arch / f"{r.id}.log"
            if log.exists():
                tail = log.read_text(errors="replace").splitlines()[-40:]
                _say("\n".join(f"      | {line}" for line in tail))
        if IN_ACTIONS and r.outcome == Outcome.FAILED:
            print(f"::error title={self.arch} {r.id}::{r.message}", flush=True)
