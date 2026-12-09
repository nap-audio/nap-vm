//! `ShowApp`: opens the GUI of a background/tray app. Clicks its notification-area icon (single,
//! then double), else shows a hidden or minimized window of it; the window then reaches the host
//! through the event hook like any other. Only processes named `<process>.exe` are touched.
use std::sync::mpsc::Sender;
use std::time::{Duration, Instant};

use nap_vm_agent::tray::{Icon, Step, click, icons, plan, restorable};
use nap_vm_proto::GuestMsg;
use windows::Win32::Foundation::{CloseHandle, HWND, LPARAM, WPARAM};
use windows::Win32::System::Diagnostics::Debug::ReadProcessMemory;
use windows::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW, TH32CS_SNAPPROCESS,
};
use windows::Win32::System::Memory::{
    MEM_COMMIT, MEM_PRIVATE, MEMORY_BASIC_INFORMATION, PAGE_READWRITE, VirtualQueryEx,
};
use windows::Win32::System::Threading::{OpenProcess, PROCESS_QUERY_INFORMATION, PROCESS_VM_READ};
use windows::Win32::UI::WindowsAndMessaging::*;
use windows::core::{BOOL, w};

use crate::windows_events::hwnd_from;

/// How long a step may take to show a window before the next one is tried.
const REVEAL: Duration = Duration::from_millis(700);
/// Explorer heap regions larger than this are not icon storage.
const MAX_REGION: usize = 256 << 20;

/// Works on its own thread (the heap scan and the waits take up to ~2.5 s) and answers with
/// `AppShown`.
pub fn show(process: String, tx: Sender<GuestMsg>) {
    std::thread::spawn(move || {
        let (ok, detail) = match run(&process) {
            Ok(d) => (true, d),
            Err(d) => (false, d),
        };
        tx.send(GuestMsg::AppShown {
            process,
            ok,
            detail,
        })
        .ok();
    });
}

fn run(process: &str) -> Result<String, String> {
    let pids = pids_of(&format!("{process}.exe"));
    if pids.is_empty() {
        return Err(format!("{process} is not running"));
    }
    // The app brings its window to the front itself, as after a real click.
    for &p in &pids {
        unsafe { AllowSetForegroundWindow(p).ok() };
    }
    let before: Vec<HWND> = windows_of(&pids)
        .into_iter()
        .filter(|&h| shown(h))
        .collect();
    let icon = tray_icon(&pids);
    for &step in plan(icon.is_some()) {
        let what = match (step, icon) {
            (Step::Click, Some(i)) => {
                post(i, false);
                "clicked its tray icon"
            }
            (Step::DoubleClick, Some(i)) => {
                post(i, true);
                "double-clicked its tray icon"
            }
            (Step::Restore, _) if restore(&windows_of(&pids)) => "showed its hidden window",
            _ => continue,
        };
        if revealed(&pids, &before) {
            return Ok(format!("{process}: {what}"));
        }
    }
    Err(format!(
        "{process}: {}",
        if icon.is_some() {
            "its tray icon opened no window and it has no hidden window"
        } else {
            "no tray icon and no hidden window found"
        }
    ))
}

fn pids_of(exe: &str) -> Vec<u32> {
    let Ok(snap) = (unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) }) else {
        return vec![];
    };
    let mut e = PROCESSENTRY32W {
        dwSize: size_of::<PROCESSENTRY32W>() as u32,
        ..Default::default()
    };
    let mut out = vec![];
    let mut more = unsafe { Process32FirstW(snap, &mut e) }.is_ok();
    while more {
        let n = e.szExeFile.iter().position(|&c| c == 0).unwrap_or(0);
        if String::from_utf16_lossy(&e.szExeFile[..n]).eq_ignore_ascii_case(exe) {
            out.push(e.th32ProcessID);
        }
        more = unsafe { Process32NextW(snap, &mut e) }.is_ok();
    }
    unsafe { CloseHandle(snap).ok() };
    out
}

