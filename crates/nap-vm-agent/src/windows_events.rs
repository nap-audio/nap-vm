//! Window tracking: SetWinEventHook on its own thread, classification, New/Changed/Gone events.
use std::collections::HashMap;
use std::sync::mpsc::Sender;
use std::sync::{LazyLock, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

use nap_vm_agent::classify::{
    Owner, WS_CAPTION, WS_CHILD, WinInfo, classify_owned, is_thread_popup, resizable,
};
use nap_vm_agent::track::{Action, Known, decide};
use nap_vm_proto::{GuestMsg, Rect, WindowKind};
use windows::Win32::Foundation::{CloseHandle, HWND, LPARAM, MAX_PATH, RECT};
use windows::Win32::Graphics::Dwm::{
    DWMWA_CLOAKED, DWMWA_EXTENDED_FRAME_BOUNDS, DwmGetWindowAttribute,
};
use windows::Win32::Storage::Packaging::Appx::GetApplicationUserModelId;
use windows::Win32::System::Threading::{
    OpenProcess, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION, QueryFullProcessImageNameW,
};
use windows::Win32::UI::Accessibility::{HWINEVENTHOOK, SetWinEventHook};
use windows::Win32::UI::HiDpi::{
    DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext,
};
use windows::Win32::UI::WindowsAndMessaging::*;
use windows::core::{BOOL, PWSTR};

struct Pending {
    id: u32,
    app: String,
    pid: Option<u32>,
    exe: Option<String>,
}

impl Pending {
    fn matches(&self, pid: u32) -> bool {
        self.pid == Some(pid)
            || self
                .exe
                .as_ref()
                .is_some_and(|e| !e.is_empty() && exe_path(pid).eq_ignore_ascii_case(e))
    }
}

#[derive(Default)]
struct State {
    sink: Option<Sender<GuestMsg>>,
    /// Windows already announced to the host, with the last reported title and rect.
    known: HashMap<u64, Known>,
    /// Announced toplevels with their (hosted) process.
    tops: HashMap<u64, u32>,
    /// Launches waiting for their window.
    pending: Vec<Pending>,
    next_launch: u32,
}

impl State {
    /// A toplevel appeared: completes the launches it satisfies.
    fn launched(&mut self, hwnd: u64, pid: u32) {
        let Some(sink) = self.sink.clone() else {
            return;
        };
        self.pending.retain(|p| {
            let hit = p.matches(pid);
            if hit {
                sink.send(GuestMsg::Launched {
                    app: p.app.clone(),
                    pid,
                    hwnd: Some(hwnd),
                })
                .ok();
            }
            !hit
        });
    }
}

const LAUNCH_TIMEOUT: Duration = Duration::from_secs(30);

static STATE: LazyLock<Mutex<State>> = LazyLock::new(Default::default);

fn state() -> MutexGuard<'static, State> {
    STATE.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Sends a `Log` to the host if connected; never blocks (the panic hook calls it, possibly from a
/// thread that panicked holding the state lock).
pub fn try_log(text: String) {
    if let Ok(st) = STATE.try_lock()
        && let Some(s) = &st.sink
    {
        s.send(GuestMsg::Log { text }).ok();
    }
}

pub fn init_dpi() {
    // Without this, coordinates are virtualized and rects are wrong at DPI > 100%.
    unsafe { SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2).ok() };
}

/// Connects (or with `None` disconnects) the event sink. On connect, announces all existing windows.
pub fn set_sink(sink: Option<Sender<GuestMsg>>) {
    let connect = sink.is_some();
    {
        let mut st = state();
        st.sink = sink;
        st.known.clear();
        st.tops.clear();
        st.pending.clear();
    }
    if connect {
        unsafe extern "system" fn each(h: HWND, _: LPARAM) -> BOOL {
            refresh(h);
            true.into()
        }
        // Owned windows enumerate before their owners; announcing an owner re-checks its
        // owned windows (see `refresh`).
        unsafe { EnumWindows(Some(each), LPARAM(0)).ok() };
    }
}

pub(crate) fn hwnd_id(h: HWND) -> u64 {
    h.0 as usize as u64
}

pub(crate) fn hwnd_from(id: u64) -> HWND {
    HWND(id as usize as *mut _)
}

pub(crate) fn rect(r: RECT) -> Rect {
    Rect {
        x: r.left,
        y: r.top,
        w: (r.right - r.left).max(0) as u32,
        h: (r.bottom - r.top).max(0) as u32,
    }
}

fn text(f: impl FnOnce(&mut [u16]) -> i32) -> String {
    let mut buf = [0u16; 512];
    let n = f(&mut buf).max(0) as usize;
    String::from_utf16_lossy(&buf[..n.min(buf.len())])
}

pub(crate) fn class_name(h: HWND) -> String {
    text(|b| unsafe { GetClassNameW(h, b) })
}

/// Full image path of a process; empty when it cannot be opened.
fn exe_path(pid: u32) -> String {
    unsafe {
        let Ok(p) = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) else {
            return String::new();
        };
        let mut buf = [0u16; MAX_PATH as usize];
        let mut len = buf.len() as u32;
        let ok =
            QueryFullProcessImageNameW(p, PROCESS_NAME_WIN32, PWSTR(buf.as_mut_ptr()), &mut len)
                .is_ok();
        CloseHandle(p).ok();
        if !ok {
            return String::new();
        }
        String::from_utf16_lossy(&buf[..len as usize])
    }
}

