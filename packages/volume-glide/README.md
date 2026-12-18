# volume-glide

The volume keys, like a Mac's: a tap is one of 16 steps, a held key moves the volume smoothly until it is let go, and
a notification's number follows it (no bar). Mute and the microphone's mute too.

```
set $volume VOLUME_GLIDE_ICONS=~/.local/share/icons/bar-icons volume-glide
bindsym --no-repeat XF86AudioRaiseVolume exec $volume press up
bindsym --release XF86AudioRaiseVolume exec $volume release up
bindsym --no-repeat XF86AudioLowerVolume exec $volume press down
bindsym --release XF86AudioLowerVolume exec $volume release down
bindsym XF86AudioMute exec $volume mute
bindsym XF86AudioMicMute exec $volume mic-mute
```

- The compositor doesn't repeat a held key (`--no-repeat`): it sends the press and the release, and the glide moves
  the volume in between, 200 ms after the press (as a key repeat would), from one end to the other in 0.5 s, or in
  `VOLUME_GLIDE_SWEEP` seconds (0.1-5). A held key
  starts two programs, not one for each repeat; a hold whose release never comes ends after 10 s.
- The first key starts the glide in the background; the next ones hand it their key over a socket in
  `$XDG_RUNTIME_DIR`. It talks to the sound server (PipeWire, or PulseAudio) through libpulse and shows the
  notification over D-Bus, in one process with one thread, starts no programs, and exits after 30 s without keys.
- The volume is the sound server's percent, within 0-100%, keeping the balance between channels. Changing it doesn't
  unmute.
- The notification has the id 1, and the icon theme's `audio-volume-*` and `audio-input-microphone-*`, or with
  `VOLUME_GLIDE_ICONS` a folder of `volume-muted.svg`, `volume-silent.svg` (0%), `volume-0.svg` (below 10%) and
  `volume-1.svg` to `volume-3.svg` (by thirds), and above 100% (set elsewhere) `volume-boost-1.svg` to
  `volume-boost-5.svg` (by tens, the last one above 140%).

## Checks

On CI, and by hand from the repository's root:

```bash
tools/c-check/run packages/volume-glide
```

Strict warnings and static analysis as errors, then `test.sh` with a build with the sanitizers (ASan, UBSan, LSan) and
`-DTESTING`: the sink and the source are a file, and the glide exits after a second without keys. It checks a tap's
step, a hold's speed and that it stops at the release, a lost release, the ends, mute, that 50 keys at once start one
glide, that keys as it exits aren't lost, and that the sanitizers report nothing.
