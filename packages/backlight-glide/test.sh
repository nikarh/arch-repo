#!/usr/bin/env bash
# Tests of backlight-glide, run by tools/c-check/run (on CI), which sets SANITIZERS, PKG_CFLAGS, PKG_LIBS and TARGET.
# A build with the sanitizers and -DTESTING (a backlight in a folder of its own, no logind, no notifications) whose
# glide exits after 1 s without presses, so that the sanitizers see it exit (LSan checks for leaks then), often.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
: "${TARGET:=$PWD/target}"
TARGET=$(realpath "$TARGET")
ROOT="$TARGET/test"
BIN="$TARGET/backlight-glide-test"
TOP=38787

rm -rf "$ROOT"
mkdir -p "$ROOT/sys/panel" "$ROOT/logs"
# The socket's path has to fit in 108 bytes, wherever this is checked out
RUN=$(mktemp -d)
trap 'rm -rf "$RUN"' EXIT
# shellcheck disable=SC2086
clang $SANITIZERS -DTESTING -DIDLE=1.0 $PKG_CFLAGS -o "$BIN" backlight-glide.c $PKG_LIBS

echo raw > "$ROOT/sys/panel/type"
echo "$TOP" > "$ROOT/sys/panel/max_brightness"
export BACKLIGHT_GLIDE_SYSFS="$ROOT/sys" XDG_RUNTIME_DIR="$RUN"
export ASAN_OPTIONS="detect_leaks=1:abort_on_error=1:log_path=$ROOT/logs/asan"
export UBSAN_OPTIONS="print_stacktrace=1:halt_on_error=1:log_path=$ROOT/logs/ubsan"

FAILURES=0
fail() {
    echo "FAIL: $*"
    FAILURES=$((FAILURES + 1))
}
ok() {
    echo "ok: $*"
}

set_raw() {
    echo "$1" > "$ROOT/sys/panel/brightness"
}
raw() {
    cat "$ROOT/sys/panel/brightness"
}
level() {
    awk -v r="$(raw)" -v m="$TOP" 'BEGIN { r = r < 1 ? 1 : r; printf "%.1f", 1000 * ((r - 1) / (m - 1)) ^ (1 / 3) }'
}
glides() {
    pgrep -fc "^$BIN " || true
}
# Waits for the glide to exit after its idle second
settle() {
    for _ in $(seq 100); do
        [[ $(glides) == 0 ]] && return
        sleep 0.05
    done
    fail "the glide didn't exit when idle"
}
# The presses' rhythm is on a clock of its own: a sleep after each press would add the time the press took to every
# gap, which on CI turns taps into a held key's repeats
begin() {
    BEGAN=${EPOCHREALTIME/[.,]/}
}
at() {  # at MS: waits until so long after begin
    local left=$((BEGAN + $1 * 1000 - ${EPOCHREALTIME/[.,]/})) seconds
    if (( left > 0 )); then
        printf -v seconds '%d.%06d' $((left / 1000000)) $((left % 1000000))
        sleep "$seconds"
    fi
}
near() {  # near VALUE EXPECTED TOLERANCE
    awk -v v="$1" -v e="$2" -v t="$3" 'BEGIN { exit !(v >= e - t && v <= e + t) }'
}

echo "== a tap is one of 16 steps"
set_raw "$TOP"
"$BIN" down
sleep 0.7
near "$(level)" 937.5 1 && ok "tap: level $(level)" || fail "tap: level $(level), not 937.5"
settle

echo "== 50 presses at once with no glide running start exactly one"
set_raw 20000
pids=()
for i in $(seq 50); do
    if (( i % 2 )); then "$BIN" up & else "$BIN" down & fi
    pids+=($!)
done
failed=0
for pid in "${pids[@]}"; do wait "$pid" || failed=$((failed + 1)); done
running=$(glides)
[[ $failed == 0 ]] && ok "all 50 presses taken" || fail "$failed of 50 presses failed"
[[ $running == 1 ]] && ok "one glide" || fail "$running glides"
settle
[[ ! -e $XDG_RUNTIME_DIR/backlight-glide.sock ]] && ok "the socket is gone after it exits" || fail "the socket stayed"

echo "== 300 presses at random moments, many as the glide exits"
failed=0
pids=()
for i in $(seq 300); do
    "$BIN" up &
    pids+=($!)
    sleep "0.0$((RANDOM % 10))"
    if (( i % 40 == 0 )); then sleep "0.$((90 + RANDOM % 15))"; fi
done
for pid in "${pids[@]}"; do wait "$pid" || failed=$((failed + 1)); done
[[ $failed == 0 ]] && ok "all 300 presses taken" || fail "$failed of 300 presses failed"
settle

