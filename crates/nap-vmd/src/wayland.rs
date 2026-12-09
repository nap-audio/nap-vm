//! The presenter: one `xdg_toplevel` per guest toplevel/dialog, owned popups as `xdg_popup`s,
//! window buffers as `wl_buffer`s in a `wl_shm_pool` over the shared heap file (no copies).
use std::collections::{BTreeSet, HashMap, HashSet};
use std::fs::File;
use std::io::{self, Read, Write};
use std::os::fd::{AsFd, OwnedFd};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, LazyLock};
use std::time::{Duration, Instant};

use nap_vm_proto::{
    BUILD_ID, DisplayMode, GuestMsg, HostMsg, MIME_PATHS, PROTO_VERSION, Rect, SHM_SIZE, WinState,
    WindowKind, write_msg,
};
use serde_json::json;
use smithay_client_toolkit::compositor::{CompositorHandler, CompositorState};
use smithay_client_toolkit::data_device_manager::data_device::{DataDevice, DataDeviceHandler};
use smithay_client_toolkit::data_device_manager::data_offer::{DataOfferHandler, DragOffer};
use smithay_client_toolkit::data_device_manager::data_source::{
    CopyPasteSource, DataSourceHandler,
};
use smithay_client_toolkit::data_device_manager::{DataDeviceManagerState, WritePipe};
use smithay_client_toolkit::output::{OutputHandler, OutputState};
use smithay_client_toolkit::reexports::calloop::generic::Generic;
use smithay_client_toolkit::reexports::calloop::timer::{TimeoutAction, Timer};
use smithay_client_toolkit::reexports::calloop::{
    EventLoop, Interest, LoopHandle, LoopSignal, Mode, PostAction, RegistrationToken, channel,
};
use smithay_client_toolkit::reexports::calloop_wayland_source::WaylandSource;
use smithay_client_toolkit::reexports::client::globals::registry_queue_init;
use smithay_client_toolkit::reexports::client::protocol::{
    wl_buffer::{self, WlBuffer},
    wl_callback::WlCallback,
    wl_data_device::WlDataDevice,
    wl_data_device_manager::DndAction,
    wl_data_source::WlDataSource,
    wl_output, wl_seat, wl_shm,
    wl_shm_pool::{self, WlShmPool},
    wl_surface::WlSurface,
};
use smithay_client_toolkit::reexports::client::{
    Connection, Dispatch, Proxy, QueueHandle, backend::ObjectId,
};
use smithay_client_toolkit::reexports::protocols::wp::viewporter::client::{
    wp_viewport::{self, WpViewport},
    wp_viewporter::WpViewporter,
};
use smithay_client_toolkit::reexports::protocols::xdg::shell::client::xdg_positioner::{
    Anchor, Gravity,
};
use smithay_client_toolkit::reexports::protocols::xdg::shell::client::xdg_surface;
use smithay_client_toolkit::registry::{ProvidesRegistryState, RegistryState, SimpleGlobal};
use smithay_client_toolkit::seat::{Capability, SeatHandler, SeatState};
use smithay_client_toolkit::shell::WaylandSurface;
use smithay_client_toolkit::shell::xdg::popup::{
    ConfigureKind, Popup, PopupConfigure, PopupHandler,
};
use smithay_client_toolkit::shell::xdg::window::{
    Window, WindowConfigure, WindowDecorations, WindowHandler,
};
use smithay_client_toolkit::shell::xdg::{XdgPositioner, XdgShell, XdgSurface};
use smithay_client_toolkit::shm::{Shm, ShmHandler};
use smithay_client_toolkit::{
    delegate_compositor, delegate_data_device, delegate_output, delegate_pointer,
    delegate_registry, delegate_seat, delegate_shm, delegate_simple, delegate_xdg_popup,
    delegate_xdg_shell, delegate_xdg_window, registry_handlers,
};

use crate::apps;
use crate::bg::{Bg, Done};
use crate::ctl::{self, Client, ClipSync, Req, Waiters};
use crate::cursor::Cursor;
use crate::hypr::{self, HyprEvent};
use crate::input::{Locks, Motion, Pressed, lock_taps, repeats};
use crate::keymap::{Out, Xkb};
use crate::link::{self, LinkEvent};
use crate::qmp;
use crate::session::{Retired, Sessions};
use crate::share::{self, Share};
use crate::sleep;
use crate::theme;

/// Selection mime types for text, in order of preference.
const CLIP_MIMES: [&str; 2] = ["text/plain;charset=utf-8", "UTF8_STRING"];
/// Bytes read from a host selection (1 Mi chars are at most 4 MiB of UTF-8).
const CLIP_MAX_BYTES: usize = 4 << 20;
/// Files: host side of `MIME_PATHS` (Nautilus also reads its own format).
const URI_LIST: &str = "text/uri-list";
const GNOME_FILES: &str = "x-special/gnome-copied-files";
const PNG: &str = "image/png";
/// Largest PNG synced either way.
const CLIP_MAX_IMAGE: usize = 16 << 20;
/// How long a frame of another size is refused after the host asked the guest for a size: the guest
/// needs a moment to resize to it, and committing the frame in between would ack the configure and
/// let the compositor show the old picture stretched.
const PLACE_GRACE: Duration = Duration::from_millis(300);
/// A balloon request QEMU refused is tried again after this.
const RAM_RETRY: Duration = Duration::from_secs(5);
/// Longest a coalesced pointer position waits: it is sent on this timer (or at a host frame
/// callback, whichever comes first), never only on a callback a surface may not get.
const MOTION_TICK: Duration = Duration::from_millis(2);
/// How long a commit waits for the frame callback the previous one asked for. A visible surface
/// answers within one vblank; one the compositor is not showing (another workspace, minimized)
/// sends none at all, and the held frame is committed on a timer at this deadline.
const FRAME_WAIT: Duration = Duration::from_millis(16);

/// `NAP_VM_TRACE` set: one log line per surface attach, commit and popup placement. Hyprland lists
/// no popups, so this is how a headless check sees what the compositor was handed.
static TRACE: LazyLock<bool> = LazyLock::new(|| std::env::var_os("NAP_VM_TRACE").is_some());

macro_rules! trace {
    ($($a:tt)*) => {
        if *TRACE {
            eprintln!("nap-vmd: trace {}", format_args!($($a)*));
        }
    };
}

/// Guest pixels as host logical pixels (at least one), rounded up: an odd size at scale 2 is shown
/// padded by a pixel (see [`align`]), never cropped.
fn logical_px(px: u32, scale: f64) -> u32 {
    (f64::from(px) / scale - 1e-6).ceil().max(1.0) as u32
}

/// Multiple the buffers of a window at `scale` are padded to: whole logical pixels, so the
/// compositor samples them 1:1. A fractional scale resamples anyway (1: no padding).
fn align(scale: f64) -> u32 {
    if scale >= 1.0 && scale.fract() == 0.0 {
        scale as u32
    } else {
        1
    }
}

/// Tells the compositor a window's size is fixed at its own: Hyprland floats (and centres) a
/// window whose minimum is its maximum instead of tiling and stretching it.
fn set_fixed_size(win: &Window, scale: f64, (w, h): (u32, u32)) {
    let size = (logical_px(w, scale), logical_px(h, scale));
    win.set_min_size(Some(size));
    win.set_max_size(Some(size));
}

/// Offset of popup `rect` (guest pixels) from its owner `parent`, in the owner's logical pixels.
fn popup_offset(parent: &Win, rect: Rect) -> (i32, i32) {
    (
        parent.logical_delta(rect.x - parent.rect.x),
        parent.logical_delta(rect.y - parent.rect.y),
    )
}

/// Damage rect `r` of a `size` frame, grown over the edge padding it touches: the agent repeats
/// the last column/row there.
fn pad_damage(r: Rect, size: (u32, u32), pad: (u32, u32)) -> Rect {
    let grow = |at: i32, len: u32, edge: u32, p: u32| {
        len + if at + len as i32 == edge as i32 { p } else { 0 }
    };
    Rect {
        w: grow(r.x, r.w, size.0, pad.0),
        h: grow(r.y, r.h, size.1, pad.1),
        ..r
    }
}

/// A surface-local pointer position on the surface showing guest rect `rect` at `scale`, in guest
/// desktop pixels. The buffer shows the guest window at its real rect (which the agent may have
/// clamped away from the `Place` target); a popup's surface is its own, at its own rect.
fn to_guest(rect: Rect, scale: f64, (x, y): (f64, f64)) -> (i32, i32) {
    (
        rect.x + (x * scale).round() as i32,
        rect.y + (y * scale).round() as i32,
    )
}

/// Userdata of every window `wl_buffer`.
pub struct BufData {
    hwnd: u64,
    buf: usize,
    serial: u32,
}

/// Commit scheduling of one window surface: the frame callback the last commit asked for, and the
/// frame attached to the surface whose own commit waits for it.
#[derive(Debug)]
struct Frame<C> {
    /// `(callback, requested at)`; a surface that is not being presented sends none, and the
    /// commit then happens without waiting.
    cb: Option<(C, Instant)>,
    /// `(buf, serial)` of the frame attached but not committed; superseded by a newer one (which
    /// then owns the commit) or committed by the callback.
    armed: Option<(usize, u32)>,
}

impl<C> Default for Frame<C> {
    fn default() -> Self {
        Self {
            cb: None,
            armed: None,
        }
    }
}

impl<C> Frame<C> {
    /// A frame was attached. Returns the buffer it supersedes (attached but never committed, so
    /// the compositor will never release it) and, when the commit waits for the callback, the
    /// deadline after which [`Frame::lost`] commits it without one.
    fn arrived(
        &mut self,
        buf: usize,
        serial: u32,
        now: Instant,
    ) -> (Option<(usize, u32)>, Option<Instant>) {
        let wait = self
            .cb
            .as_ref()
            .map(|(_, at)| *at + FRAME_WAIT)
            .filter(|deadline| now < *deadline);
        let stale = self.armed.replace((buf, serial));
        if wait.is_none() {
            // Committed right away: nothing is holding a buffer.
            self.armed = None;
            return (stale, None);
        }
        (stale.filter(|s| *s != (buf, serial)), wait)
    }

    /// The callback fired: true when a frame was waiting for it and owns the commit now.
    fn fired(&mut self) -> bool {
        self.cb = None;
        self.armed.take().is_some()
    }

    /// A `deadline` from [`Frame::arrived`] passed: true when a frame still waits for that same
    /// callback (the surface is not presented) and owns the commit now. The callback stays
    /// owed, so later frames do not wait for it again.
    fn lost(&mut self, deadline: Instant) -> bool {
        self.cb
            .as_ref()
            .is_some_and(|(_, at)| *at + FRAME_WAIT == deadline)
            && self.armed.take().is_some()
    }
}

enum Role {
    Top(Window),
    /// An owned popup (menu, tooltip, combo list) as an `xdg_popup` of its owner, without a grab:
    /// Hyprland squeezes a subsurface that reaches past its window into the window's box, and only
    /// a popup is drawn (and hit) outside it.
    Popup(Popup),
}

