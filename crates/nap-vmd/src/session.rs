//! Per-window buffer state of the host: heap allocation, presentation and release (pure).
use std::collections::HashMap;
use std::io;
use std::os::unix::fs::FileExt;

use nap_vm_proto::shm::{HEADER_LEN, Header};
use nap_vm_proto::{HostMsg, Rect, SHM_SIZE};

use crate::heap::Heap;

struct Bufs {
    serial: u32,
    w: u32,
    h: u32,
    /// Edge padding past `w`/`h` (see `HostMsg::Buffers`).
    pad: (u32, u32),
    /// Heap offsets; 0 = this slot does not exist (single-buffer fallback).
    offsets: [u64; 3],
    /// Buffers the host still uses (presented, not yet released).
    held: [bool; 3],
}

/// Edge padding that makes `size` whole logical pixels at integer scale `align`.
pub fn pad_for((w, h): (u32, u32), align: u32) -> (u32, u32) {
    let a = align.max(1);
    (w.next_multiple_of(a) - w, h.next_multiple_of(a) - h)
}

pub struct Window {
    generation: u64,
    pub hidden: bool,
    size: (u32, u32),
    /// Guest pixels per logical pixel when that is a whole number, else 1: buffers are padded to
    /// multiples of it.
    align: u32,
    bufs: Option<Bufs>,
}

impl Window {
    pub fn new(generation: u64, size: (u32, u32), hidden: bool) -> Self {
        Self {
            generation,
            hidden,
            size,
            align: 1,
            bufs: None,
        }
    }

    /// Installs a fresh buffer set; all buffers start free.
    pub fn set_buffers(&mut self, w: u32, h: u32, offsets: [u64; 3], serial: u32) {
        self.bufs = Some(Bufs {
            serial,
            w,
            h,
            pad: pad_for((w, h), self.align),
            offsets,
            held: [false; 3],
        });
    }

    /// The buffer to present, or `None` for a stale frame: other size than the current
    /// `Buffers`, other generation, unknown or still-held buffer. The buffer stays held until
    /// [`Window::release`].
    pub fn on_frame(
        &mut self,
        buf: u8,
        w: u32,
        h: u32,
        generation: u64,
        serial: u32,
    ) -> Option<usize> {
        let b = self.bufs.as_mut()?;
        let i = usize::from(buf);
        if generation != self.generation
            || serial != b.serial
            || (w, h) != (b.w, b.h)
            || i >= 3
            || b.offsets[i] == 0
            || b.held[i]
        {
            return None;
        }
        b.held[i] = true;
        Some(i)
    }

    /// Ignored (false) when `serial` belongs to an older buffer set.
    pub fn release(&mut self, buf: usize, serial: u32) -> bool {
        match self.bufs.as_mut().filter(|b| buf < 3 && b.serial == serial) {
            Some(b) => {
                b.held[buf] = false;
                true
            }
            None => false,
        }
    }
}

/// A buffer set the host stopped using; `held` marks buffers the compositor still has.
#[derive(Debug, PartialEq, Eq)]
pub struct Retired {
    pub hwnd: u64,
    pub serial: u32,
    pub held: [bool; 3],
}

/// A window's current buffer set, for the control socket.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BufInfo {
    pub serial: u32,
    pub w: u32,
    pub h: u32,
    pub pad: (u32, u32),
    /// Heap offsets; 0 = this slot does not exist (single-buffer fallback).
    pub offsets: [u64; 3],
}

/// Memory of a replaced buffer the compositor still reads; freed on its `wl_buffer.release`.
struct Zombie {
    hwnd: u64,
    serial: u32,
    buf: usize,
    offset: u64,
}

/// All windows of one agent connection plus the shared heap.
pub struct Sessions {
    heap: Heap,
    generation: u64,
    next_serial: u32,
    windows: HashMap<u64, Window>,
    zombies: Vec<Zombie>,
    retired: Vec<Retired>,
}

impl Sessions {
    pub fn new(heap_size: u64, generation: u64) -> Self {
        Self {
            heap: Heap::new(heap_size),
            generation,
            next_serial: 0,
            windows: HashMap::new(),
            zombies: vec![],
            retired: vec![],
        }
    }

    /// Buffer sets freed since the last call (the presenter destroys their `wl_buffer`s).
    pub fn take_retired(&mut self) -> Vec<Retired> {
        std::mem::take(&mut self.retired)
    }

