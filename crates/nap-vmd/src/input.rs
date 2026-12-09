//! Pointer and keyboard: Wayland events to guest input messages.
use std::collections::BTreeMap;

use nap_vm_proto::HostMsg;
use smithay_client_toolkit::reexports::client::protocol::{
    wl_keyboard::{self, KeyState, WlKeyboard},
    wl_pointer::WlPointer,
};
use smithay_client_toolkit::reexports::client::{Connection, Dispatch, QueueHandle, WEnum};
use smithay_client_toolkit::seat::pointer::{PointerEvent, PointerEventKind, PointerHandler};

use crate::wayland::App;

/// evdev `BTN_*` to the protocol's button numbers (1 left, 2 right, 3 middle, 4 x1, 5 x2).
pub fn button(evdev: u32) -> Option<u8> {
    match evdev {
        0x110 => Some(1),
        0x111 => Some(2),
        0x112 => Some(3),
        0x113 => Some(4),
        0x114 => Some(5),
        _ => None,
    }
}

/// Wayland scroll to WHEEL_DELTA units (positive = down for Wayland; Windows wants the
/// opposite). Mice report notches (`discrete`), touchpads pixels (about 10 per notch).
pub fn wheel(discrete: i32, absolute: f64) -> i32 {
    if discrete != 0 {
        discrete * 120
    } else {
        (absolute * 12.0).round() as i32
    }
}

/// Physical modifier keys implied by a `wl_keyboard` modifier mask, with the Set-1 scancode to
/// send: Shift, Control, Mod1 (Alt), all left-hand. Mod4 (Super) is absent on purpose: it is
/// the compositor's key and never reaches the guest. The xkb mask bits are the standard ones;
/// the protocol does not name them, the keymap does.
const MOD_KEYS: [(u32, u32, (u16, bool)); 3] = [
    (0x01, 42, (0x2A, false)), // Shift
    (0x04, 29, (0x1D, false)), // Control
    (0x08, 56, (0x38, false)), // Mod1 / Alt
];

/// xkb locked bit of Caps Lock and of Num Lock (Mod2).
pub const LOCK_CAPS: u32 = 0x02;
pub const LOCK_NUM: u32 = 0x10;

/// The press/release actions that bring the held keys (`held`) to what `mask` asks for:
/// `(evdev, scancode, down)`. A synthetic modifier the guest must see is pressed with the same
/// scancode a physical one would send, so a physical press is never duplicated.
pub fn mod_delta(mask: u32, held: &BTreeMap<u32, (u16, bool)>) -> Vec<(u32, (u16, bool), bool)> {
    let mut out = vec![];
    for (bit, evdev, sc) in MOD_KEYS {
        let down = mask & bit != 0;
        match (down, held.contains_key(&evdev)) {
            (true, false) => out.push((evdev, sc, true)),
            (false, true) => out.push((evdev, sc, false)),
            _ => {}
        }
    }
    out
}

/// Lock keys whose guest state differs from the host's locked bits, to toggle with one
/// press/release: `(scancode, extended)`. A lock is a tap, not a held key.
pub fn lock_delta(locked: u32, guest: (bool, bool)) -> Vec<(u16, bool)> {
    let mut out = vec![];
    if (locked & LOCK_CAPS != 0) != guest.0 {
        out.push((0x3A, false)); // VK_CAPITAL
    }
    if (locked & LOCK_NUM != 0) != guest.1 {
        out.push((0x45, true)); // VK_NUMLOCK: the extended 0x45 (plain 0x45 is Pause)
    }
    out
}

/// The guest's lock state as far as the host knows it, and the host's own locked bits.
///
/// Caps Lock and Num Lock are toggles with no way back: a tap sent against the wrong assumption
/// flips the guest the wrong way, so nothing is toggled before the guest has answered a query.
#[derive(Default)]
pub struct Locks {
    /// `(Caps Lock, Num Lock)` of the guest; `None` until it answers, and again after a reconnect.
    guest: Option<(bool, bool)>,
    /// The host compositor's locked bits (`wl_keyboard.modifiers`): what the guest should have.
    host: u32,
}

impl Locks {
    /// A new agent connection: its guest may have restarted its locks.
    pub fn forget(&mut self) {
        self.guest = None;
    }

    /// The host's locked bits: the taps that bring the guest to them, if its state is known.
    pub fn host(&mut self, locked: u32) -> Vec<(u16, bool)> {
        self.host = locked;
        self.taps()
    }

    /// The guest's answer to a query.
    pub fn answer(&mut self, caps: bool, num: bool) -> Vec<(u16, bool)> {
        self.guest = Some((caps, num));
        self.taps()
    }