fn pid_of(h: HWND) -> u32 {
    let mut pid = 0;
    unsafe { GetWindowThreadProcessId(h, Some(&mut pid)) };
    pid
}

/// Top-level windows of `pids`, front to back.
fn windows_of(pids: &[u32]) -> Vec<HWND> {
    struct Search<'a> {
        pids: &'a [u32],
        out: Vec<HWND>,
    }
    unsafe extern "system" fn each(h: HWND, l: LPARAM) -> BOOL {
        let s = unsafe { &mut *(l.0 as *mut Search) };
        if s.pids.contains(&pid_of(h)) {
            s.out.push(h);
        }
        true.into()
    }
    let mut s = Search { pids, out: vec![] };
    // The callback never stops early: no error to report.
    let _ = unsafe { EnumWindows(Some(each), LPARAM(&mut s as *mut _ as isize)) };
    s.out
}

fn shown(h: HWND) -> bool {
    unsafe { IsWindowVisible(h).as_bool() && !IsIconic(h).as_bool() }
}

/// Waits up to `REVEAL` for a window of `pids` that was not shown before.
fn revealed(pids: &[u32], before: &[HWND]) -> bool {
    let until = Instant::now() + REVEAL;
    loop {
        if windows_of(pids)
            .into_iter()
            .any(|h| shown(h) && !before.contains(&h))
        {
            return true;
        }
        if Instant::now() >= until {
            return false;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// The app's icon from explorer's heap (see `nap_vm_agent::tray`).
fn tray_icon(pids: &[u32]) -> Option<Icon> {
    let tray = unsafe { FindWindowW(w!("Shell_TrayWnd"), None) }.ok()?;
    let process = unsafe {
        OpenProcess(
            PROCESS_QUERY_INFORMATION | PROCESS_VM_READ,
            false,
            pid_of(tray),
        )
    }
    .ok()?;
    let mut buf = vec![];
    let mut addr = 0usize;
    let mut found = None;
    loop {
        let mut m = MEMORY_BASIC_INFORMATION::default();
        let len = size_of::<MEMORY_BASIC_INFORMATION>();
        if unsafe { VirtualQueryEx(process, Some(addr as *const _), &mut m, len) } == 0 {
            break;
        }
        if m.State == MEM_COMMIT
            && m.Type == MEM_PRIVATE
            && m.Protect == PAGE_READWRITE
            && m.RegionSize <= MAX_REGION
        {
            buf.resize(m.RegionSize, 0);
            let mut n = 0;
            let read = unsafe {
                ReadProcessMemory(
                    process,
                    m.BaseAddress,
                    buf.as_mut_ptr().cast(),
                    m.RegionSize,
                    Some(&mut n),
                )
            };
            if read.is_ok() {
                found = icons(&buf[..n]).find(|i| pids.contains(&pid_of(hwnd_from(i.hwnd))));
                if found.is_some() {
                    break;
                }
            }
        }
        addr = m.BaseAddress as usize + m.RegionSize;
    }
    unsafe { CloseHandle(process).ok() };
    found
}

fn post(icon: Icon, double: bool) {
    let h = hwnd_from(icon.hwnd);
    for (wparam, lparam) in click(icon.uid, double) {
        unsafe { PostMessageW(Some(h), icon.callback, WPARAM(wparam), LPARAM(lparam)).ok() };
    }
}

/// Shows the frontmost hidden or minimized captioned window of the app.
fn restore(wins: &[HWND]) -> bool {
    let Some(&h) = wins.iter().find(|&&h| unsafe {
        restorable(
            GetWindowLongW(h, GWL_STYLE) as u32,
            GetWindowLongW(h, GWL_EXSTYLE) as u32,
            IsWindowVisible(h).as_bool(),
            IsIconic(h).as_bool(),
        )
    }) else {
        return false;
    };
    unsafe {
        let cmd = if IsIconic(h).as_bool() {
            SW_RESTORE
        } else {
            SW_SHOW
        };
        let _ = ShowWindow(h, cmd);
        SetForegroundWindow(h).ok().ok();
    }
    true
}