    /// Serial of the window's current buffer set.
    pub fn serial_of(&self, hwnd: u64) -> Option<u32> {
        Some(self.windows.get(&hwnd)?.bufs.as_ref()?.serial)
    }

    /// The window's current buffer set: where its frames live in the shared heap (headless
    /// verification reads them there, `hyprctl` lists no popups).
    pub fn bufs(&self, hwnd: u64) -> Option<BufInfo> {
        let b = self.windows.get(&hwnd)?.bufs.as_ref()?;
        Some(BufInfo {
            serial: b.serial,
            w: b.w,
            h: b.h,
            pad: b.pad,
            offsets: b.offsets,
        })
    }

    /// New agent connection (new shm generation): every window is tracked again with fresh
    /// buffers. Buffers the compositor still shows stay allocated until released, so the
    /// last frame survives the reconnect.
    pub fn restart(&mut self, generation: u64) -> Vec<HostMsg> {
        self.generation = generation;
        self.windows
            .values_mut()
            .for_each(|w| w.generation = generation);
        // Visible windows first so that they win a nearly full heap.
        let mut order: Vec<(bool, u64)> =
            self.windows.iter().map(|(k, w)| (w.hidden, *k)).collect();
        order.sort_unstable();
        let mut msgs = vec![];
        for (_, hwnd) in order {
            // A new agent has nothing to detach.
            self.free_bufs(hwnd, false);
            msgs.push(HostMsg::Track { hwnd });
            msgs.extend(self.reallocate(hwnd, false));
        }
        msgs
    }

    /// Fresh buffers, or a detach for a hidden window (reallocated when shown).
    fn reallocate(&mut self, hwnd: u64, had: bool) -> Vec<HostMsg> {
        if self.windows[&hwnd].hidden {
            if had { vec![self.detach(hwnd)] } else { vec![] }
        } else {
            self.allocate(hwnd, had)
        }
    }

    #[cfg(test)]
    pub fn window(&self, hwnd: u64) -> Option<&Window> {
        self.windows.get(&hwnd)
    }

    /// Registers a window and allocates its buffers, padded to multiples of `align`. Returns the
    /// messages to send (`Track`, then `Buffers`, plus detaching `Buffers` for evicted windows).
    pub fn track(&mut self, hwnd: u64, w: u32, h: u32, hidden: bool, align: u32) -> Vec<HostMsg> {
        let had = self.free_bufs(hwnd, false);
        let mut win = Window::new(self.generation, (w, h), hidden);
        win.align = align;
        self.windows.insert(hwnd, win);
        let mut msgs = vec![HostMsg::Track { hwnd }];
        msgs.extend(self.allocate(hwnd, had));
        msgs
    }

    /// The window's scale changed: buffers padded for the new one.
    pub fn set_align(&mut self, hwnd: u64, align: u32) -> Vec<HostMsg> {
        let Some(win) = self.windows.get_mut(&hwnd).filter(|w| w.align != align) else {
            return vec![];
        };
        win.align = align;
        let had = self.free_bufs(hwnd, false);
        self.reallocate(hwnd, had)
    }

    /// The window's size changed: free and reallocate.
    pub fn resize(&mut self, hwnd: u64, w: u32, h: u32) -> Vec<HostMsg> {
        let Some(win) = self.windows.get_mut(&hwnd) else {
            return vec![];
        };
        if win.size == (w, h) {
            return vec![];
        }
        win.size = (w, h);
        let had = self.free_bufs(hwnd, false);
        self.reallocate(hwnd, had)
    }

    /// Hidden (minimized) windows are first in line for eviction; a window that was evicted
    /// and becomes visible gets its buffers back.
    pub fn set_hidden(&mut self, hwnd: u64, hidden: bool) -> Vec<HostMsg> {
        let Some(win) = self.windows.get_mut(&hwnd) else {
            return vec![];
        };
        win.hidden = hidden;
        if !hidden && win.bufs.is_none() {
            self.allocate(hwnd, false)
        } else {
            vec![]
        }
    }

    /// A window's hidden state and/or size changed.
    pub fn changed(&mut self, hwnd: u64, hidden: Option<bool>, rect: Option<Rect>) -> Vec<HostMsg> {
        let mut msgs = hidden.map_or_else(Vec::new, |h| self.set_hidden(hwnd, h));
        if let Some(r) = rect {
            msgs.extend(self.resize(hwnd, r.w, r.h));
        }
        msgs
    }

