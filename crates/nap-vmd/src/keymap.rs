//! Linux evdev keycode -> Windows Set-1 scancode (+ extended/E0 flag), and the host keymap's
//! say on what a key press means (compose, AltGr, non-ASCII symbols become Unicode text).
//!
//! KEY_SYSRQ (99) maps to extended 0x37 (Print Screen's E0 37 make code; the
//! fake-shift E0 2A prefix is not needed for SendInput-style injection).
//! KEY_PAUSE (119) returns None: Pause is the multi-byte E1 1D 45 sequence and
//! cannot be expressed as one (scancode, extended) pair.
//! KEY_LEFTMETA/KEY_RIGHTMETA (125/126) return None: Super belongs to the compositor, a Win
//! key in the guest would open its Start menu and steal the foreground.
//! Volume keys (113-115) return None: volume belongs to the host mixer.
use std::ffi::OsStr;
use std::os::fd::OwnedFd;

use xkbcommon::xkb::{self, Keysym, compose};

pub fn to_scancode(evdev: u32) -> Option<(u16, bool)> {
    let plain = |c: u32| Some((c as u16, false));
    let ext = |c: u16| Some((c, true));
    match evdev {
        // ESC, digits, letters, punctuation, modifiers, F1-F10, locks, keypad,
        // KEY_102ND (86), F11, F12: evdev code == Set-1 code.
        69 => ext(0x45), // NUMLOCK (plain 0x45 is Pause)
        1..=83 | 86..=88 => plain(evdev),
        96 => ext(0x1C),                        // KPENTER
        97 => ext(0x1D),                        // RIGHTCTRL
        98 => ext(0x35),                        // KPSLASH
        99 => ext(0x37),                        // SYSRQ / Print Screen
        100 => ext(0x38),                       // RIGHTALT
        102 => ext(0x47),                       // HOME
        103 => ext(0x48),                       // UP
        104 => ext(0x49),                       // PAGEUP
        105 => ext(0x4B),                       // LEFT
        106 => ext(0x4D),                       // RIGHT
        107 => ext(0x4F),                       // END
        108 => ext(0x50),                       // DOWN
        109 => ext(0x51),                       // PAGEDOWN
        110 => ext(0x52),                       // INSERT
        111 => ext(0x53),                       // DELETE
        117 => plain(0x59),                     // KPEQUAL
        127 => ext(0x5D),                       // COMPOSE (menu)
        163 => ext(0x19),                       // NEXTSONG
        164 => ext(0x22),                       // PLAYPAUSE
        165 => ext(0x10),                       // PREVIOUSSONG
        166 => ext(0x24),                       // STOPCD
        183..=193 => plain(0x64 + evdev - 183), // F13..F23
        194 => plain(0x76),                     // F24
        _ => None,
    }
}

/// What a key press sends to the guest.
#[derive(Debug, PartialEq)]
pub enum Out {
    Key(u16, bool),
    Text(String),
    None,
}

/// Scancode first: the guest's own layout and every shortcut work on it. Text only when the
/// scancode cannot say it: no scancode at all, an AltGr level, or a non-ASCII symbol (the
/// guest's layout need not have it). `shortcut`: Ctrl or Alt is down, the app wants the key.
pub fn route(sc: Option<(u16, bool)>, text: &str, shortcut: bool, level3: bool) -> Out {
    let printable = text.chars().next().is_some_and(|c| !c.is_control());
    if printable && !shortcut && (sc.is_none() || level3 || !text.is_ascii()) {
        return Out::Text(text.into());
    }
    sc.map_or(Out::None, |(s, e)| Out::Key(s, e))
}

/// The host keymap (from `wl_keyboard.keymap`) and the locale's compose table.
pub struct Xkb {
    ctx: xkb::Context,
    state: Option<xkb::State>,
    compose: Option<compose::State>,
}

impl Xkb {
    pub fn new(locale: &OsStr) -> Xkb {
        let ctx = xkb::Context::new(xkb::CONTEXT_NO_FLAGS);
        let compose = compose::Table::new_from_locale(&ctx, locale, compose::COMPILE_NO_FLAGS)
            .ok()
            .map(|t| compose::State::new(&t, compose::STATE_NO_FLAGS));
        Xkb {
            ctx,
            state: None,
            compose,
        }
    }

    /// The locale the compose table follows, as libc picks it.
    pub fn env_locale() -> std::ffi::OsString {
        ["LC_ALL", "LC_CTYPE", "LANG"]
            .iter()
            .filter_map(std::env::var_os)
            .find(|v| !v.is_empty())
            .unwrap_or_else(|| "C".into())
    }

    pub fn set_keymap(&mut self, fd: OwnedFd, size: u32) {
        // SAFETY: the compositor's keymap fd, mapped private and read-only.
        let km = unsafe {
            xkb::Keymap::new_from_fd(
                &self.ctx,
                fd,
                size as usize,
                xkb::KEYMAP_FORMAT_TEXT_V1,
                xkb::KEYMAP_COMPILE_NO_FLAGS,
            )
        };
        self.state = km.ok().flatten().map(|k| xkb::State::new(&k));
    }

    #[cfg(test)]
    fn set_names(&mut self, layout: &str, options: &str) {
        let km = xkb::Keymap::new_from_names(
            &self.ctx,
            "",
            "",
            layout,
            "",
            Some(options.into()),
            xkb::KEYMAP_COMPILE_NO_FLAGS,
        );
        self.state = km.map(|k| xkb::State::new(&k));
    }

