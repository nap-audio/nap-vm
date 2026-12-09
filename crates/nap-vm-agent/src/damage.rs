//! Buffer-age damage tracking for triple buffering (pure, tested on Linux).
use std::time::Duration;

use nap_vm_proto::Rect;

const MAX_RECTS: usize = 16;
/// Above this many rects [`merge`] skips [`coalesce`].
const COALESCE_MAX: usize = 64;

/// Per buffer: damage accumulated since the buffer was last written, `None` = never written
/// (or invalidated) and thus fully stale.
pub struct BufferAges {
    size: (u32, u32),
    pending: Vec<Option<Vec<Rect>>>,
}

fn bounding(rects: &[Rect]) -> Rect {
    let x0 = rects.iter().map(|r| i64::from(r.x)).min().unwrap_or(0);
    let y0 = rects.iter().map(|r| i64::from(r.y)).min().unwrap_or(0);
    let x1 = rects
        .iter()
        .map(|r| i64::from(r.x) + i64::from(r.w))
        .max()
        .unwrap_or(0);
    let y1 = rects
        .iter()
        .map(|r| i64::from(r.y) + i64::from(r.h))
        .max()
        .unwrap_or(0);
    Rect {
        x: x0 as i32,
        y: y0 as i32,
        w: (x1 - x0) as u32,
        h: (y1 - y0) as u32,
    }
}

/// Replaces rects by their bounding box wherever that box is no bigger than the two together:
/// overlapping or touching rects would be copied (staged, read back, written) twice over, and the
/// triple-buffer ages stack the damage of up to three frames, which overlaps almost completely
/// when a window repaints as a whole. The pixels copied never exceed the sum of the inputs.
fn coalesce(rects: &mut Vec<Rect>) {
    let area = |r: &Rect| u64::from(r.w) * u64::from(r.h);
    rects.retain(|r| area(r) > 0);
    'again: loop {
        for i in 0..rects.len() {
            for j in i + 1..rects.len() {
                let b = bounding(&[rects[i], rects[j]]);
                if area(&b) <= area(&rects[i]) + area(&rects[j]) {
                    rects[i] = b;
                    rects.swap_remove(j);
                    continue 'again;
                }
            }
        }
        return;
    }
}

/// Coalesces overlapping rects ([`coalesce`]), then keeps at most [`MAX_RECTS`]: when over,
/// neighbours (in y,x order) are grouped and each group replaced by its bounding box. Every input
/// pixel stays covered.
pub fn merge(rects: &mut Vec<Rect>) {
    rects.retain(|r| r.w > 0 && r.h > 0);
    // `coalesce` is cubic; a flood of rects goes straight to grouping.
    if rects.len() <= COALESCE_MAX {
        coalesce(rects);
    }
    if rects.len() <= MAX_RECTS {
        return;
    }
    rects.sort_by_key(|r| (r.y, r.x));
    let group = rects.len().div_ceil(MAX_RECTS);
    *rects = rects.chunks(group).map(bounding).collect();
}

/// Repeats a `size` frame's last column into the `pad.0` columns after it and its last row into
/// the `pad.1` rows below, where the (window-space, clipped) `rects` just written touch those
/// edges. `buf` holds `size.1 + pad.1` rows of `stride` bytes, BGRA. The host shows the padded
/// buffer at whole logical pixels: 1:1, a repeated edge pixel instead of a resampled window.
pub fn pad_edges(buf: &mut [u8], stride: usize, size: (u32, u32), pad: (u32, u32), rects: &[Rect]) {
    let (w, h) = (size.0 as usize, size.1 as usize);
    if w == 0 || h == 0 {
        return;
    }
    if pad.0 > 0 {
        let edge = (w - 1) * 4;
        for r in rects.iter().filter(|r| r.x as usize + r.w as usize == w) {
            for row in buf
                .chunks_exact_mut(stride)
                .skip(r.y as usize)
                .take(r.h as usize)
            {
                for p in 0..pad.0 as usize {
                    row.copy_within(edge..edge + 4, (w + p) * 4);
                }
            }
        }
    }
    if pad.1 > 0 && rects.iter().any(|r| r.y as usize + r.h as usize == h) {
        let last = (h - 1) * stride;
        for p in 0..pad.1 as usize {
            buf.copy_within(last..last + stride, (h + p) * stride);
        }
    }
}

