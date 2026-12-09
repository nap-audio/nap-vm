//! Keys and mouse buttons the host holds down in the guest, so a dropped connection can release
//! them (otherwise a key stays stuck until the user presses it again).
use std::collections::BTreeSet;

#[derive(Default)]
pub struct Held {
    keys: BTreeSet<(u16, bool)>,
    buttons: BTreeSet<u8>,
}

impl Held {
    pub fn key(&mut self, scancode: u16, extended: bool, down: bool) {
        if down {
            self.keys.insert((scancode, extended));
        } else {
            self.keys.remove(&(scancode, extended));
        }
    }

    pub fn button(&mut self, button: u8, down: bool) {
        if down {
            self.buttons.insert(button);
        } else {
            self.buttons.remove(&button);
        }
    }

    /// Everything still down (keys `(scancode, extended)`, buttons); forgets it.
    pub fn drain(&mut self) -> (Vec<(u16, bool)>, Vec<u8>) {
        (
            std::mem::take(&mut self.keys).into_iter().collect(),
            std::mem::take(&mut self.buttons).into_iter().collect(),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_unreleased_input_is_drained() {
        let mut h = Held::default();
        h.key(0x1d, false, true);
        h.key(0x1d, true, true);
        h.key(0x1d, false, false);
        h.button(1, true);
        h.button(2, true);
        h.button(2, false);
        assert_eq!(h.drain(), (vec![(0x1d, true)], vec![1]));
        assert_eq!(h.drain(), (vec![], vec![]));
    }
}