    /// The guest toggled a lock itself (its key was forwarded to it).
    pub fn forwarded(&mut self, evdev: u32) {
        let Some((caps, num)) = self.guest else {
            return;
        };
        self.guest = match evdev {
            58 => Some((!caps, num)), // KEY_CAPSLOCK
            69 => Some((caps, !num)), // KEY_NUMLOCK
            _ => return,
        };
    }

    /// A tap per lock the guest is known to have in the wrong state; it then has the host's.
    fn taps(&mut self) -> Vec<(u16, bool)> {
        let Some(guest) = self.guest else {
            return vec![];
        };
        let out = lock_delta(self.host, guest);
        self.guest = Some((self.host & LOCK_CAPS != 0, self.host & LOCK_NUM != 0));
        out
    }
}

/// A lock is a tap, not a held key: down and up, in that order.
pub fn lock_taps(locks: Vec<(u16, bool)>) -> impl Iterator<Item = HostMsg> {
    locks.into_iter().flat_map(|(scancode, extended)| {
        [true, false].map(move |down| HostMsg::Key {
            scancode,
            extended,
            down,
        })
    })
}

/// Pointer motion coalescing: the guest only needs the newest absolute position, and the host
/// commits it once per presented frame instead of once per device event (a 1 kHz mouse).
#[derive(Default)]
pub struct Motion(Option<(i32, i32)>);

impl Motion {
    /// A newer absolute position replaces the pending one.
    pub fn set(&mut self, pos: (i32, i32)) {
        self.0 = Some(pos);
    }

    /// The position to send now, if any.
    pub fn take(&mut self) -> Option<(i32, i32)> {
        self.0.take()
    }
}

impl PointerHandler for App {
    fn pointer_frame(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlPointer,
        events: &[PointerEvent],
    ) {
        for e in events {
            let Some(hwnd) = self.hwnd_of(&e.surface) else {
                continue;
            };
            let (x, y) = self.guest_pos(hwnd, e.position);
            match e.kind {
                PointerEventKind::Enter { serial } => {
                    self.cursor.enter_serial = Some(serial);
                    self.apply_cursor();
                    self.refresh_placement(hwnd);
                    // `refresh_placement` may have corrected the scale.
                    let (x, y) = self.guest_pos(hwnd, e.position);
                    self.pointer_move((x, y), true);
                }
                PointerEventKind::Motion { .. } => self.pointer_move((x, y), false),
                PointerEventKind::Press { button: b, .. }
                | PointerEventKind::Release { button: b, .. } => {
                    let down = matches!(e.kind, PointerEventKind::Press { .. });
                    if let Some(button) = button(b) {
                        // The button's own position is the newest known one.
                        self.pointer_move((x, y), true);
                        self.send(&HostMsg::Button { button, down, hwnd });
                    }
                }
                PointerEventKind::Axis {
                    horizontal,
                    vertical,
                    ..
                } => {
                    let dx = wheel(horizontal.discrete, horizontal.absolute);
                    let dy = -wheel(vertical.discrete, vertical.absolute);
                    if dx != 0 || dy != 0 {
                        self.flush_motion();
                        self.send(&HostMsg::Wheel { dx, dy });
                    }
                }
                PointerEventKind::Leave { .. } => self.flush_motion(),
            }
        }
    }
}

impl Dispatch<WlKeyboard, ()> for App {
    fn event(
        app: &mut Self,
        _: &WlKeyboard,
        event: wl_keyboard::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        match event {
            wl_keyboard::Event::Enter {
                serial, surface, ..
            } => {
                app.kb_serial = serial;
                if let Some(hwnd) = app.hwnd_of(&surface) {
                    app.focused = true;
                    app.resume_vm();
                    app.send(&HostMsg::Focus { hwnd });
                    app.query_locks();
                    app.forward_selection();
                }
            }
            wl_keyboard::Event::Leave { .. } => {
                app.focused = false;
                app.release_all_keys();
            }
            wl_keyboard::Event::Key {
                serial, key, state, ..
            } => {
                app.kb_serial = serial;
                app.flush_motion();
                // `key` is the evdev code (no xkb +8 offset).
                app.key_event(key, matches!(state, WEnum::Value(KeyState::Pressed)));
            }
            wl_keyboard::Event::Keymap { format, fd, size } => {
                if format == WEnum::Value(wl_keyboard::KeymapFormat::XkbV1) {
                    app.xkb.set_keymap(fd, size);
                }
            }
            wl_keyboard::Event::Modifiers {
                mods_depressed,
                mods_latched,
                mods_locked,
                group,
                ..
            } => {
                app.xkb
                    .modifiers(mods_depressed, mods_latched, mods_locked, group);
                app.flush_motion();
                app.modifiers(mods_depressed, mods_locked);
            }
            wl_keyboard::Event::RepeatInfo { rate, delay } => app.set_repeat(rate, delay),
            _ => {}
        }
    }
}

