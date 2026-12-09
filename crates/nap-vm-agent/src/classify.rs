//! Window classification, ported from `agent.ps1` and `present/watch.py`. Pure, so it is tested on Linux.
use nap_vm_proto::{Rect, WindowKind};

pub const WS_CAPTION: u32 = 0x00C0_0000;
pub const WS_CHILD: u32 = 0x4000_0000;
/// The thick frame a resizable window carries; a dialog, a message box or any fixed-size window
/// has none, and Windows then refuses (or re-centres) a size the host asks for.
pub const WS_THICKFRAME: u32 = 0x0004_0000;
pub const WS_EX_TOOLWINDOW: u32 = 0x0000_0080;
/// Window composed by its own process instead of DWM: it has no surface of its own.
pub const WS_EX_NOREDIRECTIONBITMAP: u32 = 0x0020_0000;
/// Click-through layered window: with no caption and a thin rect it is a drop shadow (JUCE's
/// DropShadower), whose capture only shows the wallpaper behind its alpha.
pub const WS_EX_LAYERED: u32 = 0x0008_0000;
pub const WS_EX_TRANSPARENT: u32 = 0x0000_0020;
const MAX_SHADOW_THICKNESS: u32 = 32;

/// Whether `style`'s window can be resized by the host (it has a thick frame).
pub fn resizable(style: u32) -> bool {
    style & WS_THICKFRAME != 0
}

#[derive(Debug, Clone)]
pub struct WinInfo {
    pub class: String,
    pub style: u32,
    pub ex_style: u32,
    /// Owner hwnd, 0 when unowned.
    pub owner: u64,
    pub visible: bool,
    pub rect: Rect,
    pub exe: String,
}

const SHELL_CLASSES: [&str; 4] = [
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
];
const MIN_TOPLEVEL: u32 = 64;
/// Smallest owned window that is still a surface: a tooltip is 37 px tall at 200% dpi and a menu
/// row about 25, while the helpers that come with a Chromium window are 0 to 16 px.
const MIN_OWNED: u32 = 16;

/// An owned window that is at least 640x480 and covers >= 90% of its owner's size acts as an
/// independent toplevel (port of `IsIndependentTopLevel` in agent.ps1).
pub fn is_independent_toplevel(rect: Rect, owner: Rect) -> bool {
    rect.w >= 640
        && rect.h >= 480
        && u64::from(rect.w) * 10 >= u64::from(owner.w) * 9
        && u64::from(rect.h) * 10 >= u64::from(owner.h) * 9
}

/// Classic menus, tooltips, combo box drop-down lists and XAML popups are unowned toplevels on their
/// app's UI thread; the agent attributes them to the window that thread works in
/// (`IsThreadPopupClass` in agent.ps1).
pub fn is_popup_class(class: &str) -> bool {
    matches!(
        class,
        "#32768" | "Xaml_WindowedPopupClass" | "tooltips_class32" | "ComboLBox"
    )
}

/// A window the agent attributes to a window of its UI thread: a popup class, or a toolkit tool
/// window: JUCE (class `JUCE_<hex>`) and Qt (`Qt<version>QWindow<flags>`, e.g.
/// `Qt6101QWindowPopupSaveBits`) draw their menus, combo lists and tooltips in unowned tool windows.
pub fn is_thread_popup(class: &str, ex_style: u32) -> bool {
    is_popup_class(class) || (is_toolkit(class) && ex_style & WS_EX_TOOLWINDOW != 0)
}

fn is_toolkit(class: &str) -> bool {
    class.starts_with("JUCE_") || (class.starts_with("Qt") && class.contains("QWindow"))
}