/// Lowercased image path and, for a packaged process, its AUMID: the host's app identity.
fn identity(pid: u32) -> (String, Option<String>) {
    let exe = exe_path(pid).to_lowercase();
    let aumid = unsafe {
        OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid)
            .ok()
            .and_then(|p| {
                let mut buf = [0u16; 256];
                let mut len = buf.len() as u32;
                let r = GetApplicationUserModelId(p, &mut len, Some(PWSTR(buf.as_mut_ptr())));
                CloseHandle(p).ok();
                // `len` counts the terminating NUL.
                (r.is_ok() && len > 1).then(|| String::from_utf16_lossy(&buf[..len as usize - 1]))
            })
    };
    (exe, aumid)
}

fn exe_name(pid: u32) -> String {
    exe_path(pid).rsplit('\\').next().unwrap_or("").to_string()
}

/// Process of the `Windows.UI.Core.CoreWindow` child of a UWP frame; `frame_pid` when none.
fn hosted_pid(frame: HWND, frame_pid: u32) -> u32 {
    struct Search {
        frame_pid: u32,
        found: u32,
    }
    unsafe extern "system" fn each(c: HWND, l: LPARAM) -> BOOL {
        let s = unsafe { &mut *(l.0 as *mut Search) };
        let mut pid = 0u32;
        unsafe { GetWindowThreadProcessId(c, Some(&mut pid)) };
        if pid != 0 && pid != s.frame_pid && class_name(c) == "Windows.UI.Core.CoreWindow" {
            s.found = pid;
            return false.into();
        }
        true.into()
    }
    let mut s = Search {
        frame_pid,
        found: 0,
    };
    // Stops early on a hit; the BOOL is not an error.
    let _ = unsafe { EnumChildWindows(Some(frame), Some(each), LPARAM(&mut s as *mut _ as isize)) };
    if s.found != 0 { s.found } else { frame_pid }
}

/// Visible frame rect (no invisible resize borders); origins may be negative.
pub(crate) fn visible_rect(h: HWND) -> Rect {
    let mut r = RECT::default();
    let dwm = unsafe {
        DwmGetWindowAttribute(
            h,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            &mut r as *mut _ as *mut _,
            size_of::<RECT>() as u32,
        )
    };
    if dwm.is_err() {
        unsafe { GetWindowRect(h, &mut r).ok() };
    }
    rect(r)
}

