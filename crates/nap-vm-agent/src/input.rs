//! Input injection: `SendInput` for pointer/keys, window focus and close.
use crate::windows_events::{class_name, hwnd_from, hwnd_id, thread_popup};
use nap_vm_agent::geom::abs_coord;
use nap_vm_agent::held::Held;
use nap_vm_agent::hittest::{
    ClickFilter, CloseAction, IDNO, activation_target, close_action, forward_click, must_raise,
    needs_activation,
};
use windows::Win32::Foundation::{HWND, LPARAM, POINT, WPARAM};
use windows::Win32::UI::Input::KeyboardAndMouse::*;
use windows::Win32::UI::WindowsAndMessaging::*;

fn send(inputs: &[INPUT]) {
    if !inputs.is_empty() {
        unsafe { SendInput(inputs, size_of::<INPUT>() as i32) };
    }
}

fn mouse(dx: i32, dy: i32, data: u32, flags: MOUSE_EVENT_FLAGS) -> INPUT {
    INPUT {
        r#type: INPUT_MOUSE,
        Anonymous: INPUT_0 {
            mi: MOUSEINPUT {
                dx,
                dy,
                mouseData: data,
                dwFlags: flags,
                time: 0,
                dwExtraInfo: 0,
            },
        },
    }
}

fn key(vk: u16, scan: u16, flags: KEYBD_EVENT_FLAGS) -> INPUT {
    INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: VIRTUAL_KEY(vk),
                wScan: scan,
                dwFlags: flags,
                time: 0,
                dwExtraInfo: 0,
            },
        },
    }
}

/// Root window under the screen point `(x, y)`.
fn root_at(x: i32, y: i32) -> Option<HWND> {
    let w = unsafe { WindowFromPoint(POINT { x, y }) };
    let root = unsafe { GetAncestor(w, GA_ROOT) };
    (!root.0.is_null()).then_some(root)
}

/// `WM_NCHITTEST` code at a screen point. Fails open as HTCLIENT when the app is hung, so input
/// stays usable and a frozen app cannot stall the agent.
fn hit_test(hwnd: HWND, x: i32, y: i32) -> u32 {
    // Signed screen coordinates packed into LPARAM.
    let packed = (x & 0xffff) | ((y & 0xffff) << 16);
    let mut result = 0usize;
    let sent = unsafe {
        SendMessageTimeoutW(
            hwnd,
            WM_NCHITTEST,
            WPARAM(0),
            LPARAM(packed as isize),
            SMTO_ABORTIFHUNG,
            75,
            Some(&mut result),
        )
    };
    if sent.0 == 0 { 1 } else { result as u32 }
}

/// The last active popup of a disabled window (its modal), or 0.
fn modal_of(h: HWND) -> (bool, u64) {
    let enabled = unsafe { IsWindowEnabled(h) }.as_bool();
    (
        enabled,
        if enabled {
            0
        } else {
            hwnd_id(unsafe { GetLastActivePopup(h) })
        },
    )
}

/// Activates `root` unless the foreground window already stands for it (see [`needs_activation`]).
/// A disabled `root` has a modal up, which is activated instead: the owner takes no input.
fn activate_family(root: HWND) {
    let (enabled, popup) = modal_of(root);
    let root = hwnd_from(activation_target(hwnd_id(root), enabled, popup));
    let fg = unsafe { GetForegroundWindow() };
    let thread = |h: HWND| unsafe { GetWindowThreadProcessId(h, None) };
    let family = std::iter::successors((!fg.0.is_null()).then_some(fg), |&h| {
        unsafe { GetWindow(h, GW_OWNER) }
            .ok()
            .filter(|o| !o.0.is_null())
    });
    if needs_activation(hwnd_id(root), thread(root), thread(fg), family.map(hwnd_id)) {
        unsafe { SetForegroundWindow(root).ok().ok() };
    }
}