    pub fn gone(&mut self, hwnd: u64) {
        self.free_bufs(hwnd, true);
        // The surface goes away, so the compositor holds nothing of it any more.
        let heap = &mut self.heap;
        self.zombies.retain(|z| {
            let mine = z.hwnd == hwnd;
            if mine {
                heap.free(z.offset);
            }
            !mine
        });
        self.windows.remove(&hwnd);
    }

    pub fn on_frame(
        &mut self,
        hwnd: u64,
        buf: u8,
        w: u32,
        h: u32,
        generation: u64,
        serial: u32,
    ) -> Option<usize> {
        self.windows
            .get_mut(&hwnd)?
            .on_frame(buf, w, h, generation, serial)
    }

    /// `wl_buffer.release`: the buffer is free again, or (replaced set) its memory is.
    pub fn release(&mut self, hwnd: u64, buf: usize, serial: u32) {
        let current = self
            .windows
            .get_mut(&hwnd)
            .is_some_and(|w| w.release(buf, serial));
        if !current
            && let Some(i) = self
                .zombies
                .iter()
                .position(|z| (z.hwnd, z.serial, z.buf) == (hwnd, serial, buf))
        {
            let z = self.zombies.swap_remove(i);
            self.heap.free(z.offset);
        }
    }

    fn serial(&mut self) -> u32 {
        self.next_serial = self.next_serial.wrapping_add(1);
        self.next_serial
    }

    /// Message telling the agent to stop writing for `hwnd` (all-zero offsets).
    fn detach(&mut self, hwnd: u64) -> HostMsg {
        HostMsg::Buffers {
            hwnd,
            serial: self.serial(),
            w: 0,
            h: 0,
            stride: 0,
            offsets: [0; 3],
            pad: (0, 0),
        }
    }

    /// Frees the window's buffers; true when it had any. Buffers the compositor still holds
    /// stay allocated until released unless `force` (window gone, eviction).
    fn free_bufs(&mut self, hwnd: u64, force: bool) -> bool {
        let Some(b) = self.windows.get_mut(&hwnd).and_then(|w| w.bufs.take()) else {
            return false;
        };
        for (buf, &offset) in b.offsets.iter().enumerate().filter(|&(_, &o)| o != 0) {
            if b.held[buf] && !force {
                self.zombies.push(Zombie {
                    hwnd,
                    serial: b.serial,
                    buf,
                    offset,
                });
            } else {
                self.heap.free(offset);
            }
        }
        self.retired.push(Retired {
            hwnd,
            serial: b.serial,
            held: b.held,
        });
        true
    }

    fn alloc_n(&mut self, bytes: u64, n: usize) -> Option<[u64; 3]> {
        let mut offs = [0; 3];
        for i in 0..n {
            match self.heap.alloc(bytes) {
                Some(o) => offs[i] = o,
                None => {
                    offs[..i].iter().for_each(|&o| self.heap.free(o));
                    return None;
                }
            }
        }
        Some(offs)
    }

    /// Triple buffers for `hwnd` (whose old buffers are already freed). Heap full: evict the
    /// buffers of hidden windows one by one, then fall back to a single buffer.
    fn allocate(&mut self, hwnd: u64, had: bool) -> Vec<HostMsg> {
        let Some(win) = self.windows.get(&hwnd) else {
            return vec![];
        };
        let (w, h) = win.size;
        if w == 0 || h == 0 {
            return if had { vec![self.detach(hwnd)] } else { vec![] };
        }
        let pad = pad_for((w, h), win.align);
        let stride = (w + pad.0) * 4;
        let bytes = u64::from(stride) * u64::from(h + pad.1);
        let mut msgs = vec![];
        let offsets = loop {
            if let Some(o) = self.alloc_n(bytes, 3) {
                break Some(o);
            }
            let victim = self
                .windows
                .iter()
                .filter(|(k, v)| **k != hwnd && v.hidden && v.bufs.is_some())
                .map(|(k, _)| *k)
                .min();
            let Some(v) = victim else {
                let single = self.alloc_n(bytes, 1);
                let mode = if single.is_some() {
                    "single-buffer mode"
                } else {
                    "no buffers"
                };
                eprintln!("nap-vmd: heap full, window {hwnd:#x}: {mode}");
                break single;
            };
            // A held buffer of the victim stays reserved (zombie) until released.
            self.free_bufs(v, false);
            msgs.push(self.detach(v));
        };
        if offsets.is_none() && had {
            msgs.push(self.detach(hwnd));
        }
        if let Some(offsets) = offsets {
            let serial = self.serial();
            self.windows
                .get_mut(&hwnd)
                .unwrap()
                .set_buffers(w, h, offsets, serial);
            msgs.push(HostMsg::Buffers {
                hwnd,
                serial,
                w,
                h,
                stride,
                offsets,
                pad,
            });
        }
        msgs
    }
}