/// Whether `h` is a menu/tooltip/combo list/XAML popup or a JUCE/Qt tool window of its UI thread.
pub(crate) fn thread_popup(h: HWND) -> bool {
    is_thread_popup(&class_name(h), unsafe { GetWindowLongW(h, GWL_EXSTYLE) }
        as u32)
}

/// The announced window a thread popup `h` (see [`thread_popup`]) belongs to: the menu owner or
/// the active window of its UI thread when announced, else an announced toplevel on that thread.
/// A combo list or a context menu of a dialog belongs to the dialog: attached to the toplevel
/// under it, the host would draw it beneath the dialog.
fn popup_owner(h: HWND, known: &HashMap<u64, Known>, tops: &HashMap<u64, u32>) -> Option<HWND> {
    if !thread_popup(h) {
        return None;
    }
    let thread = unsafe { GetWindowThreadProcessId(h, None) };
    let on_thread = |t: HWND| t != h && unsafe { GetWindowThreadProcessId(t, None) } == thread;
    let mut gti = GUITHREADINFO {
        cbSize: size_of::<GUITHREADINFO>() as u32,
        ..Default::default()
    };
    // Left zeroed (no window) when the query fails.
    unsafe { GetGUIThreadInfo(thread, &mut gti) }.ok();
    [gti.hwndMenuOwner, gti.hwndActive]
        .into_iter()
        .find(|&t| known.contains_key(&hwnd_id(t)) && on_thread(t))
        .or_else(|| tops.keys().map(|&t| hwnd_from(t)).find(|&t| on_thread(t)))
}

struct Info {
    pid: u32,
    owner: Option<u64>,
    class: String,
    title: String,
    rect: Rect,
    kind: Option<WindowKind>,
    /// The user can resize this window (it has a thick frame).
    resizable: bool,
}

/// Restored rect of a (minimized) window; the live iconic rect is bogus.
fn normal_rect(h: HWND) -> Option<Rect> {
    let mut p = WINDOWPLACEMENT {
        length: size_of::<WINDOWPLACEMENT>() as u32,
        ..Default::default()
    };
    unsafe { GetWindowPlacement(h, &mut p).ok()? };
    Some(rect(p.rcNormalPosition))
}

fn current_rect(h: HWND) -> Rect {
    if unsafe { IsIconic(h).as_bool() } {
        normal_rect(h).unwrap_or_else(|| visible_rect(h))
    } else {
        visible_rect(h)
    }
}

/// Visible and not cloaked by DWM.
fn shown(h: HWND) -> bool {
    let mut cloaked = 0u32;
    unsafe {
        DwmGetWindowAttribute(h, DWMWA_CLOAKED, &mut cloaked as *mut _ as *mut _, 4).ok();
        IsWindowVisible(h).as_bool() && cloaked == 0
    }
}

/// What classification needs to know about the owner of an owned window.
fn owner_of(h: HWND) -> Owner {
    let style = unsafe { GetWindowLongW(h, GWL_STYLE) } as u32;
    Owner {
        rect: current_rect(h),
        class: class_name(h),
        captioned: style & WS_CAPTION == WS_CAPTION,
        visible: shown(h),
    }
}

