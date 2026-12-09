//! Start Menu watcher: a shortcut added, renamed or deleted under either Programs folder (an
//! install or uninstall) tells the host, which re-runs app discovery.
use std::sync::mpsc::{self, Sender};
use std::sync::{LazyLock, Mutex, PoisonError};
use std::time::Duration;

use nap_vm_agent::notify::names_shortcut;
use nap_vm_proto::GuestMsg;
use windows::Win32::Foundation::CloseHandle;
use windows::Win32::Storage::FileSystem::*;
use windows::core::HSTRING;

/// Installers write their shortcuts in a burst: one message once it has been quiet this long.
const DEBOUNCE: Duration = Duration::from_secs(2);

static SINK: LazyLock<Mutex<Option<Sender<GuestMsg>>>> = LazyLock::new(Default::default);

pub fn set_sink(sink: Option<Sender<GuestMsg>>) {
    *SINK.lock().unwrap_or_else(PoisonError::into_inner) = sink;
}

/// Watches the machine's and the user's Programs folder; runs forever on its own thread.
pub fn run() {
    let (tx, rx) = mpsc::channel();
    for var in ["ProgramData", "APPDATA"] {
        if let Ok(base) = std::env::var(var) {
            let tx = tx.clone();
            std::thread::spawn(move || {
                watch(
                    &format!(r"{base}\Microsoft\Windows\Start Menu\Programs"),
                    &tx,
                )
            });
        }
    }
    drop(tx);
    while rx.recv().is_ok() {
        while rx.recv_timeout(DEBOUNCE).is_ok() {}
        if let Some(s) = &*SINK.lock().unwrap_or_else(PoisonError::into_inner) {
            s.send(GuestMsg::AppsChanged).ok();
        }
    }
}

/// How long to wait before watching a folder again after the watch failed (folder missing,
/// handle lost).
const RETRY: Duration = Duration::from_secs(30);

/// [`watch_once`], again and again until the receiver is gone.
fn watch(dir: &str, tx: &Sender<()>) {
    while !watch_once(dir, tx) {
        std::thread::sleep(RETRY);
    }
}

/// Blocks on `dir`'s file-name changes, recursively, and signals each batch naming a shortcut.
/// True when the receiver is gone, false when the watch failed.
fn watch_once(dir: &str, tx: &Sender<()>) -> bool {
    let Ok(h) = (unsafe {
        CreateFileW(
            &HSTRING::from(dir),
            FILE_LIST_DIRECTORY.0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
            None,
        )
    }) else {
        return false;
    };
    // u32s: the buffer must be DWORD-aligned.
    let mut buf = vec![0u32; 4096];
    let gone = loop {
        let mut n = 0u32;
        let read = unsafe {
            ReadDirectoryChangesW(
                h,
                buf.as_mut_ptr().cast(),
                (buf.len() * 4) as u32,
                true,
                FILE_NOTIFY_CHANGE_FILE_NAME,
                Some(&mut n),
                None,
                None,
            )
        };
        if read.is_err() {
            break false;
        }
        let bytes = unsafe { std::slice::from_raw_parts(buf.as_ptr().cast::<u8>(), n as usize) };
        // n == 0: more changes than the buffer holds, all dropped; one may have been a shortcut.
        if (n == 0 || names_shortcut(bytes)) && tx.send(()).is_err() {
            break true;
        }
    };
    unsafe { CloseHandle(h).ok() };
    gone
}