/// Makes `want`, the window whose host surface was clicked, the guest's root window at `(x, y)`
/// (see [`must_raise`]). False when it still is not: the click would land on a window the user
/// does not see there. A popup is never activated (that ends its thread's menu loop), and
/// activation reorders the guest asynchronously, so the point is polled briefly.
fn raise_for_click(want: u64, x: i32, y: i32) -> bool {
    let thread = |h: HWND| unsafe { GetWindowThreadProcessId(h, None) };
    let w = hwnd_from(want);
    let under = root_at(x, y);
    let popup = under.is_some_and(|u| thread(u) == thread(w) && thread_popup(u));
    if !must_raise(want, under.map_or(0, hwnd_id), popup) {
        return true;
    }
    if !thread_popup(w) {
        let (enabled, modal) = modal_of(w);
        let target = hwnd_from(activation_target(want, enabled, modal));
        unsafe { SetForegroundWindow(target).ok().ok() };
    }
    for _ in 0..20 {
        if root_at(x, y).map(hwnd_id) == Some(want) {
            return true;
        }
        std::thread::sleep(std::time::Duration::from_millis(5));
    }
    false
}

#[derive(Default)]
pub struct Input {
    pos: (i32, i32),
    filter: ClickFilter,
    /// Window each button went down on, so its up matches even when the pointer has moved.
    down_on: [u64; 6],
    held: Held,
}

impl Drop for Input {
    /// The connection ended: release whatever the host still held down.
    fn drop(&mut self) {
        let (keys, buttons) = self.held.drain();
        let mut v: Vec<INPUT> = keys
            .into_iter()
            .map(|(sc, ext)| key_input(sc, ext, false))
            .collect();
        for b in buttons {
            if let Some((flag, data)) = button_flag(b, false) {
                v.push(mouse(0, 0, data, flag));
            }
        }
        send(&v);
    }
}

/// `(flag, mouseData)` of a button transition; `button`: 1 left, 2 right, 3 middle, 4 x1, 5 x2.
fn button_flag(button: u8, down: bool) -> Option<(MOUSE_EVENT_FLAGS, u32)> {
    Some(match (button, down) {
        (1, true) => (MOUSEEVENTF_LEFTDOWN, 0),
        (1, false) => (MOUSEEVENTF_LEFTUP, 0),
        (2, true) => (MOUSEEVENTF_RIGHTDOWN, 0),
        (2, false) => (MOUSEEVENTF_RIGHTUP, 0),
        (3, true) => (MOUSEEVENTF_MIDDLEDOWN, 0),
        (3, false) => (MOUSEEVENTF_MIDDLEUP, 0),
        (4 | 5, d) => (
            if d {
                MOUSEEVENTF_XDOWN
            } else {
                MOUSEEVENTF_XUP
            },
            u32::from(button - 3),
        ),
        _ => return None,
    })
}

fn key_input(scancode: u16, extended: bool, down: bool) -> INPUT {
    let mut flags = KEYEVENTF_SCANCODE;
    if extended {
        flags |= KEYEVENTF_EXTENDEDKEY;
    }
    if !down {
        flags |= KEYEVENTF_KEYUP;
    }
    key(0, scancode, flags)
}

/// Runs input on its own thread, in order: a click that waits for the guest to raise a window
/// must not stall the rest of the protocol. Dropping it (connection end) releases held input.
type Job = Box<dyn FnOnce(&mut Input) + Send>;

pub struct InputWorker(std::sync::mpsc::Sender<Job>);

impl InputWorker {
    pub fn new() -> InputWorker {
        let (tx, rx) = std::sync::mpsc::channel::<Job>();
        std::thread::spawn(move || {
            let mut input = Input::default();
            for f in rx {
                f(&mut input);
            }
        });
        InputWorker(tx)
    }

    pub fn run(&self, f: impl FnOnce(&mut Input) + Send + 'static) {
        self.0.send(Box::new(f)).ok();
    }
}

impl Input {
    pub fn pointer(&mut self, x: i32, y: i32) {
        self.pos = (x, y);
        let (ox, oy, w, h) = unsafe {
            (
                GetSystemMetrics(SM_XVIRTUALSCREEN),
                GetSystemMetrics(SM_YVIRTUALSCREEN),
                GetSystemMetrics(SM_CXVIRTUALSCREEN),
                GetSystemMetrics(SM_CYVIRTUALSCREEN),
            )
        };
        // NOCOALESCE: Windows must not drop intermediate moves while an app is busy, or a
        // curved stroke collapses to a straight segment.
        send(&[mouse(
            abs_coord(x, ox, w),
            abs_coord(y, oy, h),
            0,
            MOUSEEVENTF_MOVE
                | MOUSEEVENTF_MOVE_NOCOALESCE
                | MOUSEEVENTF_VIRTUALDESK
                | MOUSEEVENTF_ABSOLUTE,
        )]);
    }