    pub fn modifiers(&mut self, depressed: u32, latched: u32, locked: u32, group: u32) {
        if let Some(s) = &mut self.state {
            s.update_mask(depressed, latched, locked, 0, 0, group);
        }
    }

    /// A key press (evdev code). Compose and AltGr keys never reach the guest: the host
    /// resolves what they make. Without a keymap, the scancode table alone decides.
    pub fn press(&mut self, evdev: u32) -> Out {
        let sc = to_scancode(evdev);
        let Some(st) = &self.state else {
            return route(sc, "", false, false);
        };
        let kc = xkb::Keycode::new(evdev + 8);
        let sym = st.key_get_one_sym(kc);
        if matches!(sym, Keysym::ISO_Level3_Shift | Keysym::Multi_key) {
            if sym == Keysym::Multi_key
                && let Some(c) = &mut self.compose
            {
                c.feed(sym);
            }
            return Out::None;
        }
        if let Some(c) = &mut self.compose
            && c.feed(sym) == compose::FeedResult::Accepted
        {
            match c.status() {
                compose::Status::Composing => return Out::None,
                compose::Status::Composed => {
                    let text = c.utf8().unwrap_or_default();
                    c.reset();
                    return route(None, &text, false, false);
                }
                // The key that broke a sequence is swallowed, as xkb clients do.
                compose::Status::Cancelled => {
                    c.reset();
                    return Out::None;
                }
                compose::Status::Nothing => {}
            }
        }
        let active = |m: &str| st.mod_name_is_active(m, xkb::STATE_MODS_EFFECTIVE);
        let shortcut = active(xkb::MOD_NAME_CTRL) || active(xkb::MOD_NAME_ALT);
        route(sc, &st.key_get_utf8(kc), shortcut, active("Mod5"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keys() {
        assert_eq!(to_scancode(30), Some((0x1E, false))); // A
        assert_eq!(to_scancode(44), Some((0x2C, false))); // Z
        assert_eq!(to_scancode(2), Some((0x02, false))); // 1
        assert_eq!(to_scancode(11), Some((0x0B, false))); // 0
        assert_eq!(to_scancode(59), Some((0x3B, false))); // F1
        assert_eq!(to_scancode(68), Some((0x44, false))); // F10
        assert_eq!(to_scancode(87), Some((0x57, false))); // F11
        assert_eq!(to_scancode(88), Some((0x58, false))); // F12
        assert_eq!(to_scancode(183), Some((0x64, false))); // F13
        assert_eq!(to_scancode(193), Some((0x6E, false))); // F23
        assert_eq!(to_scancode(194), Some((0x76, false))); // F24
        for (k, c) in [(103, 0x48), (108, 0x50), (105, 0x4B), (106, 0x4D)] {
            assert_eq!(to_scancode(k), Some((c, true)));
        }
        assert_eq!(to_scancode(97), Some((0x1D, true))); // RIGHTCTRL
        assert_eq!(to_scancode(29), Some((0x1D, false))); // LEFTCTRL
        assert_eq!(to_scancode(96), Some((0x1C, true))); // KPENTER
        assert_eq!(to_scancode(86), Some((0x56, false))); // 102ND
        assert_eq!(to_scancode(125), None, "Super never reaches the guest");
        assert_eq!(to_scancode(126), None);
        assert_eq!(to_scancode(99), Some((0x37, true))); // SYSRQ
        assert_eq!(to_scancode(119), None); // PAUSE
        // Plain 0x45 is Pause for SendInput; Num Lock is the extended one.
        assert_eq!(to_scancode(69), Some((0x45, true))); // NUMLOCK
        assert_eq!(to_scancode(0), None);
        assert_eq!(to_scancode(164), Some((0x22, true))); // PLAYPAUSE
        assert_eq!(to_scancode(115), None, "volume stays on the host");
    }

    #[test]
    fn routing() {
        let a = Some((0x1E, false));
        assert_eq!(route(a, "a", false, false), Out::Key(0x1E, false));
        assert_eq!(route(a, "ä", false, false), Out::Text("ä".into()));
        assert_eq!(
            route(a, "ä", true, false),
            Out::Key(0x1E, false),
            "shortcut"
        );
        assert_eq!(
            route(a, "@", false, true),
            Out::Text("@".into()),
            "AltGr level"
        );
        assert_eq!(route(None, "ろ", false, false), Out::Text("ろ".into()));
        assert_eq!(
            route(Some((0x1C, false)), "\r", false, false),
            Out::Key(0x1C, false)
        );
        assert_eq!(route(None, "", false, false), Out::None);
    }

    #[test]
    fn compose_and_altgr() {
        let mut x = Xkb::new("en_US.UTF-8".as_ref());
        x.set_names("us", "compose:caps");
        assert_eq!(x.press(58), Out::None, "Caps is Compose, not Caps Lock");
        assert_eq!(x.press(40), Out::None); // '
        assert_eq!(x.press(18), Out::Text("é".into())); // e
        assert_eq!(x.press(18), Out::Key(0x12, false), "sequence over");

        x.set_names("de", "");
        assert_eq!(x.press(40), Out::Text("ä".into()));
        assert_eq!(x.press(100), Out::None, "AltGr stays on the host");
        x.modifiers(0x80, 0, 0, 0); // Mod5: AltGr held
        assert_eq!(x.press(16), Out::Text("@".into())); // AltGr+q
        x.modifiers(0x04, 0, 0, 0); // Control
        assert_eq!(x.press(40), Out::Key(0x28, false));
    }
}
