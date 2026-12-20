#!/bin/bash
# Shows each bug the patches fix: on the unpatched code, on the unpatched code
# without asserts, and on the patched code. See ../README.md.
#
#   test/run.sh units    function-level reproducers, no root          (~1 min)
#   test/run.sh live     the real daemon, devices and socket, in a VM  (~3 min)
#   test/run.sh static   gcc -fanalyzer, cppcheck, clang-tidy, both trees
#   test/run.sh          all three
#
# Work files go to ${KEYD_TEST_WORK:-~/.cache/keyd-test}. Exits non-zero when
# a case fails: the patched build is not clean, or the unpatched builds do not
# show the problem the case is for.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

UNITS_SRC=(config dbg device evloop ini ipc keyboard keys log macro string unicode util)

build_units() {
	local v tree
	mkdir -p "$WORK/bin"
	for v in "${VARIANTS[@]}"; do
		tree=$(variant_tree "$v")
		# shellcheck disable=SC2046
		cc "${SAN[@]}" $(variant_flags "$v") -std=c11 -D_DEFAULT_SOURCE -w \
			-DVERSION='"test"' -DSOCKET_PATH="\"$WORK/units.sock\"" \
			-DCONFIG_DIR="\"$WORK/gen\"" -DDATA_DIR="\"$WORK/gen\"" \
			-iquote "$tree/src" -o "$WORK/bin/units-$v" "$HERE/units/units.c" \
			$(printf "$tree/src/%s.c " "${UNITS_SRC[@]}") "$tree/src/vkbd/stdout.c" -lpthread
	done
}

# Configs that are too big or oddly named to keep in the repository.
gen_configs() {
	local g="$WORK/gen" i
	rm -rf "$g" && mkdir -p "$g"

	# A config file name with printf conversions in it, and a line that warns.
	printf '[ids]\n*\n\n[main]\nnotakey = a\n' > "$g/x%s%s%s%s%s%s%s%s.conf"

	# An include whose path is ~1000 characters, of a file with a line that
	# warns: the warning, coloured, fills colorize()'s 1024-byte buffer.
	printf '[main]\nnotakey = a\n' > "$g/common"
	{ printf '[ids]\n*\ninclude '; for i in $(seq 490); do printf './'; done; printf 'common\n'; } > "$g/long-include.conf"

	# Limits that only an assert enforced.
	{ printf '[ids]\n'; for i in $(seq 65); do printf '%04x:%04x\n' "$i" "$i"; done; } > "$g/ids-65.conf"
	{ printf '[ids]\n*\n\n[main]\n# '; head -c 5000 /dev/zero | tr '\0' x; printf '\n'; } > "$g/line-5000.conf"
	{ printf '[ids]\n*\n'; for i in $(seq 33); do printf '[l%d]\n' "$i"; done; } > "$g/sections-33.conf"
	{ printf '[ids]\n*\n\n[main]\n'; for i in $(seq 1025); do printf 'a = b\n'; done; } > "$g/entries-1025.conf"
	{ printf '[ids]\n*\n'; for i in $(seq 4100); do printf '#\n'; done; } > "$g/lines-4100.conf"
	{ printf '[ids]\n*\n'; for i in $(seq 700); do printf '# %0100d\n' 0; done; } > "$g/bytes-70k.conf"
	{ printf '[ids]\n*\n'; for i in $(seq 130); do printf 'include common\n'; done; } > "$g/includes-130.conf"
	{ printf '[ids]\n*\ninclude '; head -c 4080 /dev/zero | tr '\0' a; printf '\n'; } > "$g/include-path-4080.conf"
}

# unit <id> <case> <units args...>
unit() {
	local id=$1 name=$2 v rc
	shift 2
	local -a out=()
	for v in "${VARIANTS[@]}"; do
		local log="$WORK/log/units-$name-$v.log"
		set +e
		{ timeout -s KILL "$TIMEOUT" "$WORK/bin/units-$v" "$@" > "$log" 2>&1; } 2>/dev/null
		rc=$?
		set -e
		out+=("$(classify "$rc" "$log")")
	done
	report "$id" "$name" "${out[@]}"
}

