//! A captured frame, and the picture cut out of it

use std::{error::Error, os::unix::fs::FileExt};

use wayland_client::protocol::{wl_output::Transform, wl_shm::Format};

use crate::{
    geometry::{Rect, Size, in_frame, upright},
    memory::{BYTES_PER_PIXEL, Memory},
};

pub struct Frame<'a> {
    pub memory: &'a Memory,
    pub size: Size,
    pub format: Format,
    pub transform: Transform,
}

/// The formats `rgb` reads, best first. The compositor offers what its renderer can read out
pub const FORMATS: [Format; 8] = [
    Format::Xrgb8888,
    Format::Argb8888,
    Format::Xbgr8888,
    Format::Abgr8888,
    Format::Xrgb2101010,
    Format::Argb2101010,
    Format::Xbgr2101010,
    Format::Abgr2101010,
];

fn rgb(format: Format, pixel: [u8; 4]) -> [u8; 3] {
    let [a, b, c, _] = pixel;
    let ten_bits = |shift: u32| {
        let [low, ..] = (u32::from_le_bytes(pixel) >> shift >> 2).to_le_bytes();
        low
    };
    match format {
        Format::Xbgr8888 | Format::Abgr8888 => [a, b, c],
        Format::Xrgb2101010 | Format::Argb2101010 => [ten_bits(20), ten_bits(10), ten_bits(0)],
        Format::Xbgr2101010 | Format::Abgr2101010 => [ten_bits(0), ten_bits(10), ten_bits(20)],
        _ => [c, b, a],
    }
}

impl Frame<'_> {
    pub const fn upright(&self) -> Size {
        upright(self.size, self.transform)
    }

    /// A part of the screen, in pixels as it is seen, as a PNG
    pub fn png(&self, rect: Rect) -> Result<Vec<u8>, Box<dyn Error>> {
        let stride = usize::try_from(self.memory.stride)?;
        let mut frame = vec![0; stride * usize::try_from(self.size.1)?];
        self.memory.settle()?;
        self.memory.file.read_exact_at(&mut frame, 0)?;
        let (pixels, _) = frame.as_chunks::<4>();

        let (width, height) = (u32::try_from(rect.width)?, u32::try_from(rect.height)?);
        let mut picture = Vec::with_capacity(usize::try_from(rect.width * rect.height * 3)?);
        for y in rect.y..rect.y + rect.height {
            for x in rect.x..rect.x + rect.width {
                let (column, row) = in_frame((x, y), self.size, self.transform);
                let index = usize::try_from(row * self.memory.stride / BYTES_PER_PIXEL + column)?;
                let pixel = pixels.get(index).ok_or("the region is not on the screen")?;
                picture.extend(rgb(self.format, *pixel));
            }
        }

        let mut out = Vec::new();
        let mut encoder = png::Encoder::new(&mut out, width, height);
        encoder.set_color(png::ColorType::Rgb);
        encoder.set_depth(png::BitDepth::Eight);
        encoder.set_compression(png::Compression::Fast);
        let mut writer = encoder.write_header()?;
        writer.write_image_data(&picture)?;
        writer.finish()?;
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn colours_come_out_in_order() {
        assert_eq!(rgb(Format::Xrgb8888, [3, 2, 1, 0]), [1, 2, 3]);
        assert_eq!(rgb(Format::Abgr8888, [1, 2, 3, 0]), [1, 2, 3]);
        let ten = (1023_u32 << 20 | 512 << 10 | 4).to_le_bytes();
        assert_eq!(rgb(Format::Xrgb2101010, ten), [255, 128, 1]);
        assert_eq!(rgb(Format::Xbgr2101010, ten), [1, 128, 255]);
    }
}