echo "== a held key: the firmware's press, a repeat 500 ms later, then every 250 ms"
set_raw "$TOP"
samples="$ROOT/samples"
: > "$samples"
start=$EPOCHREALTIME
begin
"$BIN" down
( for _ in $(seq 200); do echo "$EPOCHREALTIME $(level)"; sleep 0.01; done ) > "$samples" &
sampler=$!
for ms in 500 750; do at "$ms"; "$BIN" down; done
at 1000
release=$EPOCHREALTIME
wait "$sampler"
# Until the release the level only goes down, and never stands still for 100 ms
awk -v s="$start" -v r="$release" '
    { t = $1 - s; if ($1 > r) exit; if (n && $2 > last + 0.01) up++; if ($2 < last - 0.01 || !n) moved = t;
      if (t - moved > 0.1) { still = t; exit } last = $2; n++ }
    END { if (up) { print "went up"; exit 1 } if (still) { printf "stood still at %.2f s\n", still; exit 1 } }
' "$samples" && ok "moves steadily while held" || fail "held key: $(awk -v s="$start" -v r="$release" '{ t = $1 - s } $1 <= r && NR % 5 == 1 { printf "%.2f:%s ", t, $2 }' "$samples")"
# A tap, the first repeat as a tap's step, the second at 1200 levels a second for 250 ms
near "$(level)" "$(awk 'BEGIN { print 1000 - 62.5 - 62.5 - 0.25 * 1200 }')" 40 &&
    ok "held: level $(level)" || fail "held: level $(level)"
settle

echo "== quick taps go further each, slower taps are a step each"
# 5 quick taps: 1, 1.5, 2, 2.5 and 3 steps of 62.5
for case in "120 375" "250 375" "500 687.5"; do
    read -r gap want <<< "$case"
    set_raw "$TOP"
    begin
    for i in 0 1 2 3 4; do at $((i * gap)); "$BIN" down; done
    sleep 0.7
    near "$(level)" "$want" 2 && ok "5 taps $gap ms apart: level $(level)" || fail "5 taps $gap ms apart: level $(level), not $want"
    settle
done
set_raw "$TOP"
begin
ms=0
for key in down down down up; do at "$ms"; "$BIN" "$key"; ms=$((ms + 120)); done
sleep 0.7
near "$(level)" 781.25 2 && ok "turning back starts again at a step: level $(level)" || fail "turning back: level $(level), not 781.25"
settle

echo "== held from the top to the bottom"
set_raw "$TOP"
: > "$samples"
start=$EPOCHREALTIME
begin
"$BIN" down
( for _ in $(seq 200); do echo "$EPOCHREALTIME $(level)"; sleep 0.01; done ) > "$samples" &
sampler=$!
for ms in 500 750 1000 1250 1500; do at "$ms"; "$BIN" down; done
wait "$sampler"
bottom=$(awk -v s="$start" '$2 < 0.5 { printf "%.2f", $1 - s; exit }' "$samples")
[[ -n $bottom ]] && awk -v b="$bottom" 'BEGIN { exit !(b <= 1.8) }' && ok "at the bottom after $bottom s" ||
    fail "at the bottom after ${bottom:-never} s, not 1.4"
settle

echo "== a reading that isn't a number is skipped"
settle
echo "garbage" > "$ROOT/sys/panel/brightness"
"$BIN" up && ok "a press with no reading yet does nothing, and fails nothing" || fail "a press with no reading failed"
sleep 0.7
[[ $(cat "$ROOT/sys/panel/brightness") == garbage ]] && ok "nothing set from no reading" || fail "set from no reading: $(raw)"
set_raw 20000
"$BIN" up
sleep 0.7
near "$(level)" "$(awk 'BEGIN { print 1000 * (19999 / 38786) ^ (1 / 3) + 62.5 }')" 1 && ok "the next press goes on from a good reading" ||
    fail "after a good reading: level $(level)"
echo "-5" > "$ROOT/sys/panel/brightness"
"$BIN" up
sleep 0.7
near "$(level)" 62.5 1 && ok "one out of range is clamped: level $(level)" || fail "out of range: level $(level)"
settle

echo "== the ends"
set_raw 2
for _ in 1 2 3; do "$BIN" down; sleep 0.1; done
sleep 0.6
[[ $(raw) == 1 ]] && ok "the bottom stays lit: $(raw)" || fail "bottom: $(raw), not 1"
set_raw $((TOP - 5))
for _ in 1 2 3; do "$BIN" up; sleep 0.1; done
sleep 0.6
[[ $(raw) == "$TOP" ]] && ok "the top: $(raw)" || fail "top: $(raw), not $TOP"
settle

echo "== the sanitizers"
if compgen -G "$ROOT/logs/*" > /dev/null; then
    fail "sanitizer reports:"
    cat "$ROOT"/logs/*
else
    ok "nothing reported, also at each exit"
fi

if (( FAILURES > 0 )); then
    echo "$FAILURES failed"
    exit 1
fi