impl Role {
    fn xdg_surface(&self) -> &xdg_surface::XdgSurface {
        match self {
            Role::Top(w) => w.xdg_surface(),
            Role::Popup(p) => p.xdg_surface(),
        }
    }
}

/// A frame that arrived before the first `xdg_surface.configure`.
struct Pending {
    buf: usize,
    serial: u32,
    size: (u32, u32),
    damage: Vec<Rect>,
}

struct Win {
    owner: Option<u64>,
    rect: Rect,
    surface: WlSurface,
    viewport: WpViewport,
    role: Role,
    format: wl_shm::Format,
    bufs: HashMap<(u32, usize), WlBuffer>,
    configured: bool,
    pending: Option<Pending>,
    /// Guest position of the tile (last `Place`) and its size in guest pixels.
    origin: (i32, i32),
    /// Guest size the host asked the guest for; `(0, 0)` until the first `configure`.
    placed: (u32, u32),
    /// When that request went out: a frame of another size is refused for [`PLACE_GRACE`] after it.
    placed_at: Option<Instant>,
    /// The size the guest last answered with a different one, and how often: a size it refused
    /// twice is not asked for again.
    refused: Option<((u32, u32), u8)>,
    /// Guest pixels per logical pixel (the monitor scale).
    scale: f64,
    title: String,
    /// The compositor still shows the unique token title (Hyprland matching).
    token_title: bool,
    born: Instant,
    /// First buffer committed (the compositor maps the window now).
    mapped: bool,
    hypr_addr: Option<String>,
    /// Announced by the agent since the last reconnect.
    seen: bool,
    kind: WindowKind,
    minimized: bool,
    pid: u32,
    class: String,
    /// `nap-vm.<app slug>`; an owned window shares its owner's.
    app_id: String,
    /// The user can resize it (it has a thick frame): the host may ask it for a size. One without
    /// keeps its own size and is presented as a fixed floating window instead.
    resizable: bool,
    /// Fullscreen as the compositor configured it; only a resizable window follows.
    state: WinState,
}

impl Win {
    fn token(hwnd: u64) -> String {
        format!("nap-vm#{hwnd:x}")
    }

    fn logical_delta(&self, px: i32) -> i32 {
        (f64::from(px) / self.scale).round() as i32
    }

    fn logical(&self, px: u32) -> i32 {
        logical_px(px, self.scale) as i32
    }

    /// The guest answered the host's request for `px` with another size twice: asking again only
    /// fights it.
    fn given_up(&self, px: (u32, u32)) -> bool {
        self.refused.is_some_and(|(s, n)| n >= 2 && s == px)
    }

    /// Stores the title; the compositor sees it unless the unique token title is still shown.
    fn set_title(&mut self, t: String) {
        if let (Role::Top(win), false) = (&self.role, self.token_title) {
            win.set_title(t.clone());
        }
        self.title = t;
    }

    /// Replaces the token title with the real one.
    fn reveal_title(&mut self) {
        self.token_title = false;
        if let Role::Top(win) = &self.role {
            win.set_title(self.title.clone());
        }
    }
}

pub struct App {
    registry_state: RegistryState,
    seat_state: SeatState,
    output_state: OutputState,
    shm: Shm,
    compositor: CompositorState,
    xdg_shell: XdgShell,
    viewporter: SimpleGlobal<WpViewporter, 1>,
    qh: QueueHandle<App>,
    pool: Option<WlShmPool>,
    link: Option<std::net::TcpStream>,
    sessions: Sessions,
    wins: HashMap<u64, Win>,
    by_surface: HashMap<ObjectId, u64>,
    pub cursor: Cursor,
    hypr: bool,
    reconnected: Option<Instant>,
    loop_handle: LoopHandle<'static, App>,
    /// Keys the guest sees as down; released on focus loss and link loss.
    pressed: Pressed,
    /// Key-ups owed to a guest from a lost connection, sent once a new one is up.
    stale_ups: Vec<HostMsg>,
    /// (rate in Hz, delay in ms) from `wl_keyboard.repeat_info`.
    repeat: (u32, u32),
    /// Repeating evdev key and its timer.
    repeat_token: Option<(u32, RegistrationToken)>,
    /// Control-socket requests waiting for a guest answer.
    waiters: Waiters<Option<Client>>,
    /// (agent version, adapter) of the last `Welcome`.
    welcome: Option<(String, String, String)>,
    /// Why the agent refused the link (protocol mismatch); cleared when a link comes up.
    link_error: Option<String>,
    /// Guest display mode the agent last reported or was asked for; its size bounds `Place`.
    display: Option<DisplayMode>,
    clip: ClipSync,
    data_mgr: Option<DataDeviceManagerState>,
    data_device: Option<DataDevice>,
    clip_source: Option<CopyPasteSource>,
    /// What the Wayland selection offers, per mime type.
    clip_data: Vec<(&'static str, Arc<[u8]>)>,
    /// The guest's drive letters for host dirs (clipboard files).
    shares: Vec<Share>,
    /// Newest pointer position not yet sent to the guest (see [`crate::input::Motion`]).
    motion: Motion,
    /// Commit scheduling per window surface (frame callbacks).
    frames: HashMap<u64, Frame<WlCallback>>,
    /// Timer flushing `motion` when no frame callback arrives (no window is presenting).
    motion_token: Option<RegistrationToken>,
    /// Caps Lock and Num Lock: what the guest has versus what the host asks for.
    locks: Locks,
    /// Serial of the last keyboard event (selections need one).
    pub kb_serial: u32,
    /// A nap-vm window has keyboard focus.
    pub focused: bool,
    /// Host keymap and compose state: what a key press means.
    pub xkb: Xkb,
    /// Last Omarchy theme sent (dark, accent); resent on link up.
    theme: Option<(bool, u32)>,
    signal: LoopSignal,
    /// Set by `pause`: the link thread stays away from the agent.
    paused: Arc<AtomicBool>,
    /// Guest process -> run target that started it (from `Launched`).
    pid_app: HashMap<u32, String>,
    /// Idle timer of the VM pause (QMP).
    idle: qmp::Idle,
    /// Runs `nap-vm apps refresh` on Start Menu changes.
    apps: apps::Refresher,
    /// Discovered apps by executable/AUMID, for app ids.
    slugs: apps::Slugs,
    /// `[vm] ram_gb`: the balloon target while no open app's profile asks for more.
    ram_base: u32,
    /// Slugs with open windows and the balloon target they made; `None` = set nothing yet on
    /// this link.
    ram: Option<(BTreeSet<String>, u64)>,
    /// Running `keep_awake` apps: they hold off the idle pause.
    awake: apps::Awake,
    /// Blocking IPC (QMP, Hyprland) runs on worker threads; see [`crate::bg`].
    bg: Bg,
    /// Windows whose Hyprland geometry is being fetched, and those asked for again meanwhile.
    geom_inflight: HashSet<u64>,
    geom_dirty: HashSet<u64>,
    /// An idle `stop` is in flight. `idle_epoch` counts wakes: an answer from before one is stale.
    stopping: bool,
    idle_epoch: u64,
    /// A balloon request is in flight; a failed one is retried at `ram_retry`.
    ram_busy: bool,
    ram_retry: Option<Instant>,
}

impl App {
    pub fn hwnd_of(&self, s: &WlSurface) -> Option<u64> {
        self.by_surface.get(&s.id()).copied()
    }

    pub fn send(&mut self, m: &HostMsg) {
        let failed = match &mut self.link {
            Some(l) => match write_msg(l, m) {
                Ok(()) => return,
                Err(e) => {
                    eprintln!("nap-vmd: send failed: {e}");
                    // Wake the reader thread: its error becomes `Down` and reconnects.
                    l.shutdown(std::net::Shutdown::Both).ok();
                    true
                }
            },
            None => false,
        };
        if failed {
            self.link = None;
            self.stop_repeat();
        }
        // A key-up that did not arrive is owed to the next agent.
        if matches!(m, HostMsg::Key { down: false, .. }) {
            self.stale_ups.push(m.clone());
        }
    }

    /// Surface-local pointer position to guest desktop pixels.
    pub fn guest_pos(&self, hwnd: u64, pos: (f64, f64)) -> (i32, i32) {
        self.wins
            .get(&hwnd)
            .map_or((0, 0), |w| to_guest(w.rect, w.scale, pos))
    }

    /// Largest integer scale of any output (the compositor's view, 1 without outputs).
    fn output_scale(&self) -> i32 {
        self.output_state
            .outputs()
            .filter_map(|o| self.output_state.info(&o))
            .map(|i| i.scale_factor)
            .max()
            .unwrap_or(1)
            .max(1)
    }

    pub fn key_event(&mut self, key: u32, down: bool) {
        if !down {
            if self.repeat_token.as_ref().is_some_and(|(k, _)| *k == key) {
                self.stop_repeat();
            }
            // Without a link it stays pressed until the link's Down turns it into a queued
            // release.
            if self.link.is_some()
                && let Some((scancode, extended)) = self.pressed.release(key)
            {
                self.send(&HostMsg::Key {
                    scancode,
                    extended,
                    down,
                });
            }
            return;
        }
        if self.link.is_none() {
            return;
        }
        let msg = match self.xkb.press(key) {
            Out::Key(scancode, extended) => {
                self.locks.forwarded(key);
                self.pressed.press(key, (scancode, extended));
                HostMsg::Key {
                    scancode,
                    extended,
                    down,
                }
            }
            Out::Text(text) => HostMsg::Text { text },
            Out::None => return,
        };
        self.send(&msg);
        self.stop_repeat();
        let repeat = match msg {
            HostMsg::Key { scancode, .. } => repeats(scancode),
            _ => true,
        };
        if repeat && self.repeat.0 > 0 {
            let interval = Duration::from_micros(1_000_000 / u64::from(self.repeat.0));
            let delay = Duration::from_millis(u64::from(self.repeat.1));
            let timer = Timer::from_duration(delay);
            self.repeat_token = self
                .loop_handle
                .insert_source(timer, move |_, _, app| {
                    app.send(&msg);
                    TimeoutAction::ToDuration(interval)
                })
                .ok()
                .map(|t| (key, t));
        }
    }

    /// Focus left every window: the guest must not keep modifiers or keys down.
    pub fn release_all_keys(&mut self) {
        self.stop_repeat();
        for m in self.pressed.release_all() {
            self.send(&m);
        }
    }

    /// A newer pointer position. Sent within [`MOTION_TICK`], or earlier at a host frame
    /// callback (the pointer moves with the guest's own frame rate).
    pub fn pointer_move(&mut self, pos: (i32, i32), immediate: bool) {
        self.motion.set(pos);
        if immediate {
            self.flush_motion();
        } else if self.motion_token.is_none() {
            let timer = Timer::from_duration(MOTION_TICK);
            self.motion_token = self
                .loop_handle
                .insert_source(timer, |_, _, app| {
                    app.motion_token = None;
                    app.flush_motion();
                    TimeoutAction::Drop
                })
                .ok();
        }
    }

