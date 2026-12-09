//! Guest display mode and DPI. The virtual display driver (`Root\MttVDD`) is made the only
//! desktop monitor at the host monitor's pixel size and refresh rate, with the DPI matching the
//! host scale — one guest pixel then is one host physical pixel.
use nap_vm_agent::geom::dpi_rel;
use windows::Win32::Devices::Display::*;
use windows::Win32::Foundation::{LUID, POINTL, WIN32_ERROR};
use windows::Win32::Graphics::Gdi::*;
use windows::core::PCWSTR;

fn devices() -> Vec<DISPLAY_DEVICEW> {
    let mut v = Vec::new();
    for i in 0.. {
        let mut d = DISPLAY_DEVICEW {
            cb: size_of::<DISPLAY_DEVICEW>() as u32,
            ..Default::default()
        };
        if !unsafe { EnumDisplayDevicesW(PCWSTR::null(), i, &mut d, 0) }.as_bool() {
            break;
        }
        if d.StateFlags.0 & DISPLAY_DEVICE_ATTACHED_TO_DESKTOP.0 != 0 {
            v.push(d);
        }
    }
    v
}

fn name(d: &DISPLAY_DEVICEW) -> String {
    String::from_utf16_lossy(&d.DeviceName)
        .trim_end_matches('\0')
        .to_string()
}

/// The virtual display driver (`MttVDD`, device name "Virtual Display Driver").
fn is_virtual(d: &DISPLAY_DEVICEW) -> bool {
    String::from_utf16_lossy(&d.DeviceString)
        .to_ascii_lowercase()
        .contains("virtual display")
}

fn current_mode(device: &DISPLAY_DEVICEW) -> DEVMODEW {
    let mut m = DEVMODEW {
        dmSize: size_of::<DEVMODEW>() as u16,
        ..Default::default()
    };
    unsafe {
        EnumDisplaySettingsW(
            PCWSTR(device.DeviceName.as_ptr()),
            ENUM_CURRENT_SETTINGS,
            &mut m,
        )
    }
    .as_bool();
    m
}

/// Makes the virtual display the only desktop monitor at `w`x`h`@`hz`: the QEMU display
/// (virtio-vga, kept for the boot and install console) is detached, so no window opens on it.
/// `Err` when the virtual display is not attached or the mode is not supported.
fn set_mode(w: u32, h: u32, hz: u32) -> Result<(), String> {
    let devs = devices();
    let target = devs
        .iter()
        .find(|d| is_virtual(d))
        .ok_or("no virtual display")?;
    let cur = current_mode(target);
    let pos = unsafe { cur.Anonymous1.Anonymous2.dmPosition };
    let primary = target.StateFlags.0 & DISPLAY_DEVICE_PRIMARY_DEVICE.0 != 0;
    if devs.len() == 1
        && primary
        && cur.dmPelsWidth == w
        && cur.dmPelsHeight == h
        && (hz == 0 || cur.dmDisplayFrequency == hz)
        && pos.x == 0
        && pos.y == 0
    {
        return Ok(());
    }
    let change = |dev: &DISPLAY_DEVICEW, m: &DEVMODEW, flags: CDS_TYPE| unsafe {
        ChangeDisplaySettingsExW(PCWSTR(dev.DeviceName.as_ptr()), Some(m), None, flags, None)
    };
    let mut want = cur;
    want.Anonymous1.Anonymous2.dmPosition = POINTL { x: 0, y: 0 };
    want.dmPelsWidth = w;
    want.dmPelsHeight = h;
    want.dmFields = DM_POSITION | DM_PELSWIDTH | DM_PELSHEIGHT;
    if hz != 0 {
        want.dmDisplayFrequency = hz;
        want.dmFields |= DM_DISPLAYFREQUENCY;
    }
    let flags = CDS_UPDATEREGISTRY | CDS_NORESET | CDS_SET_PRIMARY;
    let mut rc = change(target, &want, flags);
    if rc == DISP_CHANGE_BADMODE && hz != 0 {
        // Retry without pinning the refresh rate.
        want.dmFields = DM_POSITION | DM_PELSWIDTH | DM_PELSHEIGHT;
        rc = change(target, &want, flags);
    }
    if rc != DISP_CHANGE_SUCCESSFUL {
        return Err(format!("set primary {w}x{h}@{hz} failed rc={}", rc.0));
    }
    let me = name(target);
    let mut detach_failed = Vec::new();
    for d in devs.iter().filter(|d| name(d) != me) {
        // Zero size detaches the display from the desktop.
        let off = DEVMODEW {
            dmSize: size_of::<DEVMODEW>() as u16,
            dmFields: DM_POSITION | DM_PELSWIDTH | DM_PELSHEIGHT,
            ..Default::default()
        };
        let rc = change(d, &off, CDS_UPDATEREGISTRY | CDS_NORESET);
        if rc != DISP_CHANGE_SUCCESSFUL {
            detach_failed.push(format!("{} rc={}", name(d), rc.0));
        }
    }
    let apply = unsafe { ChangeDisplaySettingsExW(PCWSTR::null(), None, None, CDS_TYPE(0), None) };
    match (apply == DISP_CHANGE_SUCCESSFUL, detach_failed.is_empty()) {
        (true, true) => Ok(()),
        (true, false) => Err(format!("detach failed: {}", detach_failed.join(", "))),
        (false, _) => Err(format!(
            "apply rc={}; detach failed: {detach_failed:?}",
            apply.0
        )),
    }
}

