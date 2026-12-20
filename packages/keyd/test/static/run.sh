#!/bin/bash
# Static analysis of the unpatched and the patched tree: gcc -fanalyzer,
# cppcheck and clang-tidy (the clang static analyzer plus the bugprone checks
# that are about memory and integers, not style). For each tool it lists what
# the patches remove, and what is left with its verdict from triage.txt.
#
# Run through ../run.sh static (which prepares the trees), or directly once
# they exist.
set -euo pipefail
. "$(dirname "$0")/../lib.sh"

DEFS=(-std=c11 -D_DEFAULT_SOURCE '-DVERSION="x"' '-DSOCKET_PATH="/x"' '-DCONFIG_DIR="/x"' '-DDATA_DIR="/x"')
# Run from the root of a tree.
sources() { printf '%s\n' src/*.c src/vkbd/uinput.c src/vkbd/usb-gadget.c; }
TIDY_CHECKS='-*,clang-analyzer-*,-clang-analyzer-security.insecureAPI.*,-clang-analyzer-optin.core.EnumCastOutOfRange,bugprone-sizeof-expression,bugprone-suspicious-memset-usage,bugprone-not-null-terminated-result,bugprone-too-small-loop-variable,bugprone-signed-char-misuse,bugprone-suspicious-string-compare,bugprone-integer-division,bugprone-misplaced-widening-cast,cert-str34-c'
OUT="$WORK/static"
mkdir -p "$OUT"

# Each tool prints one finding per line as "<file>: <check>: <message>", with
# no line numbers, so a finding matches across the two trees.
gcc_analyzer() {
	local f
	# -fanalyzer runs as part of compilation: -fsyntax-only would skip it.
	for f in $(sources); do
		gcc "${DEFS[@]}" -fanalyzer -c -o /dev/null "$f" 2>&1 || true
	done | { grep -E ': warning: .*\[-Wanalyzer' || true; } | sed -E 's#^.*(src/[^:]+):[0-9]+:[0-9]+: warning: (.*) \[(-Wanalyzer[^]]+)\]#\1: \3: \2#'
}

cppcheck_run() {
	cppcheck -q --enable=warning,portability --inconclusive --std=c11 -D__linux__ \
		-DVERSION='"x"' -DSOCKET_PATH='"/x"' -DCONFIG_DIR='"/x"' -DDATA_DIR='"/x"' \
		--template='{file}: {id}: {message}' src 2>&1
}

clang_tidy_run() {
	# shellcheck disable=SC2046
	clang-tidy -quiet --checks="$TIDY_CHECKS" $(sources) -- "${DEFS[@]}" 2>/dev/null |
		{ grep -E ': warning: ' || true; } | sed -E 's#^.*(src/[^:]+):[0-9]+:[0-9]+: warning: (.*) \[([^]]+)\]#\1: \3: \2#'
}

verdict() {
	# triage.txt: "<file>: <check>" TAB "<verdict>"
	local key
	key=$(echo "$1" | cut -d: -f1-2)
	awk -F'\t' -v k="$key" '$1 == k { print $2; found = 1 } END { if (!found) print "NOT TRIAGED" }' "$HERE/static/triage.txt"
}

NEW=0
for tool in gcc_analyzer cppcheck_run clang_tidy_run; do
	if ! command -v "$(case $tool in gcc_analyzer) echo gcc ;; cppcheck_run) echo cppcheck ;; clang_tidy_run) echo clang-tidy ;; esac)" > /dev/null; then
		printf '\n%s: not installed, skipped\n' "$tool"
		continue
	fi
	for v in unpatched patched; do
		(cd "$WORK/src/$v" && $tool) | sort -u > "$OUT/$tool-$v.txt"
	done

	printf '\n%s: %d findings unpatched, %d patched\n' "${tool%_run}" \
		"$(wc -l < "$OUT/$tool-unpatched.txt")" "$(wc -l < "$OUT/$tool-patched.txt")"
	comm -23 "$OUT/$tool-unpatched.txt" "$OUT/$tool-patched.txt" | sed 's/^/  fixed    /'
	while IFS= read -r line; do
		[ -n "$line" ] || continue
		v=$(verdict "$line")
		[ "$v" != "NOT TRIAGED" ] || NEW=$((NEW + 1))
		printf '  left     %s\n           -> %s\n' "$line" "$v"
	done < <(comm -13 "$OUT/$tool-unpatched.txt" "$OUT/$tool-patched.txt"; comm -12 "$OUT/$tool-unpatched.txt" "$OUT/$tool-patched.txt")
done

echo
if [ "$NEW" = 0 ]; then
	echo "static: every finding on the patched tree is triaged"
else
	echo "static: $NEW finding(s) on the patched tree are not in triage.txt"
	exit 1
fi