/// Writes the page-0 header with the next generation (previous + 1, or 1 for a fresh file) and
/// returns it. The agent checks magic, size and generation before writing pixels.
pub fn bump_generation(path: &std::path::Path) -> io::Result<u64> {
    let f = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(path)?;
    let mut page = [0u8; HEADER_LEN];
    f.read_exact_at(&mut page, 0)?;
    let generation = Header::read(&page).map_or(0, |h| h.generation) + 1;
    Header {
        size: SHM_SIZE,
        generation,
    }
    .write(&mut page);
    f.write_all_at(&page, 0)?;
    Ok(generation)
}

#[cfg(test)]
mod tests {
    use super::*;
    use nap_vm_proto::HEAP_OFFSET;

    fn window(gen_: u64) -> Window {
        let mut w = Window::new(gen_, (64, 32), false);
        w.set_buffers(64, 32, [4096, 8192, 12288], 1);
        w
    }

    #[test]
    fn frame_for_old_size_is_dropped() {
        let mut w = window(1);
        assert_eq!(w.on_frame(0, 32, 32, 1, 1), None);
        assert_eq!(w.on_frame(0, 64, 32, 1, 1), Some(0));
        w.set_buffers(32, 32, [4096, 8192, 12288], 1);
        assert_eq!(w.on_frame(1, 64, 32, 1, 1), None);
    }

    #[test]
    fn frame_after_reconnect_with_old_generation_is_dropped() {
        let mut w = window(2);
        assert_eq!(w.on_frame(0, 64, 32, 1, 1), None);
        assert_eq!(w.on_frame(0, 64, 32, 2, 1), Some(0));
    }

    #[test]
    fn release_makes_buffer_free_again() {
        let mut w = window(1);
        assert_eq!(w.on_frame(2, 64, 32, 1, 1), Some(2));
        assert_eq!(w.on_frame(2, 64, 32, 1, 1), None);
        w.release(2, 7); // older/other buffer set: ignored
        assert_eq!(w.on_frame(2, 64, 32, 1, 1), None);
        w.release(2, 1);
        assert_eq!(w.on_frame(2, 64, 32, 1, 1), Some(2));
        // Slot without a buffer, out-of-range slot.
        let mut single = Window::new(1, (64, 32), false);
        single.set_buffers(64, 32, [4096, 0, 0], 1);
        assert_eq!(single.on_frame(1, 64, 32, 1, 1), None);
        assert_eq!(single.on_frame(9, 64, 32, 1, 1), None);
    }

    #[test]
    fn frame_for_old_serial_is_dropped() {
        let mut w = window(1);
        w.set_buffers(64, 32, [4096, 8192, 12288], 2);
        assert_eq!(w.on_frame(0, 64, 32, 1, 1), None, "serial 1 is stale");
        assert_eq!(w.on_frame(0, 64, 32, 1, 2), Some(0));
    }

    #[test]
    fn serials_increase_per_buffer_set() {
        let mut s = Sessions::new(HEAP_OFFSET + 16 * 4096, 1);
        let serial_of = |m: &[HostMsg]| {
            m.iter().find_map(|m| match m {
                HostMsg::Buffers { serial, .. } => Some(*serial),
                _ => None,
            })
        };
        let a = serial_of(&s.track(1, 32, 32, false, 1)).unwrap();
        let b = serial_of(&s.resize(1, 32, 64)).unwrap();
        assert!(b != a);
        // A frame of the first set is stale now.
        assert_eq!(s.on_frame(1, 0, 32, 64, 1, a), None);
    }

    #[test]
    fn freeing_without_replacement_sends_detach() {
        let is_detach = |m: &HostMsg, h| matches!(m, HostMsg::Buffers { hwnd, offsets, .. } if *hwnd == h && *offsets == [0; 3]);
        // Hidden window resized: buffers freed, reallocated on show -> detach now.
        let mut s = Sessions::new(HEAP_OFFSET + 16 * 4096, 1);
        s.track(1, 32, 32, true, 1);
        let m = s.resize(1, 32, 64);
        assert!(m.iter().any(|x| is_detach(x, 1)), "{m:?}");
        // Resize that cannot be satisfied at all.
        let mut s = Sessions::new(HEAP_OFFSET + 3 * 4096, 1);
        s.track(2, 32, 32, false, 1);
        let m = s.resize(2, 64, 64);
        assert!(m.iter().any(|x| is_detach(x, 2)), "{m:?}");
        // Never had buffers: nothing to detach.
        let m = s.track(3, 64, 64, false, 1);
        assert_eq!(m, vec![HostMsg::Track { hwnd: 3 }]);
    }

