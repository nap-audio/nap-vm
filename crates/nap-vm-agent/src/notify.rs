//! `FILE_NOTIFY_INFORMATION` records as `ReadDirectoryChangesW` fills its buffer: next-entry
//! offset, action and name length in bytes (u32 LE each), then the UTF-16LE name; offset 0 ends.

/// Whether any record in `buf` names a `.lnk` file, whatever happened to it.
pub fn names_shortcut(buf: &[u8]) -> bool {
    let u32_at = |i: usize| {
        buf.get(i..i + 4)
            .map(|b| u32::from_le_bytes([b[0], b[1], b[2], b[3]]))
    };
    let mut off = 0;
    while let (Some(next), Some(len)) = (u32_at(off), u32_at(off + 8)) {
        if buf
            .get(off + 12..off + 12 + len as usize)
            .is_some_and(is_lnk)
        {
            return true;
        }
        if next == 0 {
            break;
        }
        off += next as usize;
    }
    false
}

fn is_lnk(name: &[u8]) -> bool {
    name.len() >= 8
        && name[name.len() - 8..]
            .as_chunks::<2>()
            .0
            .iter()
            .zip(*b".lnk")
            .all(|(&[lo, hi], want)| hi == 0 && lo.to_ascii_lowercase() == want)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn record(name: &str, last: bool) -> Vec<u8> {
        let name: Vec<u8> = name.encode_utf16().flat_map(u16::to_le_bytes).collect();
        let size = (12 + name.len()).next_multiple_of(4);
        let mut r = Vec::new();
        r.extend((if last { 0 } else { size as u32 }).to_le_bytes());
        r.extend(1u32.to_le_bytes());
        r.extend((name.len() as u32).to_le_bytes());
        r.extend(name);
        r.resize(size, 0);
        r
    }

    #[test]
    fn finds_a_shortcut_in_any_record() {
        let mut buf = record(r"Foo\readme.txt", false);
        buf.extend(record(r"Foo\Foo App.LNK", true));
        assert!(names_shortcut(&buf));
        assert!(!names_shortcut(&record(r"Foo\readme.txt", true)));
        assert!(!names_shortcut(&record(r"Foo\lnk", true)));
        // Truncated or empty input is no shortcut, and no panic.
        assert!(!names_shortcut(&buf[..20]));
        assert!(!names_shortcut(&[]));
    }
}
