//! Recovers a straight-alpha BGRA cursor image from two renders of it, one against black and
//! one against white (ported from `CaptureCursor` in agent.ps1). This handles colour cursors
//! with alpha and classic AND/XOR monochrome cursors alike.
//!
//! XOR ("invert") pixels, such as the text I-beam, are drawn as a near-black core with a light
//! halo; pure-bright cursors get a dark rim, so both read on light and dark backgrounds.

fn sum(px: &[u8]) -> i32 {
    i32::from(px[0]) + i32::from(px[1]) + i32::from(px[2])
}

/// True when any pixel of the 3x3 neighbourhood of `(x, y)` satisfies `mask`.
fn near(mask: &[bool], w: usize, h: usize, x: usize, y: usize) -> bool {
    (y.saturating_sub(1)..=(y + 1).min(h - 1))
        .any(|ny| (x.saturating_sub(1)..=(x + 1).min(w - 1)).any(|nx| mask[ny * w + nx]))
}

/// `black` and `white` are `w*h` BGRA pixels (alpha ignored). Returns straight-alpha BGRA.
pub fn compose(black: &[u8], white: &[u8], w: usize, h: usize) -> Vec<u8> {
    assert!(black.len() == w * h * 4 && white.len() == black.len());
    // A pixel clearly brighter on black than on white can only be XOR content: plain alpha
    // compositing makes the white render at least as bright as the black one.
    let invert: Vec<bool> = (0..w * h)
        .map(|i| sum(&black[i * 4..]) > sum(&white[i * 4..]) + 75)
        .collect();
    let mut out = vec![0u8; w * h * 4];
    for y in 0..h {
        for x in 0..w {
            let i = y * w + x;
            let (b, wh) = (&black[i * 4..i * 4 + 3], &white[i * 4..i * 4 + 3]);
            let o = &mut out[i * 4..i * 4 + 4];
            if invert[i] {
                o.copy_from_slice(&[15, 15, 15, 255]);
                continue;
            }
            let background = (sum(wh) - sum(b)) / 3;
            let alpha = (255 - background).clamp(0, 255);
            if alpha < 4 {
                if near(&invert, w, h, x, y) {
                    o.copy_from_slice(&[250, 250, 250, 230]);
                }
                continue;
            }
            for c in 0..3 {
                o[c] = (i32::from(b[c]) * 255 / alpha).clamp(0, 255) as u8;
            }
            o[3] = alpha as u8;
        }
    }
    // Pure-bright cursors (the Windows 11 text beam) vanish on light backgrounds: rim them.
    let (mut dark, mut bright) = (0, 0);
    let is_bright: Vec<bool> = out
        .as_chunks::<4>()
        .0
        .iter()
        .map(|p| {
            if p[3] < 150 {
                return false;
            }
            let lum = sum(&p[..]);
            dark += i32::from(lum < 300);
            bright += i32::from(lum > 540);
            lum > 540
        })
        .collect();
    if dark == 0 && bright > 0 {
        for y in 0..h {
            for x in 0..w {
                let o = (y * w + x) * 4;
                if out[o + 3] < 40 && near(&is_bright, w, h, x, y) {
                    out[o..o + 4].copy_from_slice(&[25, 25, 25, 215]);
                }
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    /// One pixel row: [transparent, opaque red, half-transparent white, invert].
    fn probes() -> (Vec<u8>, Vec<u8>) {
        let black = [
            0, 0, 0, 0, // transparent
            0, 0, 255, 0, // opaque red (BGR)
            128, 128, 128, 0, // 50% white over black
            255, 255, 255, 0, // XOR over black
        ];
        let white = [
            255, 255, 255, 0, //
            0, 0, 255, 0, //
            255, 255, 255, 0, // 50% white over white is white
            0, 0, 0, 0, // XOR over white
        ];
        (black.to_vec(), white.to_vec())
    }

    #[test]
    fn alpha_and_colour_are_recovered() {
        let (b, w) = probes();
        let out = compose(&b, &w, 4, 1);
        // The transparent pixel sits next to the red one, not the invert one: stays clear.
        assert_eq!(&out[0..4], &[0, 0, 0, 0]);
        assert_eq!(&out[4..8], &[0, 0, 255, 255]);
        // Half-transparent white: alpha 128, colour restored to white.
        assert_eq!(out[8 + 3], 128);
        assert_eq!(&out[8..11], &[255, 255, 255]);
    }

    #[test]
    fn invert_pixels_get_a_dark_core_and_a_light_halo() {
        // [transparent, invert]
        let black = [0, 0, 0, 0, 255, 255, 255, 0];
        let white = [255, 255, 255, 0, 0, 0, 0, 0];
        let out = compose(&black, &white, 2, 1);
        assert_eq!(&out[0..4], &[250, 250, 250, 230]);
        assert_eq!(&out[4..8], &[15, 15, 15, 255]);
    }

    #[test]
    fn bright_only_cursor_gets_a_dark_rim() {
        // [transparent, opaque white]
        let black = [0, 0, 0, 0, 255, 255, 255, 0];
        let white = [255, 255, 255, 0, 255, 255, 255, 0];
        let out = compose(&black, &white, 2, 1);
        assert_eq!(&out[0..4], &[25, 25, 25, 215]);
        assert_eq!(&out[4..8], &[255, 255, 255, 255]);
    }
}