/// `None` means the window is ignored.
pub fn classify(w: &WinInfo) -> Option<WindowKind> {
    if !w.visible || w.style & WS_CHILD != 0 || SHELL_CLASSES.contains(&w.class.as_str()) {
        return None;
    }
    if w.ex_style & (WS_EX_LAYERED | WS_EX_TRANSPARENT) == WS_EX_LAYERED | WS_EX_TRANSPARENT
        && w.style & WS_CAPTION != WS_CAPTION
        && w.rect.w.min(w.rect.h) <= MAX_SHADOW_THICKNESS
    {
        return None;
    }
    // Explorer's own windows other than file-browser windows are shell surfaces.
    if w.owner == 0
        && w.exe.eq_ignore_ascii_case("explorer.exe")
        && !matches!(w.class.as_str(), "CabinetWClass" | "ExploreWClass")
    {
        return None;
    }
    // Top-level UWP core windows sit inside ApplicationFrameHost frames.
    if w.owner == 0 && w.class == "Windows.UI.Core.CoreWindow" {
        return None;
    }
    if w.owner != 0 {
        // Any owned window can be a surface, but a composition child has none of its own and a
        // degenerate rect has nothing to show: every Chromium window announces a handful of both.
        if w.ex_style & WS_EX_NOREDIRECTIONBITMAP != 0
            || w.rect.w < MIN_OWNED
            || w.rect.h < MIN_OWNED
        {
            return None;
        }
        return Some(if w.style & WS_CAPTION == WS_CAPTION {
            WindowKind::Dialog
        } else {
            WindowKind::OwnedPopup
        });
    }
    // An unowned toolkit tool window has no announced window on its thread (it would be owned by
    // that one, see `is_thread_popup`): a tray app's menu, its only surface.
    let tool = w.ex_style & WS_EX_TOOLWINDOW != 0 && !is_toolkit(&w.class);
    if tool || w.rect.w < MIN_TOPLEVEL || w.rect.h < MIN_TOPLEVEL {
        return None;
    }
    Some(WindowKind::Toplevel)
}

/// What [`classify_owned`] needs to know about the owner of an owned window.
#[derive(Debug, Clone)]
pub struct Owner {
    pub rect: Rect,
    pub class: String,
    pub captioned: bool,
    /// Visible and not cloaked.
    pub visible: bool,
}

