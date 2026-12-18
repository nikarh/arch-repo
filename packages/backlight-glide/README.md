# backlight-glide

The brightness keys of a laptop, like a Mac's: the screen glides to the new brightness instead of jumping, and a
notification's number follows it.

```
bindsym XF86MonBrightnessUp exec backlight-glide up
bindsym XF86MonBrightnessDown exec backlight-glide down
```

- Levels are even to the eye (the cube root of the backlight's value); the lowest is the dimmest still lit, never off.
- A tap is one of 16 steps, as on a Mac, leaving fast and slowing down. Quick taps in a row (each within 0.4 s) go further: each takes half a step more than the one
  before, up to 3 steps; slower taps are a step each. A held key speeds up
  as it is held, so a short hold stays near and a long one goes from one end to the other in about 1.4 s.
- A press counts as the key held only in the firmware's rhythm (below): the first repeat 420-620 ms after the press,
  the next ones 190-320 ms apart. The first repeat still moves only a tap's step, as it could be a second tap; from
  the second one it speeds up, from 1200 levels (of 1000) a second, 1500 more each second after.
- Laptops' firmware repeats a held brightness key itself, 500 ms after the press, then every 250 ms, and sends each
  press with its release at once: nothing says that the key is still held, or when it is let go. So each press glides
  until the next repeat would come (a tap is still moving then), and the screen doesn't stop while the key is held.
  After letting go it goes on for at most 250 ms.
- The first press starts the glide in the background; the next ones hand it their press over a socket in
  `$XDG_RUNTIME_DIR`. It sets the backlight through logind (no permissions needed) and shows the notification over
  D-Bus, starts no programs, and exits after 30 s without presses.
- The notification has the id 1, and the icons `display-brightness-{low,medium,high}-symbolic` of the icon theme.

## Checks

On CI, and by hand from the repository's root:

```bash
tools/c-check/run packages/backlight-glide
```

Strict warnings and static analysis as errors, then `test.sh` with a build with the sanitizers (ASan, UBSan, LSan) and
`-DTESTING`: a backlight in a folder of its own, and a glide that exits after a second without presses. It checks a
tap's step, that 50 presses at once start one glide, that presses as it exits aren't lost, that a held key never stands
still, the ends, and that the sanitizers report nothing.
