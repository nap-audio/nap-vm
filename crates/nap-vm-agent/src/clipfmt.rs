//! Clipboard formats as bytes: CF_DIB <-> PNG and CF_HDROP <-> paths (one per line). Pure Rust;
//! `clipboard` only moves the bytes in and out of the Windows clipboard.

const BI_RGB: u32 = 0;
const BI_BITFIELDS: u32 = 3;
/// `DROPFILES`: pFiles, pt, fNC, fWide.
const DROPFILES_LEN: usize = 20;

fn u32_at(b: &[u8], o: usize) -> Option<u32> {
    Some(u32::from_le_bytes(b.get(o..o + 4)?.try_into().ok()?))
}

/// Links the guest hands to the host: http(s) and mailto, scheme case-insensitive.
pub fn is_web_url(url: &str) -> bool {
    ["http://", "https://", "mailto:"].iter().any(|p| {
        url.get(..p.len())
            .is_some_and(|s| s.eq_ignore_ascii_case(p))
    })
}

/// Little-endian UTF-16 bytes as code units (an odd last byte is dropped).
pub fn utf16(bytes: &[u8]) -> Vec<u16> {
    bytes
        .as_chunks::<2>()
        .0
        .iter()
        .map(|&c| u16::from_le_bytes(c))
        .collect()
}

/// A packed DIB (24/32 bpp, BI_RGB or BI_BITFIELDS, any header version) as RGBA PNG.
pub fn dib_to_png(dib: &[u8]) -> Option<Vec<u8>> {
    let hdr = u32_at(dib, 0)? as usize;
    let w = u32_at(dib, 4)? as i32;
    let h = u32_at(dib, 8)? as i32;
    let bpp = u16::from_le_bytes(dib.get(14..16)?.try_into().ok()?);
    let comp = u32_at(dib, 16)?;
    let colors = u32_at(dib, 32)? as usize;
    if hdr < 40 || w <= 0 || h == 0 {
        return None;
    }
    // Channel masks: BITFIELDS has them at offset 40 (after a BITMAPINFOHEADER or inside a
    // V4/V5 header, which also carries alpha); BI_RGB is BGRA with a usually unused alpha byte.
    let (masks, extra) = match (bpp, comp) {
        (24, BI_RGB) => ([0xFF_0000, 0xFF00, 0xFF, 0], 0),
        (32, BI_RGB) => ([0xFF_0000, 0xFF00, 0xFF, 0xFF00_0000], 0),
        (32, BI_BITFIELDS) => {
            let alpha = if hdr >= 56 { u32_at(dib, 52)? } else { 0 };
            let m = [u32_at(dib, 40)?, u32_at(dib, 44)?, u32_at(dib, 48)?, alpha];
            (m, if hdr == 40 { 12 } else { 0 })
        }
        _ => return None,
    };
    let (w, rows) = (w as usize, h.unsigned_abs() as usize);
    let px = usize::from(bpp / 8);
    let stride = (w * px + 3) & !3;
    let start = hdr + extra + colors * 4;
    let pixels = dib.get(start..start.checked_add(stride.checked_mul(rows)?)?)?;
    let mut rgba = Vec::with_capacity(w * rows * 4);
    for y in 0..rows {
        let row = if h > 0 { rows - 1 - y } else { y };
        for p in pixels[row * stride..][..w * px].chunks_exact(px) {
            let v = p.iter().rev().fold(0u32, |v, &b| v << 8 | u32::from(b));
            rgba.extend(masks.map(|m| ((v & m) >> m.trailing_zeros().min(31)) as u8));
        }
    }
    // An all-zero alpha channel is an unused one.
    if rgba.as_chunks::<4>().0.iter().all(|p| p[3] == 0) {
        rgba.as_chunks_mut::<4>()
            .0
            .iter_mut()
            .for_each(|p| p[3] = 255);
    }
    let mut out = Vec::new();
    let mut enc = png::Encoder::new(&mut out, w as u32, rows as u32);
    enc.set_color(png::ColorType::Rgba);
    enc.set_depth(png::BitDepth::Eight);
    enc.set_compression(png::Compression::Fast);
    let mut writer = enc.write_header().ok()?;
    writer.write_image_data(&rgba).ok()?;
    writer.finish().ok()?;
    Some(out)
}

