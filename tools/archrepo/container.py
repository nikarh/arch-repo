"""Docker/Podman: the builder image and running commands in it."""

from __future__ import annotations

import json
import hashlib
import os
import platform
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO

BASE_IMAGES = {
    "x86_64": ("linux/amd64", "docker.io/library/archlinux:base-devel"),
    "aarch64": ("linux/arm64", "docker.io/agners/archlinuxarm:latest"),
}

# The base image plus what every build needs. The build still runs
# pacman -Syu first, so an older cached image only costs a longer update.
_SETUP = """\
set -e
sed -i '/^DisableSandbox$/d; /^\\[options\\]/a DisableSandbox' /etc/pacman.conf
pacman -Syu --noconfirm --needed --noprogressbar archlinux-keyring
pacman -S --noconfirm --needed --noprogressbar base-devel git sudo gnupg ccache
pacman -Scc --noconfirm
"""

IMAGE_MAX_AGE = 24 * 3600


def host_arch() -> str:
    machine = platform.machine()
    return {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)


def _platform(arch: str) -> list[str]:
    """--platform only for the other architecture, which runs under qemu."""
    return [] if arch == host_arch() else ["--platform", BASE_IMAGES[arch][0]]


class ContainerError(Exception):
    pass


@dataclass(frozen=True)
class Engine:
    command: str
    podman: bool

    @staticmethod
    def detect(preferred: str | None = None) -> Engine:
        candidates = [preferred] if preferred else ["docker", "podman"]
        for command in candidates:
            if command and shutil.which(command):
                r = subprocess.run([command, "--version"], capture_output=True, text=True)
                return Engine(command, "podman" in r.stdout.lower())
        raise ContainerError(f"none of {', '.join(c for c in candidates if c)} found")

    def _created(self, image: str) -> float | None:
        r = subprocess.run([self.command, "image", "inspect", image], capture_output=True, text=True)
        if r.returncode != 0:
            return None
        created = json.loads(r.stdout)[0]["Created"]
        # Docker: 2026-12-14T18:06:00.123456789Z, Podman: 2026-12-14T18:06:00.123456789+02:00
        stamp = created.replace("Z", "+00:00")
        date, _, rest = stamp.partition(".")
        tz = rest[next((i for i, c in enumerate(rest) if c in "+-"), len(rest)):]
        return datetime.fromisoformat(date + tz).timestamp()

    def builder_image(self, arch: str, *, refresh: bool, log: IO[str] | None = None) -> str:
        """The tag of the builder image for arch, built if missing, older than
        a day, or when refresh is set."""
        base = BASE_IMAGES[arch][1]
        # The tag names the setup script, so changing it builds a new image.
        tag = f"archrepo-builder:{arch}-{hashlib.sha256(_SETUP.encode()).hexdigest()[:12]}"
        created = self._created(tag)
        if not refresh and created is not None and time.time() - created < IMAGE_MAX_AGE:
            return tag
        print(f"==> building {tag} from {base}", file=log or None, flush=True)
        # run + commit rather than `build`: a build mounts /etc/hosts read-only,
        # and upgrading an older base image's filesystem package writes it.
        out = {"stdout": log, "stderr": subprocess.STDOUT} if log else {}
        name = f"archrepo-setup-{arch}-{os.getpid()}"
        try:
            for step in (["pull", *_platform(arch), base],
                         ["run", "--name", name, *_platform(arch), base, "bash", "-c", _SETUP],
                         ["commit", name, tag]):
                if subprocess.run([self.command, *step], **out).returncode != 0:
                    raise ContainerError(f"building {tag} failed at: {self.command} {step[0]}")
        finally:
            subprocess.run([self.command, "rm", "-f", name], capture_output=True)
        return tag

    def run_args(self, arch: str, image: str, *, mounts: dict[Path, str], env: dict[str, str],
                 as_host_user: bool, pull: bool = False) -> list[str]:
        """`run` arguments. as_host_user runs the command with the host user's
        uid; otherwise it runs as root, and files it writes in a mount still
        belong to the host user under rootless Podman."""
        # The builder image is local: never look for it in a registry.
        args = [self.command, "run", "--rm", f"--pull={'missing' if pull else 'never'}", *_platform(arch)]
        if self.podman:
            # Rootless Podman maps the host user to root in the container;
            # keep-id keeps the host uid instead, so a build user can own /work.
            args += ["--userns=keep-id", "--passwd=false"]
            args += [] if as_host_user else ["--user", "0:0"]
        elif as_host_user:
            args += ["--user", f"{os.getuid()}:{os.getgid()}"]
        for host, target in mounts.items():
            args += ["-v", f"{host.resolve()}:{target}"]  # a relative path would name a volume
        for key, value in env.items():
            args += ["-e", f"{key}={value}"]
        return args + [image]