/// Moves a frame-space rect into window space (window origin `src` in the frame) and clips it
/// to `size`; `None` when nothing is left.
pub fn to_window(r: Rect, src: (i32, i32), size: (u32, u32)) -> Option<Rect> {
    let x0 = (i64::from(r.x) - i64::from(src.0)).max(0);
    let y0 = (i64::from(r.y) - i64::from(src.1)).max(0);
    let x1 = (i64::from(r.x) + i64::from(r.w) - i64::from(src.0)).min(i64::from(size.0));
    let y1 = (i64::from(r.y) + i64::from(r.h) - i64::from(src.1)).min(i64::from(size.1));
    (x1 > x0 && y1 > y0).then(|| Rect {
        x: x0 as i32,
        y: y0 as i32,
        w: (x1 - x0) as u32,
        h: (y1 - y0) as u32,
    })
}

/// Rows between a window's visible top and its client top: the caption/menu band whose content
/// WGC only delivers while the window is repainted as a whole.
pub fn nc_band(client_top: i32, visible_top: i32) -> u32 {
    (client_top - visible_top).max(1) as u32
}

/// Points at which a `w`-wide band of `nc` rows is sampled: (row in the band, x), 3 rows by 3 x.
/// The x positions stay clear of the rounded corners, where the window itself is transparent.
pub fn band_probes(nc: u32, w: u32) -> [(u32, u32); 9] {
    let rows = [0, nc / 2, nc.saturating_sub(1)];
    let cols = [w / 4, w / 2, 3 * w / 4];
    let mut out = [(0, 0); 9];
    for (row, chunk) in rows.iter().zip(out.chunks_mut(3)) {
        for (x, point) in cols.iter().zip(chunk.iter_mut()) {
            *point = (*row, *x);
        }
    }
    out
}

/// Alpha samples at [`band_probes`]: an unpainted band is fully transparent, so *every* sample
/// must show alpha. One painted row is not enough: WGC leaves the caption transparent while the
/// menu or the client edge below it is drawn.
pub fn band_defined(alpha: &[u8]) -> bool {
    !alpha.is_empty() && alpha.iter().all(|&a| a != 0)
}

/// Whether frame admission has to sample the non-client band at all. [`nc_band`] measures at least
/// one row, so `nc` of one means the window has no caption/menu band: a `#32768` menu, a tooltip or
/// a caption-less `WS_POPUP` has no band that could stay unpainted.
pub fn band_required(nc: u32) -> bool {
    nc > 1
}

/// Repaints (`SWP_FRAMECHANGED`) allowed before a window is presented with whatever it has.
pub const MAX_NUDGES: u32 = 3;

/// How long a window waiting for its baseline may go without a frame before
/// [`Baseline::idle`] decides instead of the next frame.
pub const HOLD_LIMIT: Duration = Duration::from_millis(200);

/// What to do with the newest frame while a window has no trusted baseline. The caller copies
/// every frame of an untrusted window whole: WGC never reports the caption as damaged again, so
/// damage-only copies would leave it blank forever.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Decision {
    /// The window may be presented from now on.
    pub present: bool,
    /// A whole-window repaint is due (at most [`MAX_NUDGES`] times).
    pub nudge: bool,
    /// The capture session must be rebuilt (a session that saw a resize stops delivering the
    /// window's caption; see `Baseline`), at most once per baseline.
    pub restart: bool,
}

/// Frame admission after a capture session or buffer set starts. WGC delivers the first frame at a
/// new size with an unpainted (fully transparent) non-client band and never reports damage there
/// again, so a window is presented only once a frame shows a painted band (or the nudges ran out).
#[derive(Debug, Default)]
pub struct Baseline {
    age: u32,
    nudges: u32,
    restarts: u32,
}

impl Baseline {
    /// A new baseline is needed: new size, new capture session or new buffers.
    pub fn reset(&mut self) {
        self.age = 0;
        self.nudges = 0;
        self.restarts = 0;
    }

