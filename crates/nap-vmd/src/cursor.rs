//! Guest cursor as a `wl_surface` cursor: BGRA bitmap in a private shm pool.
use smithay_client_toolkit::reexports::client::protocol::{
    wl_buffer::{self, WlBuffer},
    wl_pointer::WlPointer,
    wl_shm,
    wl_surface::WlSurface,
};
use smithay_client_toolkit::reexports::client::{Connection, Dispatch, QueueHandle};
use smithay_client_toolkit::shm::{Shm, raw::RawPool};

use crate::wayland::App;

/// Straight-alpha BGRA (agent) to premultiplied ARGB8888 (little-endian BGRA bytes).
pub fn premultiply(bgra: &[u8]) -> Vec<u8> {
    bgra.as_chunks::<4>()
        .0
        .iter()
        .flat_map(|p| {
            let a = u32::from(p[3]);
            let m = |c: u8| ((u32::from(c) * a + 127) / 255) as u8;
            [m(p[0]), m(p[1]), m(p[2]), p[3]]
        })
        .collect()
}

/// Userdata marking cursor `wl_buffer`s (never released to the agent).
pub struct CursorBuf;

#[derive(Default)]
pub struct Cursor {
    surface: Option<WlSurface>,
    /// Pool must outlive its buffer. `None`: hidden.
    shape: Option<(RawPool, WlBuffer, (i32, i32))>,
    /// Last `wl_pointer.enter` serial, needed for `set_cursor`.
    pub enter_serial: Option<u32>,
    pub pointer: Option<WlPointer>,
}

impl Cursor {
    pub fn set(
        &mut self,
        (w, h): (u32, u32),
        hotspot: (u32, u32),
        bgra: &[u8],
        shm: &Shm,
        qh: &QueueHandle<App>,
    ) {
        if let Some((_, b, _)) = self.shape.take() {
            b.destroy();
        }
        let len = (w as usize)
            .checked_mul(h as usize)
            .and_then(|n| n.checked_mul(4));
        if w == 0 || h == 0 || len != Some(bgra.len()) {
            return;
        }
        let Ok(mut pool) = RawPool::new(bgra.len(), shm) else {
            return;
        };
        pool.mmap().copy_from_slice(&premultiply(bgra));
        let buf = pool.create_buffer(
            0,
            w as i32,
            h as i32,
            (w * 4) as i32,
            wl_shm::Format::Argb8888,
            CursorBuf,
            qh,
        );
        self.shape = Some((pool, buf, (hotspot.0 as i32, hotspot.1 as i32)));
    }

    /// `scale`: integer buffer scale so one cursor pixel stays one physical pixel.
    pub fn apply(&mut self, make_surface: impl FnOnce() -> WlSurface, scale: i32) {
        let (Some(ptr), Some(serial)) = (&self.pointer, self.enter_serial) else {
            return;
        };
        match &self.shape {
            Some((_, buf, hot)) => {
                let s = self.surface.get_or_insert_with(make_surface);
                s.set_buffer_scale(scale);
                s.attach(Some(buf), 0, 0);
                s.damage_buffer(0, 0, i32::MAX, i32::MAX);
                s.commit();
                ptr.set_cursor(serial, Some(s), hot.0 / scale, hot.1 / scale);
            }
            None => ptr.set_cursor(serial, None, 0, 0),
        }
    }
}

impl Dispatch<WlBuffer, CursorBuf> for App {
    fn event(
        _: &mut Self,
        _: &WlBuffer,
        _: wl_buffer::Event,
        _: &CursorBuf,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }
}

#[cfg(test)]
mod tests {
    use super::premultiply;

    #[test]
    fn premultiplies_straight_alpha() {
        assert_eq!(premultiply(&[200, 100, 50, 255]), vec![200, 100, 50, 255]);
        assert_eq!(premultiply(&[200, 100, 50, 0]), vec![0, 0, 0, 0]);
        assert_eq!(premultiply(&[255, 255, 255, 128]), vec![128, 128, 128, 128]);
    }
}