    /// `button`: 1 left, 2 right, 3 middle, 4 x1, 5 x2. `want`: the window the host clicked.
    pub fn button(&mut self, button: u8, down: bool, want: u64) {
        let Some((flag, data)) = button_flag(button, down) else {
            return;
        };
        let (x, y) = self.pos;
        let forward = if down {
            let landed = raise_for_click(want, x, y);
            let root = root_at(x, y);
            let id = root.map_or(0, hwnd_id);
            self.down_on[button as usize] = id;
            let hit = match root {
                Some(root) if landed => {
                    let hit = hit_test(root, x, y);
                    // Blocked clicks (borders, min/max) still focus the window.
                    activate_family(root);
                    hit
                }
                _ => 1,
            };
            self.filter.down(id, button, landed && forward_click(hit))
        } else {
            self.filter.up(self.down_on[button as usize], button)
        };
        if forward {
            self.held.button(button, down);
            send(&[mouse(0, 0, data, flag)]);
        }
    }

    pub fn key(&mut self, scancode: u16, extended: bool, down: bool) {
        self.held.key(scancode, extended, down);
        send(&[key_input(scancode, extended, down)]);
    }

    /// `dx`/`dy` in `WHEEL_DELTA` units; +dy scrolls up, +dx right.
    pub fn wheel(&mut self, dx: i32, dy: i32) {
        let mut v = Vec::with_capacity(2);
        if dy != 0 {
            v.push(mouse(0, 0, dy as u32, MOUSEEVENTF_WHEEL));
        }
        if dx != 0 {
            v.push(mouse(0, 0, dx as u32, MOUSEEVENTF_HWHEEL));
        }
        send(&v);
    }
}

/// Types `s` as Unicode (VK_PACKET), one down/up per UTF-16 unit, whatever the guest layout.
pub fn text(s: &str) {
    let up = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP;
    let v: Vec<INPUT> = s
        .encode_utf16()
        .flat_map(|u| [key(0, u, KEYEVENTF_UNICODE), key(0, u, up)])
        .collect();
    send(&v);
}

/// Caps Lock and Num Lock as the guest has them. A toggle key reports its state in the low bit of
/// `GetKeyState`, which is not tied to the calling thread's key queue.
pub fn locks() -> (bool, bool) {
    unsafe {
        (
            GetKeyState(VK_CAPITAL.0 as i32) & 1 != 0,
            GetKeyState(VK_NUMLOCK.0 as i32) & 1 != 0,
        )
    }
}

/// Posted only: a hung app must not stall the network loop.
pub fn close(hwnd: u64) {
    let h = hwnd_from(hwnd);
    let (enabled, popup) = modal_of(h);
    let item = |id| unsafe { GetDlgItem(Some(h), id) }.ok();
    let dialog = (
        class_name(h) == "#32770",
        item(2).is_some(),
        item(IDNO).is_some(),
    );
    unsafe {
        match close_action(hwnd, enabled, popup, dialog) {
            CloseAction::Post => {
                PostMessageW(Some(h), WM_CLOSE, WPARAM(0), LPARAM(0)).ok();
            }
            CloseAction::Attention(p) => {
                let p = hwnd_from(p);
                SetForegroundWindow(p).ok().ok();
                let _ = FlashWindowEx(&FLASHWINFO {
                    cbSize: size_of::<FLASHWINFO>() as u32,
                    hwnd: p,
                    dwFlags: FLASHW_ALL,
                    uCount: 3,
                    dwTimeout: 0,
                });
            }
        }
    }
}

pub fn focus(hwnd: u64) {
    let h = hwnd_from(hwnd);
    unsafe {
        if IsIconic(h).as_bool() {
            // Async: a hung app must not stall the network loop.
            ShowWindowAsync(h, SW_RESTORE).ok().ok();
        }
        SetForegroundWindow(h).ok().ok();
    }
}