    /// The capture session was rebuilt for the same window and size: start counting again, but
    /// remember the restart so a band that never paints is still presented once.
    pub fn rewind(&mut self) {
        self.age = 0;
        self.nudges = 0;
    }

    /// Classifies the newest frame; `nc` is the window's band height in rows ([`nc_band`]) and
    /// `alpha` its band samples, `None` when the window has no band or they could not be read (a
    /// check that cannot look must not hold the window back).
    pub fn step(&mut self, nc: u32, alpha: Option<[u8; 9]>) -> Decision {
        let first = self.age == 0;
        self.age += 1;
        if !band_required(nc) || alpha.is_none_or(|a| band_defined(&a)) {
            return Decision {
                present: true,
                nudge: false,
                restart: false,
            };
        }
        if !first {
            if self.nudges < MAX_NUDGES {
                self.nudges += 1;
                return Decision {
                    present: false,
                    nudge: true,
                    restart: false,
                };
            }
            if self.restarts == 0 {
                self.restarts += 1;
                return Decision {
                    present: false,
                    nudge: false,
                    restart: true,
                };
            }
        }
        Decision {
            present: !first,
            nudge: false,
            restart: false,
        }
    }

    /// No frame arrived for [`HOLD_LIMIT`] while the window waits for a baseline. A WPF window
    /// grown by `Place` repaints neither on its own nor on a nudge, and the session that saw the
    /// resize delivered its band unpainted: waiting for frames would hold it back until the user
    /// changes its content. `painted`: the held frame has the capture's size and a painted band
    /// (or none to paint). A fresh session delivers a frame at once, so the session is rebuilt
    /// once; a window that stays silent after that is shown as it is.
    pub fn idle(&mut self, painted: bool) -> Decision {
        let restart = !painted && self.restarts == 0;
        self.restarts += u32::from(restart);
        Decision {
            present: !restart,
            nudge: false,
            restart,
        }
    }
}

impl BufferAges {
    pub fn new(n: usize) -> Self {
        Self {
            size: (0, 0),
            pending: vec![None; n],
        }
    }

    /// Every buffer becomes fully stale (new size or new buffers).
    pub fn reset(&mut self, size: (u32, u32)) {
        self.size = size;
        self.pending.iter_mut().for_each(|p| *p = None);
    }

    /// A frame with this damage was captured (every buffer is one frame older).
    pub fn record(&mut self, frame_damage: &[Rect]) {
        for p in self.pending.iter_mut().flatten() {
            p.extend_from_slice(frame_damage);
            merge(p);
        }
    }

    /// Rects to copy so `buf` is current; call after `record` of the frame about to be written
    /// into `buf`. Marks `buf` as written.
    pub fn take_for(&mut self, buf: usize) -> Vec<Rect> {
        match self.pending[buf].replace(Vec::new()) {
            Some(v) => v,
            None => vec![Rect {
                x: 0,
                y: 0,
                w: self.size.0,
                h: self.size.1,
            }],
        }
    }
}