/// Keys the guest currently sees as down (evdev code -> scancode, extended).
#[derive(Default)]
pub struct Pressed(BTreeMap<u32, (u16, bool)>);

impl Pressed {
    pub fn press(&mut self, key: u32, sc: (u16, bool)) {
        self.0.insert(key, sc);
    }

    /// The scancode the guest saw go down; None when it never did (pressed before focus,
    /// or the key went out as text).
    pub fn release(&mut self, key: u32) -> Option<(u16, bool)> {
        self.0.remove(&key)
    }

    /// Brings the modifiers the guest sees to `mask`: presses what it lacks and releases what it
    /// holds beyond `mask`. The held set stays in sync, so a physical press is never repeated.
    pub fn modifiers(&mut self, mask: u32) -> Vec<HostMsg> {
        let mut out = vec![];
        for (evdev, (scancode, extended), down) in mod_delta(mask, &self.0) {
            if down {
                self.0.insert(evdev, (scancode, extended));
            } else {
                self.0.remove(&evdev);
            }
            out.push(HostMsg::Key {
                scancode,
                extended,
                down,
            });
        }
        out
    }

    /// Key-up messages for every pressed key; the set is empty afterwards.
    ///
    /// A bare Alt release would act as a tap in Windows (menu bar), so a Ctrl tap goes first
    /// and masks it (AutoHotkey's MenuMaskKey).
    pub fn release_all(&mut self) -> Vec<HostMsg> {
        let keys = std::mem::take(&mut self.0);
        let ctrl = |down| HostMsg::Key {
            scancode: 0x1D,
            extended: false,
            down,
        };
        let mut out = vec![];
        if keys.values().any(|&(sc, _)| sc == 0x38) {
            out.extend([ctrl(true), ctrl(false)]);
        }
        out.extend(keys.into_values().map(|(scancode, extended)| HostMsg::Key {
            scancode,
            extended,
            down: false,
        }));
        out
    }
}

