import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from archrepo import config, publish, srcinfo  # noqa: E402
from archrepo.plan import PlanError, Status, build_graph, jobs, make_plan  # noqa: E402

SRCINFO = """\
pkgbase = {name}
\tpkgver = {ver}
\tpkgrel = 1
{extra}
pkgname = {name}
"""


def toml_config(entries: list[dict]) -> str:
    """packages.toml for package entries {"id": ..., options...}."""
    lines = ['[repo]\nname = "t"\n\n[packages]']
    for entry in entries:
        opts = {k: v for k, v in entry.items() if k != "id"}
        lines.append(f'"{entry["id"]}" = {{ {", ".join(f"{k} = {json.dumps(v)}" for k, v in opts.items())} }}')
    return "\n".join(lines) + "\n"


class Repo:
    """A throwaway repo: packages.toml plus recipes."""

    def __init__(self, packages: dict[str, dict]):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        entries = []
        for name, spec in packages.items():
            d = self.root / "packages" / name
            d.mkdir(parents=True)
            body = "pkgver() { :; }\n" if spec.get("vcs") else ""
            (d / "PKGBUILD").write_text(f"pkgname={name}\n{body}")
            extra = [f"\tarch = {a}" for a in spec.get("arch", ["x86_64"])]
            extra += [f"\tdepends = {dep}" for dep in spec.get("depends", [])]
            extra += [f"\tprovides = {p}" for p in spec.get("provides", [])]
            extra += [f"\tsource = {src}" for src in spec.get("source", [])]
            (d / ".SRCINFO").write_text(SRCINFO.format(name=name, ver=spec.get("ver", "1"), extra="\n".join(extra)))
            entries.append(spec.get("entry", {"id": name}))
        (self.root / "packages.toml").write_text(toml_config(entries))
        self.config = config.load(self.root)

    def plan(self, requested=None, published=None, **kw):
        return make_plan(build_graph(self.config, "x86_64"), requested, published, **kw)


class SrcInfoTest(unittest.TestCase):
    def test_parse_and_filenames(self):
        info = srcinfo.parse(
            "pkgbase = b\n\tpkgver = 2.0\n\tpkgrel = 3\n\tepoch = 1\n\tarch = x86_64\n"
            "\tdepends = foo>=1\n\tdepends = libbar.so=2-64\n\tmakedepends_aarch64 = arm-only\n"
            "pkgname = b\npkgname = b-docs\n\tarch = any\n"
        )
        self.assertEqual(info.version, "1:2.0-3")
        self.assertEqual(info.filenames("x86_64"), ["b-1.2.0-3-x86_64.pkg.tar.zst", "b-docs-1.2.0-3-any.pkg.tar.zst"])
        self.assertEqual(info.depends("x86_64"), {"foo"})
        self.assertEqual(info.depends("aarch64"), {"foo", "arm-only"})
        self.assertFalse(info.supports("aarch64"))

    def test_git_sources(self):
        info = srcinfo.parse(
            "pkgbase = b\n\tpkgver = 1\n\tpkgrel = 1\n"
            "\tsource = git+https://github.com/a/repo.git\n"
            "\tsource = named::git+https://e.org/x#branch=dev\n"
            "\tsource = git+https://e.org/lib.git#tag=v1?signed\n"
            "\tsource = git+https://e.org/pinned#commit=abc123\n"
            "\tsource = https://e.org/file.tar.gz\n"
            "\tsource_aarch64 = svn+https://e.org/svn\n"
            "pkgname = b\n"
        )
        git, other = info.vcs_sources("x86_64")
        self.assertEqual([(g.dir, g.url, g.ref) for g in git], [
            ("repo", "https://github.com/a/repo.git", "HEAD"),
            ("named", "https://e.org/x", "refs/heads/dev"),
            ("lib", "https://e.org/lib.git", "refs/tags/v1"),
            ("pinned", "https://e.org/pinned", "abc123"),
        ])
        self.assertEqual(other, [])
        self.assertEqual(info.vcs_sources("aarch64")[1], ["svn+https://e.org/svn"])

    def test_pkgfile(self):
        f = srcinfo.parse_pkgfile("qt5-location-5.15.19+kde+r7-1-x86_64.pkg.tar.zst")
        self.assertEqual((f.pkgname, f.version, f.arch), ("qt5-location", "5.15.19+kde+r7-1", "x86_64"))
        self.assertIsNone(srcinfo.parse_pkgfile("state.json"))


