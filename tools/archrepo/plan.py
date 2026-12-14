"""What to build: the dependency graph between local packages, which of them
need a build, and how the builds split into units that can run in parallel."""

from __future__ import annotations

import zlib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

from . import srcinfo
from .config import Config, Package


class PlanError(Exception):
    pass


class Status(StrEnum):
    BUILD = "build"  # the release lacks this version, or a rebuild is asked for
    CHECK = "check"  # VCS package: the build fetches it, then skips it if published
    PUBLISHED = "published"  # the release has every file of this version


@dataclass
class Node:
    package: Package
    info: srcinfo.SrcInfo
    vcs: bool
    # local package id -> the split packages of it this one needs installed
    deps: dict[str, set[str]] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.package.id


@dataclass
class Graph:
    arch: str
    nodes: dict[str, Node]
    # configured for this arch, but the PKGBUILD's arch=() excludes it
    unsupported: list[str]
    order: list[str]  # topological: dependencies first

    def closure(self, ids: set[str]) -> set[str]:
        out, stack = set(), list(ids)
        while stack:
            pid = stack.pop()
            if pid in out:
                continue
            out.add(pid)
            stack.extend(self.nodes[pid].deps)
        return out

    def trees(self) -> dict[str, str]:
        """package id -> a name for its dependency tree (connected component,
        whatever needs building): the tree's first package by name."""
        parent = {pid: pid for pid in self.nodes}

        def find(pid: str) -> str:
            while parent[pid] != pid:
                parent[pid] = parent[parent[pid]]
                pid = parent[pid]
            return pid
        for pid, node in self.nodes.items():
            for dep in node.deps:
                a, b = sorted((find(pid), find(dep)))
                parent[b] = a
        name: dict[str, str] = {}
        for pid in sorted(self.nodes):
            name.setdefault(find(pid), pid)
        return {pid: name[find(pid)] for pid in self.nodes}


def build_graph(config: Config, arch: str) -> Graph:
    nodes: dict[str, Node] = {}
    unsupported = []
    for package in config.for_arch(arch):
        info = srcinfo.load(package.path)
        if not info.supports(arch):
            unsupported.append(package.id)
            continue
        nodes[package.id] = Node(package, info, srcinfo.has_pkgver_func(package.path))

    # dependency name -> (package id, split package) providing it
    exact: dict[str, tuple[str, str]] = {}
    provided: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for node in nodes.values():
        for pkgname in node.info.pkgnames(arch):
            if pkgname in exact:
                raise PlanError(f"{pkgname} is built by both {exact[pkgname][0]} and {node.id}")
            exact[pkgname] = (node.id, pkgname)
            for name in node.info.provides(pkgname, arch):
                provided[name].append((node.id, pkgname))

    for node in nodes.values():
        for dep in node.info.depends(arch):
            if dep in exact:
                provider = exact[dep]
            elif dep in provided:
                candidates = provided[dep]
                if len({pid for pid, _ in candidates}) > 1:
                    names = ", ".join(sorted(f"{p}/{n}" for p, n in candidates))
                    raise PlanError(f"{node.id}: dependency {dep} is provided by several packages: {names}")
                provider = candidates[0]
            else:
                continue  # an official package
            if provider[0] != node.id:
                node.deps.setdefault(provider[0], set()).add(provider[1])

    return Graph(arch, nodes, unsupported, _toposort(nodes))


def _toposort(nodes: dict[str, Node]) -> list[str]:
    indegree = {pid: len(n.deps) for pid, n in nodes.items()}
    dependents: dict[str, list[str]] = defaultdict(list)
    for pid, node in nodes.items():
        for dep in node.deps:
            dependents[dep].append(pid)
    ready = sorted(pid for pid, d in indegree.items() if d == 0)
    order = []
    while ready:
        pid = ready.pop(0)
        order.append(pid)
        for dependent in sorted(dependents[pid]):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                ready.append(dependent)
    if len(order) != len(nodes):
        cycle = sorted(pid for pid, d in indegree.items() if d > 0)
        raise PlanError(f"dependency cycle between: {', '.join(cycle)}")
    return order