/// A PNG as a bottom-up 32 bpp BI_RGB packed DIB (BGRA, straight alpha).
// ponytail: the decoder's default 64 MiB limit refuses images above ~16 Mpx; raise it if needed.
pub fn png_to_dib(data: &[u8]) -> Option<Vec<u8>> {
    let mut dec = png::Decoder::new(std::io::Cursor::new(data));
    dec.set_transformations(png::Transformations::normalize_to_color8());
    let mut reader = dec.read_info().ok()?;
    let mut buf = vec![0; reader.output_buffer_size()?];
    let info = reader.next_frame(&mut buf).ok()?;
    let (w, h) = (info.width as usize, info.height as usize);
    let ch = info.color_type.samples();
    let mut dib = Vec::with_capacity(40 + w * h * 4);
    for v in [40, info.width, info.height] {
        dib.extend(v.to_le_bytes());
    }
    dib.extend(1u16.to_le_bytes()); // planes
    dib.extend(32u16.to_le_bytes());
    for v in [BI_RGB, (w * h * 4) as u32, 0, 0, 0, 0] {
        dib.extend(v.to_le_bytes());
    }
    for row in buf[..h * info.line_size].chunks(info.line_size).rev() {
        for p in row[..w * ch].chunks_exact(ch) {
            let (r, g, b, a) = match ch {
                1 => (p[0], p[0], p[0], 255),
                2 => (p[0], p[0], p[0], p[1]),
                3 => (p[0], p[1], p[2], 255),
                _ => (p[0], p[1], p[2], p[3]),
            };
            dib.extend([b, g, r, a]);
        }
    }
    Some(dib)
}

/// CF_HDROP (`DROPFILES` + NUL-separated list) -> paths, one per line.
pub fn hdrop_to_paths(data: &[u8]) -> Option<String> {
    let list = data.get(u32_at(data, 0)? as usize..)?;
    let wide = u32_at(data, 16)? != 0;
    let names: Vec<String> = if wide {
        utf16(list)
            .split(|&c| c == 0)
            .take_while(|s| !s.is_empty())
            .map(String::from_utf16_lossy)
            .collect()
    } else {
        list.split(|&c| c == 0)
            .take_while(|s| !s.is_empty())
            .map(|s| String::from_utf8_lossy(s).into_owned())
            .collect()
    };
    (!names.is_empty()).then(|| names.join("\n"))
}

/// Paths, one per line -> CF_HDROP (wide).
pub fn paths_to_hdrop(paths: &str) -> Vec<u8> {
    let mut out = Vec::with_capacity(DROPFILES_LEN + paths.len() * 2 + 4);
    for v in [DROPFILES_LEN as u32, 0, 0, 0, 1] {
        out.extend(v.to_le_bytes());
    }
    for p in paths.lines().map(str::trim).filter(|p| !p.is_empty()) {
        out.extend(p.encode_utf16().chain([0]).flat_map(u16::to_le_bytes));
    }
    out.extend([0, 0]);
    out
}

#[cfg(test)]
mod tests {
    #[test]
    fn only_web_links_count() {
        use super::is_web_url;
        assert!(is_web_url("HTTPS://a.b") && is_web_url("mailto:x@y"));
        assert!(!is_web_url("file:///c:/x") && !is_web_url("ht") && !is_web_url("é://"));
    }

    use super::*;

    /// 2x2 32 bpp bottom-up DIB: top row red (opaque), green (half); bottom row blue, clear.
    fn dib32() -> Vec<u8> {
        let mut d = Vec::new();
        for v in [40u32, 2, 2] {
            d.extend(v.to_le_bytes());
        }
        d.extend([1, 0, 32, 0]);
        d.extend([0u8; 24]);
        d.extend([255, 0, 0, 255, 0, 0, 0, 0]); // bottom row: blue, transparent
        d.extend([0, 0, 255, 255, 0, 255, 0, 128]); // top row: red, green
        d
    }

