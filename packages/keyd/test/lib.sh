# Shared by run.sh and live/: sources, builds and the result table.
# shellcheck shell=bash

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PKG=$(dirname "$HERE")
WORK=${KEYD_TEST_WORK:-${XDG_CACHE_HOME:-$HOME/.cache}/keyd-test}
# -fstrict-flex-arrays=3: keyd has no flexible array members, so a trailing array
# (struct layer.constituents) is bounds-checked like any other.
SAN=(-g -O1 -fno-omit-frame-pointer -fstrict-flex-arrays=3 -fsanitize=address,undefined -fno-sanitize-recover=all)
TIMEOUT=${KEYD_TEST_TIMEOUT:-10}

export ASAN_OPTIONS=${ASAN_OPTIONS:-detect_leaks=0:abort_on_error=0}
export UBSAN_OPTIONS=${UBSAN_OPTIONS:-print_stacktrace=1}

# The release the PKGBUILD builds, with the checksum the PKGBUILD pins.
pkgver() { sed -n 's/^pkgver=//p' "$PKG/PKGBUILD"; }
tarball_sha() { sed -n "s/^sha256sums=('\([0-9a-f]*\)'.*/\1/p" "$PKG/PKGBUILD"; }

# Unpacks keyd into $WORK/src/{unpatched,patched}: the patched tree has every
# patch of the package applied, in order, as prepare() does.
prepare_trees() {
	local ver tar
	ver=$(pkgver)
	tar="$WORK/keyd-$ver.tar.gz"
	mkdir -p "$WORK/src"

	if [ ! -f "$tar" ]; then
		curl -fsSL -o "$tar.part" "https://github.com/rvaiya/keyd/archive/refs/tags/v$ver.tar.gz"
		mv "$tar.part" "$tar"
	fi
	echo "$(tarball_sha)  $tar" | sha256sum -c --quiet - || { echo "checksum mismatch: $tar" >&2; exit 1; }

	rm -rf "$WORK/src/unpatched" "$WORK/src/patched"
	tar -xzf "$tar" -C "$WORK/src" && mv "$WORK/src/keyd-$ver" "$WORK/src/unpatched"
	tar -xzf "$tar" -C "$WORK/src" && mv "$WORK/src/keyd-$ver" "$WORK/src/patched"

	local p
	for p in "$PKG"/*.patch; do
		patch -d "$WORK/src/patched" -sNp1 -i "$p" || { echo "does not apply: $p" >&2; exit 1; }
	done
}

# The variants every case runs against. unpatched-ndebug is the unpatched code
# with its asserts compiled out: it shows what an assert-only bound was
# guarding (an out-of-bounds write, a read past the end) rather than an abort.
VARIANTS=(unpatched unpatched-ndebug patched)
variant_tree() { case $1 in unpatched*) echo "$WORK/src/unpatched" ;; patched) echo "$WORK/src/patched" ;; esac; }
variant_flags() { case $1 in *-ndebug) echo -DNDEBUG ;; esac; }

# One line describing how a run ended, from its exit code and output.
classify() {
	local rc=$1 log=$2 what loc
	if [ "$rc" = 124 ] || [ "$rc" = 137 ]; then
		echo "hangs: no answer within ${TIMEOUT}s"
	elif what=$(grep -aoE 'ERROR: AddressSanitizer: [A-Za-z-]+' "$log" | head -1) && [ -n "$what" ]; then
		loc=$(grep -aoE '#[0-9]+ 0x[0-9a-f]+ in [^ ]+ [^ ]*/src/[^ ]+' "$log" | head -1 | sed -E 's/.* in ([^ ]+) .*\/src\/([^ ]+)/\1 \2/')
		echo "ASan ${what#ERROR: AddressSanitizer: }${loc:+ in $loc}"
	elif what=$(grep -aoE '[^ /]+\.c:[0-9]+:[0-9]+: runtime error: .*' "$log" | head -1) && [ -n "$what" ]; then
		echo "UBSan ${what%%: runtime error:*}: $(echo "${what#*runtime error: }" | cut -c1-70)"
	elif what=$(grep -aoE '[^ /]+\.c:[0-9]+: [a-z0-9_]+: Assertion .* failed' "$log" | head -1) && [ -n "$what" ]; then
		echo "assert ${what%%:*}:$(echo "$what" | cut -d: -f2) aborts the daemon"
	elif [ "$rc" -gt 128 ] && [ "$rc" -lt 160 ]; then
		echo "killed by SIG$(kill -l $((rc - 128)))"
	elif [ "$rc" = 3 ]; then
		echo "$(tail -1 "$log")"
	elif [ "$rc" != 0 ]; then
		echo "exits with $rc: $(grep -av '^key:' "$log" | tail -1 | cut -c1-40)"
	else
		echo ok
	fi
}

# Table output. A case passes when the patched build is clean and at least one
# unpatched build shows the problem (so the reproducer is known to reproduce).
declare -a RESULTS=()
FAILED=0

report_header() {
	printf '\n%s\n' "$1"
	printf '%-4s %-26s %-46s %-46s %s\n' ID CASE UNPATCHED "UNPATCHED, NO ASSERTS" PATCHED
}

# report <id> <case> <unpatched> <ndebug> <patched> [expect]
# expect: "repro" (default) or "clean" (a check that both should pass)
report() {
	local id=$1 name=$2 a=$3 b=$4 c=$5 expect=${6:-repro} verdict=PASS
	if [ "$c" != ok ]; then verdict=FAIL; fi
	if [ "$expect" = repro ] && [ "$a" = ok ] && [ "$b" = ok ]; then verdict="FAIL (does not reproduce)"; fi
	[ "$verdict" = PASS ] || FAILED=$((FAILED + 1))
	printf '%-4s %-26s %-46s %-46s %-20s %s\n' "$id" "$name" "${a:0:46}" "${b:0:46}" "${c:0:20}" "$verdict"
}
