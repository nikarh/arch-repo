# keyd 2.6.0, patched

Arch's `keyd` (extra, 2.6.0-5) with seven patches: upstream's fix for the segfault after `keyd reload`, and fixes
for every memory-safety bug, undefined behaviour and daemon abort found in 2.6.0 by an audit, sanitizers and static
analysis. keyd runs as root and grabs the keyboard: when it crashes, the keyboard loses its remaps without a word, and
when it hangs, the keyboards it grabbed stop typing.

`pkgrel` stays above extra's, so `pacman -Syu` keeps this build. Install it once with `sudo pacman -S nikarh/keyd`.

What started it: on 2026-12-20 keyd segfaulted one second after `system.sh` ran `keyd reload`. The core dump's stack
(`process_event` ← `kbd_process_events` ← `event_handler` on a timeout) is K01 below, upstream's
[#1320](https://github.com/rvaiya/keyd/issues/1320).

- [The patches](#the-patches)
- [The bugs](#the-bugs): one table, then each bug: where, how it is reached, what it did, the fix, the test
- [Checking it](#checking-it): `test/run.sh units|live|static`, what each part proves, the last results
- [Left as is](#left-as-is): what was looked at and not changed, and why
- [Updating](#updating)

## The patches

Each patch is one area, applies on 2.6.0 on top of the ones before it, and has the bugs it fixes in its message.

| Patch | Area | Bugs | Upstream |
|---|---|---|---|
| `0001-daemon-clear-active_kbd-on-reload.patch` | `keyd reload` | K01 | [#1319](https://github.com/rvaiya/keyd/pull/1319) verbatim, open since 2026-09 |
| `0002-config-bound-config-files-and-bind.patch` | config files, `keyd bind` | K02–K10 | not sent |
| `0003-ipc-socket-clients-cannot-stall-or-end-the-daemon.patch` | the socket | K11–K15 | not sent |
| `0004-keyboard-full-queues-and-tables.patch` | key handling | K16–K19 | #1044 is K16 |
| `0005-devices-input-devices-cannot-crash-the-daemon.patch` | input devices | K20–K27 | #1255 is K22, #1317 is K24, #1333 is K25/K26 |
| `0006-evloop-timestamps-in-long.patch` | the clock | K28 | not sent |
| `0007-allocations-and-helpers.patch` | allocations, debug log | K29–K32 | not sent |

## The bugs

"Reached from" is who can trigger it: **config** is a file in `/etc/keyd` (root writes it; read at start and on
`keyd reload`), **socket** is any member of group `keyd` (`keyd bind`, `keyd input`, `keyd do`, `keyd listen`, or
any program talking to `/var/run/keyd.socket`), **device** is any input device: one plugged in, a Bluetooth device in
range, or a program with access to `/dev/uinput`. keyd opens every input device, not only the ones its config grabs.

Arch builds keyd with asserts on, so an assert-only bound is an abort. "Without asserts" is what the same input does
to a build with `-DNDEBUG` (or to any code path where the assert is the only check): mostly a write past a buffer.

| ID | Reached from | 2.6.0 did | Without asserts | Shown by |
|---|---|---|---|---|
| K01 | socket + timer | use after free: segfault after `keyd reload` | same | live, units¹ |
| K02 | config, socket | out-of-bounds write: 9+ layer composite | same | live, units |
| K03 | config | `strcpy(NULL)`: section `[]` or `[:]` | same | live, units |
| K04 | config, socket | abort: function with 6+ arguments | stack overflow | live, units |
| K05 | config file name | format string: `%` in a config file name | same | live, units |
| K06 | config | unterminated string: section name ≥ 256 chars | same | units |
| K07 | config | 1-byte overflow in `colorize()` | same | units |
| K08 | config | abort: size limits (8 kinds) | out-of-bounds writes | live, units |
| K09 | config, socket | read past the NUL: `C-` | same | units |
| K10 | — | `size_t` printed with `%ld`/`%zd` | same | static |
| K11 | socket | abort: truncated UTF-8 | read past the NUL | live, units |
| K12 | socket | hang forever: partial message | same | live, units |
| K13 | socket | daemon blocked: silent client | same | live, units |
| K14 | socket | daemon exits: client hangs up | same | live, units |
| K15 | — | `memcpy(NULL, 0)` in the client | same | static |
| K16 | device + config | abort: overload queue full | out-of-bounds write | live, units |
| K17 | device + config | abort: chord queue full | out-of-bounds write | live, units |
| K18 | device + config | abort: 4 chords held | — | live, units |
| K19 | device + config | abort: 128 pending wake-ups | out-of-bounds write | live, units |
| K20 | device | SIGFPE: abs axis with min = max | same | live, units |
| K21 | device | signed overflow: abs value > 2^21 | same | live, units |
| K22 | device | abort: > 64 devices at start | stack overflow | live |
| K23 | device | abort: > 64 devices plugged | out-of-bounds write | live |
| K24 | device | daemon exits: LED on unplugged keyboard | same | live |
| K25 | device | fd leak on every unplug, then exit | same | live |
| K26 | device | fd leak on `device_init()` errors | same | reading |
| K27 | device | hang: wheel value -2^31 | same | live, units |
| K28 | clock | signed overflow, misfiring timers after 24.8 days | same | live, units |
| K29 | — | allocation of `sizeof(pointer)` (32-bit) | same | units, static |
| K30 | — | unchecked `calloc()` | same | static |
| K31 | — | arithmetic on `void *` | same | static |
| K32 | device + `KEYD_DEBUG=2` | fd leak when `EVIOCGNAME` fails | same | reading |

¹ The unit runs the same code path the live case does, through `event_handler()`.

Line numbers are 2.6.0's.

### K01: `keyd reload` leaves a pointer to a freed keyboard

`daemon.c` keeps `active_kbd`, the keyboard of the last key event. `reload()` → `free_configs()` frees every
keyboard and never clears it. Two things read it next:

- the next timeout: `event_handler()` (daemon.c:509) runs `kbd_process_events(active_kbd, ...)` →
  `process_event()` → `handle_chord()`, whose first read is `kbd->config.chord_interkey_timeout` (keyboard.c:941).
  This is the crash of 2026-12-20, and needs nothing but a key held across the reload, or any pending timeout;
- the next `keyd listen` client: `add_listener()` (daemon.c:104) reads the active layers through it.

Without ASan the freed memory is often still intact, so it works "most of the time"; the shipped unit has no
`Restart=`, so when it does crash, keyd stays down.

Fix: upstream's PR [#1319](https://github.com/rvaiya/keyd/pull/1319): `free_configs()` sets `active_kbd = NULL`.

Shown by: live `reload-while-key-held` (hold Caps Lock bound to `overloadt()`, `keyd reload`, let the timeout fire) and
`reload-then-listen`.

### K02: composite layer of more than 8 layers

`new_layer()` (config.c:396-419) checks `n >= ARRAY_SIZE(layer->constituents)`, but `n` is never incremented: a
section such as `[l+l+l+l+l+l+l+l+l]` writes `constituents[8..]` into the next `struct layer` (or, for the last
layer, into the descriptors). The garbage is then used as a layer index on the next keypress. `keyd bind` can define
layers too.

Fix: check `layer->nr_constituents`. Shown by: live and units `composite-9-layers` (UBSan: index 8 out of bounds; the
sanitizer flag `-fstrict-flex-arrays=3` is needed because the array is the struct's last member).

### K03: section `[]` or `[:]`

`config_add_layer()` (config.c:457) takes `strtok(buf, ":")`, which is NULL for an empty name, and `new_layer()`
copies it with `strcpy()` (config.c:390); `do_parse()` (config.c:960) passes the same NULL to a `%s`.

Fix: such a section is a config error. Shown by: live `section-empty-name`, units `section-empty-name` and
`section-colon-only`.

### K04: a function with more than 5 arguments

`parse_fn()` (config.c:534) has `assert(*nargs < 5)` as the only bound of `args[5]` (config.c:622). `keyd bind
'a = swap(a,b,c,d,e,f)'` aborts the daemon; without asserts it overflows the stack.

Fix: more than 5 arguments is a parse error. Shown by: live and units `bind-6-arguments`.

### K05: `%` in a config file name

`config_warn()` (config.c:54) puts the file name into the format string it passes on. `/etc/keyd/x%s%s.conf` with any
warning in it makes `vprintf()` read pointers that are not there.

Fix: the file name is an argument. Shown by: live and units `percent-in-config-path` (ASan: SEGV in `_vkeyd_log`).

### K06: section name of 256 characters or more

`ini_parse_string()` (ini.c:116) copies the name with `strncpy(name, s, sizeof(name))`, which does not terminate a
name that fills it; `strcmp()` and `strlen()` then read on into `nr_entries`. It stays inside the struct, so no
sanitizer sees it.

Fix: `snprintf()`. Shown by: units `section-name-300` (checks for the missing NUL).

### K07: `colorize()` writes one byte past its buffer

`colorize()` (log.c:25) stops at `n < sizeof(buf)` and then writes `buf[n] = 0` (log.c:69), i.e. `buf[1024]`, when a
message fills the buffer: a warning about a line of a file included by a path of ~1000 characters, with colours on
(stdout a terminal).

Fix: stop at `sizeof(buf) - 1`. Shown by: units `warning-1024-bytes`.

### K08: config limits enforced only by asserts

Eight limits, each an `assert()`, each an out-of-bounds write without asserts:

| Limit | Where | Now |
|---|---|---|
| include path + config dir < PATH_MAX | config.c:145 | include not resolved (warning) |
| line < 4096 characters | config.c:182 | line cut |
| ≤ 128 includes | config.c:220 | parse of the file fails |
| ≤ 4096 lines, in all | config.c:236, 250 | parse fails |
| ≤ 64 KiB, in all | config.c:162 | parse fails |
| ≤ 64 device ids | config.c:867-882 | the extra ids are warned about and ignored |
| ≤ 32 sections | ini.c:110 | parse fails |
| ≤ 1024 entries in a section | ini.c:139 | parse fails |

A failed parse is what any other config error does: that file is skipped, with a warning. Shown by: live `ids-65`,
`sections-33`; units all eight.

### K09: `parse_key_sequence("C-")` reads past the string

The modifier loop (keys.c:356) tests `c[1] == '-'` after stepping past the last character, so for `"C-"` it reads the
byte after the NUL. At every call site that byte is still in the caller's buffer, so it does not crash.

Fix: test `c[0]` first. Shown by: units `key-sequence-C-` (ASan, with the string in a buffer of its exact size).

### K10: `size_t` printed with `%ld` and `%zd`

config.c:54, 335, 348, 587, 613. Same size on 64-bit Linux, so harmless there; it is still a mismatch the C standard
leaves undefined. Fix: `%zu`. Shown by: cppcheck.

### K11: truncated UTF-8 over the socket

`utf8_read_char()` (string.c:18-29) asserts that the bytes after a lead byte exist. `keyd input $'\xe2'` or `keyd do
$'\xf0'` aborts the daemon; without asserts it steps past the NUL (daemon.c:391, `buf += csz`) and reads on, into
the rest of the message buffer, which no sanitizer flags (the NO ASSERTS column shows `ok`).

Fix: a sequence is only taken when its continuation bytes are there; anything else reads as U+FFFD, one byte at a
time (which `keyd input` then reports as "could not find code"). Shown by: live `input-truncated-utf8`, units
`input-truncated-utf8` and `macro-truncated-utf8`.

### K12, K13: a socket client can stall the daemon

`handle_client()` reads the request with `xread()` (daemon.c:404 → util.c:18-29), in the event loop:

- K12: `read()` returning 0 (the client hung up) is not an end: a client that sends 4 bytes and closes leaves the
  daemon spinning forever, and every keyboard it grabbed stops typing;
- K13: a client that connects and sends nothing blocks the daemon until it hangs up (and then K12).

Fix: `read_message()` sets a 1 s receive timeout and treats a short read as an error; the connection is closed.
Shown by: live and units `client-sends-4-bytes`, `client-sends-nothing`.

### K14: a client that hangs up before the reply ends the daemon

Replies go through `xwrite()` (daemon.c:94, 315, 329), which calls `exit(-1)` on any error, here EPIPE.

Fix: replies are sent with `send(..., MSG_NOSIGNAL)`; a failure closes that connection. Shown by: live and units
`client-hangs-up`.

### K15: `memcpy(NULL, 0)` in the client

`ipc_exec()` (keyd.c:18) copies `data` even for `keyd reload`, whose data is NULL with size 0: undefined in C, though
glibc does nothing. Fix: copy only when there is data. Shown by: cppcheck, clang-tidy, gcc `-fanalyzer`.

### K16: overload queue full

While an `overload*()` key is undecided, events go into `pending_overload.queue[32]`, bounded by an assert
(keyboard.c:1117) and written at keyboard.c:1132. A click or wheel notch of *any* mouse (daemon.c:575) is an event:
hold an `overloadt()` key and scroll 16 notches, and the daemon aborts (upstream's
[#1044](https://github.com/rvaiya/keyd/issues/1044), reported with a UHK keyboard). Without asserts the 33rd event
overwrites `queue_sz`.

Fix: a full queue resolves the key as held, as its timeout would. Shown by: live and units `overload-queue-full`.

### K17: chord queue full

The same for `chord.queue[32]` (keyboard.c:325-327, via 1026 and 1061) while a chord waits for
`chord_hold_timeout`. Fix: a full queue ends the wait (resolves or aborts the chord as the timeout would). Shown by:
live and units `chord-queue-full`.

### K18: a fourth chord

There are three chord slots (keys.h:279-281). `resolve_chord()` asserts that a free one was found (keyboard.c:916):
hold four chords at once and the daemon aborts. Fix: the keys of a chord that finds no slot are replayed as plain
keys. Shown by: live and units `four-chords-held`.

### K19: 128 pending wake-ups

`schedule_timeout()` (keyboard.c:469) appends to `timeouts[128]`, bounded by an assert; expired entries are only
dropped after each event. A macro schedules one per strike, for `macro_timeout` (600 ms): a free-spinning wheel bound
to a macro passes 128 in well under that. Fix: a wake-up that does not fit is dropped (the action resolves at the
next event instead). Shown by: live `wheel-spins-macro`, units `macro-timeouts-200`.

### K20, K21: absolute axes

`device_read_event()` (device.c:487, 493) scales `ABS_X`/`ABS_Y` as `value * 1024 / (max - min)`:

- K20: a device whose axis has `min == max` (uinput allows it; a device declaring `ABS_X` without a range has 0/0)
  divides by zero on its first event: SIGFPE. keyd reads every device, so this needs no config at all;
- K21: `value * 1024` overflows `int` for |value| > 2^21 (tablets with large ranges).

Fix: such an axis is ignored; the product is computed in 64 bits. Shown by: live and units `abs-axis-min-eq-max`,
`abs-axis-value-3e6`.

### K22, K23: more than 64 input devices

`device_scan()` (device.c:258) at start and the hotplug path in `evloop()` (evloop.c:136) assert that there are at
most `MAX_DEVICES` (64) devices; every `/dev/input/event*` counts (lid, power button, jacks, each interface of each
receiver). Upstream's [#1255](https://github.com/rvaiya/keyd/issues/1255) hit it with a Steam Controller. Without
asserts it overflows `workers[64]` on the stack and the global device table.

Fix: the devices past 64 are ignored with a warning (and the hotplugged one's descriptor closed). Shown by: live
`65-devices-at-start`, `65-devices-plugged`.

### K24: LED on a keyboard that was just unplugged

When a program sets an LED on keyd's virtual keyboard (the compositor does, for Caps Lock), keyd passes it to every
grabbed keyboard (daemon.c:575 → `device_set_led()`, device.c:642), with `xwrite()`, which exits on any error. A
keyboard unplugged a moment before, whose removal keyd has not processed yet, answers ENODEV: the daemon exits with
"write: No such device" (upstream's [#1317](https://github.com/rvaiya/keyd/issues/1317)).

Fix: a failed LED write is logged at debug level and ignored. Shown by: live `led-on-unplugged-kbd`: keyd is stopped
(SIGSTOP), the keyboard unplugged and the LED set, keyd resumed. Both then wait in the same `poll()` pass, as when
keyd is busy for a moment, and keyd's virtual keyboard comes first in its device table, so the LED is passed on
before the unplug is seen.

### K25, K26: descriptor leaks

- K25: `device_read_event()` (device.c:424) marks a removed device with `fd = -1` without closing it: every unplug,
  Bluetooth reconnect or KVM switch leaks a descriptor, until `accept()` fails (EMFILE) and the daemon exits
  (daemon.c:597-599);
- K26: `device_init()` (device.c:166-221) returns on its error paths without closing (as upstream's
  [#1333](https://github.com/rvaiya/keyd/pull/1333), which also fixes K25).

Fix: close on removal and on every error path. Shown by: live `replug-100-times` (counts `/proc/<pid>/fd`); K26 by
reading.

### K27: a wheel event of 2^31 notches

For a grabbed mouse, a wheel event of value `v` becomes `|v|` scroll key strokes (daemon.c:553-563). `REL_WHEEL =
-2147483648` keeps the daemon in that loop for 2^31 strokes (minutes; keyboards dead meanwhile). Fix: at most 64
strokes per event. Shown by: live and units `wheel-value-int-min`.

### K28: the clock passes 2^31 milliseconds

The event loop timestamps events with `CLOCK_MONOTONIC` in milliseconds, stored in `int` (keyd.h:71, keyboard.h:30,
evloop.c:59-79, daemon.c:492-497, keyboard.c:1258). After 24.8 days of uptime (suspend not counted) the value wraps:
`ev.timestamp - start_time` overflows (undefined), and expirations stored in `long` are compared with wrapped
timestamps, so pending keys resolve at the wrong time. Fix: `long` throughout, as keyboard.c already used. Shown by:
live `clock-past-2^31-ms` (the daemon in a time namespace whose monotonic clock starts 2 s before 2^31 ms) and
units.

### K29: `calloc(1, sizeof vkbd)`

`vkbd_init()` (vkbd/uinput.c:232, vkbd/usb-gadget.c:131) allocates the size of the pointer. On 64-bit that equals
`struct vkbd` (two ints) by chance; on 32-bit the second field is written past the allocation. Fix: `sizeof *vkbd`.
Shown by: units `vkbd-alloc-32-bit` (an `-m32` build with ASan), cppcheck, clang-tidy.

### K30, K31: allocations and pointer arithmetic

- K30: `calloc()` results used unchecked: the keyboard (keyboard.c:858), each config entry (daemon.c:209), the
  virtual keyboard. Now checked, and `die()` is declared `noreturn` so analyzers know it does not return;
- K31: `xread()`/`xwrite()` (util.c:9, 24) do arithmetic on `void *`, a GNU extension. Now on `char *`.

Shown by: cppcheck, clang-tidy, gcc `-fanalyzer`.

### K32: the debug dump of a device's capabilities

With `KEYD_DEBUG=2`, `dbg_print_evdev_details()` opens each device to list its capability bits, and returns without
closing it when `EVIOCGNAME` fails (dbg.c:55-58). Fix: `close()` there. Shown by reading.

## Checking it

```sh
packages/keyd/test/run.sh units    # ~1 min, no root
packages/keyd/test/run.sh live     # ~4 min, needs virtme-ng (pacman -S virtme-ng) and /dev/kvm
packages/keyd/test/run.sh static   # ~1 min, gcc, cppcheck, clang-tidy
packages/keyd/test/run.sh          # all three
```

Each part downloads the 2.6.0 tarball (checked against the PKGBUILD's sha256), unpacks it twice, applies the
package's patches to one copy exactly as `prepare()` does, and works in `${KEYD_TEST_WORK:-~/.cache/keyd-test}`
(logs of every run in `log/`).

The units and the live cases run each case three times:

| Column | Build |
|---|---|
| UNPATCHED | 2.6.0 as Arch builds it: asserts on |
| UNPATCHED, NO ASSERTS | 2.6.0 with `-DNDEBUG`: what each assert-only bound was guarding |
| PATCHED | 2.6.0 with the patches |

All three with ASan and UBSan (`-fno-sanitize-recover=all`, `-fstrict-flex-arrays=3`). A run's outcome is the first
of: a sanitizer report (kind and place), a failed assert, a signal, no answer (hang), an exit code, or `ok`. A case
**passes** when PATCHED is `ok` and at least one unpatched column is not: a reproducer that does not reproduce counts
as a failure, so a case cannot pass by testing nothing. `run.sh` exits non-zero if any case fails.

### units: keyd's own functions

`test/units/units.c` includes `daemon.c` and calls what the daemon calls with what it would be given:
`config_parse()` on a file, `kbd_eval()` on a `keyd bind` line, `handle_client()` on one end of a socketpair,
`kbd_process_events()` with key events, `event_handler()` with an event, `device_read_event()` on a pipe holding an
`input_event`. Configs are in `units/conf/`, or generated (`gen_configs` in `run.sh`) when they are too big or oddly
named to keep. `units/vkbd32.c` builds the uinput backend for 32-bit with the kernel stubbed (K29; needs
`lib32-gcc-libs`).

### live: the daemon, devices and socket

`test/live/vm.sh` builds keyd from each tree as installed (uinput backend, `keyd.c`'s `main`) with sanitizers, then
boots the running kernel in a throwaway VM with [virtme-ng](https://github.com/arighi/virtme-ng) and runs
`live/cases.sh` there as root. The VM is a standard q35 machine (`--disable-microvm`): with virtme-ng's default
microvm, Arch's kernel stops in ACPI setup. The VM sees the host's filesystem read-only and the work dir read-write; nothing on
the host changes, the system keyd and the desktop never see the test devices, and no sudo is needed.

Each case writes a config, starts a daemon (its config dir and socket under `/tmp` in the VM), then does what a user,
a program or a device would:

- `live/vdev.c` creates devices through `/dev/uinput` (keyboards, mice, a tablet, 65 keyboards at once) and types,
  clicks, scrolls, moves, unplugs, sets LEDs, and stops and resumes the daemon;
- `keyd reload`, `keyd bind`, `keyd input`, `keyd listen` are the real client (built from the same tree without
  sanitizers: UBSan stops it on K15 first);
- `live/ipcpoke.c` is a client that misbehaves on the socket;
- `unshare --time` moves the daemon's monotonic clock to just before 2^31 ms.

Afterwards the daemon must answer on its socket within 3 s. Two calls are stubbed at link time, not in keyd's source
(`live/stubs.c`, `-Wl,--wrap`): `mlockall()`, which under ASan would try to lock its terabytes of shadow memory, and
`sched_setscheduler()`, so a daemon a case makes spin cannot starve the VM.

### static: three analyzers

`test/static/run.sh` runs gcc `-fanalyzer`, cppcheck (`warning,portability`) and clang-tidy (the clang static
analyzer and the `bugprone` checks about memory and integers, without the "use `snprintf_s`" family) on both trees,
matches findings across them by file, check and message, and prints what the patches removed and what is left. Each
finding left must have a verdict in `static/triage.txt`, or the run fails.

### Last results

Run on 2026-12-20 (Arch, kernel 7.3, gcc 16.2, cppcheck 2.23, clang-tidy 23). A column is the first thing that
went wrong in that run, cut to fit; `log/` in the work dir has each run in full.

`run.sh units`:

```text
ID   CASE                       UNPATCHED                                      UNPATCHED, NO ASSERTS                          PATCHED
K02  composite-9-layers         UBSan config.c:419:23: index 8 out of bounds f UBSan config.c:419:23: index 8 out of bounds f ok                   PASS
K03  section-empty-name         UBSan config.c:390:2: null pointer passed as a UBSan config.c:390:2: null pointer passed as a ok                   PASS
K03  section-colon-only         UBSan config.c:390:2: null pointer passed as a UBSan config.c:390:2: null pointer passed as a ok                   PASS
K04  bind-6-arguments           assert config.c:534 aborts the daemon          ASan stack-buffer-overflow in parse_fn config. ok                   PASS
K05  percent-in-config-path     ASan SEGV in _vkeyd_log log.c:89               ASan SEGV in _vkeyd_log log.c:89               ok                   PASS
K06  section-name-300           section name is not NUL-terminated             section name is not NUL-terminated             ok                   PASS
K07  warning-1024-bytes         UBSan log.c:69:5: index 1024 out of bounds for UBSan log.c:69:5: index 1024 out of bounds for ok                   PASS
K08  ids-65                     assert config.c:875 aborts the daemon          UBSan config.c:876:15: index 64 out of bounds  ok                   PASS
K08  line-5000-chars            assert config.c:180 aborts the daemon          UBSan config.c:181:7: index 4096 out of bounds ok                   PASS
K08  sections-33                assert ini.c:110 aborts the daemon             ASan global-buffer-overflow in ini_parse_strin ok                   PASS
K08  entries-1025               assert ini.c:139 aborts the daemon             ok                                             ok                   PASS
K08  lines-4100                 assert config.c:248 aborts the daemon          UBSan config.c:249:19: index 4096 out of bound ok                   PASS
K08  bytes-70k                  assert config.c:160 aborts the daemon          ASan global-buffer-overflow in append_line con ok                   PASS
K08  includes-130               assert config.c:218 aborts the daemon          UBSan config.c:220:32: index 75970617340948255 ok                   PASS
K08  include-path-4080          assert config.c:143 aborts the daemon          ok                                             ok                   PASS
K09  key-sequence-C-            ASan heap-buffer-overflow in parse_key_sequenc ASan heap-buffer-overflow in parse_key_sequenc ok                   PASS
K11  input-truncated-utf8       assert string.c:24 aborts the daemon           ok                                             ok                   PASS
K11  macro-truncated-utf8       assert string.c:18 aborts the daemon           ok                                             ok                   PASS
K12  client-sends-4-bytes       hangs: no answer within 10s                    hangs: no answer within 10s                    ok                   PASS
K13  client-sends-nothing       hangs: no answer within 10s                    hangs: no answer within 10s                    ok                   PASS
K14  client-hangs-up            exits with 255: write: Broken pipe             exits with 255: write: Broken pipe             ok                   PASS
K16  overload-queue-full        assert keyboard.c:1117 aborts the daemon       UBSan keyboard.c:1124:36: index 32 out of boun ok                   PASS
K17  chord-queue-full           assert keyboard.c:325 aborts the daemon        UBSan keyboard.c:327:18: index 32 out of bound ok                   PASS
K18  four-chords-held           assert keyboard.c:916 aborts the daemon        ok                                             ok                   PASS
K19  macro-timeouts-200         assert keyboard.c:469 aborts the daemon        UBSan keyboard.c:470:15: index 128 out of boun ok                   PASS
K20  abs-axis-min-eq-max        UBSan device.c:487:32: division by zero        UBSan device.c:487:32: division by zero        ok                   PASS
K21  abs-axis-value-3e6         UBSan device.c:487:24: signed integer overflow UBSan device.c:487:24: signed integer overflow ok                   PASS
K27  wheel-value-int-min        hangs: no answer within 10s                    hangs: no answer within 10s                    ok                   PASS
K28  clock-past-2^31-ms         UBSan daemon.c:496:27: signed integer overflow UBSan daemon.c:496:27: signed integer overflow ok                   PASS
K29  vkbd-alloc-32-bit          ASan heap-buffer-overflow                      ASan heap-buffer-overflow                      ok                   PASS
units: all cases pass
```

`run.sh live`:

```text
ID   CASE                       UNPATCHED                                      UNPATCHED, NO ASSERTS                          PATCHED
K01  reload-then-listen         ASan heap-use-after-free in add_listener daemo ASan heap-use-after-free in add_listener daemo ok                   PASS
K01  reload-while-key-held      ASan heap-use-after-free in handle_chord keybo ASan heap-use-after-free in handle_chord keybo ok                   PASS
K02  composite-9-layers         UBSan config.c:419:23: index 8 out of bounds f UBSan config.c:419:23: index 8 out of bounds f ok                   PASS
K03  section-empty-name         UBSan config.c:390:2: null pointer passed as a UBSan config.c:390:2: null pointer passed as a ok                   PASS
K04  bind-6-arguments           assert config.c:534 aborts the daemon          ASan stack-buffer-overflow in parse_fn config. ok                   PASS
K05  percent-in-config-path     ASan SEGV in _vkeyd_log log.c:89               ASan SEGV in _vkeyd_log log.c:89               ok                   PASS
K08  ids-65                     assert config.c:875 aborts the daemon          UBSan config.c:876:15: index 64 out of bounds  ok                   PASS
K08  sections-33                assert ini.c:110 aborts the daemon             ASan global-buffer-overflow in ini_parse_strin ok                   PASS
K11  input-truncated-utf8       assert string.c:24 aborts the daemon           ok                                             ok                   PASS
K12  client-sends-4-bytes       hangs: no answer within 3s                     hangs: no answer within 3s                     ok                   PASS
K13  client-sends-nothing       hangs: no answer within 3s                     hangs: no answer within 3s                     ok                   PASS
K14  client-hangs-up            exits with 255: write: Broken pipe             exits with 255: write: Broken pipe             ok                   PASS
K16  overload-queue-full        assert keyboard.c:1117 aborts the daemon       UBSan keyboard.c:1124:36: index 32 out of boun ok                   PASS
K17  chord-queue-full           assert keyboard.c:325 aborts the daemon        UBSan keyboard.c:327:18: index 32 out of bound ok                   PASS
K18  four-chords-held           assert keyboard.c:916 aborts the daemon        ok                                             ok                   PASS
K19  wheel-spins-macro          assert keyboard.c:469 aborts the daemon        UBSan keyboard.c:470:15: index 128 out of boun ok                   PASS
K20  abs-axis-min-eq-max        UBSan device.c:487:32: division by zero        UBSan device.c:487:32: division by zero        ok                   PASS
K21  abs-axis-value-3e6         UBSan device.c:487:24: signed integer overflow UBSan device.c:487:24: signed integer overflow ok                   PASS
K22  65-devices-at-start        assert device.c:258 aborts the daemon          ASan stack-buffer-overflow in device_scan devi ok                   PASS
K23  65-devices-plugged         assert evloop.c:136 aborts the daemon          UBSan evloop.c:137:17: index 64 out of bounds  ok                   PASS
K24  led-on-unplugged-kbd       exits with 255: write: No such device          exits with 255: write: No such device          ok                   PASS
K25  replug-100-times           leaks 100 fds over 100 replugs                 leaks 100 fds over 100 replugs                 ok                   PASS
K27  wheel-value-int-min        hangs: no answer within 3s                     hangs: no answer within 3s                     ok                   PASS
K28  clock-past-2^31-ms         UBSan evloop.c:79:11: signed integer overflow: UBSan evloop.c:79:11: signed integer overflow: ok                   PASS
live: all cases pass
```

`run.sh static`:

```text
gcc_analyzer: 6 findings unpatched, 2 patched
  fixed    src/daemon.c: -Wanalyzer-possible-null-dereference: dereference of possibly-NULL ‘ent’ [CWE-690]
  fixed    src/keyd.c: -Wanalyzer-null-argument: use of NULL ‘data’ where non-null expected [CWE-476]
  fixed    src/vkbd/uinput.c: -Wanalyzer-possible-null-dereference: dereference of possibly-NULL ‘vkbd’ [CWE-690]
  fixed    src/vkbd/usb-gadget.c: -Wanalyzer-possible-null-dereference: dereference of possibly-NULL ‘vkbd’ [CWE-690]
  left     src/daemon.c: -Wanalyzer-fd-leak: leak of file descriptor ‘*ev.fd’ [CWE-775]
           -> false positive: the "leaked" fd is the listening socket (ipcfd, a global open for the daemon's lifetime); the analyzer confuses it with the socket accept() returns, which handle_client() closes on every path
  left     src/ipc.c: -Wanalyzer-fd-leak: leak of file descriptor ‘sd’ [CWE-775]
           -> not a bug: ipc_create_server() returns -1 with the socket open only when another keyd holds the lock, and the daemon then exits (die)
cppcheck: 14 findings unpatched, 1 patched
  fixed    src/config.c: invalidPrintfArgType_sint: %ld in format string (no. 1) requires 'long' but the argument type is 'size_t {aka unsigned long}'.
  fixed    src/config.c: invalidPrintfArgType_sint: %zd in format string (no. 2) requires 'ssize_t' but the argument type is 'size_t {aka unsigned long}'.
  fixed    src/daemon.c: signConversionCond: Expression 'ev->devev->x' can have a negative value. That is converted to an unsigned value and used in an unsigned calculation.
  fixed    src/daemon.c: signConversionCond: Expression 'ev->devev->y' can have a negative value. That is converted to an unsigned value and used in an unsigned calculation.
  fixed    src/keyboard.c: nullPointerOutOfMemory: If memory allocation fails, then there is a possible null pointer dereference: kbd
  fixed    src/keyd.c: ctunullpointer: Null pointer dereference: data
  fixed    src/keyd.c: nullPointer: Possible null pointer dereference: data
  fixed    src/util.c: arithOperationsOnVoidPointer: 'buf' is of type 'const void *'. When using void pointers in calculations, the behaviour is undefined.
  fixed    src/util.c: arithOperationsOnVoidPointer: 'buf' is of type 'void *'. When using void pointers in calculations, the behaviour is undefined.
  fixed    src/vkbd/uinput.c: nullPointerOutOfMemory: If memory allocation fails, then there is a possible null pointer dereference: vkbd
  fixed    src/vkbd/uinput.c: pointerSize: Size of pointer 'vkbd' used instead of size of its data.
  fixed    src/vkbd/usb-gadget.c: nullPointerOutOfMemory: If memory allocation fails, then there is a possible null pointer dereference: vkbd
  fixed    src/vkbd/usb-gadget.c: pointerSize: Size of pointer 'vkbd' used instead of size of its data.
  left     src/device.c: intToPointerCast: Casting non-zero decimal integer literal to pointer.
           -> false positive: ioctl(fd, EVIOCGRAB, (void *) 1) is how the kernel ABI passes the grab flag
clang_tidy: 11 findings unpatched, 4 patched
  fixed    src/config.c: clang-analyzer-unix.cstring.UninitializedRead: The first element of the 2nd argument is undefined
  fixed    src/config.c: clang-analyzer-unix.cstring.UninitializedRead: The last accessed element (at index 7) in the 2nd argument is undefined
  fixed    src/keyd.c: clang-analyzer-core.NonNullParamChecker: Null pointer passed to 2nd parameter expecting 'nonnull'
  fixed    src/vkbd/uinput.c: bugprone-sizeof-expression: suspicious usage of 'sizeof()' on an expression of pointer type
  fixed    src/vkbd/uinput.c: clang-analyzer-unix.MallocSizeof: Result of 'calloc' is converted to a pointer of type 'struct vkbd', which is incompatible with sizeof operand type 'struct vkbd *'
  fixed    src/vkbd/usb-gadget.c: bugprone-sizeof-expression: suspicious usage of 'sizeof()' on an expression of pointer type
  fixed    src/vkbd/usb-gadget.c: clang-analyzer-unix.MallocSizeof: Result of 'calloc' is converted to a pointer of type 'struct vkbd', which is incompatible with sizeof operand type 'struct vkbd *'
  left     src/dbg.c: clang-analyzer-deadcode.DeadStores: Value stored to 'sz' is never read
           -> style: the last "sz +=" in dbg_print_evdev_details() is never read; the dump fits its buffer (3581 bytes at most, with every capability bit set)
  left     src/device.c: bugprone-suspicious-string-compare: function 'strncmp' is called without explicitly comparing result
           -> style: if (strncmp(...)) continue; is the intended "does not start with event"
  left     src/keyd.c: clang-analyzer-core.NonNullParamChecker: Null pointer passed to 1st parameter expecting 'nonnull'
           -> false positive: atoi(getenv("KEYD_DEBUG") ? getenv("KEYD_DEBUG") : ""): the analyzer assumes the second getenv() can return NULL after the first did not
  left     src/macro.c: clang-analyzer-deadcode.DeadStores: Value stored to 'len' during its initialization is never read
           -> style: an initial value that is overwritten, no effect
static: every finding on the patched tree is triaged
```

## Left as is

Looked at, and not changed:

- **An empty chord** (`+ = x`) is accepted and harmless: the audit's candidate, dropped after the unit showed nothing.
- **The 4 KiB buffer of the debug dump** (`KEYD_DEBUG=2`, dbg.c) is bounded by an assert only, but no device can fill
  it: with every capability bit the kernel has (all event types, keys up to `KEY_MAX`, every axis, switch and LED) and
  a 127-character name, the dump is 3581 bytes. The audit's candidate, dropped after counting.
- **`keyd bind 'x = command(...)'`** runs a shell command as root for anyone in group `keyd`, by design; it is why
  that group is as good as root. `execute_command()` also hands the command keyd's SCHED_FIFO priority and its
  non-`CLOEXEC` socket and lock descriptors.
- **Blocking requests by design**: `keyd input -t` waits up to 1 s per character, and macro sleeps (`500ms`) up to 65 s
  each, in the event loop. A client of group `keyd` asked for them.
- **The scroll replay itself** stays: a wheel event of a few notches still becomes that many strokes (K27 only caps
  it).
- **Asserts on internal invariants** (the built-in default config parses, the default layers exist, an unreachable
  `switch` default, `device_scan()` called once, `nr_aux_fds` at start): no input reaches them.
- **`keyd-application-mapper`** (Python) is not part of this.

## Updating

When upstream releases: drop the patches it merged (0001 once #1319 is in), rebase the rest, set `pkgver`, reset
`pkgrel` above extra's, `updpkgsums`, and run `test/run.sh`: a case whose bug upstream fixed shows `ok` in the
unpatched columns and fails as "does not reproduce", so remove it with its patch.