class PlanTest(unittest.TestCase):
    def test_filter_adds_only_real_dependencies(self):
        repo = Repo({
            "dep-a": {},
            "dep-b": {"provides": ["virtual-b"]},
            "root": {"depends": ["dep-a", "virtual-b>=1", "glibc"]},
            "unrelated": {},
        })
        plan = repo.plan(["root"])
        self.assertEqual(list(plan.items), ["dep-a", "dep-b", "root"])
        self.assertEqual(plan.units(), [["dep-a", "dep-b", "root"]])
        self.assertEqual(list(repo.plan(["root"], with_deps=False).items), ["root"])

    def test_published_dependency_is_not_rebuilt(self):
        repo = Repo({"dep": {}, "app": {"depends": ["dep"], "ver": "2"}})
        plan = repo.plan(published={"dep-1-1-x86_64.pkg.tar.zst", "app-1-1-x86_64.pkg.tar.zst"})
        self.assertEqual(plan.items["dep"].status, Status.PUBLISHED)
        self.assertEqual(plan.items["app"].status, Status.BUILD)
        self.assertEqual(plan.units(), [["app"]])

    def test_independent_packages_are_separate_units(self):
        repo = Repo({"a": {}, "b": {}, "c": {"depends": ["a"]}, "d": {"vcs": True}})
        plan = repo.plan(published=set())
        self.assertEqual(plan.units(), [["a", "c"], ["b"], ["d"]])
        self.assertEqual(plan.items["d"].status, Status.CHECK)

    def test_force(self):
        repo = Repo({"a": {}, "b": {}})
        published = {"a-1-1-x86_64.pkg.tar.zst", "b-1-1-x86_64.pkg.tar.zst"}
        self.assertEqual([i.status for i in repo.plan(published=published).items.values()],
                         [Status.PUBLISHED, Status.PUBLISHED])
        forced = repo.plan(["a"], published=published, force=True)
        self.assertEqual(forced.items["a"].status, Status.BUILD)
        self.assertNotIn("b", forced.items)

    def test_vcs_package_resolved_from_recorded_commits(self):
        repo = Repo({
            "same": {"vcs": True, "source": ["git+https://e.org/same.git"]},
            "moved": {"vcs": True, "source": ["git+https://e.org/moved.git"]},
            "bumped": {"vcs": True, "source": ["git+https://e.org/bumped.git"]},
            "unrecorded": {"vcs": True, "source": ["git+https://e.org/unrecorded.git"]},
            "offline": {"vcs": True, "source": ["git+https://e.org/offline.git"]},
        })

        def entry(name, rel="1", commits=None):
            e = {"version": f"0.r5.gabc-{rel}", "sha256": "x", "filename": f"{name}-0.r5.gabc-{rel}-x86_64.pkg.tar.zst"}
            return e | ({"commits": commits} if commits else {})
        state = {"packages": {
            "same": entry("same", commits={"same": "c1"}),
            "moved": entry("moved", commits={"moved": "c1"}),
            "bumped": entry("bumped", rel="0", commits={"bumped": "c1"}),  # .SRCINFO has pkgrel 1
            "unrecorded": entry("unrecorded"),
            "offline": entry("offline", commits={"offline": "c1"}),
        }}
        published = {e["filename"] for e in state["packages"].values()}
        asked = []

        def resolver(lookups):
            asked.extend(lookups)
            return {"same": {"same": "c1"}, "moved": {"moved": "c2"}, "offline": RuntimeError("timed out")}
        plan = repo.plan(published=published, state=state, resolver=resolver)
        status = {pid: (i.status, i.reason) for pid, i in plan.items.items()}
        self.assertEqual(status["same"][0], Status.PUBLISHED)
        self.assertEqual(status["moved"], (Status.CHECK, "new commits in moved"))
        self.assertEqual(status["bumped"][0], Status.CHECK)
        self.assertEqual(status["unrecorded"], (Status.CHECK, "no source commits recorded"))
        self.assertEqual(status["offline"], (Status.CHECK, "timed out"))
        self.assertEqual(sorted(asked), ["moved", "offline", "same"])  # only packages with a usable record
        forced = repo.plan(["same"], published=published, state=state, resolver=resolver, force=True)
        self.assertEqual(forced.items["same"].status, Status.BUILD)

    def test_jobs(self):
        repo = Repo({f"p{i}": {} for i in range(12)} | {"lib": {}, "app": {"depends": ["lib"]}})
        plan = repo.plan(published=set())
        self.assertEqual(len(jobs([plan], None)), 13)  # one per unit
        limited = jobs([plan], 4)
        self.assertLessEqual(len(limited), 4)
        ids = [pid for job in limited for pid in job.packages]
        self.assertEqual(sorted(ids), sorted(plan.to_build()))
        # a unit stays together, in build order
        self.assertTrue(any(job.packages[i:i + 2] == ["lib", "app"] for job in limited for i in range(len(job.packages))))
        # A unit's job does not depend on which other units need building
        smaller = jobs([repo.plan(["p0", "p1", "p2"], published=set())], 4)
        idle = repo.plan(published={f"{p}-1-1-x86_64.pkg.tar.zst" for p in plan.items})  # nothing to build
        self.assertEqual(jobs([idle], 4), [])
        where = {pid: job.cache for job in limited for pid in job.packages}
        self.assertTrue(all(where[pid] == job.cache for job in smaller for pid in job.packages))

    def test_heavy_packages_get_their_own_job(self):
        repo = Repo({f"p{i}": {} for i in range(8)} | {
            "big": {"entry": {"id": "big", "heavy": True}},
            "lib": {"entry": {"id": "lib", "heavy": True}},
            "app": {"depends": ["lib"]},
        })
        plan = repo.plan(published=set())
        result = jobs([plan], 4)
        own = {job.cache: job.packages for job in result if job.cache in ("big", "lib")}
        self.assertEqual(own, {"big": ["big"], "lib": ["lib", "app"]})  # with its build tree
        light = [job for job in result if job.cache not in own]
        self.assertLessEqual(len(light), 2)  # 4 jobs, 2 configured heavy packages
        self.assertEqual(sorted(p for job in light for p in job.packages), [f"p{i}" for i in range(8)])
        # The light jobs stay put when a heavy package has nothing to build
        quiet = repo.plan([f"p{i}" for i in range(8)], published=set())
        where = {p: job.cache for job in light for p in job.packages}
        self.assertTrue(all(where[p] == job.cache for job in jobs([quiet], 4) for p in job.packages))

    def test_partial_tree_keeps_its_job(self):
        repo = Repo({f"p{i}": {} for i in range(6)} | {
            "a": {}, "b": {}, "c": {"depends": ["a", "b"]},  # a light tree
            "h": {"entry": {"id": "h", "heavy": True}}, "x": {}, "y": {"depends": ["h", "x"]},  # a heavy tree
        })
        full = jobs([repo.plan(published=set())], 4)
        key = {p: job.cache for job in full for p in job.packages}
        self.assertEqual(key["h"], "h")
        files = {f"{p}-1-1-x86_64.pkg.tar.zst" for p in ("a", "b", "c", "h", "x", "y")}
        for building in (["c"], ["a"], ["a", "b"], ["x"], ["x", "h"], ["y"]):
            partial = jobs([repo.plan(building, published=files, force=True)], 4)
            self.assertEqual(len(partial), 1, building)  # units of one tree share a job
            self.assertEqual(partial[0].cache, key[building[0]], building)

    def test_arch_excluded_by_pkgbuild(self):
        repo = Repo({"a": {"arch": ["aarch64"], "entry": {"id": "a", "arches": ["x86_64"]}}})
        graph = build_graph(repo.config, "x86_64")
        self.assertEqual(graph.unsupported, ["a"])

    def test_cycle(self):
        repo = Repo({"a": {"depends": ["b"]}, "b": {"depends": ["a"]}})
        with self.assertRaises(PlanError):
            build_graph(repo.config, "x86_64")


class PublishDecisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def file(self, name: str, content: bytes = b"x") -> Path:
        p = self.dir / name
        p.write_bytes(content)
        return p

    def test_new_unchanged_and_conflicting(self):
        new = self.file("a-2-1-x86_64.pkg.tar.zst")
        same = self.file("b-1-1-x86_64.pkg.tar.zst")
        changed = self.file("c-1-1-x86_64.pkg.tar.zst", b"rebuilt")
        state = {"packages": {
            "a": {"version": "1-1", "sha256": "old", "filename": "a-1-1-x86_64.pkg.tar.zst"},
            "b": {"version": "1-1", "sha256": publish.sha256(same), "filename": same.name},
            "c": {"version": "1-1", "sha256": "other", "filename": changed.name},
        }}
        assets = {"a-1-1-x86_64.pkg.tar.zst", "a-1-1-x86_64.pkg.tar.zst.sig", same.name, changed.name}
        d = publish.decide([new, same, changed], state, assets, keep_only_latest=lambda n: n == "a")
        self.assertEqual(d.upload, [new])
        self.assertEqual(d.delete, {"a-1-1-x86_64.pkg.tar.zst", "a-1-1-x86_64.pkg.tar.zst.sig"})
        self.assertEqual(d.state["packages"]["a"]["version"], "2-1")
        self.assertTrue(any(s.startswith("WARNING c") for s in d.skipped))

    def test_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "a-1-1-x86_64.pkg.tar.zst"
            f.write_bytes(b"rebuilt")
            state = {"packages": {"a": {"version": "1-1", "sha256": "old", "filename": f.name}}}
            kept = publish.decide([f], state, {f.name}, keep_only_latest=lambda n: True)
            self.assertEqual(kept.upload, [])
            d = publish.decide([f], state, {f.name, f"{f.name}.sig"}, keep_only_latest=lambda n: True, replace=True)
            self.assertEqual((d.upload, d.replaced, d.delete), ([f], [f.name], set()))
            self.assertEqual(d.state["packages"]["a"]["sha256"], publish.sha256(f))

    def test_other_compression_replaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "a-1-1-any.pkg.tar.zst"
            f.write_bytes(b"zst")
            old = "a-1-1-any.pkg.tar.xz"
            state = {"packages": {"a": {"version": "1-1", "sha256": "xz", "filename": old}}}
            d = publish.decide([f], state, {old, f"{old}.sig"}, keep_only_latest=lambda n: False)
            self.assertEqual((d.upload, d.delete), ([f], {old, f"{old}.sig"}))
            self.assertEqual(d.state["packages"]["a"]["filename"], f.name)

    def test_records_source_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            new = Path(tmp) / "a-2-1-x86_64.pkg.tar.zst"
            new.write_bytes(b"a2")
            state = {"packages": {
                "a": {"version": "1-1", "sha256": "x", "filename": "a-1-1-x86_64.pkg.tar.zst"},
                "b": {"version": "1-1", "sha256": "y", "filename": "b-1-1-x86_64.pkg.tar.zst"},
            }}
            assets = {"a-1-1-x86_64.pkg.tar.zst", "b-1-1-x86_64.pkg.tar.zst"}
            sources = {new.name: {"a": "c2"}, "b-1-1-x86_64.pkg.tar.zst": {"b": "c1"},
                       "b-0-1-x86_64.pkg.tar.zst": {"b": "c0"}}  # another version: ignored
            d = publish.decide([new], state, assets, keep_only_latest=lambda n: False, sources=sources)
            self.assertEqual(d.state["packages"]["a"]["commits"], {"a": "c2"})
            self.assertEqual(d.state["packages"]["b"]["commits"], {"b": "c1"})  # skipped build, recorded

    def test_epoch_state_from_before_the_rename(self):
        f = self.file("w-1.4.0-1-x86_64.pkg.tar.zst")
        state = {"packages": {"w": {"version": "1:4.0-1", "sha256": publish.sha256(f),
                                    "filename": "w-1:4.0-1-x86_64.pkg.tar.zst"}}}
        d = publish.decide([f], state, {f.name}, keep_only_latest=lambda n: False)
        self.assertEqual(d.upload, [])
        self.assertEqual(d.skipped, ["w 1.4.0-1: unchanged"])


