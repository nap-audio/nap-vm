use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Rect {
    pub x: i32,
    pub y: i32,
    pub w: u32,
    pub h: u32,
}

/// Kind of guest window.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum WindowKind {
    Toplevel,
    Dialog,
    OwnedPopup,
}

/// Guest display mode; `dpi` is a scale in percent.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct DisplayMode {
    pub w: u32,
    pub h: u32,
    pub hz: u32,
    pub dpi: u32,
}

/// Window state the host compositor gives a toplevel; the guest window mirrors it.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub enum WinState {
    #[default]
    Normal,
    /// Not sent: Hyprland's xdg `maximized` only suppresses client decorations. Kept so the
    /// wire discriminants (and `PROTO_VERSION`) stay as they are.
    Maximized,
    /// Borderless, covering `Place`'s rect.
    Fullscreen,
}

/// Host to guest.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum HostMsg {
    /// First message: protocol version, shm generation and the host's nonce (see `auth`).
    Hello {
        proto: u32,
        generation: u64,
        nonce: [u8; 32],
    },
    /// Start an application with its arguments and extra environment variables (CreateProcess).
    Launch {
        app: String,
        args: Vec<String>,
        env: std::collections::HashMap<String, String>,
    },
    /// Start capturing a window.
    Track { hwnd: u64 },
    /// Stop capturing a window.
    Untrack { hwnd: u64 },
    /// Three shm buffers (heap offsets) for a window. Offset 0 means "no buffer" (single-buffer
    /// fallback leaves the others 0; all zero detaches the window, e.g. after eviction).
    Buffers {
        hwnd: u64,
        /// Identifies this buffer set; echoed in `Frame` and `Release`.
        serial: u32,
        w: u32,
        h: u32,
        stride: u32,
        offsets: [u64; 3],
        /// Columns and rows past `w`/`h` (inside `stride`) the agent fills with the window's last
        /// column/row: the host shows the buffer padded to whole logical pixels, so the compositor
        /// samples it 1:1 instead of stretching an odd size by a pixel.
        pad: (u32, u32),
    },
    /// The host is done with buffer `buf`.
    Release { hwnd: u64, buf: u8, serial: u32 },
    /// Move/resize a window and set its state.
    Place {
        hwnd: u64,
        rect: Rect,
        state: WinState,
    },
    /// Absolute pointer position in guest desktop coordinates.
    Pointer { x: i32, y: i32 },
    /// Mouse button: 1 left, 2 right, 3 middle, 4 x1, 5 x2. `hwnd`: the window whose surface the
    /// host pointer is on (0 = unknown); the click goes to it whatever the guest z-order is.
    Button { button: u8, down: bool, hwnd: u64 },
    /// Scroll in WHEEL_DELTA units.
    Wheel { dx: i32, dy: i32 },
    /// Keyboard scancode event.
    Key {
        scancode: u16,
        extended: bool,
        down: bool,
    },
    /// Ask a window to close.
    Close { hwnd: u64 },
    /// Focus a window.
    Focus { hwnd: u64 },
    /// Clipboard contents from the host: UTF-8 text (`text/plain…`), PNG (`image/png`) or
    /// files ([`crate::MIME_PATHS`]).
    Clipboard { mime: String, data: Vec<u8> },
    /// Change the guest display mode.
    Display(DisplayMode),
    /// Run a script in the guest; the child is killed after `timeout_s` seconds (0 = never).
    Exec { script: String, timeout_s: u32 },
    /// Host wall clock (Unix epoch, ms); sent after the VM was paused and on link up. The agent
    /// sets the guest's system time.
    Clock { unix_ms: u64 },
    /// Ask the guest for its lock-key state; `GuestMsg::Locks` answers.
    QueryLocks,
    /// Host colour scheme: dark or light, accent as 0xRRGGBB.
    Theme { dark: bool, accent: u32 },
    /// Text the host keymap produced that no scancode stands for (compose, AltGr, non-ASCII
    /// symbols); typed as Unicode.
    Text { text: String },
    /// Open the GUI of a background/tray app whose processes run as `process` (image name
    /// without `.exe`): click its notification-area icon, else show a hidden window of it.
    /// `GuestMsg::AppShown` answers.
    ShowApp { process: String },
    /// The host's proof after the agent's `Challenge` (see `auth`).
    Auth { proof: [u8; 32] },
}

