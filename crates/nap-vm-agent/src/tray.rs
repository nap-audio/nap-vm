//! `ShowApp`: notification-area icons as explorer keeps them, the messages a left click on one
//! delivers, and the order of attempts. Pure, so it is tested on Linux.
//!
//! Windows 11 24H2 has no tray toolbar any more (no `SysPager`/`ToolbarWindow32`, so no
//! `TB_GETBUTTON`); the agent scans explorer's private heap for its icon objects instead.
// ponytail: layout probed on build 26100 (JUCE icon: callback WM_USER+100, Electron: WM_APP+1);
// another build finds no icon and falls back to showing a hidden window.

pub const WM_LBUTTONDOWN: u32 = 0x0201;
pub const WM_LBUTTONUP: u32 = 0x0202;
pub const WM_LBUTTONDBLCLK: u32 = 0x0203;
/// `NOTIFYICON_VERSION_4` select (`WM_USER`).
pub const NIN_SELECT: u32 = 0x0400;

/// An icon: its window, `uID` and `uCallbackMessage`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Icon {
    pub hwnd: u64,
    pub uid: u32,
    pub callback: u32,
}

/// Offset of `uCallbackMessage` in explorer's icon object (hwnd at 0, uID at 8).
const CALLBACK_AT: usize = 72;

/// Candidate icon objects in an 8-aligned chunk of explorer memory; the caller keeps those whose
/// `hwnd` belongs to the app. The callback must be an application message (`WM_USER..0xBFFF`),
/// so a false hit never posts a system message.
pub fn icons(buf: &[u8]) -> impl Iterator<Item = Icon> + '_ {
    let at = |i: usize| u64::from_le_bytes(buf[i..i + 8].try_into().unwrap());
    let small = |v: u64| v <= u64::from(u32::MAX);
    (0..buf.len().saturating_sub(CALLBACK_AT + 7))
        .step_by(8)
        .filter_map(move |i| {
            let (hwnd, uid, callback) = (at(i), at(i + 8), at(i + CALLBACK_AT));
            let ok = hwnd != 0 && small(hwnd) && small(uid) && (0x400..0xC000).contains(&callback);
            ok.then_some(Icon {
                hwnd,
                uid: uid as u32,
                callback: callback as u32,
            })
        })
}

/// (wParam, lParam) to post with the callback message for a left click, or for the second click
/// of a double click. Legacy encoding (wParam = uID, lParam = event), which JUCE, Electron and
/// most Win32 apps register with; a `NOTIFYICON_VERSION_4` app reads the event from
/// LOWORD(lParam) all the same and also gets its `NIN_SELECT` (lParam = event | uID << 16),
/// which a legacy app ignores.
pub fn click(uid: u32, double: bool) -> Vec<(usize, isize)> {
    let legacy = |event: u32| (uid as usize, event as isize);
    if double {
        vec![legacy(WM_LBUTTONDBLCLK), legacy(WM_LBUTTONUP)]
    } else {
        let select = NIN_SELECT | (uid & 0xFFFF) << 16;
        vec![
            legacy(WM_LBUTTONDOWN),
            legacy(WM_LBUTTONUP),
            (0, select as isize),
        ]
    }
}

/// One attempt; each is followed by a short wait for a window of the app to appear.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Step {
    Click,
    /// Some apps open their window on a double click only.
    DoubleClick,
    /// Show a hidden or minimized captioned window of the app.
    Restore,
}

pub fn plan(icon: bool) -> &'static [Step] {
    if icon {
        &[Step::Click, Step::DoubleClick, Step::Restore]
    } else {
        &[Step::Restore]
    }
}