/// Modifiers, lock keys: Windows does not repeat them.
pub fn repeats(scancode: u16) -> bool {
    !matches!(scancode, 0x1D | 0x2A | 0x36 | 0x38 | 0x3A | 0x45 | 0x46)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn buttons() {
        assert_eq!(button(0x110), Some(1));
        assert_eq!(button(0x111), Some(2));
        assert_eq!(button(0x112), Some(3));
        assert_eq!(button(0x114), Some(5));
        assert_eq!(button(0x115), None);
    }

    #[test]
    fn wheel_units() {
        // Wayland down is Windows negative; right stays positive.
        assert_eq!(-wheel(1, 15.0), -120);
        assert_eq!(-wheel(-2, -30.0), 240);
        assert_eq!(-wheel(0, 10.0), -120);
        assert_eq!(wheel(1, 15.0), 120);
        assert_eq!(-wheel(0, 0.0), 0);
    }

    #[test]
    fn release_all_sends_key_up_once() {
        let mut p = Pressed::default();
        p.press(56, (0x38, false));
        p.press(42, (0x2A, false));
        let up = p.release_all();
        assert_eq!(up.len(), 4, "Ctrl tap masks the Alt release");
        assert!(up.contains(&HostMsg::Key {
            scancode: 0x38,
            extended: false,
            down: false
        }));
        assert!(p.release_all().is_empty());
    }

    #[test]
    fn alt_release_is_masked_by_a_ctrl_tap() {
        let ctrl = |down| HostMsg::Key {
            scancode: 0x1D,
            extended: false,
            down,
        };
        let mut p = Pressed::default();
        p.press(56, (0x38, false));
        let up = p.release_all();
        assert_eq!(up.len(), 3);
        assert_eq!((&up[0], &up[1]), (&ctrl(true), &ctrl(false)));
        // Shift alone needs no mask.
        let mut p = Pressed::default();
        p.press(42, (0x2A, false));
        assert_eq!(p.release_all().len(), 1);
    }

    #[test]
    fn super_never_reaches_the_guest() {
        // Held when focus entered, then synced by the Modifiers event: nothing is pressed.
        let mut p = Pressed::default();
        assert!(p.modifiers(0x40).is_empty());
        // With Shift: only Shift goes down, and focus loss releases only Shift (no mask tap).
        assert_eq!(p.modifiers(0x40 | 0x01).len(), 1);
        let up = p.release_all();
        assert_eq!(
            up,
            vec![HostMsg::Key {
                scancode: 0x2A,
                extended: false,
                down: false
            }]
        );
    }

    #[test]
    fn release_of_unseen_key_is_dropped() {
        let mut p = Pressed::default();
        assert_eq!(p.release(30), None);
        p.press(30, (0x1E, false));
        assert_eq!(p.release(30), Some((0x1E, false)));
        assert!(p.release_all().is_empty());
    }

    #[test]
    fn modifiers_do_not_repeat() {
        assert!(!repeats(0x2A) && !repeats(0x38) && repeats(0x0E) && repeats(0x48));
    }

    #[test]
    fn motion_keeps_only_the_newest_position() {
        let mut m = Motion::default();
        for i in 0..1000 {
            m.set((i, i * 2));
        }
        assert_eq!(m.take(), Some((999, 1998)));
        assert_eq!(m.take(), None, "the flush leaves nothing behind");
    }

    #[test]
    fn modifier_mask_is_pressed_and_released_by_difference() {
        // Shift (0x01) + Control (0x04): both left-hand.
        let d = mod_delta(0x01 | 0x04, &BTreeMap::new());
        assert_eq!(
            d,
            vec![(42, (0x2A, false), true), (29, (0x1D, false), true)]
        );
        // Shift is already down (a physical press): only Control is added.
        let held = BTreeMap::from([(42u32, (0x2Au16, false))]);
        assert_eq!(
            mod_delta(0x01 | 0x04, &held),
            vec![(29, (0x1D, false), true)]
        );
        // Nothing depressed now: the held Shift goes up.
        assert_eq!(mod_delta(0, &held), vec![(42, (0x2A, false), false)]);
        // Alt is a modifier; Super (0x40) is the compositor's and is never synced.
        assert_eq!(
            mod_delta(0x08 | 0x40, &BTreeMap::new()),
            vec![(56, (0x38, false), true)]
        );
    }

    #[test]
    fn pressed_modifiers_stay_in_sync_with_the_guest() {
        let mut p = Pressed::default();
        let down = |scancode, extended| HostMsg::Key {
            scancode,
            extended,
            down: true,
        };
        // A repeated Modifiers event for the same state sends nothing twice.
        assert_eq!(p.modifiers(0x01), vec![down(0x2A, false)]);
        assert!(p.modifiers(0x01).is_empty());
        assert_eq!(p.modifiers(0x01 | 0x04), vec![down(0x1D, false)]);
        assert_eq!(p.modifiers(0x04).len(), 1, "Shift goes up, Control stays");
        // Focus loss releases the synthetic modifiers with the physical ones.
        assert_eq!(p.release_all().len(), 1);
    }

    #[test]
    fn locks_toggle_only_where_the_guest_differs() {
        // Host: Caps on, Num off. Guest: both off -> Caps is tapped once.
        assert_eq!(lock_delta(LOCK_CAPS, (false, false)), vec![(0x3A, false)]);
        assert_eq!(lock_delta(LOCK_CAPS, (true, false)), vec![]);
        assert_eq!(lock_delta(LOCK_NUM, (false, false)), vec![(0x45, true)]);
        // The guest's Caps is on while the host's is off: that is a tap too.
        assert_eq!(
            lock_delta(LOCK_CAPS | LOCK_NUM, (false, false)),
            vec![(0x3A, false), (0x45, true)]
        );
        assert_eq!(lock_delta(LOCK_CAPS | LOCK_NUM, (true, true)), vec![]);
        assert_eq!(lock_delta(0, (false, false)), vec![]);
    }

    #[test]
    fn locks_stay_alone_until_the_guest_answered() {
        let mut l = Locks::default();
        // The host's Caps is on, but nothing is known about the guest: no tap.
        assert_eq!(l.host(LOCK_CAPS), vec![]);
        // The guest says Num Lock is on: both locks differ, both are tapped.
        assert_eq!(l.answer(false, true), vec![(0x3A, false), (0x45, true)]);
        // It now has the host's state.
        assert_eq!(l.host(LOCK_CAPS), vec![]);
        // A reconnect invalidates what was known.
        l.forget();
        assert_eq!(l.host(0), vec![]);
    }

    #[test]
    fn a_forwarded_lock_key_moves_the_known_state() {
        let mut l = Locks::default();
        assert_eq!(l.answer(false, false), vec![]);
        // The Caps key reached the guest, which toggles it itself: the Modifiers event that
        // follows must not tap as well.
        l.forwarded(58);
        assert_eq!(l.host(LOCK_CAPS), vec![]);
        // Caps off again: the guest still has it on, so it is tapped.
        assert_eq!(l.host(0), vec![(0x3A, false)]);
        // A key that is not a lock changes nothing.
        l.forwarded(30);
        assert_eq!(l.host(0), vec![]);
    }

    #[test]
    fn a_lock_tap_is_a_press_and_a_release() {
        let msgs: Vec<HostMsg> = lock_taps(vec![(0x3A, false), (0x45, true)]).collect();
        assert_eq!(msgs.len(), 4);
        assert_eq!(
            msgs[0],
            HostMsg::Key {
                scancode: 0x3A,
                extended: false,
                down: true
            }
        );
        assert_eq!(
            msgs[3],
            HostMsg::Key {
                scancode: 0x45,
                extended: true,
                down: false
            }
        );
    }
}
