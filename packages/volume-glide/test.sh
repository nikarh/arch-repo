#!/usr/bin/env bash
# Tests of volume-glide, run by tools/c-check/run (on CI), which sets SANITIZERS, PKG_CFLAGS, PKG_LIBS and TARGET.
# A build with the sanitizers and -DTESTING (the sink and the source are a file, no sound server, no notifications)
# whose glide exits after 1 s without keys, so that the sanitizers see it exit (LSan checks for leaks then), often,
# and ends a hold whose release never came after 1 s.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
: "${TARGET:=$PWD/target}"
TARGET=$(realpath "$TARGET")
ROOT="$TARGET/test"
BIN="$TARGET/volume-glide-test"

rm -rf "$ROOT"
mkdir -p "$ROOT/logs"
# The socket's path has to fit in 108 bytes, wherever this is checked out
RUN=$(mktemp -d)
trap 'rm -rf "$RUN"' EXIT
# shellcheck disable=SC2086
clang $SANITIZERS -DTESTING -DIDLE=1.0 -DLONGEST_HOLD=1.0 $PKG_CFLAGS -o "$BIN" volume-glide.c $PKG_LIBS

export VOLUME_GLIDE_STATE="$ROOT/state" XDG_RUNTIME_DIR="$RUN"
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

state() {  # state VOLUME MUTED MIC MIC_MUTED
    echo "$*" > "$VOLUME_GLIDE_STATE"
}
volume() {
    read -r v _ < "$VOLUME_GLIDE_STATE"
    echo "$v"
}
field() {
    awk -v n="$1" '{ print $n }' "$VOLUME_GLIDE_STATE"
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
near() {  # near VALUE EXPECTED TOLERANCE
    awk -v v="$1" -v e="$2" -v t="$3" 'BEGIN { exit !(v >= e - t && v <= e + t) }'
}

echo "== a tap is one of 16 steps, at once"
state 50 0 40 0
"$BIN" press up
"$BIN" release up
[[ $(volume) == 56 ]] && ok "tap: $(volume)%" || fail "tap: $(volume)%, not 56"
"$BIN" press down
"$BIN" release down
[[ $(volume) == 50 ]] && ok "and back: $(volume)%" || fail "back: $(volume)%, not 50"
settle

echo "== a press repeated while the key is held is the same press"
"$BIN" press up
"$BIN" press up
"$BIN" release up
[[ $(volume) == 56 ]] && ok "one step: $(volume)%" || fail "repeated press: $(volume)%, not 56"
state 50 0 40 0
settle

echo "== a release with no glide running starts none"
"$BIN" release up
[[ $(glides) == 0 ]] && ok "none started" || fail "a release started a glide"

echo "== held: a step, then 100% a second (VOLUME_GLIDE_SWEEP=1) from 200 ms after the press, until the release"
state 20 0 40 0
export VOLUME_GLIDE_SWEEP=1
samples="$ROOT/samples"
start=$EPOCHREALTIME
"$BIN" press up
( for _ in $(seq 100); do echo "$EPOCHREALTIME $(volume)"; sleep 0.01; done ) > "$samples" &
sampler=$!
sleep 0.7
"$BIN" release up
release=$EPOCHREALTIME
held=$(volume)
wait "$sampler"
# 20 + a step + 0.5 s at 100% a second
near "$held" 76 6 && ok "held 0.7 s: $held%" || fail "held 0.7 s: $held%, not about 76"
[[ $(volume) == "$held" ]] && ok "stops at the release" || fail "went on after the release: $held% then $(volume)%"
awk -v s="$start" -v r="$release" '
    { t = $1 - s; if ($1 > r) exit; if (n && $2 < last) down++; if ($2 != last || !n) moved = t;
      if (t > 0.25 && t - moved > 0.1) { still = t; exit } last = $2; n++ }
    END { if (down) { print "went down"; exit 1 } if (still) { printf "stood still at %.2f s\n", still; exit 1 } }
' "$samples" && ok "moves steadily while held" || fail "held key"
settle
unset VOLUME_GLIDE_SWEEP

echo "== held without VOLUME_GLIDE_SWEEP: 200% a second, from one end to the other in 0.5 s"
state 0 0 40 0
"$BIN" press up
sleep 0.45
"$BIN" release up
held=$(volume)
# a step + 0.25 s at 200% a second
near "$held" 56 8 && ok "held 0.45 s: $held%" || fail "held 0.45 s: $held%, not about 56"
settle

echo "== a hold whose release never came ends"
state 0 0 40 0
"$BIN" press up
sleep 1.6
stopped=$(volume)
sleep 0.3
[[ $(volume) == "$stopped" ]] && ok "stopped at $stopped%" || fail "still moving: $stopped% then $(volume)%"
settle

echo "== the ends"
state 3 0 40 0
"$BIN" press down; "$BIN" release down
[[ $(volume) == 0 ]] && ok "bottom: 0%" || fail "bottom: $(volume)%"
state 97 0 40 0
"$BIN" press up; "$BIN" release up
[[ $(volume) == 100 ]] && ok "top: 100%" || fail "top: $(volume)%"
state 120 0 40 0
"$BIN" press up; "$BIN" release up
[[ $(volume) == 120 ]] && ok "up from 120% (set elsewhere) stays: $(volume)%" || fail "up from 120%: $(volume)%"
"$BIN" press down; "$BIN" release down
[[ $(volume) == 114 ]] && ok "down from 120%: $(volume)%" || fail "down from 120%: $(volume)%, not 114"
settle

echo "== mute and the microphone's"
state 50 0 40 0
"$BIN" mute
[[ $(field 2) == 1 ]] && ok "muted" || fail "not muted"
"$BIN" press up; "$BIN" release up
[[ $(field 2) == 1 && $(volume) == 56 ]] && ok "the volume changes, still muted" || fail "after mute: $(cat "$VOLUME_GLIDE_STATE")"
"$BIN" mute
[[ $(field 2) == 0 ]] && ok "unmuted" || fail "not unmuted"
"$BIN" mic-mute
[[ $(field 4) == 1 && $(field 3) == 40 ]] && ok "microphone muted" || fail "microphone: $(cat "$VOLUME_GLIDE_STATE")"
"$BIN" mic-mute
[[ $(field 4) == 0 ]] && ok "microphone unmuted" || fail "microphone not unmuted"
settle

echo "== 50 keys at once with no glide running start exactly one"
state 50 0 40 0
pids=()
for i in $(seq 50); do
    if (( i % 2 )); then "$BIN" press up & else "$BIN" release up & fi
    pids+=($!)
done
failed=0
for pid in "${pids[@]}"; do wait "$pid" || failed=$((failed + 1)); done
running=$(glides)
[[ $failed == 0 ]] && ok "all 50 keys taken" || fail "$failed of 50 keys failed"
[[ $running == 1 ]] && ok "one glide" || fail "$running glides"
"$BIN" release up
settle
[[ ! -e $XDG_RUNTIME_DIR/volume-glide.sock ]] && ok "the socket is gone after it exits" || fail "the socket stayed"

echo "== 300 taps at random moments, many as the glide exits"
failed=0
pids=()
for i in $(seq 300); do
    { "$BIN" press down && "$BIN" release down; } &
    pids+=($!)
    sleep "0.0$((RANDOM % 10))"
    if (( i % 40 == 0 )); then sleep "0.$((90 + RANDOM % 15))"; fi
done
for pid in "${pids[@]}"; do wait "$pid" || failed=$((failed + 1)); done
[[ $failed == 0 ]] && ok "all 300 taps taken" || fail "$failed of 300 taps failed"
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
