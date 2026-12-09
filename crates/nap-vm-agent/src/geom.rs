//! Pure number helpers for window placement, absolute input and DPI steps.
use nap_vm_proto::Rect;

/// `v` (relative to the monitor origin) clipped to a `mon`-sized monitor: the source origin and
/// size, which must be clipped together (clipping only the origin would shift the image).
pub fn clip_to_monitor(v: Rect, mon: (u32, u32)) -> ((i32, i32), (u32, u32)) {
    let (x0, y0) = (i64::from(v.x).max(0), i64::from(v.y).max(0));
    let x1 = (i64::from(v.x) + i64::from(v.w)).min(i64::from(mon.0));
    let y1 = (i64::from(v.y) + i64::from(v.h)).min(i64::from(mon.1));
    (
        (x0 as i32, y0 as i32),
        ((x1 - x0).max(0) as u32, (y1 - y0).max(0) as u32),
    )
}

/// Invisible frame between a window's outer rect and its visible rect.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Pad {
    pub left: i32,
    pub top: i32,
    pub w: i32,
    pub h: i32,
}

/// Frame compensation for `MoveWindow` (which takes the outer rect). Values outside what real
/// Windows frames produce are treated as bogus and give no compensation.
pub fn frame_pad(outer: Rect, visible: Rect) -> Pad {
    let p = Pad {
        left: visible.x - outer.x,
        top: visible.y - outer.y,
        w: outer.w as i32 - visible.w as i32,
        h: outer.h as i32 - visible.h as i32,
    };
    if (0..=32).contains(&p.left)
        && (0..=32).contains(&p.top)
        && (0..=64).contains(&p.w)
        && (0..=64).contains(&p.h)
    {
        p
    } else {
        Pad::default()
    }
}

/// Keeps a window of `size` inside `[0, screen]` along one axis.
pub fn clamp_origin(v: i32, screen: i32, size: i32) -> i32 {
    v.min(screen - size).max(0)
}

/// Pixel coordinate to the 0..=65535 range of `MOUSEEVENTF_ABSOLUTE` over a span starting at
/// `origin` and `size` pixels wide.
pub fn abs_coord(v: i32, origin: i32, size: i32) -> i32 {
    let n = f64::from(v - origin) * 65535.0 / f64::from((size - 1).max(1));
    n.round().clamp(0.0, 65535.0) as i32
}

pub const DPI_STEPS: [u32; 12] = [100, 125, 150, 175, 200, 225, 250, 300, 350, 400, 450, 500];

/// Windows stores scaling relative to each display's recommended step: `min` is the (negative)
/// distance from the recommendation to 100%.
pub fn dpi_rel(percent: u32, min: i32, max: i32) -> i32 {
    let wanted = DPI_STEPS.iter().position(|&s| s == percent).unwrap_or(0) as i32;
    (wanted + min).clamp(min, max)
}

#[cfg(test)]
mod tests {
    #[test]
    fn crop_is_clipped_with_its_origin() {
        let r = |x, y, w, h| nap_vm_proto::Rect { x, y, w, h };
        assert_eq!(
            super::clip_to_monitor(r(-10, 5, 100, 50), (1000, 800)),
            ((0, 5), (90, 50))
        );
        assert_eq!(
            super::clip_to_monitor(r(950, 780, 100, 100), (1000, 800)),
            ((950, 780), (50, 20))
        );
        assert_eq!(
            super::clip_to_monitor(r(-200, 0, 100, 10), (1000, 800)).1,
            (0, 10)
        );
    }

    use super::*;

    fn r(x: i32, y: i32, w: u32, h: u32) -> Rect {
        Rect { x, y, w, h }
    }

    #[test]
    fn pad_of_a_win11_frame() {
        // 7 px invisible resize border left/right/bottom, none on top.
        let p = frame_pad(r(93, 100, 914, 707), r(100, 100, 900, 700));
        assert_eq!(
            p,
            Pad {
                left: 7,
                top: 0,
                w: 14,
                h: 7
            }
        );
    }

    #[test]
    fn bogus_pad_is_dropped() {
        assert_eq!(
            frame_pad(r(0, 0, 100, 100), r(50, 0, 10, 100)),
            Pad::default()
        );
        // Visible rect larger than outer: negative pad.
        assert_eq!(
            frame_pad(r(10, 10, 10, 10), r(0, 0, 30, 30)),
            Pad::default()
        );
    }

    #[test]
    fn origin_stays_on_screen() {
        assert_eq!(clamp_origin(-5, 1920, 500), 0);
        assert_eq!(clamp_origin(1800, 1920, 500), 1420);
        assert_eq!(clamp_origin(10, 400, 500), 0);
    }

    #[test]
    fn absolute_coordinates_span_the_desktop() {
        assert_eq!(abs_coord(0, 0, 3200), 0);
        assert_eq!(abs_coord(3199, 0, 3200), 65535);
        assert_eq!(abs_coord(-1920, -1920, 5120), 0);
        assert_eq!(abs_coord(99999, 0, 3200), 65535);
        assert_eq!(abs_coord(5, 0, 1), 65535);
    }

    #[test]
    fn dpi_steps_are_relative_to_the_recommendation() {
        // Recommended 150% (min = -2): 100% is rel -2, 150% rel 0, 200% rel 2.
        assert_eq!(dpi_rel(100, -2, 3), -2);
        assert_eq!(dpi_rel(150, -2, 3), 0);
        assert_eq!(dpi_rel(200, -2, 3), 2);
        assert_eq!(dpi_rel(500, -2, 3), 3);
        // Unknown percent falls back to 100%.
        assert_eq!(dpi_rel(133, -2, 3), -2);
    }
}