/// The size to tell the host a window has, if any. Frames are only written into buffers of their
/// own size, so a capture whose size the buffers do not have (its rect came from elsewhere, or the
/// window resized without a location event) would hold every frame back for good; reporting the
/// captured size makes the buffers follow it. Reported once per size until the two match again.
pub fn size_report(
    captured: (u32, u32),
    bufs: (u32, u32),
    reported: &mut Option<(u32, u32)>,
) -> Option<(u32, u32)> {
    if captured == bufs {
        *reported = None;
        return None;
    }
    (*reported != Some(captured)).then(|| *reported.insert(captured))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn r(x: i32, y: i32, w: u32, h: u32) -> Rect {
        Rect { x, y, w, h }
    }

    #[test]
    fn a_flood_of_rects_is_grouped_and_stays_covered() {
        let mut v: Vec<Rect> = (0..500).map(|i| r(i * 10, (i % 7) * 20, 3, 3)).collect();
        v.push(r(5, 5, 0, 9));
        let all = v.clone();
        merge(&mut v);
        assert!(v.len() <= MAX_RECTS);
        for a in all.iter().filter(|a| a.w > 0) {
            assert!(v.iter().any(|b| b.x <= a.x
                && b.y <= a.y
                && b.x + b.w as i32 >= a.x + a.w as i32
                && b.y + b.h as i32 >= a.y + a.h as i32));
        }
    }

    fn ages() -> BufferAges {
        let mut a = BufferAges::new(3);
        a.reset((100, 50));
        a
    }

    #[test]
    fn a_capture_of_another_size_than_its_buffers_is_reported_once() {
        let mut reported = None;
        let (a, b) = ((3184, 1918), (3210, 1944));
        assert_eq!(size_report(b, a, &mut reported), Some(b));
        assert_eq!(
            size_report(b, a, &mut reported),
            None,
            "asked once per size"
        );
        assert_eq!(size_report(b, b, &mut reported), None, "buffers followed");
        // The window's rect resets the buffers to the other size: reported again.
        assert_eq!(size_report(b, a, &mut reported), Some(b));
    }

    #[test]
    fn to_window_shifts_and_clips() {
        assert_eq!(
            to_window(r(110, 60, 20, 20), (100, 50), (100, 50)),
            Some(r(10, 10, 20, 20))
        );
        assert_eq!(
            to_window(r(90, 40, 30, 30), (100, 50), (100, 50)),
            Some(r(0, 0, 20, 20))
        );
        assert_eq!(
            to_window(r(190, 90, 50, 50), (100, 50), (100, 50)),
            Some(r(90, 40, 10, 10))
        );
        assert_eq!(to_window(r(0, 0, 50, 50), (100, 50), (100, 50)), None);
    }

    #[test]
    fn pad_repeats_the_edges_the_damage_touches() {
        // A 3x2 frame padded to 4x3, one byte per pixel channel = pixel value.
        let px = |b: &[u8], x: usize, y: usize| b[y * 16 + x * 4];
        let mut b = vec![0u8; 16 * 3];
        for y in 0..2 {
            for x in 0..3 {
                b[y * 16 + x * 4..][..4].fill((10 * y + x + 1) as u8);
            }
        }
        // Damage away from both edges: the pad is left alone.
        pad_edges(&mut b, 16, (3, 2), (1, 1), &[r(0, 0, 1, 1)]);
        assert_eq!((px(&b, 3, 0), px(&b, 0, 2)), (0, 0));
        // Right edge, first row only.
        pad_edges(&mut b, 16, (3, 2), (1, 1), &[r(2, 0, 1, 1)]);
        assert_eq!((px(&b, 3, 0), px(&b, 3, 1)), (3, 0));
        // The whole frame: column, then the last row with its padded pixel.
        pad_edges(&mut b, 16, (3, 2), (1, 1), &[r(0, 0, 3, 2)]);
        assert_eq!(px(&b, 3, 1), 13);
        assert_eq!(
            (0..4).map(|x| px(&b, x, 2)).collect::<Vec<_>>(),
            [11, 12, 13, 13]
        );
    }

    #[test]
    fn never_written_buffer_gets_full_rect() {
        let mut a = ages();
        a.record(&[r(1, 1, 2, 2)]);
        assert_eq!(a.take_for(0), vec![r(0, 0, 100, 50)]);
        a.record(&[r(5, 5, 1, 1)]);
        assert_eq!(a.take_for(0), vec![r(5, 5, 1, 1)]);
        assert_eq!(a.take_for(1), vec![r(0, 0, 100, 50)]);
    }

    #[test]
    fn buffer_gets_union_of_frames_since_its_last_write() {
        let mut a = ages();
        for b in 0..3 {
            a.take_for(b);
        }
        a.record(&[r(0, 0, 10, 10)]);
        assert_eq!(a.take_for(0), vec![r(0, 0, 10, 10)]);
        a.record(&[r(20, 20, 5, 5)]);
        assert_eq!(a.take_for(1), vec![r(0, 0, 10, 10), r(20, 20, 5, 5)]);
        a.record(&[r(30, 0, 1, 1)]);
        assert_eq!(a.take_for(0), vec![r(20, 20, 5, 5), r(30, 0, 1, 1)]);
        // Buffer 1 was written two frames ago, buffer 2 never since reset.
        assert_eq!(a.take_for(1), vec![r(30, 0, 1, 1)]);
        assert_eq!(a.take_for(1), vec![]);
    }

    #[test]
    fn reset_marks_all_full() {
        let mut a = ages();
        for b in 0..3 {
            a.take_for(b);
        }
        a.reset((8, 4));
        for b in 0..3 {
            assert_eq!(a.take_for(b), vec![r(0, 0, 8, 4)]);
        }
    }

    #[test]
    fn band_covers_caption_and_menu_and_defines_itself() {
        assert_eq!(nc_band(171, 74), 97);
        // No measured band still leaves one row to probe.
        assert_eq!(nc_band(74, 74), 1);
        // 3 rows by 3 x positions, clear of the rounded corners.
        assert_eq!(
            band_probes(97, 1586),
            [
                (0, 396),
                (0, 793),
                (0, 1189),
                (48, 396),
                (48, 793),
                (48, 1189),
                (96, 396),
                (96, 793),
                (96, 1189)
            ]
        );
        // One painted row under a blank caption is not a usable baseline.
        assert!(band_defined(&[112, 113, 112, 254, 254, 254, 255, 255, 255]));
        assert!(!band_defined(&[0, 0, 0, 0, 0, 0, 0, 0, 1]));
        assert!(!band_defined(&[0; 9]));
        assert!(!band_defined(&[]));
    }

    fn d(present: bool) -> Decision {
        Decision {
            present,
            nudge: false,
            restart: false,
        }
    }

    /// A window with a caption/menu band of `NC` rows; a frame shows the band unpainted or painted.
    const NC: u32 = 97;
    fn blank() -> Option<[u8; 9]> {
        Some([0; 9])
    }
    fn painted() -> Option<[u8; 9]> {
        Some([255; 9])
    }

    #[test]
    fn undefined_band_delays_the_present_until_a_painted_frame() {
        let mut b = Baseline::default();
        b.reset();
        // Unpainted frames at a new size are held back; presenting one is the defect.
        assert_eq!(b.step(NC, blank()), d(false));
        assert_eq!(
            b.step(NC, blank()),
            Decision {
                present: false,
                nudge: true,
                restart: false
            }
        );
        assert_eq!(b.step(NC, painted()), d(true));
    }

    #[test]
    fn a_window_without_a_caption_band_is_trusted_at_once() {
        // A menu, a tooltip, a caption-less `WS_POPUP`: `nc_band` measures a single row and there
        // is no caption that could be delivered blank, so its very first frame is presented.
        let mut b = Baseline::default();
        assert_eq!(nc_band(74, 74), 1);
        assert!(!band_required(1));
        assert_eq!(b.step(1, None), d(true));
        // A readback that cannot look must not hold a captioned window back either.
        let mut b = Baseline::default();
        assert!(band_required(NC));
        assert_eq!(b.step(NC, None), d(true));
    }

    #[test]
    fn painted_first_frame_presents_at_once() {
        let mut b = Baseline::default();
        b.reset();
        assert_eq!(b.step(NC, painted()), d(true));
    }

    #[test]
    fn nudges_then_a_restart_then_the_frame_is_presented_anyway() {
        let mut b = Baseline::default();
        b.reset();
        let mut nudges = 0;
        let mut restarts = 0;
        let mut presented = None;
        for frame in 1..12 {
            let d = b.step(NC, blank());
            nudges += u32::from(d.nudge);
            restarts += u32::from(d.restart);
            if d.present {
                presented = Some(frame);
                break;
            }
        }
        assert_eq!(nudges, MAX_NUDGES);
        assert_eq!(restarts, 1);
        assert_eq!(presented, Some(6));

        // One restart only, then the next undefined frame is presented instead of looping.
        b.reset();
        for _ in 0..(2 + MAX_NUDGES) {
            assert!(!b.step(NC, blank()).present);
        }
        assert!(
            b.step(NC, blank()).present,
            "nudges and restart spent: present anyway"
        );
        b.rewind();
        let mut after = None;
        for frame in 1..10 {
            if b.step(NC, blank()).present {
                after = Some(frame);
                break;
            }
        }
        assert_eq!(
            after,
            Some(5),
            "a rebuilt session may not hold a window back forever"
        );
    }

    #[test]
    fn a_painted_frame_ends_the_acquisition() {
        let mut b = Baseline::default();
        b.reset();
        assert!(
            !b.step(NC, blank()).present,
            "an unpainted frame is held back"
        );
        assert!(
            b.step(NC, painted()).present,
            "the painted frame is the baseline"
        );
        assert!(
            !b.step(NC, painted()).nudge,
            "nothing to recover once painted"
        );
    }

    #[test]
    fn a_window_silent_after_a_resize_is_rebuilt_once_then_shown() {
        // A WPF window grown by `Place`: the session that saw the resize delivers an unpainted
        // band, and neither the app nor a nudge produces another frame. Waiting for frames would
        // hold it back until the user changes its content, so the silence itself decides.
        let mut b = Baseline::default();
        b.reset();
        assert_eq!(b.step(NC, blank()), d(false));
        let rebuild = Decision {
            present: false,
            nudge: false,
            restart: true,
        };
        assert_eq!(
            b.idle(false),
            rebuild,
            "silent and unpainted: fresh session"
        );
        b.rewind();
        assert_eq!(b.idle(false), d(true), "rebuilt and still silent: show it");
        // The frame-driven path cannot rebuild a second time after the silence spent it.
        b.rewind();
        assert_eq!(b.step(NC, blank()), d(false));
        for _ in 0..MAX_NUDGES {
            assert!(b.step(NC, blank()).nudge);
        }
        assert_eq!(b.step(NC, blank()), d(true));

        // A held frame that is painted (new buffers for a static window) is shown as it is.
        let mut b = Baseline::default();
        b.reset();
        assert_eq!(b.idle(true), d(true));
        assert!(HOLD_LIMIT <= std::time::Duration::from_millis(250));
    }

    #[test]
    fn more_than_16_rects_merge_to_bounding_boxes() {
        let mut a = ages();
        a.take_for(0);
        let many: Vec<Rect> = (0..40).map(|i| r(i, i, 1, 1)).collect();
        a.record(&many);
        let got = a.take_for(0);
        assert!(got.len() <= MAX_RECTS && got.len() > 1);
        for m in &many {
            assert!(got.iter().any(|g| g.x <= m.x
                && g.y <= m.y
                && g.x + g.w as i32 > m.x
                && g.y + g.h as i32 > m.y));
        }
    }

    #[test]
    fn overlapping_and_touching_rects_become_one_but_distant_ones_stay() {
        // Three near-identical full-window repaints (what the buffer ages stack up).
        let mut v = vec![r(0, 0, 100, 50), r(0, 0, 100, 50), r(2, 0, 98, 50)];
        merge(&mut v);
        assert_eq!(v, vec![r(0, 0, 100, 50)]);
        // Two bands of one dirty region stacked on each other.
        let mut v = vec![r(10, 0, 20, 10), r(10, 10, 20, 15)];
        merge(&mut v);
        assert_eq!(v, vec![r(10, 0, 20, 25)]);
        // A playhead's old and new position, far apart: two thin rects, not their box.
        let mut v = vec![r(10, 0, 3, 40), r(900, 0, 3, 40)];
        merge(&mut v);
        assert_eq!(v.len(), 2);
        // Empty rects vanish.
        let mut v = vec![r(5, 5, 0, 9), r(1, 1, 2, 2)];
        merge(&mut v);
        assert_eq!(v, vec![r(1, 1, 2, 2)]);
    }

    #[test]
    fn coalescing_never_copies_more_pixels_than_the_inputs_had() {
        let area = |v: &[Rect]| {
            v.iter()
                .map(|r| u64::from(r.w) * u64::from(r.h))
                .sum::<u64>()
        };
        let mut v: Vec<Rect> = (0..12)
            .map(|i| {
                r(
                    i * 7 % 40,
                    i * 13 % 30,
                    5 + (i as u32 * 3) % 20,
                    4 + (i as u32 * 5) % 15,
                )
            })
            .collect();
        let before = area(&v);
        merge(&mut v);
        assert!(area(&v) <= before);
    }
}
