"""What to build: the dependency graph between local packages, which of them
need a build, and how the builds split into units that can run in parallel."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from enum import StrEnum

from . import srcinfo
from .config import Config, Package


class PlanError(Exception):
    pass


class Status(StrEnum):
    BUILD = "build"  # the release lacks this version, or a build is forced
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


def decide(node: Node, arch: str, published: set[str] | None, force: bool) -> tuple[Status, str]:
    if force:
        return Status.BUILD, "forced"
    if published is None:
        return Status.BUILD, "release not checked"
    if node.package.always_rebuild:
        return Status.BUILD, "always_rebuild"
    if node.vcs:
        return Status.CHECK, "VCS package, version known after fetching"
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
    force: bool = False,
) -> ArchPlan:
    """requested: package ids, or None for every package. Their local
    dependencies are added unless with_deps is false; a dependency the
    release already has is then installed from the release."""
    if requested:
        selected = {pid for pid in requested if pid in graph.nodes}
        if with_deps:
            selected = graph.closure(selected)
        forced = set(requested) if force else set()
    else:
        selected = set(graph.nodes)
        forced = selected if force else set()

    items = {}
    for pid in graph.order:
        if pid in selected:
            status, reason = decide(graph.nodes[pid], graph.arch, published, pid in forced)
            items[pid] = Item(pid, status, reason)
    return ArchPlan(graph, items)