    #[test]
    fn odd_sizes_get_buffers_padded_to_whole_logical_pixels() {
        assert_eq!(pad_for((439, 384), 2), (1, 0));
        assert_eq!(pad_for((290, 265), 2), (0, 1));
        assert_eq!(pad_for((439, 265), 3), (2, 2));
        assert_eq!(pad_for((439, 265), 1), (0, 0));
        let mut s = Sessions::new(HEAP_OFFSET + 1024 * 4096, 1);
        let m = s.track(1, 439, 265, false, 2);
        let Some(HostMsg::Buffers {
            w, h, stride, pad, ..
        }) = m.get(1)
        else {
            panic!("{m:?}")
        };
        assert_eq!((*w, *h, *stride, *pad), (439, 265, 440 * 4, (1, 1)));
        assert_eq!(s.bufs(1).unwrap().pad, (1, 1));
        // Frames keep the window's own size.
        assert_eq!(
            s.on_frame(1, 0, 439, 265, 1, s.serial_of(1).unwrap()),
            Some(0)
        );
        // Scale 1: unpadded buffers in a new set.
        let m = s.set_align(1, 1);
        assert!(
            matches!(
                m.as_slice(),
                [HostMsg::Buffers {
                    stride: 1756,
                    pad: (0, 0),
                    ..
                }]
            ),
            "{m:?}"
        );
        assert!(s.set_align(1, 1).is_empty());
    }

    /// A 32x32 window is exactly one page per buffer.
    fn bufs_of(msgs: &[HostMsg], hwnd: u64) -> Option<[u64; 3]> {
        msgs.iter().find_map(|m| match m {
            HostMsg::Buffers {
                hwnd: h, offsets, ..
            } if *h == hwnd => Some(*offsets),
            _ => None,
        })
    }

    #[test]
    fn heap_full_evicts_hidden_windows_first_then_single_buffers() {
        // Seven pages: two triple-buffered windows plus one spare page.
        let mut s = Sessions::new(HEAP_OFFSET + 7 * 4096, 1);
        let a = s.track(1, 32, 32, true, 1);
        assert!(bufs_of(&a, 1).unwrap().iter().all(|&o| o != 0));
        s.track(2, 32, 32, false, 1);
        // C needs three pages, only one is free: the hidden window A is evicted.
        let c = s.track(3, 32, 32, false, 1);
        assert_eq!(bufs_of(&c, 1), Some([0; 3]), "A detached");
        assert!(bufs_of(&c, 3).unwrap().iter().all(|&o| o != 0), "C triple");
        assert!(s.window(1).unwrap().bufs.is_none());
        // D: nothing hidden left, one page free: single-buffer mode.
        let d = s.track(4, 32, 32, false, 1);
        let o = bufs_of(&d, 4).unwrap();
        assert!(o[0] != 0 && o[1] == 0 && o[2] == 0);
        // E: heap completely full, no buffers at all.
        let e = s.track(5, 32, 32, false, 1);
        assert_eq!(bufs_of(&e, 5), None);
        assert_eq!(e, vec![HostMsg::Track { hwnd: 5 }]);
        // B was never touched.
        assert!(s.window(2).unwrap().bufs.is_some());
    }

    #[test]
    fn evicted_window_gets_buffers_back_when_shown() {
        let mut s = Sessions::new(HEAP_OFFSET + 5 * 4096, 1);
        s.track(1, 32, 32, true, 1);
        s.track(2, 32, 32, false, 1);
        assert!(s.window(1).unwrap().bufs.is_none());
        s.gone(2);
        let m = s.set_hidden(1, false);
        assert!(bufs_of(&m, 1).unwrap().iter().all(|&o| o != 0));
    }

    fn serial_of(m: &[HostMsg], hwnd: u64) -> u32 {
        m.iter()
            .find_map(|m| match m {
                HostMsg::Buffers {
                    hwnd: h, serial, ..
                } if *h == hwnd => Some(*serial),
                _ => None,
            })
            .unwrap()
    }