    fn decode(png: &[u8]) -> (u32, u32, Vec<u8>) {
        let mut r = png::Decoder::new(std::io::Cursor::new(png))
            .read_info()
            .unwrap();
        let mut buf = vec![0; r.output_buffer_size().unwrap()];
        let i = r.next_frame(&mut buf).unwrap();
        assert_eq!(i.color_type, png::ColorType::Rgba);
        (i.width, i.height, buf)
    }

    #[test]
    fn dib_png_roundtrip() {
        let png = dib_to_png(&dib32()).unwrap();
        let (w, h, rgba) = decode(&png);
        assert_eq!((w, h), (2, 2));
        assert_eq!(
            rgba,
            [255, 0, 0, 255, 0, 255, 0, 128, 0, 0, 255, 255, 0, 0, 0, 0]
        );
        // Back to a bottom-up DIB: the same pixels.
        let dib = png_to_dib(&png).unwrap();
        assert_eq!(dib.len(), 40 + 16);
        assert_eq!(&dib[40..], &dib32()[40..]);
        assert_eq!(dib_to_png(&dib).unwrap(), png);
    }

    #[test]
    fn dib24_padding_top_down_and_unused_alpha() {
        // 1x2 top-down 24 bpp: rows padded to 4 bytes.
        let mut d = Vec::new();
        for v in [40u32, 1, (-2i32) as u32] {
            d.extend(v.to_le_bytes());
        }
        d.extend([1, 0, 24, 0]);
        d.extend([0u8; 24]);
        d.extend([1, 2, 3, 0, 4, 5, 6, 0]);
        let (_, _, rgba) = decode(&dib_to_png(&d).unwrap());
        assert_eq!(rgba, [3, 2, 1, 255, 6, 5, 4, 255]);
        // 32 bpp BI_RGB with an all-zero alpha byte is opaque.
        let mut d = dib32();
        d[40..].iter_mut().skip(3).step_by(4).for_each(|a| *a = 0);
        let (_, _, rgba) = decode(&dib_to_png(&d).unwrap());
        assert!(rgba.chunks(4).all(|p| p[3] == 255));
        // Truncated or unsupported input is refused.
        assert_eq!(dib_to_png(&dib32()[..50]), None);
        let mut d = dib32();
        d[14] = 8;
        assert_eq!(dib_to_png(&d), None);
    }

    #[test]
    fn dib_bitfields_v5() {
        // BITMAPV5HEADER (124 bytes) with RGBA-ordered masks.
        let mut d = Vec::new();
        for v in [124u32, 1, 1] {
            d.extend(v.to_le_bytes());
        }
        d.extend([1, 0, 32, 0]);
        d.extend(BI_BITFIELDS.to_le_bytes());
        d.extend([0u8; 20]);
        for m in [0xFFu32, 0xFF00, 0xFF_0000, 0xFF00_0000] {
            d.extend(m.to_le_bytes());
        }
        d.resize(124, 0);
        d.extend([10, 20, 30, 40]);
        let (_, _, rgba) = decode(&dib_to_png(&d).unwrap());
        assert_eq!(rgba, [10, 20, 30, 40]);
    }

    #[test]
    fn hdrop_roundtrip() {
        let paths = "N:\\a b\\ü.txt\nM:\\Samples";
        let h = paths_to_hdrop(paths);
        assert_eq!(hdrop_to_paths(&h).as_deref(), Some(paths));
        assert_eq!(hdrop_to_paths(&paths_to_hdrop("")), None);
        // Narrow (ANSI) lists still parse.
        let mut a = Vec::new();
        for v in [20u32, 0, 0, 0, 0] {
            a.extend(v.to_le_bytes());
        }
        a.extend(b"C:\\x\0D:\\y\0\0");
        assert_eq!(hdrop_to_paths(&a).as_deref(), Some("C:\\x\nD:\\y"));
    }
}