    /// Sends the coalesced pointer position, if one is waiting.
    pub fn flush_motion(&mut self) {
        if let Some((x, y)) = self.motion.take() {
            self.send(&HostMsg::Pointer { x, y });
        }
    }

    /// The host's modifier state as the guest must see it: a modifier the guest does not have
    /// down is pressed, one it holds that the host lost is released. Caps Lock and Num Lock are
    /// toggles, so the guest gets a tap only for a lock it is known to have in the wrong state.
    pub fn modifiers(&mut self, depressed: u32, locked: u32) {
        if self.link.is_none() {
            return;
        }
        let mut msgs = self.pressed.modifiers(depressed);
        msgs.extend(lock_taps(self.locks.host(locked)));
        for m in msgs {
            self.send(&m);
        }
    }

    /// Asks the guest for its lock state; until it answers, no lock is toggled.
    pub fn query_locks(&mut self) {
        self.locks.forget();
        self.send(&HostMsg::QueryLocks);
    }

    /// The guest's answer: it is the authority on its own locks, the host on where they should be.
    pub fn locks_answered(&mut self, caps: bool, num: bool) {
        for m in lock_taps(self.locks.answer(caps, num)) {
            self.send(&m);
        }
    }

    pub fn set_repeat(&mut self, rate: i32, delay: i32) {
        self.repeat = (rate.max(0) as u32, delay.max(0) as u32);
    }

    fn stop_repeat(&mut self) {
        if let Some((_, t)) = self.repeat_token.take() {
            self.loop_handle.remove(t);
        }
    }

    pub fn apply_cursor(&mut self) {
        let scale = self.output_scale();
        let (compositor, qh) = (&self.compositor, &self.qh);
        self.cursor.apply(|| compositor.create_surface(qh), scale);
    }

    fn flush(&mut self, msgs: Vec<HostMsg>) {
        for m in &msgs {
            if let HostMsg::Buffers {
                hwnd,
                serial,
                w,
                h,
                stride,
                offsets,
                pad,
            } = m
            {
                let size = (w + pad.0, h + pad.1);
                self.make_buffers(*hwnd, *serial, size, *stride, *offsets);
            }
        }
        // After make_buffers: a set replaced within this very flush is retired too.
        self.apply_retired();
        for m in &msgs {
            self.send(m);
        }
    }

    fn apply_retired(&mut self) {
        for Retired { hwnd, serial, held } in self.sessions.take_retired() {
            let Some(w) = self.wins.get_mut(&hwnd) else {
                continue;
            };
            // Buffers the compositor still shows are destroyed on their release.
            for (i, held) in held.iter().enumerate() {
                if !held && let Some(b) = w.bufs.remove(&(serial, i)) {
                    b.destroy();
                }
            }
        }
    }

    fn make_buffers(
        &mut self,
        hwnd: u64,
        serial: u32,
        (w, h): (u32, u32),
        stride: u32,
        offsets: [u64; 3],
    ) {
        let (Some(pool), Some(win)) = (&self.pool, self.wins.get_mut(&hwnd)) else {
            return;
        };
        for (i, &o) in offsets.iter().enumerate().filter(|&(_, &o)| o != 0) {
            let b = pool.create_buffer(
                o as i32,
                w as i32,
                h as i32,
                stride as i32,
                win.format,
                &self.qh,
                BufData {
                    hwnd,
                    buf: i,
                    serial,
                },
            );
            win.bufs.insert((serial, i), b);
        }
    }

    /// A buffer is released: the agent hears of it when it belongs to the current set; a buffer
    /// of a replaced set also loses its `wl_buffer`.
    fn release_and_reap(&mut self, hwnd: u64, buf: usize, serial: u32) {
        self.sessions.release(hwnd, buf, serial);
        if self.sessions.serial_of(hwnd) == Some(serial) {
            self.send(&HostMsg::Release {
                hwnd,
                buf: buf as u8,
                serial,
            });
        } else if let Some(b) = self
            .wins
            .get_mut(&hwnd)
            .and_then(|w| w.bufs.remove(&(serial, buf)))
        {
            b.destroy();
        }
    }

    /// A frame is attached to the surface (and its damage set): commit it right now, or in the
    /// frame callback that is already on its way — a commit that lands just after the compositor
    /// read the pointer waits out a whole vblank (8.3 ms at 120 Hz).
    fn schedule_commit(&mut self, hwnd: u64, buf: usize, serial: u32) {
        let (stale, wait) =
            self.frames
                .entry(hwnd)
                .or_default()
                .arrived(buf, serial, Instant::now());
        if let Some((old, serial)) = stale {
            self.release_and_reap(hwnd, old, serial);
        }
        let Some(deadline) = wait else {
            return self.commit_now(hwnd);
        };
        // A surface the compositor stopped presenting never answers: commit without it then.
        let timer = Timer::from_deadline(deadline);
        self.loop_handle
            .insert_source(timer, move |_, _, app| {
                if app.frames.get_mut(&hwnd).is_some_and(|f| f.lost(deadline)) {
                    app.commit_now(hwnd);
                }
                TimeoutAction::Drop
            })
            .ok();
    }

    /// Commits what `present` attached, asking for the frame callback that paces the next one.
    fn commit_now(&mut self, hwnd: u64) {
        let Some(w) = self.wins.get_mut(&hwnd) else {
            return;
        };
        // `frame` is double-buffered state of the commit after it: asked for after this commit,
        // the callback would ride on the next frame's commit, the one that waits for it.
        if let Some(f) = self.frames.get_mut(&hwnd)
            && f.cb.is_none()
        {
            f.cb = Some((w.surface.frame(&self.qh, w.surface.clone()), Instant::now()));
        }
        w.surface.commit();
        trace!("commit {hwnd:#x}");
    }

    fn present(&mut self, hwnd: u64, p: Pending) {
        // A frame held while a place grace ran out is older than this one.
        if let Some(old) = self.wins.get_mut(&hwnd).and_then(|w| w.pending.take()) {
            self.release_and_reap(hwnd, old.buf, old.serial);
        }
        let Some(w) = self.wins.get_mut(&hwnd) else {
            return;
        };
        if p.size != w.placed {
            // A frame of a size the window no longer has: committing it would ack the configure and
            // let the compositor show the old picture stretched.
            if w.placed_at.is_some_and(|t| t.elapsed() < PLACE_GRACE) {
                // Hold it for the tick that presents it once the grace is over: dropping it loses
                // the guest's first (and for a static window, only) frame, and the window would
                // never be mapped at all.
                let old = w.pending.replace(p);
                if let Some(old) = old {
                    self.release_and_reap(hwnd, old.buf, old.serial);
                }
                return;
            }
            // The guest is the size authority: a dialog, an app with a minimum or a fixed size has
            // the size it has, and adopting it is the only way to show such a window at all. Only
            // the guest can tell, so once it answered our request with another size twice, the host
            // stops asking for that one (the guest's own size is what `refresh_placement` asks for).
            let asked = w.placed;
            w.placed = p.size;
            w.placed_at = None;
            if asked != (0, 0) && w.resizable {
                let n = w
                    .refused
                    .filter(|(s, _)| *s == asked)
                    .map_or(1, |(_, n)| n.saturating_add(1));
                w.refused = Some((asked, n));
                if n >= 2 && (p.size.0 > asked.0 || p.size.1 > asked.1) {
                    // Twice refused and bigger than the tile: the window cannot be tiled this small.
                    // Telling the compositor its minimum size is how a client says so, and Hyprland
                    // floats a window whose minimum does not fit (`min-size > tile`).
                    if let Role::Top(win) = &w.role {
                        win.set_min_size(Some((
                            w.logical(p.size.0) as u32,
                            w.logical(p.size.1) as u32,
                        )));
                    }
                }
            }
        }
        let Some(b) = w.bufs.get(&(p.serial, p.buf)) else {
            return self.release_and_reap(hwnd, p.buf, p.serial);
        };
        if !w.mapped {
            // `openwindow` follows the first buffer commit; the token timeout starts here.
            w.mapped = true;
            w.born = Instant::now();
        }
        w.surface.attach(Some(b), 0, 0);
        let pad = self.sessions.bufs(hwnd).map_or((0, 0), |b| b.pad);
        if p.damage.is_empty() {
            w.surface.damage_buffer(0, 0, i32::MAX, i32::MAX);
        }
        for r in p.damage.iter().map(|&r| pad_damage(r, p.size, pad)) {
            w.surface.damage_buffer(r.x, r.y, r.w as i32, r.h as i32);
        }
        // The whole (padded) buffer at whole logical pixels: sampled 1:1 at an integer scale.
        let buf = (p.size.0 + pad.0, p.size.1 + pad.1);
        let dest = (w.logical(buf.0), w.logical(buf.1));
        w.viewport.set_destination(dest.0, dest.1);
        trace!(
            "attach {hwnd:#x} {:?} buf {} {}x{} px pad {}x{} -> buffer {}x{} viewport dst {}x{} logical{}, {} damage rect(s)",
            w.kind,
            p.buf,
            p.size.0,
            p.size.1,
            pad.0,
            pad.1,
            buf.0,
            buf.1,
            dest.0,
            dest.1,
            if f64::from(dest.0) * w.scale == f64::from(buf.0)
                && f64::from(dest.1) * w.scale == f64::from(buf.1)
            {
                " 1:1"
            } else {
                " resampled"
            },
            p.damage.len()
        );
        self.schedule_commit(hwnd, p.buf, p.serial);
    }

    /// The guest's own spot for a popup: `at` from its owner's top-left, `size`, both logical. The
    /// guest keeps its popups on its screen already, so nothing is left for the compositor to
    /// adjust (no constraint adjustment).
    fn positioner(&self, at: (i32, i32), size: (i32, i32)) -> io::Result<XdgPositioner> {
        let p = XdgPositioner::new(&self.xdg_shell).map_err(io::Error::other)?;
        p.set_size(size.0, size.1);
        p.set_anchor_rect(0, 0, 1, 1);
        p.set_anchor(Anchor::TopLeft);
        p.set_gravity(Gravity::BottomRight);
        p.set_offset(at.0, at.1);
        Ok(p)
    }

