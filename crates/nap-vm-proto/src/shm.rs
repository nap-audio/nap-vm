//! Page-0 header of the ivshmem file. Layout (little endian): magic[8] | size u64 |
//! generation u64. Protocol compatibility is negotiated in `Hello`/`Welcome`, not here.
pub const MAGIC: [u8; 8] = *b"NAPVMSH\0";
pub const HEADER_LEN: usize = 24;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Header {
    pub size: u64,
    pub generation: u64,
}

impl Header {
    /// `None` if `buf` is too short or the magic is wrong.
    pub fn read(buf: &[u8]) -> Option<Header> {
        if buf.len() < HEADER_LEN || buf[0..8] != MAGIC {
            return None;
        }
        Some(Header {
            size: u64::from_le_bytes(buf[8..16].try_into().unwrap()),
            generation: u64::from_le_bytes(buf[16..24].try_into().unwrap()),
        })
    }

    /// Panics if `buf` is shorter than [`HEADER_LEN`].
    pub fn write(&self, buf: &mut [u8]) {
        buf[0..8].copy_from_slice(&MAGIC);
        buf[8..16].copy_from_slice(&self.size.to_le_bytes());
        buf[16..24].copy_from_slice(&self.generation.to_le_bytes());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn header_rejects_wrong_magic() {
        assert_eq!(Header::read(&[0u8; 4096]), None);
        assert_eq!(Header::read(&[0u8; 3]), None);
    }

    #[test]
    fn header_roundtrip() {
        let h = Header {
            size: 512 << 20,
            generation: 7,
        };
        let mut page = [0u8; 4096];
        h.write(&mut page);
        assert_eq!(Header::read(&page), Some(h));
    }
}