/// Queries and classifies `h`. A minimized window uses `known_rect` (or, when unknown, its
/// restored placement rect) instead of the live iconic rect.
fn query(h: HWND, minimized: bool, known_rect: Option<Rect>, st: &State) -> Info {
    unsafe {
        let mut pid = 0u32;
        GetWindowThreadProcessId(h, Some(&mut pid));
        let class = class_name(h);
        // UWP: the frame is hosted by ApplicationFrameHost; attribute it to the app's process.
        if class == "ApplicationFrameWindow" {
            pid = hosted_pid(h, pid);
        }
        let owner_hwnd = GetWindow(h, GW_OWNER)
            .ok()
            .filter(|o| !o.0.is_null())
            .or_else(|| popup_owner(h, &st.known, &st.tops));
        let title = text(|b| GetWindowTextW(h, b));
        let rect = if minimized {
            known_rect
                .or_else(|| normal_rect(h))
                .unwrap_or_else(|| visible_rect(h))
        } else {
            visible_rect(h)
        };
        let mut style = GetWindowLongW(h, GWL_STYLE) as u32;
        // A child of the desktop is a top-level window all the same: a combo box's drop-down list
        // is one (a simple combo box's list is a real child, of the combo box).
        if GetAncestor(h, GA_PARENT) == GetDesktopWindow() {
            style &= !WS_CHILD;
        }
        let visible = shown(h);
        // The process image is only consulted for windows that can still be kept.
        let exe = if visible && style & WS_CHILD == 0 {
            exe_name(pid)
        } else {
            String::new()
        };
        let info = WinInfo {
            class: class.clone(),
            style,
            ex_style: GetWindowLongW(h, GWL_EXSTYLE) as u32,
            owner: owner_hwnd.map_or(0, hwnd_id),
            visible,
            rect,
            exe,
        };
        // Classified with the real owner; a large owned window covering its owner is promoted
        // to a toplevel and then announced without owner.
        let kind = classify_owned(&info, owner_hwnd.map(owner_of).as_ref());
        let owner = if kind == Some(WindowKind::Toplevel) {
            None
        } else {
            owner_hwnd.map(hwnd_id)
        };
        Info {
            pid,
            owner,
            class,
            title,
            rect,
            kind,
            resizable: resizable(style),
        }
    }
}

/// Brings the host's view of `h` up to date; a newly announced window triggers a refresh of
/// the windows it owns (they may have been skipped while their owner was unknown).
fn refresh(h: HWND) {
    if !refresh_one(h) {
        return;
    }
    unsafe extern "system" fn owned_by(c: HWND, id: LPARAM) -> BOOL {
        let owner = unsafe { GetWindow(c, GW_OWNER) }.map(hwnd_id).unwrap_or(0);
        if owner == id.0 as u64 {
            refresh(c);
        }
        true.into()
    }
    unsafe { EnumWindows(Some(owned_by), LPARAM(hwnd_id(h) as isize)).ok() };
}

/// Returns true when `h` was newly announced.
fn refresh_one(h: HWND) -> bool {
    let id = hwnd_id(h);
    // The lock spans snapshot, query and send so that a racing connect-time enumeration
    // cannot announce a window the hook has just seen disappear.
    let mut st = state();
    if st.sink.is_none() {
        return false;
    }
    let minimized = unsafe { IsIconic(h).as_bool() };
    let known = st.known.get(&id).cloned();
    let i = query(h, minimized, known.as_ref().map(|k| k.rect), &st);
    let owner_known = i.owner.is_none_or(|o| st.known.contains_key(&o));
    let mut is_new = false;
    let mut toplevel_pid = None;
    let action = decide(
        i.kind,
        known.as_ref(),
        minimized,
        owner_known,
        &i.title,
        i.rect,
    );
    if matches!(action, Action::New(_) | Action::Changed { .. }) {
        st.known.insert(
            id,
            Known {
                title: i.title.clone(),
                rect: i.rect,
                minimized,
            },
        );
    }
    let msg = match action {
        Action::Nothing => None,
        Action::New(kind) => {
            is_new = true;
            if kind == WindowKind::Toplevel {
                st.tops.insert(id, i.pid);
                toplevel_pid = Some(i.pid);
            }
            let (exe, aumid) = identity(i.pid);
            Some(GuestMsg::WindowNew {
                exe,
                aumid,
                hwnd: id,
                pid: i.pid,
                owner: i.owner,
                class: i.class,
                title: i.title,
                rect: i.rect,
                kind,
                minimized,
                resizable: i.resizable,
            })
        }
        Action::Changed {
            title,
            rect,
            minimized,
        } => Some(GuestMsg::WindowChanged {
            hwnd: id,
            title,
            rect,
            minimized,
        }),
        Action::Gone => {
            st.known.remove(&id);
            st.tops.remove(&id);
            Some(GuestMsg::WindowGone { hwnd: id })
        }
    };
    if let Some(m) = msg {
        st.sink.as_ref().unwrap().send(m).ok();
    }
    if let Some(pid) = toplevel_pid {
        st.launched(id, pid);
    }
    is_new
}

