#!/bin/bash
# The live cases: a real keyd daemon (built by vm.sh with ASan and UBSan, the
# uinput backend, its config in /tmp/kt-<variant>/etc and its socket at
# /tmp/kt-<variant>.sock), real input devices made through /dev/uinput, and the
# real socket. Run as root, in the VM vm.sh boots: it creates and destroys
# input devices and starts daemons that grab them.
#
# Every case runs once per variant (unpatched, unpatched without asserts,
# patched). After the case's actions the daemon is asked to answer on its
# socket: a daemon that died, or does not answer within 3 s, is the result.
set -uo pipefail
. "$(dirname "$0")/../lib.sh"
WORK=$1
TIMEOUT=3
BIN="$WORK/live/bin"
mkdir -p "$WORK/log"

modprobe uinput 2>/dev/null || true
[ -w /dev/uinput ] || { echo "no /dev/uinput" >&2; exit 1; }

# Test devices: 1209 is the pid.codes vendor id, the products are ours.
KBD=1209:0001     # managed by the test configs
MOUSE=1209:0002   # not managed: keyd only watches it
MMOUSE=1209:0003  # managed mouse

V= PID= VPID= ETC= SOCK= LOG= RC_OVERRIDE= NOTE=

vdev() { "$BIN/vdev" "$@"; }
# Starts vdev in the background with its devices held until finish.
vdev_bg() { "$BIN/vdev" "$@" hold < <(sleep 600) & VPID=$!; }
# The client waits for the reply forever if the daemon dies (it loops on EOF).
client() { timeout 5 "$BIN/client-$V" "$@"; }

conf() { mkdir -p "$ETC" && printf '%b' "$1" > "$ETC/${2:-default}.conf"; }

reset() {
	V=$1
	ETC=/tmp/kt-$V/etc
	SOCK=/tmp/kt-$V.sock
	LOG="$WORK/log/live-$NAME-$V.log"
	PID= VPID= RC_OVERRIDE= NOTE=
	rm -rf "/tmp/kt-$V" "$SOCK" "$SOCK.lock"
	mkdir -p "$ETC"
}

# start [prefix command...]: starts the daemon, waits until it answers or dies.
start() {
	"$@" "$BIN/keyd-$V" > "$LOG" 2>&1 &
	PID=$!
	local i
	for i in $(seq 50); do
		kill -0 "$PID" 2> /dev/null || return 0
		[ -S "$SOCK" ] && "$BIN/ipcpoke-$V" "$SOCK" ping 2> /dev/null && return 0
		sleep 0.1
	done
}

# The daemon's state after the case, in RESULT: dead (and how), hung, or ok.
# Not run in $(...): wait only reaches children of this shell.
# Signals the daemon. Started under a wrapper (unshare --fork, which ignores
# SIGTERM while it waits), the daemon is the wrapper's child.
signal_daemon() { pkill "-$1" -P "$PID" 2> /dev/null; kill "-$1" "$PID" 2> /dev/null; }

finish() {
	local rc
	if kill -0 "$PID" 2> /dev/null; then
		if "$BIN/ipcpoke-$V" "$SOCK" ping 2> /dev/null; then
			rc=0
			signal_daemon TERM
		else
			rc=124
			signal_daemon KILL
		fi
		wait "$PID" 2> /dev/null
	else
		wait "$PID" 2> /dev/null
		rc=$?
	fi
	[ -z "$VPID" ] || { kill "$VPID" 2> /dev/null; wait "$VPID" 2> /dev/null; }
	if [ -n "$RC_OVERRIDE" ] && [ "$rc" = 0 ]; then
		rc=$RC_OVERRIDE
		echo "$NOTE" >> "$LOG"
	fi
	RESULT=$(classify "$rc" "$LOG")
}

# live <id> <name> <function>: runs the function for every variant.
live() {
	local id=$1 v
	NAME=$2
	local -a out=()
	for v in "${VARIANTS[@]}"; do
		reset "$v"
		"$3"
		finish
		out+=("$RESULT")
	done
	report "$id" "$NAME" "${out[@]}"
}

event_node() {
	local n
	for n in /sys/class/input/event*; do
		[ "$(cat "$n/device/name" 2> /dev/null)" = "$1" ] && { echo "/dev/input/${n##*/}"; return; }
	done
}

# --- cases -----------------------------------------------------------------