@dataclass
class Item:
    id: str
    status: Status
    reason: str


@dataclass
class ArchPlan:
    graph: Graph
    items: dict[str, Item]  # the selected packages, in build order

    @property
    def arch(self) -> str:
        return self.graph.arch

    def to_build(self) -> list[str]:
        return [pid for pid, item in self.items.items() if item.status != Status.PUBLISHED]

    def units(self) -> list[list[str]]:
        """Packages to build, grouped so that a package and the local
        dependencies built in the same run share a unit. Units are
        independent of each other: each can build on its own machine.
        Within a unit, packages are in build order."""
        todo = self.to_build()
        parent = {pid: pid for pid in todo}

        def find(pid: str) -> str:
            while parent[pid] != pid:
                parent[pid] = parent[parent[pid]]
                pid = parent[pid]
            return pid

        for pid in todo:
            for dep in self.graph.nodes[pid].deps:
                if dep in parent:
                    parent[find(dep)] = find(pid)

        groups: dict[str, list[str]] = defaultdict(list)
        for pid in todo:  # todo is in build order, so each group is too
            groups[find(pid)].append(pid)
        return sorted(groups.values(), key=lambda unit: unit[0])


@dataclass
class Job:
    """One CI job: one or more build units of one arch."""
    arch: str
    packages: list[str]
    name: str
    # Identifies the job's compiler cache across runs. A unit always lands in
    # the same job for a given limit, so the cache follows its packages.
    cache: str


def jobs(plans: list[ArchPlan], max_jobs: int | None) -> list[Job]:
    """The CI jobs for the plans: one per build unit, or with max_jobs:

    - a unit with a heavy package (a long compile) gets a job of its own;
    - the other units spread over the jobs left (at least one per arch),
      which the arches share by how many packages each has.

    The jobs left are counted from the configuration (every planned arch,
    every heavy package), not from tonight's work, and a light unit goes to
    a job by a hash of its first package: the same unit lands in the same job
    (and compiler cache) whatever else needs building."""
    out: list[Job] = []
    if max_jobs is None:
        for plan in plans:
            out += [Job(plan.arch, unit, _job_name([unit]), unit[0]) for unit in plan.units()]
        return out

    light_count = [sum(not n.package.heavy for n in plan.graph.nodes.values()) for plan in plans]
    heavy_count = sum(len(plan.graph.nodes) for plan in plans) - sum(light_count)
    slots = max(max_jobs - heavy_count, len(plans))
    total = sum(light_count) or 1
    shares = [max(1, round(slots * n / total)) for n in light_count]
    while sum(shares) > slots:
        shares[shares.index(max(shares))] -= 1

    for plan, share in zip(plans, shares, strict=True):
        # Jobs are keyed by dependency tree, so a partial build of a tree
        # (only a dependency, or only a dependent) lands in the same job.
        tree = plan.graph.trees()
        # a tree with a heavy package is named after (the first of) them
        heavy_key: dict[str, str] = {}
        for pid in sorted(plan.graph.nodes):
            if plan.graph.nodes[pid].package.heavy:
                heavy_key.setdefault(tree[pid], pid)
        groups: dict[str, list[list[str]]] = defaultdict(list)
        for unit in plan.units():
            t = tree[unit[0]]
            groups[heavy_key.get(t) or f"{zlib.crc32(t.encode()) % share + 1}of{share}"].append(unit)
        heavy_jobs = sorted(k for k in groups if k in heavy_key.values())
        light_jobs = sorted((k for k in groups if k not in heavy_key.values()), key=lambda k: int(k.split("of")[0]))
        for key in heavy_jobs + light_jobs:
            members = groups[key]
            out.append(Job(plan.arch, [pid for unit in members for pid in unit], _job_name(members), key))
    return out


def _job_name(units: list[list[str]]) -> str:
    name = ", ".join(unit[-1] + (f" +{len(unit) - 1}" if len(unit) > 1 else "") for unit in units)
    return name if len(name) <= 60 else name[:57] + "..."


Resolver = Callable[[dict[str, list[srcinfo.GitSource]]], dict[str, "dict[str, str] | Exception"]]