/// A top-level window `Restore` may show: a real (captioned, non-tool) window the app hid or
/// minimized; message and helper windows have no caption.
pub fn restorable(style: u32, ex_style: u32, visible: bool, iconic: bool) -> bool {
    use crate::classify::{WS_CAPTION, WS_CHILD, WS_EX_TOOLWINDOW};
    style & WS_CAPTION == WS_CAPTION
        && style & WS_CHILD == 0
        && ex_style & WS_EX_TOOLWINDOW == 0
        && (!visible || iconic)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bytes(hex: &str) -> Vec<u8> {
        hex.split(['-', ' ', '\n'])
            .filter(|s| !s.is_empty())
            .map(|b| u8::from_str_radix(b, 16).unwrap())
            .collect()
    }

    // Explorer memory from the guest (build 26100), 128 bytes from the hwnd.
    const JUCE: &str = "
        88-02-01-00-00-00-00-00-88-02-01-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00
        30-0A-E7-0A-00-00-00-00-00-00-00-00-00-00-00-00-50-00-00-00-00-00-00-00-57-00-00-00-00-00-00-00
        00-00-00-00-00-00-00-00-64-04-00-00-00-00-00-00-00-00-00-00-00-00-00-00-70-B2-29-0B-00-00-00-00
        3E-A8-80-85-F8-64-E6-70-60-36-37-0B-00-00-00-00-50-36-37-0B-00-00-00-00-60-34-39-0B-00-00-00-00";
    const ELECTRON: &str = "
        12-02-03-00-00-00-00-00-03-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00-00
        10-01-48-0B-00-00-00-00-00-00-00-00-00-00-00-00-40-00-00-00-00-00-00-00-47-00-00-00-00-00-00-00
        00-00-00-00-00-00-00-00-01-80-00-00-00-00-00-00-30-CA-31-0B-00-00-00-00-A0-BB-46-0B-00-00-00-00
        6D-B1-BA-50-7E-75-17-A1-20-AB-43-0B-00-00-00-00-10-AB-43-0B-00-00-00-00-E0-0F-39-0B-00-00-00-00";
    // Other objects holding the same window (and its id) in the same explorer.
    const OTHERS: &str = "
        86-02-02-00-00-00-00-00-86-02-02-00-00-00-00-00-00-00-00-00-00-00-00-00-8A-65-71-41-FF-7F-00-00
        26-08-BA-7A-66-FD-00-00-B8-DD-8F-03-00-00-00-00-03-00-00-00-00-00-00-00-AF-6E-CF-41-FF-7F-00-00
        00-00-00-00-00-00-00-00-48-A1-FB-32-FF-7F-00-00-10-A1-FB-32-FF-7F-00-00-00-00-00-00-00-00-00-00
        9F-0D-8F-7C-2D-65-00-00-01-A9-4B-0B-00-00-00-00-10-A1-FB-32-FF-7F-00-00-80-93-F7-0A-00-00-00-00
        86-02-02-00-00-00-00-00-01-00-00-00-00-00-00-00-03-00-00-00-00-00-00-00-28-00-00-00-00-00-00-00
        A0-F5-D8-03-00-00-00-00-20-32-A6-CE-F7-7F-00-00-E0-EC-CB-42-FF-7F-00-00-58-00-00-00-00-00-00-00
        23-34-75-34-02-00-00-00-20-00-00-00-00-00-00-00-86-02-02-00-F0-DF-D0-03-00-00-00-00-00-00-00-00
        00-00-00-00-00-00-00-00-EF-8E-70-41-FF-7F-00-00-70-00-00-00-00-00-00-00-FF-FF-FF-FF-FF-FF-FF-FF";

    fn found(hex: &str, hwnd: u64) -> Vec<Icon> {
        let buf = bytes(hex);
        icons(&buf).filter(|i| i.hwnd == hwnd).collect()
    }

    #[test]
    fn icon_objects_parse() {
        let juce = Icon {
            hwnd: 0x10288,
            uid: 0x10288,
            callback: 0x464,
        };
        assert_eq!(found(JUCE, 0x10288), vec![juce]);
        let electron = Icon {
            hwnd: 0x30212,
            uid: 3,
            callback: 0x8001,
        };
        assert_eq!(found(ELECTRON, 0x30212), vec![electron]);
        // Inside a larger chunk, at an 8-aligned offset.
        let buf = [vec![0; 16], bytes(OTHERS), bytes(JUCE)].concat();
        assert_eq!(icons(&buf).find(|i| i.hwnd == 0x10288), Some(juce));
    }

    #[test]
    fn other_objects_with_the_window_are_no_icons() {
        assert!(found(OTHERS, 0x20286).is_empty());
        // Too short to hold the callback.
        assert_eq!(icons(&bytes(JUCE)[..79]).count(), 0);
        assert!(found(&JUCE.replace("64-04", "00-00"), 0x10288).is_empty());
    }

    #[test]
    fn click_messages() {
        assert_eq!(
            click(3, false),
            vec![(3, 0x201), (3, 0x202), (0, 0x0003_0400)]
        );
        assert_eq!(click(3, true), vec![(3, 0x203), (3, 0x202)]);
        // A JUCE uID is its window handle: only its low word fits NIN_SELECT's lParam.
        assert_eq!(click(0x10288, false)[2], (0, 0x0288_0400));
    }

    #[test]
    fn single_click_then_double_then_a_hidden_window() {
        assert_eq!(plan(true), [Step::Click, Step::DoubleClick, Step::Restore]);
        assert_eq!(plan(false), [Step::Restore]);
    }

    #[test]
    fn only_hidden_or_minimized_captioned_windows_are_restored() {
        use crate::classify::{WS_CAPTION, WS_EX_TOOLWINDOW};
        assert!(restorable(WS_CAPTION, 0, false, false));
        assert!(restorable(WS_CAPTION, 0, true, true));
        assert!(!restorable(WS_CAPTION, 0, true, false));
        // JUCE's hidden tray window (WS_POPUP) and Electron's message windows have no caption.
        assert!(!restorable(0x8000_0000, 0, false, false));
        assert!(!restorable(WS_CAPTION, WS_EX_TOOLWINDOW, false, false));
    }
}