class ConfigTest(unittest.TestCase):
    def test_unknown_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "packages.toml").write_text(toml_config([{"id": "a", "typo": 1}]))
            with self.assertRaisesRegex(config.ConfigError, "unknown keys"):
                config.load(root)

    def test_listed_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "packages.toml").write_text(toml_config([{"id": "a"}, {"id": "a"}]))
            with self.assertRaises(config.ConfigError):
                config.load(root)

    def test_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "packages.toml").write_text(
                '[repo]\nname = "t"\narches = ["x86_64"]\n\n[packages]\nplain = {}\n'
                '"with.dot" = { heavy = true, arches = ["x86_64", "aarch64"] }  # comment\n')
            cfg = config.load(root)
            self.assertEqual([p.id for p in cfg.packages], ["plain", "with.dot"])
            self.assertTrue(cfg.package("with.dot").heavy)
            self.assertEqual(cfg.package("with.dot").arches, ("x86_64", "aarch64"))
            self.assertEqual(cfg.package("plain").path, root / "packages/plain")


if __name__ == "__main__":
    unittest.main()


class FakeGitHub:
    """Releases kept in memory, with the calls publish.py makes."""

    def __init__(self):
        self.releases: dict[str, dict] = {}
        self.blobs: dict[int, bytes] = {}
        self.next_id = 1

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def release(self, tag):
        return self.releases.get(tag)

    def ensure_release(self, tag, title, notes):
        return self.releases.setdefault(tag, {"id": self._id(), "tag": tag, "assets": []})

    def assets(self, release):
        return list(release["assets"])

    def download(self, asset, dest):
        dest.write_bytes(self.blobs[asset["id"]])
        return dest

    def delete_asset(self, asset):
        for rel in self.releases.values():
            rel["assets"] = [a for a in rel["assets"] if a["id"] != asset["id"]]

    def upload(self, release, path, name, existing):
        if name in existing:
            self.delete_asset(existing.pop(name))
        asset = {"id": self._id(), "name": name, "url": ""}
        self.blobs[asset["id"]] = path.read_bytes()
        release["assets"].append(asset)
        existing[name] = asset

    def names(self, tag):
        return sorted(a["name"] for a in self.releases[tag]["assets"])


