use serde::{Serialize, de::DeserializeOwned};
use std::io::{self, Read, Write};

const MAX_LEN: u32 = 64 * 1024 * 1024;

fn invalid(e: impl std::fmt::Display) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, e.to_string())
}

/// Writes one message: u32 LE length prefix, then the postcard body, in a single write.
pub fn write_msg<W: Write, M: Serialize>(w: &mut W, m: &M) -> io::Result<()> {
    let mut buf = postcard::to_extend(m, vec![0u8; 4]).map_err(invalid)?;
    let len = u32::try_from(buf.len() - 4)
        .ok()
        .filter(|l| *l <= MAX_LEN)
        .ok_or_else(|| invalid("message too large"))?;
    buf[..4].copy_from_slice(&len.to_le_bytes());
    w.write_all(&buf)
}

/// Reads one message written by [`write_msg`].
pub fn read_msg<R: Read, M: DeserializeOwned>(r: &mut R) -> io::Result<M> {
    read_msg_max(r, MAX_LEN)
}

/// [`read_msg`] with a smaller length limit, for peers that are not authenticated yet.
pub fn read_msg_max<R: Read, M: DeserializeOwned>(r: &mut R, max: u32) -> io::Result<M> {
    let mut len = [0u8; 4];
    r.read_exact(&mut len)?;
    let len = u32::from_le_bytes(len);
    if len > max.min(MAX_LEN) {
        return Err(invalid("message too large"));
    }
    let mut body = vec![0u8; len as usize];
    r.read_exact(&mut body)?;
    postcard::from_bytes(&body).map_err(invalid)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn write_msg_is_one_write() {
        struct Counter(usize);
        impl Write for Counter {
            fn write(&mut self, b: &[u8]) -> io::Result<usize> {
                self.0 += 1;
                Ok(b.len())
            }
            fn flush(&mut self) -> io::Result<()> {
                Ok(())
            }
        }
        let mut c = Counter(0);
        write_msg(&mut c, &"hello".to_string()).unwrap();
        assert_eq!(c.0, 1);
    }

    #[test]
    fn pre_auth_limit_rejects_before_allocating() {
        let mut buf = Vec::new();
        write_msg(&mut buf, &vec![0u8; 5000]).unwrap();
        let e = read_msg_max::<_, Vec<u8>>(&mut buf.as_slice(), 4096).unwrap_err();
        assert_eq!(e.kind(), io::ErrorKind::InvalidData);
        assert!(read_msg::<_, Vec<u8>>(&mut buf.as_slice()).is_ok());
    }
}