/// Guest to host.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum GuestMsg {
    /// Reply to `Hello`.
    Welcome {
        /// `PROTO_VERSION` this agent speaks; the host refuses another one.
        proto: u32,
        agent_version: String,
        /// Git hash (+`-dirty`) the agent was built from: tells builds apart that share a
        /// `PROTO_VERSION`.
        build: String,
        adapter: String,
        display: DisplayMode,
    },
    /// A window appeared.
    WindowNew {
        hwnd: u64,
        pid: u32,
        owner: Option<u64>,
        class: String,
        title: String,
        rect: Rect,
        kind: WindowKind,
        minimized: bool,
        /// The user (and so the host) can resize it: it has a thick frame. A window without one
        /// keeps its own size; the compositor is told that size is fixed.
        resizable: bool,
        /// Lowercased full image path of the (hosted) process; "" when it cannot be read.
        exe: String,
        /// Application User Model ID of a packaged (UWP) process.
        aumid: Option<String>,
    },
    /// A window's title and/or rect changed.
    WindowChanged {
        hwnd: u64,
        title: Option<String>,
        rect: Option<Rect>,
        minimized: Option<bool>,
    },
    /// A window disappeared.
    WindowGone { hwnd: u64 },
    /// Result of `Launch`.
    Launched {
        app: String,
        pid: u32,
        hwnd: Option<u64>,
    },
    /// New frame in buffer `buf`; `damage` is this frame's damaged rects. `generation` is the
    /// shm generation from `Hello` the pixels were written under.
    Frame {
        hwnd: u64,
        buf: u8,
        generation: u64,
        serial: u32,
        w: u32,
        h: u32,
        damage: Vec<Rect>,
    },
    /// Cursor shape (sent only on change); straight (non-premultiplied) alpha BGRA pixels.
    /// Hidden cursor: `w == h == 0` and no pixels.
    Cursor {
        hotspot: (u32, u32),
        w: u32,
        h: u32,
        bgra: Vec<u8>,
    },
    /// Clipboard contents from the guest; `mime` as in `HostMsg::Clipboard`.
    Clipboard { mime: String, data: Vec<u8> },
    /// Result of `Exec`.
    ExecResult {
        rc: i32,
        stdout: String,
        stderr: String,
    },
    /// Agent log line.
    Log { text: String },
    /// Reply to `QueryLocks`: the guest's own Caps Lock and Num Lock state.
    Locks { caps: bool, num: bool },
    /// A Start Menu shortcut was added, renamed or deleted: the host re-runs app discovery.
    AppsChanged,
    /// A link was opened in the guest (its default browser is the agent): the host opens it.
    OpenUrl { url: String },
    /// Reply to `ShowApp`: what was done, or why nothing could be.
    AppShown {
        process: String,
        ok: bool,
        detail: String,
    },
    /// Reply to `Hello`: the agent's nonce and its proof (see `auth`); `Welcome` follows `Auth`.
    Challenge { nonce: [u8; 32], proof: [u8; 32] },
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{read_msg, write_msg};
    use std::io::{Cursor, ErrorKind};

    fn rt<M: serde::Serialize + serde::de::DeserializeOwned + PartialEq + std::fmt::Debug>(m: M) {
        let mut buf = Vec::new();
        write_msg(&mut buf, &m).unwrap();
        assert_eq!(read_msg::<_, M>(&mut Cursor::new(buf)).unwrap(), m);
    }

    fn host_samples() -> Vec<HostMsg> {
        let r = Rect {
            x: -1,
            y: -2,
            w: 3,
            h: 4,
        };
        vec![
            HostMsg::Hello {
                proto: 3,
                generation: 2,
                nonce: [5; 32],
            },
            HostMsg::Auth { proof: [6; 32] },
            HostMsg::Launch {
                app: "a".into(),
                args: vec!["x y".into()],
                env: std::collections::HashMap::new(),
            },
            HostMsg::Track { hwnd: 1 },
            HostMsg::Untrack { hwnd: 1 },
            HostMsg::Buffers {
                hwnd: 1,
                serial: 5,
                w: 2,
                h: 3,
                stride: 8,
                offsets: [4096, 5000, 6000],
                pad: (1, 0),
            },
            HostMsg::Release {
                hwnd: 1,
                buf: 2,
                serial: 5,
            },
            HostMsg::Place {
                hwnd: 1,
                rect: r,
                state: WinState::Fullscreen,
            },
            HostMsg::Pointer { x: -1, y: 2 },
            HostMsg::Button {
                button: 3,
                down: true,
                hwnd: 7,
            },
            HostMsg::Wheel { dx: -120, dy: 240 },
            HostMsg::Key {
                scancode: 0x1c,
                extended: true,
                down: false,
            },
            HostMsg::Close { hwnd: 1 },
            HostMsg::Focus { hwnd: 1 },
            HostMsg::Clipboard {
                mime: "text/plain".into(),
                data: vec![1, 2],
            },
            HostMsg::Display(DisplayMode {
                w: 1,
                h: 2,
                hz: 60,
                dpi: 150,
            }),
            HostMsg::Exec {
                script: "dir".into(),
                timeout_s: 40,
            },
            HostMsg::Clock {
                unix_ms: 1_760_000_000_000,
            },
            HostMsg::QueryLocks,
            HostMsg::Theme {
                dark: true,
                accent: 0xf7768e,
            },
            HostMsg::Text {
                text: "é€".into()
            },
            HostMsg::ShowApp {
                process: "AudioGridderServer".into(),
            },
        ]
    }
    fn guest_samples() -> Vec<GuestMsg> {
        let r = Rect {
            x: -1,
            y: -2,
            w: 3,
            h: 4,
        };
        let display = DisplayMode {
            w: 1,
            h: 2,
            hz: 60,
            dpi: 100,
        };
        vec![
            GuestMsg::Challenge {
                nonce: [7; 32],
                proof: [8; 32],
            },
            GuestMsg::Welcome {
                proto: 10,
                agent_version: "1".into(),
                build: "abc".into(),
                adapter: "gpu".into(),
                display,
            },
            GuestMsg::WindowNew {
                hwnd: 1,
                pid: 2,
                owner: Some(3),
                class: "c".into(),
                title: "t".into(),
                rect: r,
                kind: WindowKind::Dialog,
                minimized: true,
                resizable: false,
                exe: "c:\\x.exe".into(),
                aumid: Some("P!A".into()),
            },
            GuestMsg::WindowChanged {
                hwnd: 1,
                title: Some("x".into()),
                rect: None,
                minimized: Some(false),
            },
            GuestMsg::WindowGone { hwnd: 1 },
            GuestMsg::Launched {
                app: "a".into(),
                pid: 2,
                hwnd: None,
            },
            GuestMsg::Frame {
                hwnd: 1,
                buf: 0,
                generation: 4,
                serial: 5,
                w: 2,
                h: 3,
                damage: vec![r, r],
            },
            GuestMsg::Cursor {
                hotspot: (2, 3),
                w: 1,
                h: 1,
                bgra: vec![0; 4],
            },
            GuestMsg::Clipboard {
                mime: "m".into(),
                data: vec![],
            },
            GuestMsg::ExecResult {
                rc: -1,
                stdout: "o".into(),
                stderr: "e".into(),
            },
            GuestMsg::Log { text: "w".into() },
            GuestMsg::Locks {
                caps: true,
                num: false,
            },
            GuestMsg::AppsChanged,
            GuestMsg::OpenUrl {
                url: "https://example.org/".into(),
            },
            GuestMsg::AppShown {
                process: "p".into(),
                ok: false,
                detail: "not running".into(),
            },
        ]
    }

    #[test]
    fn roundtrip_every_variant() {
        host_samples().into_iter().for_each(rt);
        guest_samples().into_iter().for_each(rt);
    }

    /// FNV-1a over the encoding of every sample. A layout change (field, order, type, variant)
    /// changes the hash; it must come with a `PROTO_VERSION` bump, then update both numbers.
    #[test]
    fn wire_layout_is_tied_to_proto_version() {
        let mut bytes = Vec::new();
        host_samples()
            .iter()
            .for_each(|m| write_msg(&mut bytes, m).unwrap());
        guest_samples()
            .iter()
            .for_each(|m| write_msg(&mut bytes, m).unwrap());
        let hash = bytes.iter().fold(0xcbf29ce484222325u64, |h, b| {
            (h ^ *b as u64).wrapping_mul(0x100000001b3)
        });
        assert_eq!(
            (crate::PROTO_VERSION, hash),
            (12, 9514504917198971076),
            "wire layout changed: bump PROTO_VERSION, then update this pair"
        );
    }

    #[test]
    fn oversized_length_rejected() {
        let buf = (64u32 * 1024 * 1024 + 1).to_le_bytes();
        let e = read_msg::<_, HostMsg>(&mut Cursor::new(buf)).unwrap_err();
        assert_eq!(e.kind(), ErrorKind::InvalidData);
    }

    #[test]
    fn truncated_stream_is_unexpected_eof() {
        let mut buf = Vec::new();
        write_msg(
            &mut buf,
            &HostMsg::Launch {
                app: "abc".into(),
                args: vec![],
                env: std::collections::HashMap::new(),
            },
        )
        .unwrap();
        buf.pop();
        let e = read_msg::<_, HostMsg>(&mut Cursor::new(buf)).unwrap_err();
        assert_eq!(e.kind(), ErrorKind::UnexpectedEof);
    }
}