class PackageFiles:
    def pkg(self, dist: Path, name: str, version: str, builddate: int = 0) -> Path:
        import subprocess
        import tarfile
        root = dist.parent / f"pkgroot-{name}-{version}-{builddate}"
        root.mkdir()
        (root / ".PKGINFO").write_text(
            f"pkgname = {name}\npkgver = {version}\narch = any\nsize = 0\nbuilddate = {builddate}\n")
        tar = root.parent / f"{name}.tar"
        with tarfile.open(tar, "w") as t:
            t.add(root / ".PKGINFO", ".PKGINFO")
        out = dist / f"{name}-{version.replace(':', '.')}-any.pkg.tar.zst"
        subprocess.run(["zstd", "-q", "-f", str(tar), "-o", str(out)], check=True)
        return out


@unittest.skipUnless(__import__("shutil").which("repo-add"), "needs pacman's repo-add")
class PublishTest(PackageFiles, unittest.TestCase):
    """publish() end to end against a fake GitHub, with real repo-add."""

    def test_publish_add_replace_and_cleanup(self):
        import subprocess
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            dist.mkdir()
            self.pkg(dist, "a", "1-1")
            self.pkg(dist, "w", "1:4.0-1")
            publish.publish(gh, None, "t", "x86_64", dist, lambda n: n == "a", dry_run=False, reindex=False)
            self.assertEqual(gh.names("repo-x86_64"), [
                "a-1-1-any.pkg.tar.zst", "state.json", "t.db", "t.db.tar.gz", "t.files", "t.files.tar.gz",
                "w-1.4.0-1-any.pkg.tar.zst"])

            for p in dist.iterdir():
                p.unlink()
            self.pkg(dist, "a", "2-1")
            publish.publish(gh, None, "t", "x86_64", dist, lambda n: n == "a", dry_run=False, reindex=False)
            names = gh.names("repo-x86_64")
            self.assertIn("a-2-1-any.pkg.tar.zst", names)
            self.assertNotIn("a-1-1-any.pkg.tar.zst", names)  # keep_only_latest

            rel = gh.releases["repo-x86_64"]
            db = next(a for a in rel["assets"] if a["name"] == "t.db")
            listing = subprocess.run(["tar", "-tz"], input=gh.blobs[db["id"]], capture_output=True, check=True).stdout
            self.assertIn(b"a-2-1/", listing)
            self.assertIn(b"w-1:4.0-1/", listing)
            state = json.loads(gh.blobs[next(a for a in rel["assets"] if a["name"] == "state.json")["id"]])
            self.assertEqual(state["packages"]["a"]["version"], "2-1")

            publish.remove(gh, None, "t", ["x86_64"], ["w"], dry_run=False)
            self.assertNotIn("w-1.4.0-1-any.pkg.tar.zst", gh.names("repo-x86_64"))

    def test_replace_same_version(self):
        import subprocess
        gh = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            dist.mkdir()
            first = self.pkg(dist, "a", "1-1")
            publish.publish(gh, None, "t", "x86_64", dist, lambda n: False, dry_run=False, reindex=False)
            first.unlink()
            rebuilt = self.pkg(dist, "a", "1-1", builddate=1)  # same version, different bytes

            def asset(name):
                rel = gh.releases["repo-x86_64"]
                return gh.blobs[next(x for x in rel["assets"] if x["name"] == name)["id"]]
            publish.publish(gh, None, "t", "x86_64", dist, lambda n: False, dry_run=False, reindex=False)
            self.assertNotEqual(asset(rebuilt.name), rebuilt.read_bytes())  # not replaced without --replace
            publish.publish(gh, None, "t", "x86_64", dist, lambda n: False, dry_run=False, reindex=False,
                            replace=True)
            self.assertEqual(asset(rebuilt.name), rebuilt.read_bytes())
            self.assertEqual(gh.names("repo-x86_64").count(rebuilt.name), 1)
            desc = subprocess.run(["tar", "-xzO", "a-1-1/desc"], input=asset("t.db"), capture_output=True,
                                  check=True).stdout.decode()
            self.assertIn(publish.sha256(rebuilt), desc)  # the database lists the rebuilt file