c_reload_listen() {
	# `keyd reload` frees the keyboards; the next client of `keyd listen` reads
	# the active keyboard's layers through the stale pointer.
	conf "[ids]\n$KBD\n\n[main]\na = b\n"
	start
	vdev_bg kbd $KBD sleep 700 tap 0 a
	sleep 1
	client reload > /dev/null 2>&1
	timeout 2 "$BIN/client-$V" listen > /dev/null 2>&1
	sleep 0.3
}

c_reload_timeout() {
	# The crash seen on 2026-12-20: an overloaded key is held, so a timeout is
	# pending; `keyd reload` runs; the timeout fires on the freed keyboard.
	conf "[ids]\n$KBD\n\n[main]\ncapslock = overloadt(control, esc, 1500)\n"
	start
	vdev_bg kbd $KBD sleep 700 press 0 capslock
	sleep 1
	client reload > /dev/null 2>&1
	sleep 2
}

c_composite() {
	conf "[ids]\n$KBD\n\n[l]\n\n[main]\na = b\n\n[l+l+l+l+l+l+l+l+l]\na = c\n"
	start
	vdev kbd $KBD sleep 700 tap 0 a sleep 200
}

c_empty_section() {
	conf "[ids]\n$KBD\n\n[]\n"
	start
}

c_bind_args() {
	conf "[ids]\n$KBD\n\n[main]\na = b\n"
	start
	client bind 'a = swap(a,b,c,d,e,f)' > /dev/null 2>&1
}

c_percent_path() {
	conf "[ids]\n$KBD\n\n[main]\nnotakey = a\n" 'x%s%s%s%s%s%s%s%s'
	start
}

c_ids_65() {
	local body="[ids]\n" i
	for i in $(seq 65); do body+=$(printf '%04x:%04x' "$i" "$i")"\n"; done
	conf "$body"
	start
}

c_sections_33() {
	local body="[ids]\n$KBD\n" i
	for i in $(seq 33); do body+="[l$i]\n"; done
	conf "$body"
	start
}

c_input_utf8() {
	conf "[ids]\n$KBD\n"
	start
	client input $'\xe2' > /dev/null 2>&1
}

c_client_short() {
	conf "[ids]\n$KBD\n"
	start
	"$BIN/ipcpoke-$V" "$SOCK" short
	sleep 0.5
}

c_client_silent() {
	conf "[ids]\n$KBD\n"
	start
	"$BIN/ipcpoke-$V" "$SOCK" silent 30 &
	sleep 0.5
}

c_client_hangup() {
	conf "[ids]\n$KBD\n"
	start
	local i
	for i in $(seq 20); do "$BIN/ipcpoke-$V" "$SOCK" hangup 2> /dev/null || break; done
	sleep 0.3
}

c_overload_queue() {
	# Hold an overloaded key and click an unmanaged mouse: each click is queued.
	conf "[ids]\n$KBD\n\n[main]\ncapslock = overloadt(control, esc, 2000)\n"
	start
	vdev kbd $KBD mouse $MOUSE sleep 700 press 0 capslock click 1 20 sleep 200 release 0 capslock sleep 200
}

c_chord_queue() {
	conf "[ids]\n$KBD\n\n[global]\nchord_hold_timeout = 2000\n\n[main]\na+b = x\n"
	start
	# Hold a chord, then click 20 times while keyd waits for chord_hold_timeout:
	# every click is queued as a press and a release.
	vdev kbd $KBD mouse $MOUSE sleep 700 press 0 a press 0 b sleep 20 click 1 20 sleep 200 release 0 a release 0 b sleep 200
}

c_four_chords() {
	conf "[ids]\n$KBD\n\n[main]\na+b = x\nc+d = x\ne+f = x\ng+h = x\n"
	start
	vdev kbd $KBD sleep 700 press 0 a press 0 b press 0 c press 0 d press 0 e press 0 f press 0 g press 0 h sleep 300
}

c_wheel_macro() {
	# A free-spinning wheel bound to a macro: each notch schedules a wake-up.
	conf "[ids]\n$MMOUSE\n\n[main]\nscrollup = macro(a)\n"
	start
	vdev mouse $MMOUSE sleep 700 wheel 0 1 200 sleep 300
}

c_abs_zero_range() {
	# Any absolute device, managed or not: keyd reads them all.
	conf "[ids]\n$KBD\n"
	start
	vdev abs 1209:0004 0 0 sleep 700 absx 0 5 sleep 300
}

