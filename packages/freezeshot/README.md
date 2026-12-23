# freezeshot

Screenshots of a frozen screen, for sway and other wlroots compositors. It does what `wayfreeze`, `slurp`, `grim` and
a script between them did, in one program:

- The screens freeze as the key is pressed, with tooltips and open menus on them.
- **A click takes the whole screen, a drag a region**, in the screen's own pixels at any scale. While dragging, Space
  moves the region and Shift keeps it square. Escape cancels.
- There is only ever one: more keys, or one that is held, do nothing until it is done.

```
exec freezeshot serve ~/Screenshots
bindsym --no-repeat Print exec freezeshot copy
bindsym --no-repeat Control+Print exec freezeshot save ~/Screenshots
```

`copy` needs `wl-clipboard`. `save` names the file by the time, as `2026-12-23_18-59-34.png`.

`serve` is optional: without it `copy` and `save` do the same by themselves, some 20 ms later. It keeps the memory for
the frames ready, 33 MB for a 4K screen, and makes it anew when the screens change. It only saves to the folder it was
started with: another one makes `save` do the work itself.

## How it is fast

From the key to the frozen picture given to sway, with two 4K screens and a laptop's, in a headless sway: about 90 ms
for the first overlay of the old chain, 33 ms for this without `serve`, 7-9 ms with it. The compositor shows it with
the screen's next refresh.

- Everything is asked of the compositor at once, not one step after the other.
- The frame stays with the GPU: it is captured into a dmabuf and shown from it. Copying it to the CPU and back took sway
  15 ms for each 4K screen. The dmabuf is plain memory made into one by `/dev/udmabuf`, as loading Mesa to get one takes
  longer than the capture. Where the GPU doesn't take it, it goes through shared memory.
- The kernel clears new memory (8 ms) and the GPU maps it when it first writes there (5 ms a screen). `serve` has that
  done before.
- The film and the outline are single pixels that the compositor scales, so dragging redraws nothing.
- The picture is cut out of the frame that was shown, there is no second capture.

It uses `ext-image-copy-capture-v1`, `wlr-layer-shell-v1`, `wp-single-pixel-buffer-v1`, `wp-viewporter` and
`wp-cursor-shape-v1`.

## Checks

```bash
cargo clippy --all-targets && cargo test
```
