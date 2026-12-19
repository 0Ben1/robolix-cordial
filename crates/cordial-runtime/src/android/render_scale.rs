//! Whole-canvas scaling at the host surface boundary, not an engine setting.
//!
//! A smaller window reduced GPU work in the r02 reversal. Keeping that buffer
//! inside the same logical window needs two coordinate spaces; changing only
//! Vulkan's extent would leave input and the GTK editor at the wrong positions.
//! The optional Wayland path is unverified until measured with real input.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::OnceLock;

pub const ENV: &str = "CORDIAL_RENDER_SCALE";

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Scale(f64);

/// The pump changes this; info and input readers need the current factor.
pub struct AtomicScale(AtomicU64);

impl AtomicScale {
    pub fn new(scale: Scale) -> Self {
        Self(AtomicU64::new(scale.0.to_bits()))
    }

    pub fn load(&self) -> Scale {
        Scale(f64::from_bits(self.0.load(Ordering::Relaxed)))
    }

    pub fn store(&self, scale: Scale) {
        self.0.store(scale.0.to_bits(), Ordering::Relaxed);
    }
}

impl Scale {
    pub const NATIVE: Self = Self(1.0);

    pub fn parse(value: &str) -> Option<Self> {
        let value = value.trim().parse::<f64>().ok()?;
        (value.is_finite() && (0.25..=1.0).contains(&value)).then_some(Self(value))
    }

    pub fn active(self) -> bool {
        self != Self::NATIVE
    }

    pub fn value(self) -> f64 {
        self.0
    }

    pub fn extent(self, logical: (i32, i32)) -> (i32, i32) {
        if !self.active() {
            return logical;
        }
        let pixels = |v: i32| ((v as f64 * self.0).round() as i32).max(1);
        (pixels(logical.0), pixels(logical.1))
    }
}

pub fn requested() -> Scale {
    static REQUESTED: OnceLock<Scale> = OnceLock::new();
    *REQUESTED.get_or_init(|| match std::env::var(ENV) {
        Err(_) => Scale::NATIVE,
        Ok(value) => Scale::parse(&value).unwrap_or_else(|| {
            eprintln!("[android] {ENV}={value:?} is not a finite scale from 0.25 to 1; scaling disabled");
            Scale::NATIVE
        }),
    })
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Transform {
    pub logical: (i32, i32),
    pub render: (i32, i32),
}

impl Transform {
    pub fn new(logical: (i32, i32), render: (i32, i32)) -> Self {
        debug_assert!(logical.0 > 0 && logical.1 > 0 && render.0 > 0 && render.1 > 0);
        Self { logical, render }
    }

    pub fn identity(self) -> bool {
        self.logical == self.render
    }

    pub fn ratios(self) -> (f32, f32) {
        (self.render.0 as f32 / self.logical.0 as f32,
         self.render.1 as f32 / self.logical.1 as f32)
    }

    pub fn to_render(self, point: (f32, f32)) -> (f32, f32) {
        if self.identity() {
            return point;
        }
        let (sx, sy) = self.ratios();
        (point.0 * sx, point.1 * sy)
    }

    pub fn to_logical(self, point: (f32, f32)) -> (f32, f32) {
        if self.identity() {
            return point;
        }
        let (sx, sy) = self.ratios();
        (point.0 / sx, point.1 / sy)
    }

    pub fn logical_rect(self, rect: (f32, f32, f32, f32)) -> (f32, f32, f32, f32) {
        let (x, y) = self.to_logical((rect.0, rect.1));
        let (w, h) = self.to_logical((rect.2, rect.3));
        (x, y, w, h)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn near(a: (f32, f32), b: (f32, f32)) {
        assert!((a.0 - b.0).abs() < 0.001 && (a.1 - b.1).abs() < 0.001, "{a:?} != {b:?}");
    }

    #[test]
    fn invalid_scales_cannot_make_an_empty_or_unbounded_surface() {
        for value in ["", "NaN", "inf", "-inf", "0", "-1", "0.249", "1.001", "half"] {
            assert!(Scale::parse(value).is_none(), "{value}");
        }
        assert_eq!(Scale::parse(" 1 "), Some(Scale::NATIVE));
        assert_eq!(Scale::parse("0.25").unwrap().extent((3, 1)), (1, 1));
    }

    #[test]
    fn disabled_scaling_preserves_coordinates_bit_for_bit() {
        let t = Transform::new((1280, 719), (1280, 719));
        let p = (-0.0_f32, 123.456_f32);
        assert_eq!(t.to_render(p).0.to_bits(), p.0.to_bits());
        assert_eq!(t.to_logical(p).1.to_bits(), p.1.to_bits());
        assert_eq!(Scale::NATIVE.extent((1280, 719)), (1280, 719));
    }

    #[test]
    fn rounded_extents_still_map_the_same_visible_corners_and_centre() {
        let t = Transform::new((1370, 911), Scale::parse("0.5").unwrap().extent((1370, 911)));
        assert_eq!(t.render, (685, 456));
        near(t.to_render((1370.0, 911.0)), (685.0, 456.0));
        near(t.to_render((685.0, 455.5)), (342.5, 228.0));
        near(t.to_logical((342.5, 228.0)), (685.0, 455.5));
    }

    #[test]
    fn text_rectangles_and_pointer_release_use_the_same_inverse() {
        let t = Transform::new((1920, 1200), (960, 600));
        assert_eq!(t.logical_rect((100.0, 120.0, 400.0, 36.0)), (200.0, 240.0, 800.0, 72.0));
        near(t.to_logical((300.0, 138.0)), (600.0, 276.0));
        near(t.to_render((600.0, 276.0)), (300.0, 138.0));
        near(t.to_render((16.0, -8.0)), (8.0, -4.0));
    }

    #[test]
    fn the_visibility_anchor_belongs_to_the_logical_window() {
        let t = Transform::new((1920, 1199), Scale::parse("0.5").unwrap().extent((1920, 1199)));
        assert_eq!(t.render, (960, 600));
        assert_eq!(t.logical, (1920, 1199));
        near(t.to_logical((960.0, 600.0)), (1920.0, 1199.0));
        assert_ne!(t.logical.1, 1200, "the viewport must not cover GTK's final row");
    }
}