    #[test]
    fn reconnect_keeps_windows_and_sends_new_buffers() {
        let mut s = Sessions::new(HEAP_OFFSET + 64 * 4096, 1);
        let a = s.track(1, 32, 32, false, 1);
        s.track(2, 32, 32, true, 1);
        let old = serial_of(&a, 1);
        let m = s.restart(2);
        // Both windows are tracked again; only the visible one gets buffers.
        assert!(m.contains(&HostMsg::Track { hwnd: 1 }) && m.contains(&HostMsg::Track { hwnd: 2 }));
        assert!(serial_of(&m, 1) != old);
        assert_eq!(bufs_of(&m, 2), None);
        // Frames of the old generation are dropped, the new generation is accepted.
        assert_eq!(s.on_frame(1, 0, 32, 32, 1, serial_of(&m, 1)), None);
        assert_eq!(s.on_frame(1, 0, 32, 32, 2, serial_of(&m, 1)), Some(0));
        // Hidden window gets its buffers when shown.
        assert!(bufs_of(&s.set_hidden(2, false), 2).is_some());
    }

    #[test]
    fn held_buffer_memory_is_freed_only_after_release() {
        // Three pages: one triple-buffered window fills the heap.
        let mut s = Sessions::new(HEAP_OFFSET + 3 * 4096, 1);
        let a = s.track(1, 32, 32, false, 1);
        let serial = serial_of(&a, 1);
        assert_eq!(s.on_frame(1, 0, 32, 32, 1, serial), Some(0));
        // Reallocation while buffer 0 is on screen: its page stays reserved, the new set is a
        // single buffer in the remaining space.
        let m = s.restart(2);
        let o = bufs_of(&m, 1).unwrap();
        assert!(o[0] != 0 && o[1] == 0 && o[2] == 0, "{m:?}");
        assert_eq!(
            s.take_retired(),
            vec![Retired {
                hwnd: 1,
                serial,
                held: [true, false, false]
            }]
        );
        assert!(s.heap.alloc(4096).is_some(), "one page left");
        assert!(s.heap.alloc(4096).is_none(), "zombie page still reserved");
        // Releasing the old set frees its page; releasing an unknown buffer does nothing.
        s.release(1, 1, serial);
        assert!(s.heap.alloc(4096).is_none());
        s.release(1, 0, serial);
        assert!(s.heap.alloc(4096).is_some());
    }

    #[test]
    fn gone_frees_zombie_pages() {
        let mut s = Sessions::new(HEAP_OFFSET + 3 * 4096, 1);
        let a = s.track(1, 32, 32, false, 1);
        assert_eq!(s.on_frame(1, 0, 32, 32, 1, serial_of(&a, 1)), Some(0));
        s.restart(2); // buffer 0 stays reserved as zombie
        s.gone(1);
        assert!(s.heap.alloc(3 * 4096).is_some(), "all pages free again");
    }

    #[test]
    fn eviction_keeps_held_buffer_as_zombie() {
        // Window A (hidden, one buffer on screen) fills the heap; B needs it.
        let mut s = Sessions::new(HEAP_OFFSET + 3 * 4096, 1);
        let a = s.track(1, 32, 32, true, 1);
        let sa = serial_of(&a, 1);
        assert_eq!(s.on_frame(1, 0, 32, 32, 1, sa), Some(0));
        let b = s.track(2, 32, 32, false, 1);
        // A was evicted, but its shown page is not given away: B falls back to one buffer.
        assert_eq!(bufs_of(&b, 1), Some([0; 3]));
        let o = bufs_of(&b, 2).unwrap();
        assert!(o[0] != 0 && o[1] == 0 && o[2] == 0, "{o:?}");
        assert!(!o.contains(&HEAP_OFFSET), "page of the held buffer reused");
        s.release(1, 0, sa);
        assert!(s.heap.alloc(4096).is_some(), "freed on release");
    }

    #[test]
    fn bump_generation_increments_per_call() {
        let p = std::env::temp_dir().join(format!("nap-vm-shm-test-{}", std::process::id()));
        std::fs::write(&p, vec![0u8; 8192]).unwrap();
        assert_eq!(bump_generation(&p).unwrap(), 1);
        assert_eq!(bump_generation(&p).unwrap(), 2);
        let page = std::fs::read(&p).unwrap();
        let h = Header::read(&page).unwrap();
        assert_eq!((h.generation, h.size), (2, SHM_SIZE));
        std::fs::remove_file(&p).ok();
    }
}