run_units() {
	local c="$HERE/units/conf" g="$WORK/gen"
	mkdir -p "$WORK/log"
	echo "Building the function-level reproducers..."
	build_units
	gen_configs

	report_header "Function-level reproducers (test/units): keyd's own functions, fed what the daemon would be fed"
	unit K02 composite-9-layers       press "$c/composite.conf" a
	unit K03 section-empty-name       config "$c/empty-section.conf"
	unit K03 section-colon-only       config "$c/colon-section.conf"
	unit K04 bind-6-arguments         bind "$c/plain.conf" 'a = swap(a,b,c,d,e,f)'
	unit K05 percent-in-config-path   config "$g/x%s%s%s%s%s%s%s%s.conf"
	unit K06 section-name-300         ini-name
	unit K07 warning-1024-bytes       config-tty "$g/long-include.conf"
	unit K08 ids-65                   config "$g/ids-65.conf"
	unit K08 line-5000-chars          config "$g/line-5000.conf"
	unit K08 sections-33              config "$g/sections-33.conf"
	unit K08 entries-1025             config "$g/entries-1025.conf"
	unit K08 lines-4100               config "$g/lines-4100.conf"
	unit K08 bytes-70k                config "$g/bytes-70k.conf"
	unit K08 includes-130             config "$g/includes-130.conf"
	unit K08 include-path-4080        config "$g/include-path-4080.conf"
	unit K09 key-sequence-C-          keyseq
	unit K11 input-truncated-utf8     ipc-input $'\xe2'
	unit K11 macro-truncated-utf8     ipc-macro $'\xf0'
	unit K12 client-sends-4-bytes     ipc-short
	unit K13 client-sends-nothing     ipc-silent
	unit K14 client-hangs-up          ipc-hangup
	unit K16 overload-queue-full      overload "$c/overload.conf"
	unit K17 chord-queue-full         chordhold "$c/chordhold.conf"
	unit K18 four-chords-held         chords "$c/chords.conf"
	unit K19 macro-timeouts-200       macros "$c/macro.conf"
	unit K20 abs-axis-min-eq-max      abs 5 0 0
	unit K21 abs-axis-value-3e6       abs 3000000 0 4000000
	unit K27 wheel-value-int-min      scroll "$c/plain.conf" -2147483648
	unit K28 clock-past-2^31-ms       timestamps
	vkbd32
}

# K29: vkbd_init() allocates sizeof(pointer). On 64-bit that is the size of the
# struct by coincidence (two ints), so it shows only in a 32-bit build.
vkbd32() {
	local v rc
	local -a out=()
	for v in "${VARIANTS[@]}"; do
		local tree log="$WORK/log/units-vkbd32-$v.log"
		tree=$(variant_tree "$v")
		set +e
		# shellcheck disable=SC2046
		cc -m32 -g -fsanitize=address $(variant_flags "$v") -std=c11 -D_DEFAULT_SOURCE -w -iquote "$tree/src" \
			-o "$WORK/bin/vkbd32-$v" "$HERE/units/vkbd32.c" "$tree/src/vkbd/uinput.c" "$tree/src/util.c" -lpthread > "$log" 2>&1
		rc=$?
		if [ $rc = 0 ]; then
			{ timeout -s KILL "$TIMEOUT" "$WORK/bin/vkbd32-$v" > "$log" 2>&1; } 2>/dev/null
			rc=$?
			out+=("$(classify "$rc" "$log")")
		else
			out+=("skipped: no 32-bit ASan (lib32-gcc-libs)")
		fi
		set -e
	done
	if [[ ${out[2]} == skipped* ]]; then
		printf '%-4s %-26s %s\n' K29 vkbd-alloc-32-bit "${out[2]}"
	else
		report K29 vkbd-alloc-32-bit "${out[@]}"
	fi
}

run_static() { "$HERE/static/run.sh"; }
run_live() { "$HERE/live/vm.sh"; }

what=${1:-all}
prepare_trees
case $what in
units) run_units ;;
static) run_static ;;
live) run_live ;;
all) run_units; run_static; run_live ;;
*) echo "usage: $0 [units|live|static|all]" >&2; exit 2 ;;
esac

if [ "$what" = units ] || [ "$what" = all ]; then
	echo
	if [ "$FAILED" = 0 ]; then echo "units: all cases pass"; else echo "units: $FAILED failing"; exit 1; fi
fi