def recorded_commits(node: Node, arch: str, state: dict, published: set[str]) -> tuple[dict[str, str] | None, str]:
    """The source commits the published build of a VCS package was made
    from, as publish records them in state.json; None (and why) when there is
    no usable record. A pkgrel or epoch change makes the record stale."""
    records = []
    for pkgname in node.info.pkgnames(arch):
        entry = state.get("packages", {}).get(pkgname)
        if entry is None or srcinfo.asset_name(entry.get("filename", "")) not in published:
            return None, f"{pkgname} not published"
        version = srcinfo.asset_name(entry["version"])
        if version.rsplit("-", 1)[-1] != node.info.pkgrel or (
                node.info.epoch and not version.startswith(f"{node.info.epoch}.")):
            return None, f"published {entry['version']}, .SRCINFO has pkgrel {node.info.pkgrel}"
        if "commits" not in entry:
            return None, "no source commits recorded"
        records.append(entry["commits"])
    if not records or any(r != records[0] for r in records):
        return None, "no source commits recorded"
    return records[0], ""


def decide(node: Node, arch: str, published: set[str] | None, rebuild: bool,
           current: dict[str, str] | Exception | None = None,
           recorded: tuple[dict[str, str] | None, str] | None = None) -> tuple[Status, str]:
    """current: for a VCS package, its sources' commits now (or why they
    could not be looked up); recorded: what recorded_commits() returned."""
    if rebuild:
        return Status.BUILD, "rebuild"
    if published is None:
        return Status.BUILD, "offline: release not checked"
    if node.vcs:
        commits, why = recorded or (None, "release state not read")
        if commits is None:
            return Status.CHECK, why
        if isinstance(current, Exception):
            return Status.CHECK, str(current)
        if current is None:
            return Status.CHECK, "sources not looked up"
        changed = sorted(d for d in current.keys() | commits.keys() if current.get(d) != commits.get(d))
        if changed:
            return Status.CHECK, f"new commits in {', '.join(changed)}"
        return Status.PUBLISHED, "published, sources unchanged"
    missing = [f for f in node.info.filenames(arch) if f not in published]
    if missing:
        return Status.BUILD, f"{node.info.version} not published"
    return Status.PUBLISHED, f"{node.info.version} published"


def make_plan(
    graph: Graph,
    requested: list[str] | None,
    published: set[str] | None,
    *,
    with_deps: bool = True,
    rebuild: bool = False,
    state: dict | None = None,
    resolver: Resolver | None = None,
) -> ArchPlan:
    """requested: package ids, or None for every package. Their local
    dependencies are added unless with_deps is false; a dependency the
    release already has is installed from the release.

    VCS packages: with the release's state and a resolver (vcs.resolve_many),
    one whose sources are at the commits its published build recorded is
    published; otherwise the build fetches it and decides."""
    if requested:
        selected = {pid for pid in requested if pid in graph.nodes}
        if with_deps:
            selected = graph.closure(selected)
        rebuilding = set(requested) if rebuild else set()
    else:
        selected = set(graph.nodes)
        rebuilding = selected if rebuild else set()

    recorded: dict[str, tuple[dict[str, str] | None, str]] = {}
    lookups: dict[str, list[srcinfo.GitSource]] = {}
    if published is not None and state is not None:
        for pid in selected - rebuilding:
            node = graph.nodes[pid]
            if not node.vcs:
                continue
            git, other = node.info.vcs_sources(graph.arch)
            if other or not git:
                recorded[pid] = (None, "no git sources to look up" if not other else "non-git VCS source")
                continue
            recorded[pid] = recorded_commits(node, graph.arch, state, published)
            if recorded[pid][0] is not None:
                lookups[pid] = git
    current = resolver(lookups) if lookups and resolver else {}

    items = {}
    for pid in graph.order:
        if pid in selected:
            status, reason = decide(graph.nodes[pid], graph.arch, published, pid in rebuilding,
                                    current.get(pid), recorded.get(pid))
            items[pid] = Item(pid, status, reason)
    return ArchPlan(graph, items)
