//! Cursor shape: `GetCursorInfo` at 250 Hz on its own thread; the bitmap is rendered once per
//! handle change and sent. Position is never sent (the host pointer is authoritative). A hidden
//! cursor is a `Cursor` with `w == h == 0` and no pixels.
use std::ffi::c_void;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::Sender;
use std::time::Duration;

use nap_vm_agent::cursor_img::compose;
use nap_vm_proto::GuestMsg;
use windows::Win32::Graphics::Gdi::*;
use windows::Win32::UI::WindowsAndMessaging::*;

const MAX_SIZE: i32 = 256;
const POLL: Duration = Duration::from_millis(4);

/// Stops its thread when dropped.
pub struct CursorWatcher(Arc<AtomicBool>);

impl CursorWatcher {
    pub fn start(tx: Sender<GuestMsg>) -> CursorWatcher {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        std::thread::spawn(move || {
            let mut last = None;
            while !flag.load(Ordering::Relaxed) {
                let mut info = CURSORINFO {
                    cbSize: size_of::<CURSORINFO>() as u32,
                    ..Default::default()
                };
                if unsafe { GetCursorInfo(&mut info) }.is_ok() {
                    let handle = if info.flags.0 & CURSOR_SHOWING.0 != 0 {
                        info.hCursor.0 as usize as u64
                    } else {
                        0
                    };
                    if last != Some(handle) {
                        last = Some(handle);
                        if tx.send(shape(handle, info.hCursor)).is_err() {
                            return;
                        }
                    }
                }
                std::thread::sleep(POLL);
            }
        });
        CursorWatcher(stop)
    }
}

impl Drop for CursorWatcher {
    fn drop(&mut self) {
        self.0.store(true, Ordering::Relaxed);
    }
}

fn hidden() -> GuestMsg {
    GuestMsg::Cursor {
        hotspot: (0, 0),
        w: 0,
        h: 0,
        bgra: Vec::new(),
    }
}

fn shape(id: u64, cursor: HCURSOR) -> GuestMsg {
    if id == 0 {
        return hidden();
    }
    render(cursor).map_or_else(hidden, |(hot, w, h, bgra)| GuestMsg::Cursor {
        hotspot: hot,
        w,
        h,
        bgra,
    })
}

/// Size of the cursor bitmap: colour cursors from `hbmColor`, monochrome ones are a doubled
/// AND/XOR mask.
fn size_of_icon(info: &ICONINFO) -> Option<(i32, i32)> {
    let mut bm = BITMAP::default();
    let get = |h: HBITMAP, bm: &mut BITMAP| unsafe {
        GetObjectW(
            h.into(),
            size_of::<BITMAP>() as i32,
            Some(bm as *mut _ as *mut c_void),
        ) != 0
    };
    let (w, h) = if !info.hbmColor.is_invalid() && get(info.hbmColor, &mut bm) {
        (bm.bmWidth, bm.bmHeight.abs())
    } else if !info.hbmMask.is_invalid() && get(info.hbmMask, &mut bm) {
        (bm.bmWidth, bm.bmHeight.abs() / 2)
    } else {
        return None;
    };
    ((1..=MAX_SIZE).contains(&w) && (1..=MAX_SIZE).contains(&h)).then_some((w, h))
}

/// Draws the cursor into a fresh 32-bit DIB prefilled with `fill` and returns its BGRA bytes.
fn draw(cursor: HCURSOR, w: i32, h: i32, fill: u8) -> Option<Vec<u8>> {
    unsafe {
        let dc = CreateCompatibleDC(None);
        let bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w,
                biHeight: -h,
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };
        let mut bits: *mut c_void = std::ptr::null_mut();
        let dib = CreateDIBSection(Some(dc), &bmi, DIB_RGB_COLORS, &mut bits, None, 0);
        let out = dib.ok().filter(|_| !bits.is_null()).map(|dib| {
            let len = (w * h * 4) as usize;
            std::ptr::write_bytes(bits as *mut u8, fill, len);
            let old = SelectObject(dc, dib.into());
            DrawIconEx(dc, 0, 0, HICON(cursor.0), w, h, 0, None, DI_NORMAL).ok();
            let _ = GdiFlush();
            let px = std::slice::from_raw_parts(bits as *const u8, len).to_vec();
            SelectObject(dc, old);
            DeleteObject(dib.into()).ok().ok();
            px
        });
        DeleteDC(dc).ok().ok();
        out
    }
}

type Rendered = ((u32, u32), u32, u32, Vec<u8>);

fn render(cursor: HCURSOR) -> Option<Rendered> {
    let mut info = ICONINFO::default();
    unsafe { GetIconInfo(HICON(cursor.0), &mut info) }.ok()?;
    let out = (|| {
        let (w, h) = size_of_icon(&info)?;
        // Black and white renders let `compose` recover alpha and XOR pixels.
        let black = draw(cursor, w, h, 0x00)?;
        let white = draw(cursor, w, h, 0xff)?;
        let bgra = compose(&black, &white, w as usize, h as usize);
        Some(((info.xHotspot, info.yHotspot), w as u32, h as u32, bgra))
    })();
    unsafe {
        for b in [info.hbmColor, info.hbmMask] {
            if !b.is_invalid() {
                DeleteObject(b.into()).ok().ok();
            }
        }
    }
    out
}
