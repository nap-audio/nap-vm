//! Application launch. `Launch{app, args, env}`: `app` is exe or shell: ; env passed to CreateProcess.
use std::path::Path;
use std::sync::mpsc::Sender;

use nap_vm_proto::GuestMsg;
use windows::Win32::Foundation::CloseHandle;
use windows::Win32::System::Com::{
    CLSCTX_LOCAL_SERVER, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx,
};
use windows::Win32::System::Threading::{
    CREATE_UNICODE_ENVIRONMENT, CreateProcessW, PROCESS_INFORMATION, STARTUPINFOW,
};
use windows::Win32::UI::Shell::{
    AO_NONE, ApplicationActivationManager, IApplicationActivationManager,
};
use windows::core::{HSTRING, PCWSTR, PWSTR};

use nap_vm_agent::cmdline::{command_line, joined};
use nap_vm_agent::envblock;

use crate::windows_events::{cancel_launch, expect_launch, set_launch_pid};

const APPS_FOLDER: &str = r"shell:AppsFolder\";

/// Starts `app` on a worker thread (COM, and `CreateProcessW` can block on slow disks).
pub fn launch(
    app: String,
    args: Vec<String>,
    env: std::collections::HashMap<String, String>,
    tx: Sender<GuestMsg>,
) {
    std::thread::spawn(move || {
        let r = match app.get(..APPS_FOLDER.len()) {
            Some(p) if p.eq_ignore_ascii_case(APPS_FOLDER) => {
                if !env.is_empty() {
                    tx.send(GuestMsg::Log {
                        text: format!("launch {app}: env ignored for packaged apps"),
                    })
                    .ok();
                }
                activate(&app[APPS_FOLDER.len()..], &args).map(|pid| {
                    expect_launch(app.clone(), Some(pid), None);
                })
            }
            _ => start(&app, &args, env, &tx),
        };
        if let Err(e) = r {
            tx.send(GuestMsg::Log {
                text: format!("launch {app}: {e}"),
            })
            .ok();
            tx.send(GuestMsg::Launched {
                app,
                pid: 0,
                hwnd: None,
            })
            .ok();
        }
    });
}

fn start(
    exe: &str,
    args: &[String],
    env: std::collections::HashMap<String, String>,
    tx: &Sender<GuestMsg>,
) -> windows::core::Result<()> {
    // An exe launch always starts a process (a second document/instance); only pid launches
    // (packaged apps) report an already-open window.
    // (`None`: no host connected, nobody to report to.)
    let Some(pending) = expect_launch(exe.to_string(), None, Some(exe.to_string())) else {
        return Ok(());
    };
    let mut cmd: Vec<u16> = command_line(exe, args).encode_utf16().chain([0]).collect();
    let dir = Path::new(exe)
        .parent()
        .map(|p| HSTRING::from(p.as_os_str()));
    let si = STARTUPINFOW {
        cb: size_of::<STARTUPINFOW>() as u32,
        ..Default::default()
    };
    let mut pi = PROCESS_INFORMATION::default();
    // Profile vars extend the agent's own environment (a bare block would drop PATH, SystemRoot…);
    // vars_os + lossy: `env::vars` panics on non-Unicode values.
    let env_block: Option<Vec<u16>> = (!env.is_empty()).then(|| {
        let base = std::env::vars_os().map(|(k, v)| {
            (
                k.to_string_lossy().into_owned(),
                v.to_string_lossy().into_owned(),
            )
        });
        let (b, rejected) = envblock::build(base, env);
        if !rejected.is_empty() {
            tx.send(GuestMsg::Log {
                text: format!("launch {exe}: env keys rejected: {rejected:?}"),
            })
            .ok();
        }
        b
    });
    let env_ptr: *const std::ffi::c_void = env_block
        .as_ref()
        .map_or(std::ptr::null(), |b| b.as_ptr().cast());
    let created = unsafe {
        CreateProcessW(
            &HSTRING::from(exe),
            Some(PWSTR(cmd.as_mut_ptr())),
            None,
            None,
            false,
            if env_ptr.is_null() {
                Default::default()
            } else {
                CREATE_UNICODE_ENVIRONMENT
            },
            if env_ptr.is_null() {
                None
            } else {
                Some(env_ptr)
            },
            dir.as_ref().map_or(PCWSTR::null(), |d| PCWSTR(d.as_ptr())),
            &si,
            &mut pi,
        )
    };
    if let Err(e) = created {
        // No stale entry: the failure is reported once by the caller.
        cancel_launch(pending);
        return Err(e);
    }
    set_launch_pid(pending, pi.dwProcessId);
    unsafe {
        CloseHandle(pi.hThread).ok();
        CloseHandle(pi.hProcess).ok();
    }
    Ok(())
}

/// Packaged app: returns the pid of the activated app process (the existing one when running).
fn activate(aumid: &str, args: &[String]) -> windows::core::Result<u32> {
    unsafe {
        CoInitializeEx(None, COINIT_MULTITHREADED).ok()?;
        let m: IApplicationActivationManager =
            CoCreateInstance(&ApplicationActivationManager, None, CLSCTX_LOCAL_SERVER)?;
        m.ActivateApplication(&HSTRING::from(aumid), &HSTRING::from(joined(args)), AO_NONE)
    }
}
