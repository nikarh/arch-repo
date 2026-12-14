"""The GitHub REST calls the repo needs: releases and their assets."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.github.com"


class GitHubError(Exception):
    pass


def detect_repository(root: Path) -> str | None:
    if repo := os.environ.get("GITHUB_REPOSITORY"):
        return repo
    try:
        url = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(\.git)?$", url)
    return m[1] if m else None


def detect_token() -> str | None:
    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        if token := os.environ.get(var):
            return token
    if shutil.which("gh"):
        r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    return None


class GitHub:
    def __init__(self, repository: str, token: str | None):
        self.repository = repository
        self.token = token

    def _request(self, method: str, url: str, *, body: object = None, data=None,
                 headers: dict[str, str] | None = None) -> urllib.request.addinfourl:
        if not url.startswith("https://"):
            url = f"{API}/repos/{self.repository}/{url}"
        hdrs = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            return urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            detail = e.read().decode(errors="replace")[:500]
            raise GitHubError(f"{method} {url}: HTTP {e.code}: {detail}") from None

    def _json(self, method: str, url: str, **kw) -> object:
        with self._request(method, url, **kw) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def release(self, tag: str) -> dict | None:
        try:
            return self._json("GET", f"releases/tags/{urllib.parse.quote(tag)}")  # type: ignore[return-value]
        except urllib.error.HTTPError:
            return None

    def ensure_release(self, tag: str, title: str, notes: str) -> dict:
        if (rel := self.release(tag)) is not None:
            return rel
        return self._json("POST", "releases", body={"tag_name": tag, "name": title, "body": notes})  # type: ignore[return-value]

    def assets(self, release: dict) -> list[dict]:
        out: list[dict] = []
        url: str | None = f"releases/{release['id']}/assets?per_page=100"
        while url:
            with self._request("GET", url) as r:
                out.extend(json.loads(r.read()))
                m = re.search(r'<([^>]+)>;\s*rel="next"', r.headers.get("Link", ""))
            url = m[1] if m else None
        return out

    def asset_names(self, tag: str) -> set[str] | None:
        """None when the release does not exist."""
        rel = self.release(tag)
        return None if rel is None else {a["name"] for a in self.assets(rel)}

    def download(self, asset: dict, dest: Path) -> Path:
        with self._request("GET", asset["url"], headers={"Accept": "application/octet-stream"}) as r, \
                open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        return dest

    def delete_asset(self, asset: dict) -> None:
        self._request("DELETE", f"releases/assets/{asset['id']}").close()

    def upload(self, release: dict, path: Path, name: str, existing: dict[str, dict]) -> None:
        """Upload path as asset name, replacing an asset of that name."""
        if name in existing:
            self.delete_asset(existing.pop(name))
        url = release["upload_url"].split("{", 1)[0] + "?" + urllib.parse.urlencode({"name": name})
        size = path.stat().st_size
        with open(path, "rb") as f:
            self._request("POST", url, data=f, headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
            }).close()