/// Undocumented `DisplayConfig*DeviceInfo` packets for the DPI scale (types -3 get, -4 set).
#[repr(C)]
struct GetDpi {
    header: DISPLAYCONFIG_DEVICE_INFO_HEADER,
    min_rel: i32,
    cur_rel: i32,
    max_rel: i32,
}

#[repr(C)]
struct SetDpi {
    header: DISPLAYCONFIG_DEVICE_INFO_HEADER,
    rel: i32,
}

fn header(kind: i32, size: usize, adapter: LUID, id: u32) -> DISPLAYCONFIG_DEVICE_INFO_HEADER {
    DISPLAYCONFIG_DEVICE_INFO_HEADER {
        r#type: DISPLAYCONFIG_DEVICE_INFO_TYPE(kind),
        size: size as u32,
        adapterId: adapter,
        id,
    }
}

fn set_dpi(percent: u32) -> String {
    let (mut np, mut nm) = (0u32, 0u32);
    if unsafe { GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, &mut np, &mut nm) }
        != WIN32_ERROR(0)
    {
        return "dpi query failed".into();
    }
    let mut paths = vec![DISPLAYCONFIG_PATH_INFO::default(); np as usize];
    let mut modes = vec![DISPLAYCONFIG_MODE_INFO::default(); nm as usize];
    let rc = unsafe {
        QueryDisplayConfig(
            QDC_ONLY_ACTIVE_PATHS,
            &mut np,
            paths.as_mut_ptr(),
            &mut nm,
            modes.as_mut_ptr(),
            None,
        )
    };
    if rc != WIN32_ERROR(0) {
        return "dpi query failed".into();
    }
    let mut log = String::new();
    let mut unreadable = 0;
    for (i, p) in paths.iter().take(np as usize).enumerate() {
        let (adapter, id) = (p.sourceInfo.adapterId, p.sourceInfo.id);
        let mut get = GetDpi {
            header: header(-3, size_of::<GetDpi>(), adapter, id),
            min_rel: 0,
            cur_rel: 0,
            max_rel: 0,
        };
        if unsafe { DisplayConfigGetDeviceInfo(&mut get.header) } != 0 {
            unreadable += 1;
            continue;
        }
        let rel = dpi_rel(percent, get.min_rel, get.max_rel);
        if rel == get.cur_rel {
            continue;
        }
        let set = SetDpi {
            header: header(-4, size_of::<SetDpi>(), adapter, id),
            rel,
        };
        let rc = unsafe { DisplayConfigSetDeviceInfo(&set.header) };
        log += &format!("path{i} dpi->{percent}% rc={rc} ");
    }
    if unreadable > 0 {
        log += &format!("dpi unreadable on {unreadable} path(s)");
    }
    if log.is_empty() {
        "dpi ok".into()
    } else {
        log.trim().into()
    }
}

/// Applies mode and DPI; blocking, run it off the network thread. Returns a one-line status for
/// the log. The DPI only changes together with the mode: an unplugged virtual display would
/// otherwise rescale the desktop the host is mapping.
pub fn apply(w: u32, h: u32, hz: u32, dpi: u32) -> String {
    match set_mode(w, h, hz) {
        Err(e) => e,
        Ok(()) => format!("mode {w}x{h}@{hz}; {}", set_dpi(dpi)),
    }
}