    #[allow(clippy::too_many_arguments)]
    fn new_window(
        &mut self,
        hwnd: u64,
        owner: Option<u64>,
        class_pid: (u32, &str),
        ident: (&str, Option<&str>),
        title: &str,
        rect: Rect,
        kind: WindowKind,
        minimized: bool,
        resizable: bool,
    ) {
        let class = class_pid.1;
        // Dialogs and popups belong to their owner's app.
        let app_id = match owner.and_then(|o| self.wins.get(&o)) {
            Some(o) => o.app_id.clone(),
            None => self.slugs.app_id(ident.0, ident.1, class),
        };
        let popup_parent = match (kind, owner.and_then(|o| self.wins.get(&o))) {
            // A popup's parent must be mapped before it.
            (WindowKind::OwnedPopup, Some(p)) if p.mapped => Some(p),
            (WindowKind::OwnedPopup, _) => return,
            _ => None,
        };
        let popup_scale = popup_parent.map(|p| p.scale);
        let (surface, role, format) = if let Some(parent) = popup_parent {
            let at = popup_offset(parent, rect);
            let pos = self.positioner(at, (parent.logical(rect.w), parent.logical(rect.h)));
            let popup = pos.and_then(|pos| {
                Popup::new(
                    parent.role.xdg_surface(),
                    &pos,
                    &self.qh,
                    &self.compositor,
                    &self.xdg_shell,
                )
                .map_err(io::Error::other)
            });
            let popup = match popup {
                Ok(p) => p,
                Err(e) => {
                    eprintln!("nap-vmd: popup {hwnd:#x}: {e}");
                    return;
                }
            };
            trace!(
                "popup {hwnd:#x} of {:#x} at {at:?} logical",
                owner.unwrap_or(0)
            );
            let s = popup.wl_surface().clone();
            (s, Role::Popup(popup), wl_shm::Format::Argb8888)
        } else {
            let surface = self.compositor.create_surface(&self.qh);
            let window =
                self.xdg_shell
                    .create_window(surface, WindowDecorations::RequestServer, &self.qh);
            window.set_app_id(app_id.clone());
            // Hyprland: the token is how the daemon recognises its own `openwindow`.
            window.set_title(if self.hypr {
                Win::token(hwnd)
            } else {
                title.into()
            });
            if kind == WindowKind::Dialog
                && let Some(Role::Top(p)) = owner.and_then(|o| self.wins.get(&o)).map(|w| &w.role)
            {
                window.set_parent(Some(p));
                trace!(
                    "toplevel {hwnd:#x} {kind:?} parent {:#x}",
                    owner.unwrap_or(0)
                );
            }
            if !resizable {
                // Before the first commit, so the compositor's very first `configure` is the
                // window's own size and no frame of another size has to be refused.
                set_fixed_size(&window, f64::from(self.output_scale()), (rect.w, rect.h));
            }
            window.commit();
            let s = window.wl_surface().clone();
            (s, Role::Top(window), wl_shm::Format::Xrgb8888)
        };
        // A popup scales like its owner (which Hyprland's exact scale may have corrected).
        let scale = popup_scale.unwrap_or_else(|| f64::from(self.output_scale()));
        let viewport = self
            .viewporter
            .get()
            .expect("wp_viewporter checked at startup")
            .get_viewport(&surface, &self.qh, ());
        self.by_surface.insert(surface.id(), hwnd);
        let is_top = matches!(role, Role::Top(_));
        self.wins.insert(
            hwnd,
            Win {
                owner,
                rect,
                surface,
                viewport,
                role,
                format,
                bufs: HashMap::new(),
                // Toplevels and popups alike commit a buffer only after their first configure.
                configured: false,
                pending: None,
                origin: (0, 0),
                placed: (0, 0),
                placed_at: None,
                refused: None,
                scale,
                title: title.into(),
                token_title: is_top && self.hypr,
                born: Instant::now(),
                mapped: false,
                hypr_addr: None,
                seen: true,
                kind,
                minimized,
                pid: class_pid.0,
                class: class_pid.1.to_string(),
                app_id,
                resizable,
                state: WinState::Normal,
            },
        );
    }

    fn destroy_window(&mut self, hwnd: u64) {
        // Popups die with their owner.
        let children: Vec<u64> = self
            .wins
            .iter()
            .filter(|(_, w)| w.owner == Some(hwnd))
            .map(|(k, _)| *k)
            .collect();
        for c in children {
            self.destroy_window(c);
        }
        self.sessions.gone(hwnd);
        self.sessions.take_retired();
        // A frame callback of a surface that is going away never arrives; dropping it is enough
        // (`wl_callback` has no destroy request and the backend drops its events).
        self.frames.remove(&hwnd);
        if let Some(w) = self.wins.remove(&hwnd) {
            self.by_surface.remove(&w.surface.id());
            trace!("destroy {hwnd:#x} {:?}", w.kind);
            w.bufs.values().for_each(WlBuffer::destroy);
            w.viewport.destroy();
            // A role and its surface go with the `Window` or `Popup` (a popup's own popups are
            // gone already: the topmost one has to go first).
            if !self.wins.values().any(|x| x.pid == w.pid) {
                self.pid_app.remove(&w.pid);
            }
        }
    }

    fn on_guest(&mut self, m: GuestMsg) {
        match m {
            GuestMsg::WindowNew {
                hwnd,
                pid,
                owner,
                class,
                title,
                rect,
                kind,
                minimized,
                resizable,
                exe,
                aumid,
            } => {
                if let Some(w) = self.wins.get_mut(&hwnd) {
                    // Re-announced after a reconnect: keep the surface, buffers are already new.
                    w.seen = true;
                    w.minimized = minimized;
                    w.rect = rect;
                    w.set_title(title);
                    let msgs = self.sessions.changed(hwnd, Some(minimized), Some(rect));
                    self.flush(msgs);
                    return;
                }
                self.new_window(
                    hwnd,
                    owner,
                    (pid, &class),
                    (&exe, aumid.as_deref()),
                    &title,
                    rect,
                    kind,
                    minimized,
                    resizable,
                );
                if let Some(w) = self.wins.get(&hwnd) {
                    let msgs = self
                        .sessions
                        .track(hwnd, rect.w, rect.h, minimized, align(w.scale));
                    self.flush(msgs);
                }
                self.apply_ram();
            }
            GuestMsg::WindowChanged {
                hwnd,
                title,
                rect,
                minimized,
            } => {
                if let Some(w) = self.wins.get_mut(&hwnd) {
                    if let Some(t) = title {
                        w.set_title(t);
                    }
                    if let Some(r) = rect {
                        // A window that cannot be resized keeps its own size: the compositor is
                        // told to hold it there, and the frame check follows the guest.
                        if !w.resizable && (r.w, r.h) != (w.rect.w, w.rect.h) {
                            w.placed = (r.w, r.h);
                            if let Role::Top(win) = &w.role {
                                set_fixed_size(win, w.scale, (r.w, r.h));
                            }
                        }
                        w.rect = r;
                        // The guest confirmed the size the host asked it for: from here on a frame
                        // of another size can only be the guest's own, adopted at once.
                        if (r.w, r.h) == w.placed {
                            w.placed_at = None;
                        }
                    }
                    if let Some(m) = minimized {
                        w.minimized = m;
                    }
                }
                let msgs = self.sessions.changed(hwnd, minimized, rect);
                if rect.is_some() {
                    self.reposition_popup(hwnd);
                }
                self.flush(msgs);
            }
            GuestMsg::WindowGone { hwnd } => {
                self.destroy_window(hwnd);
                self.send(&HostMsg::Untrack { hwnd });
                self.apply_ram();
            }
            GuestMsg::Frame {
                hwnd,
                buf,
                generation,
                serial,
                w,
                h,
                damage,
                ..
            } => {
                let Some(i) = self.sessions.on_frame(hwnd, buf, w, h, generation, serial) else {
                    return;
                };
                let p = Pending {
                    buf: i,
                    serial,
                    size: (w, h),
                    damage,
                };
                let Some(win) = self.wins.get_mut(&hwnd) else {
                    return;
                };
                if win.configured {
                    self.present(hwnd, p);
                } else if let Some(old) = win.pending.replace(p) {
                    // Latest frame wins; the superseded buffer is free again.
                    self.release_and_reap(hwnd, old.buf, old.serial);
                }
            }
            GuestMsg::Cursor {
                hotspot,
                w,
                h,
                bgra,
            } => {
                self.cursor.set((w, h), hotspot, &bgra, &self.shm, &self.qh);
                self.apply_cursor();
            }
            // Only during the handshake (conn.rs); after it, a stray one means nothing.
            GuestMsg::Challenge { .. } => {}
            GuestMsg::Welcome {
                agent_version,
                build,
                adapter,
                display,
                ..
            } => {
                eprintln!(
                    "nap-vmd: guest adapter {adapter}, display {}x{}@{} {}%",
                    display.w, display.h, display.hz, display.dpi
                );
                self.welcome = Some((agent_version, build, adapter));
                self.display = Some(display);
                // The desktop changed (a `Display` we asked for): place the windows again.
                let hwnds: Vec<u64> = self.wins.keys().copied().collect();
                hwnds.into_iter().for_each(|h| self.refresh_placement(h));
            }
            GuestMsg::Log { text } => eprintln!("nap-vmd: agent: {text}"),
            GuestMsg::Launched { app, pid, hwnd } => {
                if pid != 0 {
                    self.pid_app.insert(pid, app.clone());
                }
                Self::answer(self.waiters.launched(&app, pid, hwnd));
            }
            GuestMsg::AppShown {
                process,
                ok,
                detail,
            } => Self::answer(self.waiters.shown(&process, ok, &detail)),
            GuestMsg::ExecResult { rc, stdout, stderr } => {
                if let Some((c, r, next)) = self.waiters.exec_result(rc, &stdout, &stderr) {
                    match c {
                        Some(c) => ctl::reply(&c, &r),
                        None => {
                            self.awake.result(rc, &stdout);
                            self.apply_ram();
                        }
                    }
                    if let Some(m) = next {
                        self.send(&m);
                    }
                }
            }
            GuestMsg::Locks { caps, num } => self.locks_answered(caps, num),
            GuestMsg::Clipboard { mime, data } => self.guest_clipboard(&mime, &data),
            GuestMsg::OpenUrl { url } => share::open_url(&url),
            GuestMsg::AppsChanged => self.apps.request(),
        }
    }