@unittest.skipUnless(__import__("shutil").which("repo-add") and __import__("shutil").which("gpg"),
                     "needs repo-add and gpg")
class SignedPublishTest(PackageFiles, unittest.TestCase):
    """With the GPG secrets set, packages and the database get .sig files
    pacman verifies, and armored signatures from earlier versions go."""

    def test_signatures(self):
        import base64
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "gnupg"
            home.mkdir(mode=0o700)
            env = {**os.environ, "GNUPGHOME": str(home)}
            subprocess.run(["gpg", "--batch", "--passphrase", "", "--quick-gen-key", "Test <t@example.com>",
                            "ed25519", "sign", "never"], env=env, check=True, capture_output=True)
            key = subprocess.run(["gpg", "--batch", "--export-secret-keys", "--armor"], env=env,
                                 check=True, capture_output=True).stdout
            fpr = subprocess.run(["gpg", "--batch", "--with-colons", "--list-keys"], env=env, check=True,
                                 capture_output=True, text=True).stdout.split("fpr:::::::::")[1].split(":")[0]

            gh = FakeGitHub()
            rel = gh.ensure_release("repo-x86_64", "", "")
            legacy = Path(tmp) / "t.db.asc"
            legacy.write_text("old")
            gh.upload(rel, legacy, "t.db.asc", {})

            dist = Path(tmp) / "dist"
            dist.mkdir()
            self.pkg(dist, "a", "1-1")
            saved = {k: os.environ.get(k) for k in ("GPG_PRIVATE_KEY_B64", "GPG_KEY_ID", "GPG_PASSPHRASE")}
            os.environ.update(GPG_PRIVATE_KEY_B64=base64.b64encode(key).decode(), GPG_KEY_ID=fpr, GPG_PASSPHRASE="")
            try:
                publish.publish(gh, None, "t", "x86_64", dist, lambda n: False, dry_run=False, reindex=False)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

            names = gh.names("repo-x86_64")
            for asset in ["a-1-1-any.pkg.tar.zst", "t.db", "t.db.tar.gz", "t.files", "t.files.tar.gz"]:
                self.assertIn(f"{asset}.sig", names)
            self.assertNotIn("t.db.asc", names)

            blobs = {a["name"]: gh.blobs[a["id"]] for a in gh.releases["repo-x86_64"]["assets"]}
            for name in ("t.db", "a-1-1-any.pkg.tar.zst"):
                (Path(tmp) / name).write_bytes(blobs[name])
                (Path(tmp) / f"{name}.sig").write_bytes(blobs[f"{name}.sig"])
                subprocess.run(["gpg", "--batch", "--verify", str(Path(tmp) / f"{name}.sig"), str(Path(tmp) / name)],
                               env=env, check=True, capture_output=True)
            subprocess.run(["gpgconf", "--kill", "all"], env=env, capture_output=True)
