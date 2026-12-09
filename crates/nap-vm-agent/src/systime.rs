//! Sets the guest system time from the host clock (the guest clock stands still while the VM is
//! paused). Needs `SeSystemtimePrivilege`; the agent runs elevated but the privilege is
//! disabled by default in the token.
use nap_vm_agent::civil::from_unix_ms;
use std::sync::mpsc::Sender;

use nap_vm_proto::GuestMsg;
use windows::Win32::Foundation::{
    CloseHandle, ERROR_NOT_ALL_ASSIGNED, GetLastError, HANDLE, LUID, SYSTEMTIME,
};
use windows::Win32::Security::*;
use windows::Win32::System::SystemInformation::SetSystemTime;
use windows::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
use windows::core::w;

fn enable_privilege() -> windows::core::Result<()> {
    unsafe {
        let mut token = HANDLE::default();
        OpenProcessToken(
            GetCurrentProcess(),
            TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
            &mut token,
        )?;
        let mut luid = LUID::default();
        let tp =
            LookupPrivilegeValueW(None, w!("SeSystemtimePrivilege"), &mut luid).and_then(|_| {
                let tp = TOKEN_PRIVILEGES {
                    PrivilegeCount: 1,
                    Privileges: [LUID_AND_ATTRIBUTES {
                        Luid: luid,
                        Attributes: SE_PRIVILEGE_ENABLED,
                    }],
                };
                AdjustTokenPrivileges(token, false, Some(&tp), 0, None, None)?;
                // Succeeds even when the privilege was not granted.
                if GetLastError() == ERROR_NOT_ALL_ASSIGNED {
                    return Err(ERROR_NOT_ALL_ASSIGNED.into());
                }
                Ok(())
            });
        CloseHandle(token).ok();
        tp
    }
}

/// Sets the system clock to `unix_ms` (UTC). Failures go to the host log, never fatal.
pub fn set(unix_ms: u64, log: &Sender<GuestMsg>) {
    let c = from_unix_ms(unix_ms);
    let st = SYSTEMTIME {
        wYear: c.year,
        wMonth: c.month,
        wDayOfWeek: c.weekday,
        wDay: c.day,
        wHour: c.hour,
        wMinute: c.minute,
        wSecond: c.second,
        wMilliseconds: c.millis,
    };
    if let Err(e) = enable_privilege().and_then(|()| unsafe { SetSystemTime(&st) }) {
        // No console here: the host log is the only place anyone looks.
        log.send(GuestMsg::Log {
            text: format!("cannot set the system time: {e}"),
        })
        .ok();
    }
}