    fn on_link(&mut self, ev: LinkEvent) {
        match ev {
            LinkEvent::Up(stream, generation) => {
                self.link_error = None;
                if self.paused.load(Ordering::Relaxed) {
                    // Connected just as `pause` arrived.
                    stream.shutdown(std::net::Shutdown::Both).ok();
                    return;
                }
                // A fresh agent may have restarted the guest's locks with it.
                self.locks.forget();
                // libwayland maps the pool PROT_WRITE, so the fd must be read-write (never
                // written). The pool covers the file as it is: a longer pool would SIGBUS.
                let opened = File::options()
                    .read(true)
                    .write(true)
                    .open(crate::conn::shm_path())
                    .and_then(|f| {
                        let len = f.metadata()?.len();
                        if len < SHM_SIZE {
                            return Err(io::Error::other(format!(
                                "heap file is {len} bytes, need {SHM_SIZE}"
                            )));
                        }
                        let pool = self.shm.wl_shm().create_pool(
                            f.as_fd(),
                            i32::try_from(len).map_err(io::Error::other)?,
                            &self.qh,
                            (),
                        );
                        Ok((f, pool))
                    });
                match opened {
                    Ok((_file, pool)) => {
                        // The compositor keeps its own mapping; the file can be closed.
                        if let Some(old) = self.pool.replace(pool) {
                            old.destroy();
                        }
                    }
                    Err(e) => {
                        eprintln!("nap-vmd: cannot use the shared heap: {e}");
                        // Dropping the stream ends the connection; the reader thread retries.
                        stream.shutdown(std::net::Shutdown::Both).ok();
                        return;
                    }
                }
                self.link = Some(stream);
                for m in std::mem::take(&mut self.stale_ups) {
                    self.send(&m);
                }
                self.send_clock();
                self.theme = None;
                self.sync_theme();
                // The guest renders the host monitor: same pixels, same refresh, DPI = scale.
                self.bg.mode();
                self.wins.values_mut().for_each(|w| w.seen = false);
                self.reconnected = Some(Instant::now());
                let msgs = self.sessions.restart(generation);
                self.flush(msgs);
                self.flush_runs();
                if let Some(m) = self.waiters.link_up() {
                    self.send(&m);
                }
                self.apps.request_if_stale();
                // A new link may be a new boot: the balloon starts at the whole `-m`.
                self.ram = None;
                self.ram_busy = false;
                self.pid_app.clear();
                self.awake.clear();
                self.apply_ram();
            }
            LinkEvent::Msg(m) => self.on_guest(m),
            LinkEvent::Refused(why) => self.link_error = Some(why),
            LinkEvent::Unrefused => self.link_error = None,
            LinkEvent::Down => {
                self.link = None;
                self.reconnected = None; // no sweep without an agent
                // The guest keeps whatever was down; tell the next agent.
                self.stop_repeat();
                self.stale_ups.extend(self.pressed.release_all());
                for f in self.waiters.link_lost("agent link down") {
                    Self::answer(Some(f));
                }
            }
        }
    }

    /// Popup moved or resized in the guest: new spot next to its owner. It takes effect with the
    /// commit that follows the compositor's configure (see [`PopupHandler::configure`]).
    fn reposition_popup(&mut self, hwnd: u64) {
        let Some(w) = self.wins.get(&hwnd) else {
            return;
        };
        let (Role::Popup(popup), Some(parent)) = (&w.role, w.owner.and_then(|o| self.wins.get(&o)))
        else {
            return;
        };
        let at = popup_offset(parent, w.rect);
        if let Ok(pos) = self.positioner(at, (parent.logical(w.rect.w), parent.logical(w.rect.h))) {
            popup.reposition(&pos, 0);
            trace!("popup {hwnd:#x} moved to {at:?} logical");
        }
    }

    /// Asks Hyprland where this toplevel is and moves the guest window there. Only the *origin*
    /// comes from the compositor: its size for a window already on screen is the client's own
    /// (the guest's), so using it would feed the guest its own size back.
    pub fn refresh_placement(&mut self, hwnd: u64) {
        let Some(w) = self.wins.get_mut(&hwnd) else {
            return;
        };
        let Some(addr) = w.hypr_addr.clone() else {
            return;
        };
        if w.placed == (0, 0) {
            return; // No `configure` yet: the size is still unknown.
        }
        if !w.resizable {
            // A window without a thick frame is never sized by the host, and the compositor's
            // position for it is meaningless: the guest shows it where it put itself. Only a
            // window the guest left outside its own desktop is moved back into it.
            let Some(d) = self.display else {
                return;
            };
            let rect = w.rect;
            if rect.x >= 0
                && rect.y >= 0
                && rect.x + rect.w as i32 <= d.w as i32
                && rect.y + rect.h as i32 <= d.h as i32
            {
                return;
            }
            let rect = Rect {
                x: rect.x.clamp(0, d.w.saturating_sub(rect.w) as i32),
                y: rect.y.clamp(0, d.h.saturating_sub(rect.h) as i32),
                ..rect
            };
            self.send(&HostMsg::Place {
                hwnd,
                rect,
                state: WinState::Normal,
            });
            return;
        }
        if self.geom_inflight.insert(hwnd) {
            self.bg.geometry(hwnd, addr);
        } else {
            self.geom_dirty.insert(hwnd);
        }
    }

    /// Hyprland's answer to [`Self::refresh_placement`].
    fn apply_geometry(&mut self, hwnd: u64, g: hypr::Geom) {
        let Some(w) = self.wins.get_mut(&hwnd) else {
            return;
        };
        w.origin = g.origin;
        let (px, state) = (w.placed, w.state);
        let popups: Vec<u64> = self
            .wins
            .iter()
            .filter(|(_, c)| c.owner == Some(hwnd) && matches!(c.role, Role::Popup(_)))
            .map(|(k, _)| *k)
            .collect();
        for h in std::iter::once(hwnd).chain(popups) {
            self.set_scale(h, g.scale);
        }
        self.send(&HostMsg::Place {
            hwnd,
            rect: Rect {
                x: g.origin.0,
                y: g.origin.1,
                w: px.0,
                h: px.1,
            },
            state,
        });
    }

    /// An answer of a [`crate::bg`] worker.
    pub fn on_done(&mut self, d: Done) {
        match d {
            Done::Geometry { hwnd, geom } => {
                self.geom_inflight.remove(&hwnd);
                if let Some(g) = geom {
                    self.apply_geometry(hwnd, g);
                }
                if self.geom_dirty.remove(&hwnd) {
                    self.refresh_placement(hwnd);
                }
            }
            Done::Mode(mode) => {
                if let Some((w, h, hz, dpi)) = mode {
                    self.set_display(DisplayMode { w, h, hz, dpi });
                }
            }
            Done::Balloon { open, target, done } => {
                self.ram_busy = false;
                if done {
                    self.ram = Some((open, target));
                    self.ram_retry = None;
                    self.apply_ram();
                } else {
                    self.ram_retry = Some(Instant::now() + RAM_RETRY);
                }
            }
            Done::Paused { epoch, ok } => {
                self.stopping = false;
                // Woken meanwhile: the wake's `cont` is queued behind this `stop`.
                if epoch == self.idle_epoch {
                    self.idle.pause_done(Instant::now(), ok);
                    if ok {
                        self.bg.vm.set_status("paused");
                    }
                }
            }
        }
    }

    /// Shows the frame `p` unless a newer buffer set replaced the one it belongs to.
    fn present_current(&mut self, hwnd: u64, p: Pending) {
        if self.sessions.serial_of(hwnd) == Some(p.serial) {
            self.present(hwnd, p);
        } else {
            self.release_and_reap(hwnd, p.buf, p.serial);
        }
    }

    /// A window's scale changed (or was corrected): its buffers are padded for the new one.
    fn set_scale(&mut self, hwnd: u64, scale: f64) {
        if let Some(w) = self.wins.get_mut(&hwnd) {
            w.scale = scale;
        }
        let msgs = self.sessions.set_align(hwnd, align(scale));
        self.flush(msgs);
    }

    fn on_hypr(&mut self, ev: HyprEvent) {
        match ev {
            HyprEvent::Open { addr, title } => {
                let found = self
                    .wins
                    .iter()
                    .find(|(h, w)| w.token_title && title.contains(&Win::token(**h)))
                    .map(|(h, _)| *h);
                if let Some(hwnd) = found {
                    let w = self.wins.get_mut(&hwnd).unwrap();
                    w.hypr_addr = Some(addr);
                    w.reveal_title();
                    self.refresh_placement(hwnd);
                }
            }
            HyprEvent::Moved { addr } => {
                let found = self
                    .wins
                    .iter()
                    .find(|(_, w)| w.hypr_addr.as_deref() == Some(addr.as_str()))
                    .map(|(h, _)| *h);
                if let Some(h) = found {
                    self.refresh_placement(h);
                }
            }
        }
    }

    /// Resyncs the guest clock (it stands still while the VM is paused).
    fn send_clock(&mut self) {
        let unix_ms = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_or(0, |d| d.as_millis() as u64);
        self.send(&HostMsg::Clock { unix_ms });
    }

    /// Sends the Omarchy theme when it differs from what the guest last got.
    fn sync_theme(&mut self) {
        if let Some((dark, accent)) = theme::read()
            && self.theme != Some((dark, accent))
        {
            self.theme = Some((dark, accent));
            self.send(&HostMsg::Theme { dark, accent });
        }
    }

    /// Wakes a VM that was paused (idling, or from outside: `nap-vm vm pause`) and resyncs its
    /// clock. Call before anything reaches the guest.
    pub fn resume_vm(&mut self) {
        if self.idle.resume() | (self.bg.vm.status() == "paused") {
            self.wake_vm();
        }
    }

    /// Runs the VM after any pause (idle, host suspend, `nap-vm vm pause`) and resyncs the
    /// guest clock, which stood still meanwhile. The idle timer starts over. The `cont` runs on
    /// the QMP worker; the clock message queues in the socket until the guest runs.
    pub fn wake_vm(&mut self) {
        self.idle.resume();
        self.idle_epoch += 1;
        self.bg.cont();
        self.send_clock();
    }

    /// Pauses the VM once nothing has needed the guest for the idle limit. A VM that cannot be
    /// paused (no QMP socket) is left alone without log noise.
    fn idle_pause(&mut self) {
        let busy = !self.wins.is_empty()
            || !self.waiters.is_empty()
            || self.link.is_none()
            || self.paused.load(Ordering::Relaxed)
            || self.awake.active();
        if self.stopping {
            return;
        }
        if self.idle.tick(Instant::now(), busy) {
            self.stopping = true;
            self.bg.stop(self.idle_epoch);
        }
    }

    /// Housekeeping every 250 ms.
    fn tick(&mut self) {
        self.idle_pause();
        if self.ram_retry.is_some_and(|t| Instant::now() >= t) {
            self.ram_retry = None;
            self.apply_ram();
        }
        if self.link.is_some()
            && !self.idle.paused()
            && let Some(script) = self.awake.poll(Instant::now(), apps::keep_awake_profiles)
            && let Some(m) = self.waiters.exec(script, 15, None, true, Instant::now())
        {
            self.send(&m);
        }
        // A frame held while the place grace ran out is presented now: the guest answered the
        // host's size with its own, and its frame is the only one a static window ever sends.
        let ready: Vec<(u64, Pending)> = self
            .wins
            .iter_mut()
            .filter(|(_, w)| {
                w.configured && w.placed_at.is_some_and(|t| t.elapsed() >= PLACE_GRACE)
            })
            .filter_map(|(h, w)| w.pending.take().map(|p| (*h, p)))
            .collect();
        for (h, p) in ready {
            self.present_current(h, p);
        }
        for (c, r) in self.waiters.expire(Instant::now()) {
            Self::answer(Some((c, r)));
        }
        // Hyprland never announced the window: show the real title anyway.
        for w in self.wins.values_mut() {
            if w.token_title && w.mapped && w.born.elapsed() > Duration::from_secs(2) {
                w.reveal_title();
            }
        }
        // Windows the new agent did not announce are gone.
        if self
            .reconnected
            .is_some_and(|t| t.elapsed() > Duration::from_secs(3))
        {
            self.reconnected = None;
            let gone: Vec<u64> = self
                .wins
                .iter()
                .filter(|(_, w)| !w.seen)
                .map(|(h, _)| *h)
                .collect();
            gone.into_iter().for_each(|h| self.destroy_window(h));
            self.apply_ram();
        }
    }

