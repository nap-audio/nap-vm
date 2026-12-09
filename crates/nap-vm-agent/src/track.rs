//! Pure decision logic: which event (if any) a window refresh produces.
use nap_vm_proto::{Rect, WindowKind};

/// What the host was last told about a window.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Known {
    pub title: String,
    pub rect: Rect,
    pub minimized: bool,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Action {
    Nothing,
    New(WindowKind),
    Changed {
        title: Option<String>,
        rect: Option<Rect>,
        minimized: Option<bool>,
    },
    Gone,
}

/// `rect` of a minimized window is its normal (restored) rect, never the bogus iconic one;
/// minimized windows are announced like any other (with `minimized` set by the caller) so the
/// host knows them before they are restored. A new window whose owner is not itself tracked is
/// not announced (`owner_known` is true for unowned windows). A rect change while minimized
/// is not reported (the restored rect arrives with the restore).
pub fn decide(
    kind: Option<WindowKind>,
    known: Option<&Known>,
    minimized: bool,
    owner_known: bool,
    title: &str,
    rect: Rect,
) -> Action {
    match (kind, known) {
        (Some(k), None) if owner_known => Action::New(k),
        (Some(_), Some(old)) => {
            let rect = (!minimized && rect != old.rect).then_some(rect);
            let title = (title != old.title).then(|| title.to_string());
            let minimized = (minimized != old.minimized).then_some(minimized);
            if rect.is_none() && title.is_none() && minimized.is_none() {
                Action::Nothing
            } else {
                Action::Changed {
                    title,
                    rect,
                    minimized,
                }
            }
        }
        (None, Some(_)) => Action::Gone,
        _ => Action::Nothing,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const R: Rect = Rect {
        x: 0,
        y: 0,
        w: 800,
        h: 600,
    };

    fn known(minimized: bool) -> Known {
        Known {
            title: "t".into(),
            rect: R,
            minimized,
        }
    }

    #[test]
    fn new_window_announced() {
        assert_eq!(
            decide(Some(WindowKind::Toplevel), None, false, true, "t", R),
            Action::New(WindowKind::Toplevel)
        );
    }

    #[test]
    fn window_with_untracked_owner_not_announced() {
        assert_eq!(
            decide(Some(WindowKind::Dialog), None, false, false, "t", R),
            Action::Nothing
        );
        assert_eq!(
            decide(Some(WindowKind::Dialog), None, false, true, "t", R),
            Action::New(WindowKind::Dialog)
        );
    }

    #[test]
    fn unknown_minimized_window_is_announced() {
        assert_eq!(
            decide(Some(WindowKind::Toplevel), None, true, true, "t", R),
            Action::New(WindowKind::Toplevel)
        );
    }

    #[test]
    fn minimizing_known_window_reports_only_the_flag() {
        assert_eq!(
            decide(
                Some(WindowKind::Toplevel),
                Some(&known(false)),
                true,
                true,
                "t",
                R
            ),
            Action::Changed {
                title: None,
                rect: None,
                minimized: Some(true)
            }
        );
        // Steady minimized state is quiet.
        assert_eq!(
            decide(
                Some(WindowKind::Toplevel),
                Some(&known(true)),
                true,
                true,
                "t",
                R
            ),
            Action::Nothing
        );
    }

    #[test]
    fn restore_reports_flag() {
        assert_eq!(
            decide(
                Some(WindowKind::Toplevel),
                Some(&known(true)),
                false,
                true,
                "t",
                R
            ),
            Action::Changed {
                title: None,
                rect: None,
                minimized: Some(false)
            }
        );
    }

    #[test]
    fn minimized_title_change_reported_without_rect() {
        let r2 = Rect { w: 5, ..R };
        let a = decide(
            Some(WindowKind::Toplevel),
            Some(&known(true)),
            true,
            true,
            "u",
            r2,
        );
        assert_eq!(
            a,
            Action::Changed {
                title: Some("u".into()),
                rect: None,
                minimized: None
            }
        );
    }

    #[test]
    fn rect_change_reported() {
        let r2 = Rect { w: 900, ..R };
        let a = decide(
            Some(WindowKind::Toplevel),
            Some(&known(false)),
            false,
            true,
            "t",
            r2,
        );
        assert_eq!(
            a,
            Action::Changed {
                title: None,
                rect: Some(r2),
                minimized: None
            }
        );
    }

    #[test]
    fn ignored_known_window_is_gone() {
        assert_eq!(
            decide(None, Some(&known(false)), false, true, "t", R),
            Action::Gone
        );
    }
}
