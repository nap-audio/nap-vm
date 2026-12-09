// No console window: the agent is started by a scheduled task at logon.
#![cfg_attr(windows, windows_subsystem = "windows")]

#[cfg(windows)]
mod adapter;
#[cfg(windows)]
mod capture;
#[cfg(windows)]
mod clipboard;
#[cfg(windows)]
mod cursor;
#[cfg(windows)]
mod display;
#[cfg(windows)]
mod input;
#[cfg(windows)]
mod launch;
#[cfg(windows)]
mod net;
#[cfg(windows)]
mod place;
#[cfg(windows)]
mod show;
#[cfg(windows)]
mod startmenu;
#[cfg(windows)]
mod stats;
#[cfg(windows)]
mod systime;
#[cfg(windows)]
mod theme;
#[cfg(windows)]
mod windows_events;

/// Logs a fatal (unhandled) access violation (fault address, module base) for post-mortems: a silent
/// agent exit leaves no other trace (the process runs without a console).
#[cfg(windows)]
unsafe extern "system" fn on_crash(
    i: *const windows::Win32::System::Diagnostics::Debug::EXCEPTION_POINTERS,
) -> i32 {
    unsafe {
        let r = &*(*i).ExceptionRecord;
        if r.ExceptionCode.0 as u32 == 0xC000_0005 {
            let base = windows::Win32::System::LibraryLoader::GetModuleHandleW(
                windows::core::PCWSTR::null(),
            )
            .unwrap_or_default()
            .0 as usize;
            let text = format!(
                "access violation at {:#x} (agent base {base:#x}), info {:?}\n",
                r.ExceptionAddress as usize,
                &r.ExceptionInformation[..2]
            );
            std::fs::write(r"C:\Windows\Temp\nap-vm-agent-crash.txt", text).ok();
        }
    }
    0
}

/// Appends a line to the agent's own log: the process has no console and the host may not be
/// connected.
#[cfg(windows)]
pub fn diag(text: &str) {
    use std::io::Write;
    if let Ok(mut f) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(r"C:\Windows\Temp\nap-vm-agent.log")
    {
        writeln!(f, "{text}").ok();
    }
}

/// A panic ends only its thread; the agent stays "connected" while that part is dead. Record it in
/// `nap-vm-agent-panic.log` and tell the host.
#[cfg(windows)]
fn install_panic_hook() {
    std::panic::set_hook(Box::new(|info| {
        let thread = std::thread::current();
        let text = format!("panic in thread {:?}: {info}", thread.name().unwrap_or("?"));
        std::fs::write(
            r"C:\Windows\Temp\nap-vm-agent-panic.log",
            format!("{text}\n"),
        )
        .ok();
        windows_events::try_log(text);
    }));
}

#[cfg(windows)]
fn main() {
    // Edge's ProgID runs this for links (vm-firstlogon step 'url-handler'): hand over and exit.
    // A `"` in the link splits it into more arguments; never start a second agent for that.
    if let [_, flag, url @ ..] = &std::env::args().collect::<Vec<_>>()[..]
        && flag == "--open-url"
    {
        return clipboard::open_url(&url.join(" "));
    }
    install_panic_hook();
    unsafe {
        windows::Win32::System::Diagnostics::Debug::SetUnhandledExceptionFilter(Some(on_crash))
    };
    // Pinned for the process lifetime: once the last capture object is released the runtime
    // unloads GraphicsCapture.dll while a FrameArrived callback still runs, and the agent dies
    // with an execute fault on disconnect.
    unsafe {
        windows::Win32::System::LibraryLoader::LoadLibraryW(windows::core::w!(
            "GraphicsCapture.dll"
        ))
        .ok()
    };
    windows_events::init_dpi();
    capture::init_shm();
    // timeBeginPeriod(1) held only while >=1 window is tracked (see capture.rs)
    std::thread::spawn(windows_events::run_hook_thread);
    std::thread::spawn(clipboard::run);
    std::thread::spawn(startmenu::run);
    net::serve();
}

#[cfg(not(windows))]
fn main() {
    eprintln!("nap-vm-agent only runs on Windows");
    std::process::exit(1);
}