    /// Answers a client; `Launch`/`Exec` replies wait for the guest. The daemon's own requests
    /// (no client) are answered elsewhere.
    fn answer(c: Option<(Option<Client>, String)>) {
        if let Some((Some(c), r)) = c {
            ctl::reply(&c, &r);
        }
    }

    /// Sets the balloon target when the set of apps with open windows or running `keep_awake`
    /// processes changed: the largest profile `ram_gb` among them, at least `ram_base`. Profiles
    /// are read here, so an edit applies with the next change.
    fn apply_ram(&mut self) {
        if self.link.is_none() || self.ram_busy {
            return;
        }
        let open: BTreeSet<String> = self
            .wins
            .values()
            .filter_map(|w| w.app_id.strip_prefix("nap-vm."))
            .chain(self.awake.slugs())
            .map(str::to_string)
            .collect();
        if self.ram.as_ref().is_some_and(|(s, _)| *s == open) {
            return;
        }
        let target = apps::ram_target(
            self.ram_base,
            open.iter().map(|s| apps::Profile::load(s).ram_gb),
        );
        if self.ram.as_ref().is_some_and(|(_, t)| *t == target) {
            self.ram = Some((open, target));
            return;
        }
        // Remembered only once QEMU took it (`Done::Balloon`): a failure is retried.
        self.ram_busy = true;
        self.bg.balloon(open, target);
    }

    /// `pause`: no windows, no agent link, no reconnecting.
    fn pause(&mut self) {
        self.paused.store(true, Ordering::Relaxed);
        self.stop_repeat();
        self.stale_ups.extend(self.pressed.release_all());
        if let Some(l) = self.link.take() {
            l.shutdown(std::net::Shutdown::Both).ok();
        }
        let hwnds: Vec<u64> = self.wins.keys().copied().collect();
        hwnds.into_iter().for_each(|h| self.destroy_window(h));
        self.pid_app.clear();
        self.awake.clear();
        for f in self.waiters.fail_all("nap-vmd is paused") {
            Self::answer(Some(f));
        }
    }

    /// Asks the guest for a display mode and remembers it (it bounds what `Place` may ask for).
    pub fn set_display(&mut self, mode: DisplayMode) {
        self.display = Some(mode);
        self.send(&HostMsg::Display(mode));
    }

    fn flush_runs(&mut self) {
        for m in self.waiters.unsent() {
            self.send(&m);
        }
    }

    pub fn on_ctl(&mut self, req: Req, c: Client) {
        let paused = self.paused.load(Ordering::Relaxed);
        if !paused
            && matches!(
                req,
                Req::Run { .. }
                    | Req::Exec { .. }
                    | Req::Close { .. }
                    | Req::Display { .. }
                    | Req::Show { .. }
            )
        {
            self.resume_vm();
        }
        let linked = self.link.is_some();
        match req {
            Req::State => {
                let windows: Vec<_> = self
                    .wins
                    .iter()
                    .filter(|(_, w)| w.seen)
                    .map(|(h, w)| {
                        // `rect` is the guest's own window rect (visible pixels, what the
                        // compositor shows); `placed` is what the host asked the guest for.
                        json!({"hwnd": h, "title": w.title, "kind": format!("{:?}", w.kind),
                               "minimized": w.minimized, "pid": w.pid, "class": w.class,
                               "app": self.pid_app.get(&w.pid),
                               "rect": {"x": w.rect.x, "y": w.rect.y,
                                        "w": w.rect.w, "h": w.rect.h},
                               "placed": {"w": w.placed.0, "h": w.placed.1},
                               // A size the guest answered with another one, and how often.
                               "refused": w.refused.map(|(s, n)| json!([s.0, s.1, n])),
                               // Where the window's frames are in the shared heap: headless
                               // verification reads them there.
                               "bufs": self.sessions.bufs(*h).map(|b| json!({
                                   "serial": b.serial, "w": b.w, "h": b.h, "pad": [b.pad.0, b.pad.1],
                                   "offsets": b.offsets})),
                               "origin": [w.origin.0, w.origin.1]})
                    })
                    .collect();
                let (version, build, adapter) = self.welcome.clone().unwrap_or_default();
                let link = if linked { "up" } else { "down" };
                let vm = if self.idle.paused() {
                    "paused"
                } else {
                    self.bg.vm.status()
                };
                let display = self
                    .display
                    .map(|d| json!({"w": d.w, "h": d.h, "hz": d.hz, "dpi": d.dpi}));
                let r = json!({"ok": true, "link": link, "paused": paused, "vm": vm,
                               "adapter": adapter, "agent_version": version, "agent_build": build,
                               "build": BUILD_ID,
                               "proto": PROTO_VERSION, "link_error": self.link_error,
                               "display": display, "windows": windows});
                ctl::reply(&c, &r.to_string());
            }
            Req::Quit => {
                // The process ends right after: the reply cannot wait for a thread.
                ctl::reply_now(&c, &ctl::ok());
                self.signal.stop();
            }
            Req::Pause => {
                self.pause();
                ctl::reply(&c, &ctl::ok());
            }
            Req::Resume => {
                self.paused.store(false, Ordering::Relaxed);
                ctl::reply(&c, &ctl::ok());
            }
            Req::Wake => {
                self.wake_vm();
                ctl::reply(&c, &ctl::ok());
            }
            _ if paused => ctl::reply(&c, &ctl::err("nap-vmd is paused")),
            // A launch right after daemon start waits for the link (40 s limit).
            Req::Run {
                app,
                args,
                slug,
                env,
            } => {
                let p = apps::Profile::load(&slug);
                if p.keep_awake {
                    self.awake.add(&slug, &p.process, Instant::now());
                }
                self.waiters.run(app, args, env, Some(c), Instant::now());
                if linked {
                    self.flush_runs();
                }
            }
            // Like `run`: a script right after daemon start waits for the link (40 s limit).
            Req::Exec { script, timeout_s } => {
                if let Some(m) = self.waiters.exec(
                    script,
                    ctl::exec_timeout(timeout_s),
                    Some(c),
                    linked,
                    Instant::now(),
                ) {
                    self.send(&m);
                }
            }
            _ if !linked => ctl::reply(&c, &ctl::err("agent link down")),
            Req::Close { hwnd } => {
                self.send(&HostMsg::Close { hwnd });
                ctl::reply(&c, &ctl::ok());
            }
            Req::Display { w, h, hz, dpi } => {
                if w == 0 || h == 0 || hz == 0 || dpi == 0 {
                    ctl::reply(&c, &ctl::err("display w, h, hz and dpi must be positive"));
                } else {
                    self.set_display(DisplayMode { w, h, hz, dpi });
                    ctl::reply(&c, &ctl::ok());
                }
            }
            Req::Show { slug } => {
                let process = apps::Profile::load(&slug).process;
                if process.is_empty() {
                    ctl::reply(
                        &c,
                        &ctl::err(&format!("{slug}: no process name in its profile")),
                    );
                } else {
                    self.send(&HostMsg::ShowApp {
                        process: process.clone(),
                    });
                    self.waiters.show(process, Some(c), Instant::now());
                }
            }
        }
    }

    /// Guest clipboard data becomes the Wayland selection (needs a recent input serial).
    fn guest_clipboard(&mut self, mime: &str, data: &[u8]) {
        let offers: Vec<(&'static str, Arc<[u8]>)> = match mime {
            _ if data.is_empty() => return,
            PNG if data.len() <= CLIP_MAX_IMAGE => vec![(PNG, data.into())],
            MIME_PATHS => {
                let paths = String::from_utf8_lossy(data);
                let Some(uris) = share::guest_to_uris(&paths, &self.shares) else {
                    return;
                };
                let mut gnome = b"copy\n".to_vec();
                gnome.extend(uris.split(|&b| b == b'\r').flatten());
                vec![(URI_LIST, uris.into()), (GNOME_FILES, gnome.into())]
            }
            m if m.starts_with("text/plain") => {
                let text: Arc<[u8]> = ctl::cap_text(data).into();
                CLIP_MIMES.iter().map(|m| (*m, text.clone())).collect()
            }
            _ => return,
        };
        let (Some(mgr), Some(dev)) = (&self.data_mgr, &self.data_device) else {
            return;
        };
        let source = mgr.create_copy_paste_source(&self.qh, offers.iter().map(|o| o.0));
        source.set_selection(dev, self.kb_serial);
        self.clip.guest_data(data);
        self.clip_data = offers;
        self.clip_source = Some(source);
    }

    /// A host selection offer while a nap-vm window has keyboard focus goes to the guest.
    pub fn forward_selection(&mut self) {
        self.forward_offer(true);
    }

    /// Forwards the selection as files (when `files` and all are on shares), else text (office
    /// apps add a picture of it), else PNG.
    fn forward_offer(&mut self, files: bool) {
        if !self.focused || self.clip.own || self.link.is_none() {
            return;
        }
        let Some(offer) = self
            .data_device
            .as_ref()
            .and_then(|d| d.data().selection_offer())
        else {
            return;
        };
        let Some(mime) = offer.with_mime_types(|m| {
            [URI_LIST]
                .into_iter()
                .skip(usize::from(!files))
                .chain(CLIP_MIMES)
                .chain([PNG])
                .find(|w| m.iter().any(|x| x == w))
        }) else {
            return;
        };
        let Ok(pipe) = offer.receive(mime.into()) else {
            return;
        };
        let max = if mime == PNG {
            CLIP_MAX_IMAGE
        } else {
            CLIP_MAX_BYTES
        };
        let mut data = Vec::new();
        let inserted = self.loop_handle.insert_source(pipe, move |_, file, app| {
            // Level-triggered: one read per wake-up never blocks.
            let mut chunk = [0u8; 65536];
            match unsafe { file.get_mut() }.read(&mut chunk) {
                Ok(n) if n > 0 && data.len() <= max => {
                    data.extend_from_slice(&chunk[..n]);
                    return PostAction::Continue;
                }
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                    ) =>
                {
                    return PostAction::Continue;
                }
                _ => {}
            }
            let data = std::mem::take(&mut data);
            match mime {
                URI_LIST => match share::uris_to_guest(&data, &app.shares) {
                    Some(paths) => app.send_clipboard(MIME_PATHS, paths.into_bytes()),
                    // Not (only) files on the shares: the next format.
                    None => app.forward_offer(false),
                },
                PNG if data.len() <= max => app.send_clipboard(PNG, data),
                PNG => {}
                _ => app.send_clipboard("text/plain", ctl::cap_text(&data)),
            }
            PostAction::Remove
        });
        if let Err(e) = inserted {
            eprintln!("nap-vmd: clipboard read: {e}");
        }
    }

