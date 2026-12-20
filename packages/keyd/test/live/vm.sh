#!/bin/bash
# Builds the live test binaries on the host, then boots the running kernel in
# a throwaway VM (virtme-ng: the host's root filesystem, read-only, plus a
# writable work dir) and runs cases.sh there as root. Nothing on the host is
# touched: no sudo, the system keyd and the desktop never see the devices.
set -euo pipefail
. "$(dirname "$0")/../lib.sh"

command -v vng > /dev/null || { echo "live: needs virtme-ng (pacman -S virtme-ng)" >&2; exit 1; }
[ -r /dev/kvm ] && [ -w /dev/kvm ] || echo "live: no access to /dev/kvm, the VM will be slow" >&2

B="$WORK/live/bin"
rm -rf "$WORK/live" && mkdir -p "$B"

for v in "${VARIANTS[@]}"; do
	tree=$(variant_tree "$v")
	# The daemon as installed (uinput backend, keyd.c's main), with sanitizers, its
	# config and socket under /tmp in the VM, and mlockall/sched_setscheduler
	# wrapped (see stubs.c).
	# shellcheck disable=SC2046
	cc "${SAN[@]}" $(variant_flags "$v") -std=c11 -D_DEFAULT_SOURCE -w \
		-DVERSION="\"test-$v\"" -DSOCKET_PATH="\"/tmp/kt-$v.sock\"" \
		-DCONFIG_DIR="\"/tmp/kt-$v/etc\"" -DDATA_DIR="\"/tmp/kt-$v/etc\"" \
		-iquote "$tree/src" -o "$B/keyd-$v" "$tree"/src/*.c "$tree/src/vkbd/uinput.c" "$HERE/live/stubs.c" \
		-lpthread -Wl,--wrap=mlockall -Wl,--wrap=sched_setscheduler
	# The same program as a client (keyd reload, bind, input, listen), without
	# sanitizers: the client has a bug of its own (K15) that UBSan stops it on.
	cc -O1 -std=c11 -D_DEFAULT_SOURCE -w -DVERSION="\"test-$v\"" -DSOCKET_PATH="\"/tmp/kt-$v.sock\"" \
		-DCONFIG_DIR="\"/tmp/kt-$v/etc\"" -DDATA_DIR="\"/tmp/kt-$v/etc\"" \
		-iquote "$tree/src" -o "$B/client-$v" "$tree"/src/*.c "$tree/src/vkbd/uinput.c" -lpthread
	cc -O1 -std=c11 -D_DEFAULT_SOURCE -w -iquote "$tree/src" -o "$B/ipcpoke-$v" "$HERE/live/ipcpoke.c"
done
cc -O1 -std=c11 -D_DEFAULT_SOURCE -o "$B/vdev" "$HERE/live/vdev.c"

# --disable-microvm: with the microvm machine, Arch's kernel stops in ACPI setup.
vng --run --disable-microvm --rwdir "$WORK" --cpus 2 --memory 2G --user root \
	--exec "$HERE/live/cases.sh $WORK"
