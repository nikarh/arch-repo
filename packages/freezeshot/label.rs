//! The selection's size in pixels, next to it

use std::{
    process::Command,
    sync::{Arc, OnceLock},
    thread,
};

use ab_glyph::{Font, FontVec, PxScale, ScaleFont, point};

use crate::geometry::Size;

/// The desktop's sans-serif font, once it is there: finding it takes longer than showing the screen, so nothing waits
/// for it
#[derive(Clone, Default)]
pub struct LabelFont(Arc<OnceLock<FontVec>>);

impl LabelFont {
    pub fn load() -> Self {
        let font = Self::default();
        let loading = font.clone();
        thread::spawn(move || {
            if let Some(found) = find() {
                let _ = loading.0.set(found);
            }
        });
        font
    }

    pub fn get(&self) -> Option<&FontVec> {
        self.0.get()
    }
}

fn find() -> Option<FontVec> {
    let output = Command::new("fc-match")
        .args(["-f", "%{index} %{file}", "sans-serif:fontformat=TrueType"])
        .output()
        .ok()?;
    let found = String::from_utf8(output.stdout).ok()?;
    let (index, file) = found.split_once(' ')?;
    // The upper half is the instance of a variable font
    let index = index.parse::<u32>().ok()? & 0xffff;
    FontVec::try_from_vec_and_index(std::fs::read(file).ok()?, index).ok()
}

/// Dark, at nine tenths, as premultiplied BGRA
const BACKGROUND: [u8; 4] = [0x1b, 0x1b, 0x1b, 0xe6];

/// The text in white on the background
#[allow(
    clippy::cast_possible_truncation,
    clippy::cast_sign_loss,
    clippy::cast_precision_loss,
    clippy::cast_possible_wrap
)]
pub fn draw(font: &FontVec, text: &str, height: i32) -> (Size, Vec<u8>) {
    let scaled = font.as_scaled(PxScale::from(height as f32 * 0.78));
    let padding = height as f32 * 0.35;
    let baseline = (height as f32 + scaled.ascent() + scaled.descent()) / 2.0;

    let mut advance = padding;
    let mut glyphs = Vec::new();
    for c in text.chars() {
        let id = scaled.glyph_id(c);
        glyphs.push(id.with_scale_and_position(scaled.scale(), point(advance, baseline)));
        advance += scaled.h_advance(id);
    }

    let width = (advance + padding).ceil() as usize;
    let height = height as usize;
    let mut pixels = BACKGROUND.repeat(width * height);
    for outline in glyphs.into_iter().filter_map(|g| font.outline_glyph(g)) {
        let bounds = outline.px_bounds();
        outline.draw(|dx, dy, coverage| {
            let (x, y) = (
                bounds.min.x as i32 + dx.cast_signed(),
                bounds.min.y as i32 + dy.cast_signed(),
            );
            let (Ok(x), Ok(y)) = (usize::try_from(x), usize::try_from(y)) else {
                return;
            };
            if x >= width {
                return;
            }
            if let Some(pixel) = pixels.as_chunks_mut::<4>().0.get_mut(y * width + x) {
                for c in pixel {
                    *c += (f32::from(255 - *c) * coverage.min(1.0)) as u8;
                }
            }
        });
    }
    ((width as i32, height as i32), pixels)
}
