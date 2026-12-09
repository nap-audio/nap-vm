//! First-fit page allocator over the IVSHMEM heap region `[HEAP_OFFSET, size)`.

use nap_vm_proto::HEAP_OFFSET;
use std::collections::HashMap;

const PAGE: u64 = 4096;

pub struct Heap {
    /// Free extents `(offset, len)`, sorted by offset, never adjacent.
    free: Vec<(u64, u64)>,
    /// Live allocations: offset -> rounded length.
    used: HashMap<u64, u64>,
}

impl Heap {
    pub fn new(size: u64) -> Heap {
        let free = if size > HEAP_OFFSET {
            vec![(HEAP_OFFSET, size - HEAP_OFFSET)]
        } else {
            vec![]
        };
        Heap {
            free,
            used: HashMap::new(),
        }
    }

    pub fn alloc(&mut self, bytes: u64) -> Option<u64> {
        let len = bytes.max(1).checked_next_multiple_of(PAGE)?;
        let i = self.free.iter().position(|&(_, l)| l >= len)?;
        let (off, l) = self.free[i];
        if l == len {
            self.free.remove(i);
        } else {
            self.free[i] = (off + len, l - len);
        }
        self.used.insert(off, len);
        Some(off)
    }

    pub fn free(&mut self, offset: u64) {
        let Some(len) = self.used.remove(&offset) else {
            debug_assert!(false, "free of unknown offset {offset:#x}");
            return;
        };
        let i = self.free.partition_point(|&(o, _)| o < offset);
        self.free.insert(i, (offset, len));
        // merge with next, then previous
        if i + 1 < self.free.len() && offset + len == self.free[i + 1].0 {
            self.free[i].1 += self.free[i + 1].1;
            self.free.remove(i + 1);
        }
        if i > 0 && self.free[i - 1].0 + self.free[i - 1].1 == offset {
            self.free[i - 1].1 += self.free[i].1;
            self.free.remove(i);
        }
    }

    #[cfg(test)]
    pub fn free_bytes(&self) -> u64 {
        self.free.iter().map(|&(_, l)| l).sum()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const HEAP: u64 = 512 << 20;

    #[test]
    fn alloc_is_page_aligned() {
        let mut h = Heap::new(HEAP);
        let a = h.alloc(1).unwrap();
        let b = h.alloc(5000).unwrap();
        assert_eq!(a, HEAP_OFFSET);
        assert_eq!(b, HEAP_OFFSET + PAGE);
        assert_eq!(b % PAGE, 0);
        assert_eq!(h.free_bytes(), HEAP - HEAP_OFFSET - 3 * PAGE);
    }

    #[test]
    fn free_coalesces_neighbours() {
        let mut h = Heap::new(HEAP);
        let a = h.alloc(PAGE).unwrap();
        let b = h.alloc(PAGE).unwrap();
        let c = h.alloc(PAGE).unwrap();
        h.free(a);
        h.free(c);
        h.free(b);
        assert_eq!(h.free, vec![(HEAP_OFFSET, HEAP - HEAP_OFFSET)]);
        assert_eq!(h.alloc(HEAP - HEAP_OFFSET), Some(HEAP_OFFSET));
    }

    #[test]
    fn exhaustion_returns_none() {
        let mut h = Heap::new(HEAP_OFFSET + 2 * PAGE);
        assert!(h.alloc(2 * PAGE).is_some());
        assert_eq!(h.alloc(1), None);
    }

    #[test]
    fn eight_3200x2000_windows_triple_buffered_do_not_fit_but_five_do() {
        let buf = 3200 * 2000 * 4;
        let try_windows = |n: usize| {
            let mut h = Heap::new(HEAP);
            (0..n * 3).all(|_| h.alloc(buf).is_some())
        };
        assert!(try_windows(5));
        assert!(!try_windows(8));
    }
}
