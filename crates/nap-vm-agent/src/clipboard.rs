//! Clipboard sync (text, PNG images, files) and the guest's URL handler. A message-only window
//! (invisible) receives `WM_CLIPBOARDUPDATE`, and `WM_COPYDATA` from `nap-vm-agent --open-url`.
use std::ffi::c_void;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc::Sender;
use std::sync::{LazyLock, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

use nap_vm_agent::clipfmt::{
    dib_to_png, hdrop_to_paths, is_web_url, paths_to_hdrop, png_to_dib, utf16,
};
use nap_vm_proto::{GuestMsg, MIME_PATHS};
use windows::Win32::Foundation::{GlobalFree, HANDLE, HGLOBAL, HWND, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::DataExchange::*;
use windows::Win32::System::Memory::{
    GMEM_MOVEABLE, GlobalAlloc, GlobalLock, GlobalSize, GlobalUnlock,
};
use windows::Win32::UI::WindowsAndMessaging::*;
use windows::core::{PCWSTR, w};

const CF_DIB: u32 = 8;
const CF_UNICODETEXT: u32 = 13;
const CF_HDROP: u32 = 15;
const MAX_CHARS: usize = 1 << 20;
const MAX_PNG: usize = 16 << 20;
/// DIBs read for conversion to PNG (a 4K BGRA screenshot is 33 MiB).
const MAX_DIB: usize = 128 << 20;
const MIME: &str = "text/plain;charset=utf-8";
const PNG: &str = "image/png";
const CLASS: PCWSTR = w!("NapVmClipboard");
/// `WM_COPYDATA` tag of a URL from `--open-url`.
const OPEN_URL: usize = 0x4857_5552;
const EDGE: &str = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe";

static SINK: LazyLock<Mutex<Option<Sender<GuestMsg>>>> = LazyLock::new(Default::default);
/// The message-only window. It owns the clipboard whenever the host set it, so its own
/// updates are recognised by `GetClipboardOwner` without a race.
static WINDOW: AtomicUsize = AtomicUsize::new(0);

fn sink_lock() -> MutexGuard<'static, Option<Sender<GuestMsg>>> {
    SINK.lock().unwrap_or_else(PoisonError::into_inner)
}

pub fn set_sink(sink: Option<Sender<GuestMsg>>) {
    *sink_lock() = sink;
}

fn registered(name: PCWSTR) -> u32 {
    unsafe { RegisterClipboardFormatW(name) }
}

fn open(owner: Option<HWND>) -> bool {
    for _ in 0..20 {
        if unsafe { OpenClipboard(owner) }.is_ok() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    false
}

/// At most `max` bytes of a clipboard format.
fn get(format: u32, max: usize) -> Option<Vec<u8>> {
    if unsafe { IsClipboardFormatAvailable(format) }.is_err() || !open(None) {
        return None;
    }
    let data = (|| unsafe {
        let g = HGLOBAL(GetClipboardData(format).ok()?.0);
        let p = GlobalLock(g) as *const u8;
        if p.is_null() {
            return None;
        }
        let v = std::slice::from_raw_parts(p, GlobalSize(g).min(max)).to_vec();
        GlobalUnlock(g).ok();
        Some(v)
    })();
    unsafe { CloseClipboard().ok() };
    data
}

fn get_text() -> Option<String> {
    let b = get(CF_UNICODETEXT, (MAX_CHARS + 1) * 2)?;
    let units = utf16(&b);
    let end = units.iter().position(|&c| c == 0).unwrap_or(units.len());
    // Oversized text is truncated, not dropped.
    Some(String::from_utf16_lossy(&units[..end.min(MAX_CHARS)]))
}

/// The guest clipboard for the host: files, else text (Office adds pictures of text), else PNG.
fn read() -> Option<(&'static str, Vec<u8>)> {
    // Over the cap the list would end mid-path: not sent at all.
    const MAX_DROP: usize = 1 << 20;
    let drop = get(CF_HDROP, MAX_DROP + 1).filter(|d| d.len() <= MAX_DROP);
    if let Some(p) = drop.as_deref().and_then(hdrop_to_paths) {
        return Some((MIME_PATHS, p.into_bytes()));
    }
    if let Some(t) = get_text() {
        return Some((MIME, t.into_bytes()));
    }
    let png = get(registered(w!("PNG")), MAX_PNG + 1)
        .or_else(|| get(CF_DIB, MAX_DIB).as_deref().and_then(dib_to_png))?;
    (png.len() <= MAX_PNG).then_some((PNG, png))
}

/// Replaces the guest clipboard with `items` (format, bytes).
fn set(items: &[(u32, &[u8])]) {
    let owner = HWND(WINDOW.load(Ordering::Relaxed) as *mut _);
    if owner.0.is_null() || !open(Some(owner)) {
        return;
    }
    unsafe {
        EmptyClipboard().ok();
        for &(format, data) in items {
            let Ok(g) = GlobalAlloc(GMEM_MOVEABLE, data.len()) else {
                continue;
            };
            let p = GlobalLock(g) as *mut u8;
            if p.is_null() {
                GlobalFree(Some(g)).ok();
                continue;
            }
            std::ptr::copy_nonoverlapping(data.as_ptr(), p, data.len());
            GlobalUnlock(g).ok();
            if SetClipboardData(format, Some(HANDLE(g.0))).is_err() {
                GlobalFree(Some(g)).ok();
            }
        }
        CloseClipboard().ok();
    }
}

static HOST: LazyLock<std::sync::mpsc::Sender<(String, Vec<u8>)>> = LazyLock::new(|| {
    let (tx, rx) = std::sync::mpsc::channel::<(String, Vec<u8>)>();
    // Off the network loop: opening the clipboard retries and a PNG converts for a while.
    std::thread::spawn(move || {
        while let Ok(mut item) = rx.recv() {
            while let Ok(newer) = rx.try_recv() {
                item = newer;
            }
            set_host(&item.0, &item.1);
        }
    });
    tx
});

/// Queues host clipboard data (`HostMsg::Clipboard`); a burst collapses to its newest item.
pub fn set_host_async(mime: String, data: Vec<u8>) {
    HOST.send((mime, data)).ok();
}

/// Puts host clipboard data on the guest clipboard.
fn set_host(mime: &str, data: &[u8]) {
    if mime.starts_with("text/plain") {
        let text = String::from_utf8_lossy(data);
        let units: Vec<u8> = text
            .encode_utf16()
            .take(MAX_CHARS)
            .chain([0])
            .flat_map(u16::to_le_bytes)
            .collect();
        set(&[(CF_UNICODETEXT, &units)]);
    } else if mime == PNG {
        if let Some(dib) = png_to_dib(data) {
            set(&[(registered(w!("PNG")), data), (CF_DIB, &dib)]);
        }
    } else if mime == MIME_PATHS {
        let drop = paths_to_hdrop(&String::from_utf8_lossy(data));
        // DROPEFFECT_COPY: Explorer copies the files instead of moving them off the share.
        let effect = 1u32.to_le_bytes();
        set(&[
            (CF_HDROP, &drop),
            (registered(w!("Preferred DropEffect")), &effect),
        ]);
    }
}

/// `nap-vm-agent --open-url URL`, Edge's open command (vm-firstlogon step 'url-handler'): the
/// running agent sends http(s)/mailto links to the host; Edge opens the rest (local .htm files
/// share Edge's ProgID) and every link while the host is not linked.
pub fn open_url(url: &str) {
    let web = is_web_url(url);
    let bytes: Vec<u8> = url.encode_utf16().flat_map(u16::to_le_bytes).collect();
    let cds = COPYDATASTRUCT {
        dwData: OPEN_URL,
        cbData: bytes.len() as u32,
        lpData: bytes.as_ptr() as *mut c_void,
    };
    let agent = unsafe { FindWindowExW(Some(HWND_MESSAGE), None, CLASS, PCWSTR::null()) };
    let sent = web
        && agent.is_ok_and(|h| {
            let l = LPARAM(&cds as *const _ as isize);
            // Bounded: a stuck clipboard pump must not hang Edge's link handler.
            let mut handled = 0usize;
            let ok = unsafe {
                SendMessageTimeoutW(
                    h,
                    WM_COPYDATA,
                    WPARAM(0),
                    l,
                    SMTO_ABORTIFHUNG,
                    2000,
                    Some(&mut handled),
                )
            };
            ok.0 != 0 && handled == 1
        });
    if !sent {
        std::process::Command::new(EDGE)
            .args(["--single-argument", url])
            .spawn()
            .ok();
    }
}

unsafe extern "system" fn wnd_proc(h: HWND, msg: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    if msg == WM_CLIPBOARDUPDATE {
        let own = unsafe { GetClipboardOwner() }.is_ok_and(|o| o == h);
        // The sink is cloned out: reading the clipboard must not hold the lock.
        let sink = sink_lock().clone();
        if !own
            && let Some(sink) = sink
            && let Some((mime, data)) = read()
        {
            sink.send(GuestMsg::Clipboard {
                mime: mime.into(),
                data,
            })
            .ok();
        }
        return LRESULT(0);
    }
    if msg == WM_COPYDATA {
        let cds = unsafe { &*(l.0 as *const COPYDATASTRUCT) };
        if cds.dwData != OPEN_URL || cds.lpData.is_null() {
            return LRESULT(0);
        }
        let bytes =
            unsafe { std::slice::from_raw_parts(cds.lpData as *const u8, cds.cbData as usize) };
        let url = String::from_utf16_lossy(&utf16(bytes));
        // Second fence behind the host's own check: only web links leave the guest.
        let sent = is_web_url(&url)
            && sink_lock()
                .as_ref()
                .is_some_and(|s| s.send(GuestMsg::OpenUrl { url }).is_ok());
        return LRESULT(sent.into());
    }
    unsafe { DefWindowProcW(h, msg, w, l) }
}

/// Creates the message-only window and pumps its messages forever; run on a dedicated thread.
pub fn run() {
    unsafe {
        let wc = WNDCLASSW {
            lpfnWndProc: Some(wnd_proc),
            lpszClassName: CLASS,
            ..Default::default()
        };
        RegisterClassW(&wc);
        let Ok(h) = CreateWindowExW(
            WINDOW_EX_STYLE(0),
            CLASS,
            CLASS,
            WINDOW_STYLE(0),
            0,
            0,
            0,
            0,
            Some(HWND_MESSAGE),
            None,
            None,
            None,
        ) else {
            crate::diag("clipboard: CreateWindowExW failed");
            return;
        };
        WINDOW.store(h.0 as usize, Ordering::Relaxed);
        // The agent runs elevated; `--open-url` runs at the caller's (medium) integrity.
        ChangeWindowMessageFilterEx(h, WM_COPYDATA, MSGFLT_ALLOW, None).ok();
        if AddClipboardFormatListener(h).is_err() {
            crate::diag("clipboard: AddClipboardFormatListener failed");
            return;
        }
        let mut msg = MSG::default();
        while GetMessageW(&mut msg, None, 0, 0).as_bool() {
            DispatchMessageW(&msg);
        }
    }
}
