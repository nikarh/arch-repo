//! Rectangles on the screen, and where their pixels are in a captured frame

use wayland_client::protocol::wl_output::Transform;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Rect {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

pub type Point = (i32, i32);
pub type Size = (i32, i32);

/// A press and a release this close to each other are a click, whatever the hand did in between
const CLICK: i32 = 4;

impl Rect {
    pub const fn whole(size: Size) -> Self {
        Self {
            x: 0,
            y: 0,
            width: size.0,
            height: size.1,
        }
    }

    /// Between two corners, both included, within the screen
    pub fn between(anchor: Point, pointer: Point, square: bool, size: Size) -> Self {
        let (mut dx, mut dy) = (pointer.0 - anchor.0, pointer.1 - anchor.1);
        if square {
            // The longer side, or as much of it as there is room for
            let room = |from: i32, delta: i32, size: i32| {
                if delta < 0 { from } else { size - 1 - from }
            };
            let side = dx
                .abs()
                .max(dy.abs())
                .min(room(anchor.0, dx, size.0))
                .min(room(anchor.1, dy, size.1));
            dx = if dx < 0 { -side } else { side };
            dy = if dy < 0 { -side } else { side };
        }
        Self {
            x: anchor.0.min(anchor.0 + dx),
            y: anchor.1.min(anchor.1 + dy),
            width: dx.abs() + 1,
            height: dy.abs() + 1,
        }
    }

    pub const fn is_click(self) -> bool {
        self.width <= CLICK && self.height <= CLICK
    }

    /// The parts of the screen around this one: above, below, left and right
    pub const fn around(self, size: Size) -> [Self; 4] {
        let (right, bottom) = (self.x + self.width, self.y + self.height);
        [
            Self {
                x: 0,
                y: 0,
                width: size.0,
                height: self.y,
            },
            Self {
                x: 0,
                y: bottom,
                width: size.0,
                height: size.1 - bottom,
            },
            Self {
                x: 0,
                y: self.y,
                width: self.x,
                height: self.height,
            },
            Self {
                x: right,
                y: self.y,
                width: size.0 - right,
                height: self.height,
            },
        ]
    }

    /// Its outline, outside of it, so it hides nothing of what the screenshot will have
    pub fn outline(self, width: i32, size: Size) -> [Self; 4] {
        let outer = Self::from_edges(
            (self.x - width).max(0),
            (self.y - width).max(0),
            (self.x + self.width + width).min(size.0),
            (self.y + self.height + width).min(size.1),
        );
        let (right, bottom) = (self.x + self.width, self.y + self.height);
        let (outer_right, outer_bottom) = (outer.x + outer.width, outer.y + outer.height);
        [
            Self::from_edges(outer.x, outer.y, outer_right, self.y),
            Self::from_edges(outer.x, bottom, outer_right, outer_bottom),
            Self::from_edges(outer.x, self.y, self.x, bottom),
            Self::from_edges(right, self.y, outer_right, bottom),
        ]
    }

    const fn from_edges(left: i32, top: i32, right: i32, bottom: i32) -> Self {
        Self {
            x: left,
            y: top,
            width: right - left,
            height: bottom - top,
        }
    }

    pub const fn is_empty(self) -> bool {
        self.width <= 0 || self.height <= 0
    }
}

/// How a screen's logical coordinates become pixels
#[derive(Clone, Copy, Debug)]
pub struct Scale {
    /// In 120ths, as the fractional scale protocol has it
    scale: i32,
    logical: Size,
    /// The screen as it is seen, so turned if the output is
    pixels: Size,
}

impl Scale {
    /// The logical size is rounded, a scale is a whole number of 120ths: only one fits
    pub fn new(logical: Size, pixels: Size) -> Self {
        let logical = (logical.0.max(1), logical.1.max(1));
        Self {
            scale: ((240 * pixels.0 + logical.0) / (2 * logical.0)).max(1),
            logical,
            pixels,
        }
    }

    /// Rounded as the compositor rounds, so the pixels are the ones inside the outline
    pub const fn apply(self, value: i32) -> i32 {
        (2 * value * self.scale + 120) / 240
    }

    /// The part of the frame that fills the logical size without resampling
    pub fn shown(self) -> Size {
        (
            self.apply(self.logical.0).min(self.pixels.0),
            self.apply(self.logical.1).min(self.pixels.1),
        )
    }

    /// A region that reaches the screen's edge has its last pixel too, which rounding may leave out
    pub fn pixels(self, rect: Rect) -> Rect {
        let edge = |value: i32, logical: i32, pixels: i32| {
            if value >= logical {
                pixels
            } else {
                self.apply(value).min(pixels)
            }
        };
        Rect::from_edges(
            edge(rect.x, self.logical.0, self.pixels.0),
            edge(rect.y, self.logical.1, self.pixels.1),
            edge(rect.x + rect.width, self.logical.0, self.pixels.0),
            edge(rect.y + rect.height, self.logical.1, self.pixels.1),
        )
    }
}

/// The size of a frame as it is seen
pub const fn upright(frame: Size, transform: Transform) -> Size {
    match transform {
        Transform::_90 | Transform::_270 | Transform::Flipped90 | Transform::Flipped270 => (frame.1, frame.0),
        _ => frame,
    }
}

/// Where a pixel of the screen as it is seen is in the frame
pub const fn in_frame(point: Point, frame: Size, transform: Transform) -> Point {
    let (x, y) = point;
    let (right, bottom) = (frame.0 - 1, frame.1 - 1);
    match transform {
        Transform::_90 => (y, bottom - x),
        Transform::_180 => (right - x, bottom - y),
        Transform::_270 => (right - y, x),
        Transform::Flipped => (right - x, y),
        Transform::Flipped90 => (y, x),
        Transform::Flipped180 => (x, bottom - y),
        Transform::Flipped270 => (right - y, bottom - x),
        _ => (x, y),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const fn rect(x: i32, y: i32, width: i32, height: i32) -> Rect {
        Rect { x, y, width, height }
    }

    #[test]
    fn corners_in_any_order_are_included() {
        let size = (100, 100);
        assert_eq!(Rect::between((10, 20), (30, 50), false, size), rect(10, 20, 21, 31));
        assert_eq!(Rect::between((30, 50), (10, 20), false, size), rect(10, 20, 21, 31));
        assert_eq!(Rect::between((0, 0), (99, 99), false, size), Rect::whole(size));
    }

    #[test]
    fn a_square_stays_on_the_screen() {
        assert_eq!(
            Rect::between((90, 10), (95, 60), true, (100, 100)),
            rect(90, 10, 10, 10)
        );
        assert_eq!(
            Rect::between((50, 50), (40, 48), true, (100, 100)),
            rect(40, 40, 11, 11)
        );
    }

    #[test]
    fn a_shaky_click_is_a_click() {
        assert!(Rect::between((10, 10), (13, 8), false, (100, 100)).is_click());
        assert!(!Rect::between((10, 10), (10, 40), false, (100, 100)).is_click());
    }

    #[test]
    fn the_film_covers_all_but_the_selection() {
        let area = |rects: [Rect; 4]| rects.iter().map(|r| r.width * r.height).sum::<i32>();
        let (size, selection) = ((100, 80), rect(10, 20, 30, 40));
        assert_eq!(area(selection.around(size)), 100 * 80 - 30 * 40);
        assert_eq!(area(selection.outline(2, size)), 34 * 44 - 30 * 40);
        // Against the edge there is no outline
        assert_eq!(area(Rect::whole(size).outline(2, size)), 0);
    }

    #[test]
    fn the_whole_screen_has_every_pixel() {
        // sway's logical sizes at 1, 1.2, 1.4 and 2
        for (logical, pixels) in [
            ((2560, 1440), (2560, 1440)),
            ((3199, 1799), (3840, 2160)),
            ((3200, 1800), (3840, 2160)),
            ((1828, 1142), (2560, 1600)),
            ((1920, 1080), (3840, 2160)),
        ] {
            let scale = Scale::new(logical, pixels);
            assert_eq!(scale.pixels(Rect::whole(logical)), Rect::whole(pixels));
        }
        assert_eq!(Scale::new((3199, 1799), (3840, 2160)).scale, 144);
        assert_eq!(Scale::new((1828, 1142), (2560, 1600)).scale, 168);
    }

    #[test]
    fn a_region_is_scaled() {
        let scale = Scale::new((3199, 1799), (3840, 2160));
        assert_eq!(scale.pixels(rect(100, 100, 501, 401)), rect(120, 120, 601, 481));
    }

    #[test]
    fn a_turned_screen_begins_in_the_right_corner() {
        // As grim has it, compared in sway
        assert_eq!(in_frame((0, 0), (5, 3), Transform::_90), (0, 2));
        assert_eq!(in_frame((0, 0), (5, 3), Transform::_270), (4, 0));
        assert_eq!(in_frame((0, 0), (5, 3), Transform::Flipped270), (4, 2));
    }

    #[test]
    fn turned_frames_keep_every_pixel() {
        let frame = (5, 3);
        for transform in [
            Transform::Normal,
            Transform::_90,
            Transform::_180,
            Transform::_270,
            Transform::Flipped,
            Transform::Flipped90,
            Transform::Flipped180,
            Transform::Flipped270,
        ] {
            let size = upright(frame, transform);
            let mut seen: Vec<_> = (0..size.1)
                .flat_map(|y| (0..size.0).map(move |x| in_frame((x, y), frame, transform)))
                .collect();
            seen.sort_unstable();
            seen.dedup();
            assert_eq!(seen.len(), 15, "{transform:?}");
            assert!(seen.iter().all(|p| (0..5).contains(&p.0) && (0..3).contains(&p.1)));
        }
    }
}
