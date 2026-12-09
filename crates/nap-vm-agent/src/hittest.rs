//! Pointer hit-test and window-management policy (ported from the PowerShell agent's
//! `IsWindowManagementHit`).

pub const HTMINBUTTON: u32 = 8;
pub const HTMAXBUTTON: u32 = 9;
pub const HTLEFT: u32 = 10;
pub const HTBORDER: u32 = 18;
pub const HTHELP: u32 = 21;

/// Whether a pointer-down on this hit-test code is forwarded to Windows.
/// The compositor owns min/max/resize/help (8, 9, 10..=18, 21).
/// HTCAPTION (2) and HTSYSMENU (3) are forwarded (modern apps put real controls in the
/// caption strip; the PS agent deliberately does not block them), and HTCLOSE (20)
/// is forwarded so the close button keeps its WM_CLOSE behavior.
pub fn forward_click(hit: u32) -> bool {
    !(hit == HTMINBUTTON
        || hit == HTMAXBUTTON
        || (HTLEFT..=HTBORDER).contains(&hit)
        || hit == HTHELP)
}

/// Pointer-down clicks the compositor owns are swallowed together with their matching up.
#[derive(Default)]
pub struct ClickFilter {
    blocked: std::collections::HashSet<(u64, u8)>,
}

impl ClickFilter {
    /// Records a down on `hwnd`; one that is not `forward`ed swallows its up as well.
    pub fn down(&mut self, hwnd: u64, button: u8, forward: bool) -> bool {
        if !forward {
            self.blocked.insert((hwnd, button));
        }
        forward
    }

    /// Whether an up is forwarded: false when its down was swallowed.
    pub fn up(&mut self, hwnd: u64, button: u8) -> bool {
        !self.blocked.remove(&(hwnd, button))
    }
}

/// Whether a click on the root window `root` must activate it first. Not when the foreground
/// window or one of its owners (`fg_family`, foreground first) is `root`: that keeps an open owned
/// dialog in front. And not when `root` runs on the foreground's own UI thread: a `#32768` menu, a
/// combo list or a tooltip is no window's owned window, Windows never activates one, and forcing it
/// ends the thread's menu loop before the click lands, so the click hits whatever was under it.
pub fn needs_activation(
    root: u64,
    root_thread: u32,
    fg_thread: u32,
    mut fg_family: impl Iterator<Item = u64>,
) -> bool {
    root_thread != fg_thread && !fg_family.any(|w| w == root)
}

/// Whether a click the host meant for window `want` must first bring `want` forward in the guest,
/// whose root window at that point is `under`: the guest z-order is not the host's (a window the
/// guest raised itself, a dialog Windows placed elsewhere than Hyprland). Not for an unknown
/// `want` (0) or `want` itself, and not when `under` is a popup on `want`'s thread
/// (`under_popup_of_want`, e.g. a menu the host does not show yet): activating anything ends that
/// thread's menu loop.
pub fn must_raise(want: u64, under: u64, under_popup_of_want: bool) -> bool {
    want != 0 && want != under && !under_popup_of_want
}

/// `IDNO`: the No button of a message box.
pub const IDNO: i32 = 7;

/// What a host close request does to a guest window.
#[derive(Debug, PartialEq)]
pub enum CloseAction {
    /// `WM_CLOSE` to the window itself.
    Post,
    /// The window needs the user (a disabled owner's modal `popup`, or a Yes/No box itself):
    /// activate and flash it.
    Attention(u64),
}

/// `enabled` false with a different last active `popup` means a modal is up: the owner ignores
/// input, so its close goes to the modal. A `#32770` dialog (`dialog`) without an IDCANCEL button
/// ignores `WM_CLOSE` (a Yes/No message box); answering No could discard "Save changes?", so the
/// box is brought forward for the user to answer.
pub fn close_action(
    hwnd: u64,
    enabled: bool,
    popup: u64,
    dialog: (bool, bool, bool),
) -> CloseAction {
    let (is_dialog, has_cancel, has_no) = dialog;
    if !enabled && popup != 0 && popup != hwnd {
        CloseAction::Attention(popup)
    } else if is_dialog && !has_cancel && has_no {
        CloseAction::Attention(hwnd)
    } else {
        CloseAction::Post
    }
}

/// The window a click on `root` activates: a disabled owner hands it to its modal `popup`.
pub fn activation_target(root: u64, enabled: bool, popup: u64) -> u64 {
    if enabled || popup == 0 { root } else { popup }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn table() {
        for hit in [1, 2, 3, 20, 0, 4, 5, 6, 7, 19, 22] {
            assert!(forward_click(hit), "{hit}");
        }
        for hit in [
            HTMINBUTTON,
            HTMAXBUTTON,
            HTHELP,
            10,
            11,
            12,
            13,
            14,
            15,
            16,
            17,
            HTBORDER,
        ] {
            assert!(!forward_click(hit), "{hit}");
        }
    }

    #[test]
    fn swallowed_down_swallows_its_up_only() {
        let mut f = ClickFilter::default();
        assert!(!f.down(1, 1, forward_click(HTLEFT)));
        assert!(f.down(1, 2, forward_click(1)));
        assert!(f.up(1, 2));
        assert!(f.up(2, 1), "other window's up is forwarded");
        assert!(!f.up(1, 1));
        assert!(f.up(1, 1), "blocked state is consumed by the up");
    }

    #[test]
    fn activation_spares_the_foreground_family() {
        // A menu of the foreground's thread: owned by nobody, never activated.
        assert!(!needs_activation(10, 5, 5, [1].into_iter()));
        // The owner of a foreground dialog that runs on another thread.
        assert!(!needs_activation(1, 9, 5, [3, 1].into_iter()));
        // Another app's window, and any window while nothing is in the foreground.
        assert!(needs_activation(2, 7, 5, [1].into_iter()));
        assert!(needs_activation(2, 7, 0, std::iter::empty()));
    }

    #[test]
    fn a_click_goes_to_the_window_the_host_pointer_is_on() {
        // Another window covers the intended one in the guest: raise it first.
        assert!(must_raise(2, 1, false));
        // Already the guest's window at that point, or no window known (old host, no surface).
        assert!(!must_raise(2, 2, false));
        assert!(!must_raise(0, 1, false));
        // A menu of the intended window's thread at that point: left alone, never activated.
        assert!(!must_raise(2, 9, true));
    }

    #[test]
    fn close_routes_to_the_modal_and_leaves_yes_no_boxes_to_the_user() {
        // Disabled owner with a modal up: the modal takes the request.
        assert_eq!(
            close_action(1, false, 2, (false, false, false)),
            CloseAction::Attention(2)
        );
        // Disabled without a popup of its own (GetLastActivePopup returns the window): plain close.
        assert_eq!(
            close_action(1, false, 1, (false, false, false)),
            CloseAction::Post
        );
        // Yes/No message box: left to the user. With a Cancel button WM_CLOSE already means Cancel.
        assert_eq!(
            close_action(2, true, 2, (true, false, true)),
            CloseAction::Attention(2)
        );
        assert_eq!(
            close_action(2, true, 2, (true, true, true)),
            CloseAction::Post
        );
        // Child ID 7 of a non-dialog window is not a No button.
        assert_eq!(
            close_action(3, true, 3, (false, false, true)),
            CloseAction::Post
        );
    }

    #[test]
    fn a_click_on_a_disabled_owner_activates_its_modal() {
        assert_eq!(activation_target(1, false, 2), 2);
        assert_eq!(activation_target(1, true, 2), 1);
        assert_eq!(activation_target(1, false, 0), 1);
    }
}