fn gone(h: HWND) {
    let id = hwnd_id(h);
    let mut st = state();
    st.tops.remove(&id);
    if st.known.remove(&id).is_some()
        && let Some(s) = &st.sink
    {
        s.send(GuestMsg::WindowGone { hwnd: id }).ok();
    }
}

/// Reports a launch: now when `pid` is given and an existing toplevel of it/its exe is already
/// announced (returns `None`), otherwise as soon as a matching toplevel appears (`Launched{hwnd: None}` after
/// 30 s); `Some(id)` identifies the pending entry.
pub fn expect_launch(app: String, pid: Option<u32>, exe: Option<String>) -> Option<u32> {
    // A packaged app's window often belongs to another process than the activated one (the
    // same image, re-executed); the image path still identifies it.
    let exe = exe.or_else(|| pid.map(exe_path));
    let mut st = state();
    let sink = st.sink.clone()?;
    let p = Pending {
        id: st.next_launch,
        app,
        pid,
        exe,
    };
    st.next_launch += 1;
    // Only pid launches (packaged apps) reuse an open window; an exe launch starts a new process.
    let existing = pid.and_then(|_| {
        st.tops
            .iter()
            .find(|(_, wpid)| p.matches(**wpid))
            .map(|(&h, &wpid)| (h, wpid))
    });
    if let Some((hwnd, wpid)) = existing {
        sink.send(GuestMsg::Launched {
            app: p.app,
            pid: wpid,
            hwnd: Some(hwnd),
        })
        .ok();
        return None;
    }
    let id = p.id;
    st.pending.push(p);
    drop(st);
    std::thread::spawn(move || {
        std::thread::sleep(LAUNCH_TIMEOUT);
        let mut st = state();
        if let Some(i) = st.pending.iter().position(|p| p.id == id) {
            let p = st.pending.remove(i);
            if let Some(s) = &st.sink {
                s.send(GuestMsg::Launched {
                    app: p.app,
                    pid: p.pid.unwrap_or(0),
                    hwnd: None,
                })
                .ok();
            }
        }
    });
    Some(id)
}

/// The started process of a pending launch: reported with the timeout, and it matches too.
pub fn set_launch_pid(id: u32, pid: u32) {
    if let Some(p) = state().pending.iter_mut().find(|p| p.id == id) {
        p.pid = Some(pid);
    }
}

/// Forgets a pending launch (its start failed; the caller reports the failure itself).
pub fn cancel_launch(id: u32) {
    state().pending.retain(|p| p.id != id);
}

unsafe extern "system" fn on_event(
    _: HWINEVENTHOOK,
    event: u32,
    h: HWND,
    id_object: i32,
    id_child: i32,
    _: u32,
    _: u32,
) {
    // Only events about the window itself.
    if h.0.is_null() || id_object != OBJID_WINDOW.0 || id_child != 0 {
        return;
    }
    if event == EVENT_OBJECT_DESTROY {
        gone(h);
    } else {
        refresh(h);
    }
}

/// Registers the hooks and pumps messages forever; run on a dedicated thread.
pub fn run_hook_thread() {
    unsafe {
        let flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS;
        // foreground; destroy/show/hide; location/name change; cloak/uncloak
        for (lo, hi) in [
            (EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND),
            (EVENT_OBJECT_DESTROY, EVENT_OBJECT_HIDE),
            (EVENT_OBJECT_LOCATIONCHANGE, EVENT_OBJECT_NAMECHANGE),
            (EVENT_OBJECT_CLOAKED, EVENT_OBJECT_UNCLOAKED),
        ] {
            SetWinEventHook(lo, hi, None, Some(on_event), 0, 0, flags);
        }
        let mut msg = MSG::default();
        while GetMessageW(&mut msg, None, 0, 0).as_bool() {
            DispatchMessageW(&msg);
        }
    }
}