/// Classifies with the real owner (`owner`); an owned window that is independent of it is promoted
/// to a toplevel unless it is ignored. Callers then drop the owner from the announced info when the
/// result is `Toplevel` and an owner is known.
pub fn classify_owned(w: &WinInfo, owner: Option<&Owner>) -> Option<WindowKind> {
    let kind = classify(w)?;
    let independent = owner.is_some_and(|o| {
        // A dialog whose owner is never shown (Delphi's 0x0 TApplication window, a hidden parking
        // window) would wait forever for that owner to be announced: it is the app's window.
        let owner_hidden = !o.visible || o.rect.w < MIN_OWNED || o.rect.h < MIN_OWNED;
        (kind == WindowKind::Dialog && owner_hidden)
            // A companion that shares its owner's class and caption state is part of the owner's
            // own composition, not a second window: Chromium announces one per browser window and
            // WGC refuses it, so promoting it would only announce a phantom.
            || (is_independent_toplevel(w.rect, o.rect)
                && (w.class != o.class || (w.style & WS_CAPTION == WS_CAPTION) != o.captioned))
    });
    Some(if independent {
        WindowKind::Toplevel
    } else {
        kind
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn win() -> WinInfo {
        WinInfo {
            class: "Notepad".into(),
            style: WS_CAPTION,
            ex_style: 0,
            owner: 0,
            visible: true,
            rect: Rect {
                x: 0,
                y: 0,
                w: 800,
                h: 600,
            },
            exe: "notepad.exe".into(),
        }
    }

    #[test]
    fn thick_frame_is_what_a_resizable_window_has() {
        // Notepad: WS_CAPTION | WS_THICKFRAME; a dialog, a message box and Calculator have none.
        assert!(resizable(0x00CF_0000));
        assert!(!resizable(0x94C8_0000));
        assert!(!resizable(0x14CA_0000));
        assert!(!resizable(WS_CAPTION));
    }

    #[test]
    fn popup_classes() {
        assert!(is_popup_class("#32768"));
        assert!(is_popup_class("tooltips_class32"));
        assert!(is_popup_class("Xaml_WindowedPopupClass"));
        assert!(is_popup_class("ComboLBox"));
        assert!(!is_popup_class("Notepad"));
    }

    #[test]
    fn toolkit_tool_windows_are_thread_popups() {
        assert!(is_thread_popup("#32768", 0));
        assert!(is_thread_popup("JUCE_1a1495445a7", WS_EX_TOOLWINDOW | 0x8));
        // A JUCE window on the taskbar (WS_EX_APPWINDOW) is a window of its own.
        assert!(!is_thread_popup("JUCE_1a1495445a7", 0x0004_0000));
        assert!(!is_thread_popup("Notepad", WS_EX_TOOLWINDOW));
        // Notator 6's menus (Qt 6.10.1): unowned, layered, topmost tool windows.
        assert!(is_thread_popup("Qt6101QWindowPopupSaveBits", 0x0008_0088));
        assert!(is_thread_popup(
            "Qt5QWindowToolTipSaveBits",
            WS_EX_TOOLWINDOW
        ));
        // Its main window is not.
        assert!(!is_thread_popup("Qt6101QWindowIcon", 0x100));
    }

    #[test]
    fn drop_shadows_are_ignored_but_juce_menus_kept() {
        let shadow = WinInfo {
            class: "JUCE_1a14bafcf76".into(),
            style: 0x9608_0000,
            ex_style: 0x0008_00A0,
            owner: 5,
            rect: Rect {
                x: 2000,
                y: -24,
                w: 24,
                h: 1276,
            },
            ..win()
        };
        assert_eq!(classify(&shadow), None);
        let menu = WinInfo {
            ex_style: 0x0008_0088,
            rect: Rect {
                x: 0,
                y: 0,
                w: 200,
                h: 300,
            },
            ..shadow
        };
        assert_eq!(classify(&menu), Some(WindowKind::OwnedPopup));
    }

    #[test]
    fn qt_menu_is_attributed_to_its_window() {
        let menu = WinInfo {
            class: "Qt6101QWindowPopupSaveBits".into(),
            style: 0x9600_0000,
            ex_style: 0x0008_0088,
            rect: Rect {
                x: 10,
                y: 196,
                w: 504,
                h: 918,
            },
            ..win()
        };
        // Attributed to the window of its UI thread (`popup_owner`): a popup of it.
        assert_eq!(
            classify(&WinInfo {
                owner: 7,
                ..menu.clone()
            }),
            Some(WindowKind::OwnedPopup)
        );
        // also with owner and typical Qt menu ex_style
        assert_eq!(
            classify(&WinInfo {
                owner: 1,
                class: "Qt6101QWindowPopupDropShadowSaveBits".into(),
                ex_style: 0x0008_0088,
                style: 0,
                rect: Rect {
                    x: 0,
                    y: 0,
                    w: 100,
                    h: 20
                },
                ..win()
            }),
            Some(WindowKind::OwnedPopup)
        );
        // A Qt tray app's menu with no window of its own is the app's surface.
        assert_eq!(classify(&menu), Some(WindowKind::Toplevel));
    }

    #[test]
    fn tray_menu_of_a_juce_app_is_a_toplevel() {
        // AudioGridder Server's tray menu: no other window of the app is shown.
        let menu = WinInfo {
            class: "JUCE_1a1495445a7".into(),
            style: 0x9600_0000,
            ex_style: WS_EX_TOOLWINDOW | 0x8,
            rect: Rect {
                x: 2900,
                y: 1500,
                w: 380,
                h: 420,
            },
            ..win()
        };
        assert_eq!(classify(&menu), Some(WindowKind::Toplevel));
        // Its combo list once a settings window is shown: attributed to that window.
        assert_eq!(
            classify(&WinInfo {
                owner: 7,
                ..menu.clone()
            }),
            Some(WindowKind::OwnedPopup)
        );
        let tooltip = Rect {
            x: 0,
            y: 0,
            w: 200,
            h: 40,
        };
        assert_eq!(
            classify(&WinInfo {
                rect: tooltip,
                ..menu
            }),
            None
        );
    }

    #[test]
    fn plain_window_is_toplevel() {
        assert_eq!(classify(&win()), Some(WindowKind::Toplevel));
    }

    #[test]
    fn shell_classes_ignored() {
        for c in SHELL_CLASSES {
            let w = WinInfo {
                class: c.into(),
                ..win()
            };
            assert_eq!(classify(&w), None, "{c}");
        }
    }

    #[test]
    fn child_window_ignored() {
        assert_eq!(
            classify(&WinInfo {
                style: WS_CAPTION | WS_CHILD,
                ..win()
            }),
            None
        );
    }

    #[test]
    fn explorer_shell_windows_ignored_but_file_browser_kept() {
        let shell = WinInfo {
            class: "SomethingShell".into(),
            exe: "explorer.exe".into(),
            ..win()
        };
        assert_eq!(classify(&shell), None);
        for c in ["CabinetWClass", "ExploreWClass"] {
            let w = WinInfo {
                class: c.into(),
                exe: "Explorer.EXE".into(),
                ..win()
            };
            assert_eq!(classify(&w), Some(WindowKind::Toplevel), "{c}");
        }
    }

    #[test]
    fn owned_dialog_in_explorer_kept() {
        let w = WinInfo {
            class: "#32770".into(),
            exe: "explorer.exe".into(),
            owner: 7,
            ..win()
        };
        assert_eq!(classify(&w), Some(WindowKind::Dialog));
    }

    fn owner(rect: Rect, class: &str, captioned: bool) -> Owner {
        Owner {
            rect,
            class: class.into(),
            captioned,
            visible: true,
        }
    }

    #[test]
    fn dialog_of_a_hidden_owner_is_a_toplevel() {
        // Inno Setup's "Select Setup Language": owned by Delphi's TApplication window, visible
        // but 0x0 (style 0x9CCA0000, ex 0x100), never announced.
        let r = |w, h| Rect { x: 0, y: 0, w, h };
        let lang = WinInfo {
            class: "TSelectLanguageForm".into(),
            style: 0x96C8_0000,
            ex_style: 0x0001_0101,
            owner: 1_835_370,
            rect: r(310, 170),
            exe: "guitar-pro-soundbank-full.tmp".into(),
            ..win()
        };
        let app = owner(r(0, 0), "TApplication", true);
        assert_eq!(
            classify_owned(&lang, Some(&app)),
            Some(WindowKind::Toplevel)
        );
        // A hidden (or cloaked) owner of any size.
        let parked = Owner {
            visible: false,
            ..owner(r(800, 600), "WindowsForms10.Window", true)
        };
        assert_eq!(
            classify_owned(&lang, Some(&parked)),
            Some(WindowKind::Toplevel)
        );
        // A shown owner keeps its dialog.
        let shown = owner(r(800, 600), "TWizardForm", true);
        assert_eq!(
            classify_owned(&lang, Some(&shown)),
            Some(WindowKind::Dialog)
        );
        // Uncaptioned popups (menus, tooltips) of a hidden owner stay attached, not toplevels.
        let tip = WinInfo {
            style: 0x9400_0000,
            ..lang
        };
        assert_eq!(
            classify_owned(&tip, Some(&app)),
            Some(WindowKind::OwnedPopup)
        );
    }

    #[test]
    fn large_owned_explorer_dialog_is_promoted_not_ignored() {
        let r = |w, h| Rect { x: 0, y: 0, w, h };
        let w = WinInfo {
            class: "#32770".into(),
            exe: "explorer.exe".into(),
            owner: 7,
            rect: r(800, 600),
            ..win()
        };
        let own = owner(r(800, 600), "Notepad", true);
        assert_eq!(classify_owned(&w, Some(&own)), Some(WindowKind::Toplevel));
        let big = Owner {
            rect: r(2000, 1500),
            ..own
        };
        assert_eq!(classify_owned(&w, Some(&big)), Some(WindowKind::Dialog));
        // Unowned explorer shell windows stay ignored.
        let shell = WinInfo { owner: 0, ..w };
        assert_eq!(classify_owned(&shell, None), None);
    }

    #[test]
    fn composition_companion_is_not_an_independent_toplevel() {
        // Chromium's owned widget window: the owner's class and caption, nearly the owner's size.
        let r = |w, h| Rect { x: 0, y: 0, w, h };
        let companion = WinInfo {
            class: "Chrome_WidgetWin_1".into(),
            exe: "msedge.exe".into(),
            owner: 7,
            rect: r(1582, 952),
            ..win()
        };
        let own = owner(r(1586, 954), "Chrome_WidgetWin_1", true);
        assert_eq!(
            classify_owned(&companion, Some(&own)),
            Some(WindowKind::Dialog)
        );
        // Another class, or the other caption state, is a window of its own.
        let other = owner(r(1586, 954), "#32770", true);
        assert_eq!(
            classify_owned(&companion, Some(&other)),
            Some(WindowKind::Toplevel)
        );
        let uncaptioned = owner(r(1586, 954), "Chrome_WidgetWin_1", false);
        assert_eq!(
            classify_owned(&companion, Some(&uncaptioned)),
            Some(WindowKind::Toplevel)
        );
    }

    #[test]
    fn degenerate_owned_windows_are_ignored() {
        // A composition child has no surface of its own, a 15 px helper nothing to show.
        let composed = WinInfo {
            owner: 7,
            ex_style: WS_EX_NOREDIRECTIONBITMAP,
            ..win()
        };
        assert_eq!(classify(&composed), None);
        for (w, h) in [(15, 600), (600, 15)] {
            let tiny = WinInfo {
                owner: 7,
                rect: Rect { x: 0, y: 0, w, h },
                ..win()
            };
            assert_eq!(classify(&tiny), None, "{w}x{h}");
        }
        // A tooltip: 37 px tall at 200% dpi, no caption.
        let tooltip = WinInfo {
            owner: 7,
            class: "tooltips_class32".into(),
            style: 0,
            rect: Rect {
                x: 0,
                y: 0,
                w: 246,
                h: 37,
            },
            ..win()
        };
        assert_eq!(classify(&tooltip), Some(WindowKind::OwnedPopup));
    }

    #[test]
    fn independent_toplevel_predicate() {
        let r = |w, h| Rect { x: 0, y: 0, w, h };
        assert!(is_independent_toplevel(r(800, 600), r(800, 600)));
        assert!(is_independent_toplevel(r(720, 540), r(800, 600)));
        assert!(!is_independent_toplevel(r(639, 600), r(100, 100)));
        assert!(!is_independent_toplevel(r(800, 479), r(100, 100)));
        assert!(!is_independent_toplevel(r(700, 500), r(800, 600)));
        // Degenerate owner: anything big enough qualifies.
        assert!(is_independent_toplevel(r(800, 600), r(0, 0)));
    }

    #[test]
    fn toplevel_core_window_ignored() {
        let w = WinInfo {
            class: "Windows.UI.Core.CoreWindow".into(),
            ..win()
        };
        assert_eq!(classify(&w), None);
    }

    #[test]
    fn invisible_ignored() {
        assert_eq!(
            classify(&WinInfo {
                visible: false,
                ..win()
            }),
            None
        );
    }

    #[test]
    fn unowned_tool_window_ignored() {
        assert_eq!(
            classify(&WinInfo {
                ex_style: WS_EX_TOOLWINDOW,
                ..win()
            }),
            None
        );
    }

    #[test]
    fn tiny_toplevel_ignored() {
        let rect = Rect {
            x: 0,
            y: 0,
            w: 63,
            h: 600,
        };
        assert_eq!(classify(&WinInfo { rect, ..win() }), None);
        let rect = Rect {
            x: 0,
            y: 0,
            w: 600,
            h: 63,
        };
        assert_eq!(classify(&WinInfo { rect, ..win() }), None);
    }

    #[test]
    fn owned_with_caption_is_dialog() {
        assert_eq!(
            classify(&WinInfo { owner: 7, ..win() }),
            Some(WindowKind::Dialog)
        );
    }

    #[test]
    fn owned_without_caption_is_popup() {
        // A classic menu: 222x309, owned by its app's window, no caption.
        let w = WinInfo {
            owner: 7,
            style: 0,
            class: "#32768".into(),
            rect: Rect {
                x: 0,
                y: 0,
                w: 222,
                h: 309,
            },
            ..win()
        };
        assert_eq!(classify(&w), Some(WindowKind::OwnedPopup));
    }

    #[test]
    fn combo_list_of_a_dialog_is_popup() {
        // A drop-down list as the agent sees it: a tool window of the dialog's thread, attributed
        // to the dialog, with the WS_CHILD of its desktop parent cleared.
        let w = WinInfo {
            owner: 7,
            style: 0x1480_8051,
            ex_style: WS_EX_TOOLWINDOW | 0x8,
            class: "ComboLBox".into(),
            rect: Rect {
                x: 436,
                y: 1104,
                w: 390,
                h: 226,
            },
            ..win()
        };
        assert_eq!(classify(&w), Some(WindowKind::OwnedPopup));
    }
}