    fn send_clipboard(&mut self, mime: &str, data: Vec<u8>) {
        if self.clip.host_is_new(&data) {
            self.send(&HostMsg::Clipboard {
                mime: mime.into(),
                data,
            });
        }
    }
}

pub fn run(addr: String) -> io::Result<()> {
    let sock = ctl::socket_path()?;
    let (listener, _lock) = ctl::bind(&sock)?;
    let _sock = ctl::RemoveOnDrop(sock);
    let conn = Connection::connect_to_env().map_err(io::Error::other)?;
    let (globals, queue) = registry_queue_init(&conn).map_err(io::Error::other)?;
    let qh = queue.handle();
    let mut event_loop: EventLoop<App> = EventLoop::try_new().map_err(io::Error::other)?;
    let handle = event_loop.handle();
    WaylandSource::new(conn.clone(), queue)
        .insert(handle.clone())
        .map_err(io::Error::other)?;

    let compositor = CompositorState::bind(&globals, &qh).map_err(io::Error::other)?;
    let viewporter =
        SimpleGlobal::<WpViewporter, 1>::bind(&globals, &qh).map_err(io::Error::other)?;
    let (done_tx, done_rx) = channel::channel::<Done>();
    let hypr_events = hypr::events();
    let mut app = App {
        registry_state: RegistryState::new(&globals),
        seat_state: SeatState::new(&globals, &qh),
        output_state: OutputState::new(&globals, &qh),
        shm: Shm::bind(&globals, &qh).map_err(io::Error::other)?,
        compositor,
        xdg_shell: XdgShell::bind(&globals, &qh).map_err(io::Error::other)?,
        viewporter,
        qh: qh.clone(),
        pool: None,
        link: None,
        sessions: Sessions::new(SHM_SIZE, 0),
        wins: HashMap::new(),
        by_surface: HashMap::new(),
        cursor: Cursor::default(),
        hypr: hypr_events.is_some(),
        reconnected: None,
        loop_handle: handle.clone(),
        pressed: Pressed::default(),
        stale_ups: vec![],
        repeat: (25, 600),
        repeat_token: None,
        waiters: Waiters::default(),
        welcome: None,
        link_error: None,
        display: None,
        clip: ClipSync::default(),
        data_mgr: DataDeviceManagerState::bind(&globals, &qh)
            .inspect_err(|e| eprintln!("nap-vmd: no clipboard sync: {e}"))
            .ok(),
        data_device: None,
        clip_source: None,
        clip_data: vec![],
        shares: share::from_env(),
        motion: Motion::default(),
        frames: HashMap::new(),
        motion_token: None,
        locks: Locks::default(),
        kb_serial: 0,
        focused: false,
        xkb: Xkb::new(&Xkb::env_locale()),
        theme: None,
        signal: event_loop.get_signal(),
        paused: Arc::new(AtomicBool::new(false)),
        pid_app: HashMap::new(),
        idle: qmp::Idle::new(qmp::idle_limit()),
        apps: apps::Refresher::start(apps::refresh),
        slugs: apps::Slugs::default(),
        ram_base: apps::base_ram_gb(),
        ram: None,
        awake: apps::Awake::default(),
        bg: Bg::new(done_tx),
        geom_inflight: HashSet::new(),
        geom_dirty: HashSet::new(),
        stopping: false,
        idle_epoch: 0,
        ram_busy: false,
        ram_retry: None,
    };
    // A pause left by an earlier daemon would hide the guest: wake it.
    if app.bg.vm.status() == "paused" {
        qmp::cont().ok();
        app.bg.vm.set_status("running");
    }
    handle
        .insert_source(done_rx, |ev, _, app| {
            if let channel::Event::Msg(d) = ev {
                app.on_done(d);
            }
        })
        .map_err(|e| io::Error::other(e.to_string()))?;

    let (tx, rx) = channel::channel();
    handle
        .insert_source(rx, |ev, _, app| {
            if let channel::Event::Msg(ev) = ev {
                app.on_link(ev);
            }
        })
        .map_err(|e| io::Error::other(e.to_string()))?;
    app.paused = link::spawn(addr, tx);

    // Off Omarchy there is nothing to watch; the guest keeps its own colours.
    if let Ok(fd) = theme::watch() {
        handle
            .insert_source(
                Generic::new(fd, Interest::READ, Mode::Level),
                |_, fd, app| {
                    theme::drain(fd);
                    app.sync_theme();
                    Ok(PostAction::Continue)
                },
            )
            .map_err(|e| io::Error::other(e.to_string()))?;
    }

    if let Some(sock) = hypr_events {
        sock.set_nonblocking(true)?;
        let mut buf = Vec::new();
        handle
            .insert_source(
                Generic::new(sock, Interest::READ, Mode::Level),
                move |_, sock, app| {
                    let mut chunk = [0u8; 4096];
                    loop {
                        // SAFETY of API: Generic hands out a NoIoDrop wrapper, read through it.
                        match unsafe { sock.get_mut() }.read(&mut chunk) {
                            Ok(0) => {
                                app.hypr = false;
                                return Ok(PostAction::Remove);
                            }
                            Ok(n) => buf.extend_from_slice(&chunk[..n]),
                            Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                            Err(_) => {
                                app.hypr = false;
                                return Ok(PostAction::Remove);
                            }
                        }
                    }
                    while let Some(i) = buf.iter().position(|&b| b == b'\n') {
                        let line: Vec<u8> = buf.drain(..=i).collect();
                        if let Some(ev) = hypr::parse(String::from_utf8_lossy(&line).trim_end()) {
                            app.on_hypr(ev);
                        }
                    }
                    Ok(PostAction::Continue)
                },
            )
            .map_err(|e| io::Error::other(e.to_string()))?;
    }

    ctl::serve(&handle, listener)?;
    sleep::spawn(&handle);
    let result = event_loop
        .run(Duration::from_millis(250), &mut app, |app| app.tick())
        .map_err(io::Error::other);
    // `quit` (or a loop error): close every window and leave no socket behind.
    let hwnds: Vec<u64> = app.wins.keys().copied().collect();
    hwnds.into_iter().for_each(|h| app.destroy_window(h));
    conn.flush().ok();
    result
}

impl CompositorHandler for App {
    fn scale_factor_changed(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlSurface,
        new_factor: i32,
    ) {
        // ponytail: integer scales only; Hyprland's exact (fractional) scale comes from its IPC.
        if !self.hypr {
            let hwnds: Vec<u64> = self.wins.keys().copied().collect();
            for h in hwnds {
                self.set_scale(h, f64::from(new_factor));
            }
        }
    }
    fn transform_changed(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlSurface,
        _: wl_output::Transform,
    ) {
    }
    fn frame(&mut self, _: &Connection, _: &QueueHandle<Self>, surface: &WlSurface, _: u32) {
        // The host frame callback paces the coalesced pointer: one `Pointer` per frame.
        self.flush_motion();
        let Some(hwnd) = self.hwnd_of(surface) else {
            return;
        };
        let armed = self.frames.get_mut(&hwnd).is_some_and(Frame::fired);
        if armed {
            // The frame held back for this callback owns the commit now.
            self.commit_now(hwnd);
        }
    }
    fn surface_enter(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlSurface,
        _: &wl_output::WlOutput,
    ) {
    }
    fn surface_leave(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlSurface,
        _: &wl_output::WlOutput,
    ) {
    }
}

impl OutputHandler for App {
    fn output_state(&mut self) -> &mut OutputState {
        &mut self.output_state
    }
    fn new_output(&mut self, _: &Connection, _: &QueueHandle<Self>, _: wl_output::WlOutput) {}
    fn update_output(&mut self, _: &Connection, _: &QueueHandle<Self>, _: wl_output::WlOutput) {}
    fn output_destroyed(&mut self, _: &Connection, _: &QueueHandle<Self>, _: wl_output::WlOutput) {}
}

impl ShmHandler for App {
    fn shm_state(&mut self) -> &mut Shm {
        &mut self.shm
    }
}

impl SeatHandler for App {
    fn seat_state(&mut self) -> &mut SeatState {
        &mut self.seat_state
    }
    fn new_seat(&mut self, _: &Connection, _: &QueueHandle<Self>, _: wl_seat::WlSeat) {}
    fn new_capability(
        &mut self,
        _: &Connection,
        qh: &QueueHandle<Self>,
        seat: wl_seat::WlSeat,
        cap: Capability,
    ) {
        match cap {
            Capability::Pointer => {
                if let Ok(p) = self.seat_state.get_pointer(qh, &seat) {
                    self.cursor.pointer = Some(p);
                }
            }
            Capability::Keyboard => {
                seat.get_keyboard(qh, ());
                self.data_device = self.data_mgr.as_ref().map(|m| m.get_data_device(qh, &seat));
            }
            _ => {}
        }
    }
    fn remove_capability(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: wl_seat::WlSeat,
        _: Capability,
    ) {
    }
    fn remove_seat(&mut self, _: &Connection, _: &QueueHandle<Self>, _: wl_seat::WlSeat) {}
}

impl WindowHandler for App {
    fn request_close(&mut self, _: &Connection, _: &QueueHandle<Self>, window: &Window) {
        if let Some(hwnd) = self.hwnd_of(window.wl_surface()) {
            if self.link.is_none() {
                // Nobody to ask: an orphaned window closes locally.
                self.destroy_window(hwnd);
            } else {
                self.send(&HostMsg::Close { hwnd });
            }
        }
    }

    fn configure(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        window: &Window,
        c: WindowConfigure,
        _: u32,
    ) {
        let Some(hwnd) = self.hwnd_of(window.wl_surface()) else {
            return;
        };
        let (mw, mh) = self.display.map_or((u32::MAX, u32::MAX), |d| (d.w, d.h));
        let Some(w) = self.wins.get_mut(&hwnd) else {
            return;
        };
        let first = !w.configured;
        w.configured = true;
        let mut place = false;
        // Hyprland puts `maximized` on every toplevel at map to suppress client decorations and
        // never uses it for a real maximize (that is just a bigger size): it is not a state.
        let state = if c.is_fullscreen() {
            WinState::Fullscreen
        } else {
            WinState::Normal
        };
        if w.resizable && state != w.state {
            w.state = state;
            place = true;
        }
        if let (Some(lw), Some(lh)) = c.new_size {
            // The compositor's window size in guest pixels: one guest pixel per physical pixel.
            // The guest window is the only size source; its own rect only feeds the buffers.
            // Clipped to the guest desktop, which is all Windows will honour anyway.
            let px = hypr::guest_size((lw.get(), lh.get()), w.scale);
            let px = (px.0.min(mw), px.1.min(mh));
            // A size the guest answered with another one twice is not asked for again, and a
            // window without a thick frame keeps the size its guest gave it: nothing is asked of
            // it, the first frame's size becomes its own (see `Win::resizable`).
            if w.resizable && px != w.placed && !w.given_up(px) {
                w.placed = px;
                w.placed_at = Some(Instant::now());
                place = true;
            }
        }
        let place = (place && w.placed != (0, 0)).then_some(HostMsg::Place {
            hwnd,
            rect: Rect {
                x: w.origin.0,
                y: w.origin.1,
                w: w.placed.0,
                h: w.placed.1,
            },
            state: w.state,
        });
        let pending = w.pending.take();
        let moved = place.is_some() && w.hypr_addr.is_some();
        if let Some(p) = place {
            self.send(&p);
        }
        if let Some(p) = pending {
            self.present_current(hwnd, p);
        }
        if first || moved {
            self.refresh_placement(hwnd);
        }
    }
}

