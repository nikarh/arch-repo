#!/bin/bash
# Builds one package inside the builder container, as root.
#
# Mounts:
#   /work      a copy of the package recipe (writable)
#   /out       where the package files go (PKGDEST)
#   /deps      package files built earlier in this run to install first (optional)
#   /srcdest   a persistent source cache (SRCDEST, optional)
#   /ccache    a persistent compiler cache for this package (optional)
#   /published a list of release asset names (optional): when every file the
#              recipe would build is in it, the build is skipped (exit 99)
# Environment:
#   REPO_NAME, REPO_URL  the published repo, for local dependencies not built in this run
#   EXTRA_DEPS           packages to install before building
#   DEBUG_PACKAGES       true to keep makepkg's -debug split packages
set -euo pipefail
export HOME=/root
shopt -s nullglob

# The build user owns /work, so it has the host user's uid.
uid=$(stat -c %u /work)
gid=$(stat -c %g /work)
getent group "$gid" >/dev/null || groupadd -g "$gid" builder
getent passwd "$uid" >/dev/null || useradd -m -u "$uid" -g "$gid" builder
user=$(getent passwd "$uid" | cut -d: -f1)
echo "$user ALL=(ALL) NOPASSWD: /usr/bin/pacman" > /etc/sudoers.d/builder
chmod 0440 /etc/sudoers.d/builder

if [[ -n ${REPO_NAME:-} && -n ${REPO_URL:-} ]]; then
  printf '\n[%s]\nSigLevel = Never\nServer = %s\n' "$REPO_NAME" "$REPO_URL" >> /etc/pacman.conf
fi

echo "==> pacman -Syu"
pacman -Syu --noconfirm --noprogressbar
[[ -z ${EXTRA_DEPS:-} ]] || pacman -S --noconfirm --needed --noprogressbar $EXTRA_DEPS

deps=()
for f in /deps/*.pkg.tar.*; do [[ $f == *.sig ]] || deps+=("$f"); done
if (( ${#deps[@]} )); then
  echo "==> installing packages built in this run: ${deps[*]##*/}"
  pacman -U --noconfirm --noprogressbar "${deps[@]}"
fi

# Same file names on every arch (the aarch64 image defaults to .pkg.tar.xz).
mkdir -p /etc/makepkg.conf.d
{
  echo "PKGEXT='.pkg.tar.zst'"
  echo "MAKEFLAGS='-j$(nproc)'"  # makepkg.conf leaves make serial
  [[ ${DEBUG_PACKAGES:-false} == true ]] || echo 'OPTIONS=("${OPTIONS[@]/#debug/!debug}")'
  # makepkg puts ccache's compiler wrappers first in PATH
  [[ ! -d /ccache ]] || ! command -v ccache >/dev/null || echo 'BUILDENV=("${BUILDENV[@]/#!ccache/ccache}")'
} > /etc/makepkg.conf.d/zz-archrepo.conf

cd /work
as_user() { sudo -u "$user" -H "$@"; }
makepkg_env=(PKGDEST=/out)
[[ ! -d /srcdest ]] || makepkg_env+=(SRCDEST=/srcdest)
[[ ! -d /ccache ]] || makepkg_env+=(CCACHE_DIR=/ccache CCACHE_MAXSIZE=1G)
mkpkg() { as_user env "${makepkg_env[@]}" makepkg --noprogressbar "$@"; }

# makepkg verifies signed sources against validpgpkeys, so the build user's
# keyring needs those keys: from the recipe's keys/pgp/ when it ships them,
# otherwise from a keyserver.
mapfile -t pgpkeys < <(sed -n 's/^[[:space:]]*validpgpkeys = //p' .SRCINFO)
if (( ${#pgpkeys[@]} )); then
  echo "==> importing validpgpkeys: ${pgpkeys[*]}"
  for f in keys/pgp/*.asc; do as_user gpg --batch --quiet --import "$f"; done
  for key in "${pgpkeys[@]}"; do
    as_user gpg --batch --list-keys "$key" >/dev/null 2>&1 && continue
    for server in hkps://keyserver.ubuntu.com hkps://keys.openpgp.org; do
      as_user gpg --batch --keyserver "$server" --recv-keys "$key" && break
    done
  done
fi

# The commit of every git checkout, for publish to record: the planner
# compares them with the remotes to tell whether a VCS package changed.
record_sources() {
  local d
  for d in src/*/; do
    d=${d%/}
    [[ -e $d/.git ]] || continue
    printf '%s\t%s\n' "${d#src/}" "$(as_user git -C "$d" rev-parse HEAD)"
  done | as_user tee .archrepo-commits >/dev/null
}

if [[ -f /published ]]; then
  if grep -Eq '^[[:space:]]*(function[[:space:]]+)?pkgver[[:space:]]*\(\)' PKGBUILD; then
    echo "==> fetching sources to resolve pkgver()"
    mkpkg --nobuild --nodeps --noprepare
  fi
  all=1
  while read -r file; do
    # GitHub stores an epoch's ':' as '.'
    grep -Fxq "${file//:/.}" /published || { all=0; break; }
  done < <(mkpkg --packagelist | sed 's#.*/##')
  if (( all )); then
    mkpkg --packagelist | sed 's#.*/##' | as_user tee .archrepo-files >/dev/null
    echo "==> already published: $(tr '\n' ' ' < .archrepo-files)"
    record_sources
    exit 99
  fi
fi

echo "==> makepkg"
mkpkg --syncdeps --noconfirm --force --cleanbuild
record_sources
if [[ -d /ccache ]] && command -v ccache >/dev/null; then
  as_user env CCACHE_DIR=/ccache ccache --show-stats --verbose | grep -E 'Hits|Misses|Cache size' || true
fi