c_abs_overflow() {
	conf "[ids]\n$KBD\n"
	start
	vdev abs 1209:0004 0 4000000 sleep 700 absx 0 3000000 sleep 300
}

devices_to_65() { echo $((65 - $(ls /dev/input/event* 2> /dev/null | wc -l))); }

c_devices_at_start() {
	conf "[ids]\n$KBD\n"
	vdev_bg many "$(devices_to_65)"
	sleep 1
	start
}

c_devices_plugged() {
	conf "[ids]\n$KBD\n"
	start
	vdev_bg many "$(devices_to_65)"
	sleep 2
}

c_led_unplugged() {
	# A compositor sets Caps Lock's LED on keyd's virtual keyboard while a
	# grabbed keyboard is being unplugged. keyd is stopped for the two, so they
	# reach it in the same poll() pass, as when it is busy for a moment: the
	# virtual keyboard comes first in its table, and keyd passes the LED on to
	# the keyboard that is gone.
	conf "[ids]\n$KBD\n"
	start
	local node
	node=$(event_node "keyd virtual keyboard")
	[ -n "$node" ] || { echo "no keyd virtual keyboard" >> "$LOG"; return; }
	vdev kbd $KBD sleep 700 signal "$PID" STOP destroy 0 led "$node" 1 signal "$PID" CONT sleep 500
}

c_replug_fds() {
	conf "[ids]\n$KBD\n"
	start
	local before after i script=()
	before=$(ls "/proc/$PID/fd" | wc -l)
	for i in $(seq 0 99); do script+=(kbd 1209:0005 sleep 40 destroy "$i" sleep 10); done
	vdev "${script[@]}"
	sleep 0.5
	kill -0 "$PID" 2> /dev/null || return
	after=$(ls "/proc/$PID/fd" | wc -l)
	if [ $((after - before)) -ge 50 ]; then
		RC_OVERRIDE=3 NOTE="leaks $((after - before)) fds over 100 replugs"
	fi
}

c_wheel_int_min() {
	conf "[ids]\n$MMOUSE\n"
	start
	vdev mouse $MMOUSE sleep 700 wheel 0 -2147483648 1 sleep 300
}

c_clock_wrap() {
	# A time namespace starts the daemon's CLOCK_MONOTONIC 2 s before 2^31 ms
	# (24.8 days); a key struck after that is timestamped past it.
	conf "[ids]\n$KBD\n\n[main]\na = b\n"
	local mono off
	mono=$(awk '/^now at/ { printf "%d", $3 / 1e9; exit }' /proc/timer_list)
	off=$((2147483 - mono - 2))
	start unshare --time --monotonic="$off" --fork
	vdev kbd $KBD sleep 700 tap 0 a sleep 2500 tap 0 a sleep 300
}

report_header "Live cases (test/live): the daemon, input devices and the socket, in a VM"
live K01 reload-then-listen        c_reload_listen
live K01 reload-while-key-held     c_reload_timeout
live K02 composite-9-layers        c_composite
live K03 section-empty-name        c_empty_section
live K04 bind-6-arguments          c_bind_args
live K05 percent-in-config-path    c_percent_path
live K08 ids-65                    c_ids_65
live K08 sections-33               c_sections_33
live K11 input-truncated-utf8      c_input_utf8
live K12 client-sends-4-bytes      c_client_short
live K13 client-sends-nothing      c_client_silent
live K14 client-hangs-up           c_client_hangup
live K16 overload-queue-full       c_overload_queue
live K17 chord-queue-full          c_chord_queue
live K18 four-chords-held          c_four_chords
live K19 wheel-spins-macro         c_wheel_macro
live K20 abs-axis-min-eq-max       c_abs_zero_range
live K21 abs-axis-value-3e6        c_abs_overflow
live K22 65-devices-at-start       c_devices_at_start
live K23 65-devices-plugged        c_devices_plugged
live K24 led-on-unplugged-kbd      c_led_unplugged
live K25 replug-100-times          c_replug_fds
live K27 wheel-value-int-min       c_wheel_int_min
live K28 clock-past-2^31-ms        c_clock_wrap

echo
if [ "$FAILED" = 0 ]; then echo "live: all cases pass"; else echo "live: $FAILED failing"; exit 1; fi