impl PopupHandler for App {
    fn configure(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        popup: &Popup,
        c: PopupConfigure,
    ) {
        let Some(hwnd) = self.hwnd_of(popup.wl_surface()) else {
            return;
        };
        let Some(w) = self.wins.get_mut(&hwnd) else {
            return;
        };
        trace!(
            "popup {hwnd:#x} configured at {:?} {}x{} logical",
            c.position, c.width, c.height
        );
        if !w.configured {
            w.configured = true;
            if let Some(p) = w.pending.take() {
                self.present_current(hwnd, p);
            }
        } else if matches!(c.kind, ConfigureKind::Reposition { .. }) {
            // The new spot applies with a commit.
            w.surface.commit();
        }
    }

    fn done(&mut self, _: &Connection, _: &QueueHandle<Self>, popup: &Popup) {
        // Dismissed by the compositor (its owner went away). The guest decides when its popup
        // closes, so only the host side goes.
        if let Some(hwnd) = self.hwnd_of(popup.wl_surface()) {
            self.destroy_window(hwnd);
            self.send(&HostMsg::Untrack { hwnd });
        }
    }
}

impl ProvidesRegistryState for App {
    fn registry(&mut self) -> &mut RegistryState {
        &mut self.registry_state
    }
    registry_handlers!(OutputState, SeatState);
}

impl AsMut<SimpleGlobal<WpViewporter, 1>> for App {
    fn as_mut(&mut self) -> &mut SimpleGlobal<WpViewporter, 1> {
        &mut self.viewporter
    }
}

impl Dispatch<WpViewport, ()> for App {
    fn event(
        _: &mut Self,
        _: &WpViewport,
        _: wp_viewport::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<WlShmPool, ()> for App {
    fn event(
        _: &mut Self,
        _: &WlShmPool,
        _: wl_shm_pool::Event,
        _: &(),
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<WlBuffer, BufData> for App {
    fn event(
        app: &mut Self,
        _: &WlBuffer,
        event: wl_buffer::Event,
        d: &BufData,
        _: &Connection,
        _: &QueueHandle<Self>,
    ) {
        if matches!(event, wl_buffer::Event::Release) {
            app.release_and_reap(d.hwnd, d.buf, d.serial);
        }
    }
}

delegate_data_device!(App);
impl DataDeviceHandler for App {
    fn enter(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlDataDevice,
        _: f64,
        _: f64,
        _: &WlSurface,
    ) {
    }
    fn leave(&mut self, _: &Connection, _: &QueueHandle<Self>, _: &WlDataDevice) {}
    fn motion(&mut self, _: &Connection, _: &QueueHandle<Self>, _: &WlDataDevice, _: f64, _: f64) {}
    fn selection(&mut self, _: &Connection, _: &QueueHandle<Self>, _: &WlDataDevice) {
        self.forward_selection();
    }
    fn drop_performed(&mut self, _: &Connection, _: &QueueHandle<Self>, _: &WlDataDevice) {}
}

impl DataOfferHandler for App {
    fn source_actions(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &mut DragOffer,
        _: DndAction,
    ) {
    }
    fn selected_action(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &mut DragOffer,
        _: DndAction,
    ) {
    }
}

impl DataSourceHandler for App {
    fn accept_mime(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlDataSource,
        _: Option<String>,
    ) {
    }
    fn send_request(
        &mut self,
        _: &Connection,
        _: &QueueHandle<Self>,
        _: &WlDataSource,
        mime: String,
        fd: WritePipe,
    ) {
        let Some((_, data)) = self.clip_data.iter().find(|o| o.0 == mime) else {
            return;
        };
        // The reader may be slow: the write must not stall the loop.
        let (data, mut out) = (data.clone(), File::from(OwnedFd::from(fd)));
        std::thread::spawn(move || out.write_all(&data).ok());
    }
    fn cancelled(&mut self, _: &Connection, _: &QueueHandle<Self>, _: &WlDataSource) {
        self.clip.own = false;
        self.clip_source = None;
    }
    fn dnd_dropped(&mut self, _: &Connection, _: &QueueHandle<Self>, _: &WlDataSource) {}
    fn dnd_finished(&mut self, _: &Connection, _: &QueueHandle<Self>, _: &WlDataSource) {}
    fn action(&mut self, _: &Connection, _: &QueueHandle<Self>, _: &WlDataSource, _: DndAction) {}
}

delegate_compositor!(App);
delegate_output!(App);
delegate_shm!(App);
delegate_seat!(App);
delegate_pointer!(App);
delegate_xdg_popup!(App);
delegate_xdg_shell!(App);
delegate_xdg_window!(App);
delegate_simple!(App, WpViewporter, 1);
delegate_registry!(App);

#[cfg(test)]
mod tests {
    use super::*;

    /// `()` stands in for the `wl_callback` proxy: the scheduling is what is under test.
    type F = Frame<()>;

    #[test]
    fn pointer_on_a_popup_maps_to_the_popup_rect() {
        // Notepad's File menu at guest (10, 170), 439x384, shown at scale 2 as a popup of the
        // window at guest (8, 74): the compositor places it at (1, 48) logical from its owner.
        let menu = Rect {
            x: 10,
            y: 170,
            w: 439,
            h: 384,
        };
        // "New Window", second row, as the host pointer reports it on the popup surface.
        assert_eq!(to_guest(menu, 2.0, (60.0, 35.0)), (130, 240));
        assert_eq!(to_guest(menu, 2.0, (0.0, 0.0)), (10, 170));
        // The same spot on the owner's surface lands on the same guest pixel, give or take the
        // half logical pixel the popup offset rounds away.
        let owner = Rect {
            x: 8,
            y: 74,
            w: 3184,
            h: 1918,
        };
        assert_eq!(to_guest(owner, 2.0, (1.0 + 60.0, 48.0 + 35.0)), (130, 240));
    }

    #[test]
    fn odd_sizes_are_padded_and_shown_one_to_one() {
        // The 439x384 menu at scale 2: padded to 440x384, destination 220x192 = 440x384 px.
        assert_eq!(align(2.0), 2);
        assert_eq!(align(1.5), 1);
        assert_eq!(align(1.0), 1);
        assert_eq!(logical_px(439, 2.0), 220);
        assert_eq!(logical_px(440, 2.0), 220);
        assert_eq!(logical_px(265, 2.0), 133);
        assert_eq!(logical_px(441, 3.0), 147);
        assert_eq!(logical_px(1, 2.0), 1);
        let r = |x, y, w, h| Rect { x, y, w, h };
        // Touching the right edge grows over the pad column, the bottom over the pad row.
        assert_eq!(
            pad_damage(r(400, 0, 39, 10), (439, 265), (1, 1)),
            r(400, 0, 40, 10)
        );
        assert_eq!(
            pad_damage(r(0, 260, 10, 5), (439, 265), (1, 1)),
            r(0, 260, 10, 6)
        );
        assert_eq!(
            pad_damage(r(0, 0, 439, 265), (439, 265), (1, 1)),
            r(0, 0, 440, 266)
        );
        assert_eq!(
            pad_damage(r(5, 5, 10, 10), (439, 265), (1, 1)),
            r(5, 5, 10, 10)
        );
        assert_eq!(
            pad_damage(r(0, 0, 439, 265), (439, 265), (0, 0)),
            r(0, 0, 439, 265)
        );
    }

    #[test]
    fn without_a_callback_the_frame_commits_at_once() {
        let mut f = F::default();
        let now = Instant::now();
        assert_eq!(f.arrived(0, 7, now), (None, None));
        assert_eq!(f.armed, None, "a committed frame holds nothing back");
    }

    #[test]
    fn a_fresh_callback_holds_the_frame_and_the_newest_wins() {
        let now = Instant::now();
        let mut f = F {
            cb: Some(((), now)),
            armed: None,
        };
        // Frame 1 waits for the callback that is on its way.
        assert_eq!(f.arrived(1, 7, now), (None, Some(now + FRAME_WAIT)));
        // Frame 2 replaces it: the never-committed frame 1 is the caller's to free.
        assert_eq!(f.arrived(2, 7, now), (Some((1, 7)), Some(now + FRAME_WAIT)));
        assert_eq!(f.armed, Some((2, 7)));
        // The callback fires once and commits what is waiting.
        assert!(f.fired());
        assert_eq!(f.armed, None);
        assert!(f.cb.is_none());
        assert!(
            !f.fired(),
            "a callback that fired once does not commit again"
        );
    }

    #[test]
    fn a_callback_that_never_came_does_not_hold_frames_back() {
        let now = Instant::now();
        let mut f = F {
            cb: Some(((), now - FRAME_WAIT)),
            armed: None,
        };
        // A surface the compositor does not present sends no callback: commit anyway.
        assert_eq!(f.arrived(1, 7, now), (None, None));
        assert!(!f.fired(), "nothing waited for the stale callback");
        assert!(f.cb.is_none());
    }

    #[test]
    fn a_held_frame_is_committed_when_its_callback_never_comes() {
        let at = Instant::now();
        let mut f = F {
            cb: Some(((), at)),
            armed: None,
        };
        // Held for the callback; the caller's timer runs out at the deadline. No callback and
        // no newer frame ever come (the last frame of a burst, a surface not presented).
        assert_eq!(f.arrived(1, 7, at), (None, Some(at + FRAME_WAIT)));
        assert!(
            f.lost(at + FRAME_WAIT),
            "the frame is committed without the callback"
        );
        assert_eq!(f.armed, None);
        // The callback is still owed: the next frame does not wait for it again.
        assert_eq!(f.arrived(2, 7, at + FRAME_WAIT), (None, None));
    }

    #[test]
    fn a_deadline_of_a_callback_that_came_commits_nothing() {
        let at = Instant::now();
        let mut f = F {
            cb: Some(((), at)),
            armed: None,
        };
        assert_eq!(f.arrived(1, 7, at), (None, Some(at + FRAME_WAIT)));
        assert!(f.fired());
        // The commit asked for a new callback, and a newer frame waits for that one.
        let next = at + Duration::from_millis(8);
        f.cb = Some(((), next));
        assert_eq!(f.arrived(2, 7, next), (None, Some(next + FRAME_WAIT)));
        assert!(
            !f.lost(at + FRAME_WAIT),
            "the first deadline belongs to a callback that came"
        );
        assert_eq!(f.armed, Some((2, 7)));
    }
}
