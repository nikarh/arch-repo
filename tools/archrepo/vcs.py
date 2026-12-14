"""The current commits of git sources, without cloning them: git ls-remote."""

from __future__ import annotations

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor

from .srcinfo import GitSource

_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


class ResolveError(Exception):
    pass


def ls_remote(url: str, refs: list[str], timeout: float = 60) -> dict[str, str]:
    """ref name -> commit for the refs the remote has. A tag's entry is the
    commit it points to (an annotated tag is peeled)."""
    patterns = refs + [f"{r}^{{}}" for r in refs if r.startswith("refs/tags/")]
    try:
        proc = subprocess.run(["git", "ls-remote", "--", url, *patterns], capture_output=True, text=True,
                              timeout=timeout, env=_ENV, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ResolveError(f"git ls-remote {url}: timed out") from None
    if proc.returncode != 0:
        raise ResolveError(f"git ls-remote {url}: {proc.stderr.strip() or f'exit {proc.returncode}'}")
    out: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if name.endswith("^{}"):
            peeled[name[:-3]] = sha
        else:
            out[name] = sha
    return out | peeled


def resolve(sources: list[GitSource]) -> dict[str, str]:
    """checkout directory -> the commit makepkg would check out now."""
    wanted: dict[str, list[str]] = {}
    for s in sources:
        if not s.pinned:
            wanted.setdefault(s.url, []).append(s.ref)
    remote = {url: ls_remote(url, sorted(set(refs))) for url, refs in wanted.items()}
    out = {}
    for s in sources:
        if s.pinned:
            out[s.dir] = s.ref
        elif (sha := remote[s.url].get(s.ref)) is not None:
            out[s.dir] = sha
        else:
            raise ResolveError(f"{s.url} has no {s.ref}")
    return out


def resolve_many(sources: dict[str, list[GitSource]], workers: int = 16) -> dict[str, dict[str, str] | ResolveError]:
    """resolve() for several packages at once: package id -> its commits, or
    the error that prevented looking them up."""
    def one(item: tuple[str, list[GitSource]]) -> tuple[str, dict[str, str] | ResolveError]:
        pid, srcs = item
        try:
            return pid, resolve(srcs)
        except ResolveError as e:
            return pid, e
    if not sources:
        return {}
    with ThreadPoolExecutor(max_workers=min(workers, len(sources))) as pool:
        return dict(pool.map(one, sources.items()))
