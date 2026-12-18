# backlight-glide

The brightness keys of a laptop, like a Mac's: the screen glides to the new brightness instead of jumping, and a
notification's number and bar follow it.

```
bindsym XF86MonBrightnessUp exec backlight-glide up
bindsym XF86MonBrightnessDown exec backlight-glide down
```

- Levels are even to the eye (the cube root of the backlight's value); the lowest is the dimmest still lit, never off.
- A tap is one of 16 steps. A held key moves at one steady speed, from one end to the other in 2 s. Laptops' firmware
  repeats a held brightness key itself (500 ms after the press, then every 250 ms), so each press glides until the next
  repeat would come: the screen starts moving at once and doesn't stop between repeats.
- The first press starts the glide in the background; the next ones hand it their press over a socket in
  `$XDG_RUNTIME_DIR`. It sets the backlight through logind (no permissions needed) and shows the notification over
  D-Bus, starts no programs, and exits after 30 s without presses.
- The notification has the id 1, and the icons `display-brightness-{low,medium,high}-symbolic` of the icon theme.

## Checks

```bash
make check   # gcc -fanalyzer, clang -Weverything, clang-tidy (.clang-tidy), cppcheck, scan-build; all as errors
```

It also builds `target/backlight-glide-sanitized` (ASan, UBSan, LSan). With `-DIDLE=1.0` the glide exits after a
second, so the sanitizers see whole lives of it, also presses that arrive as it exits.
