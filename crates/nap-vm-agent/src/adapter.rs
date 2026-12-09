//! DXGI adapter selection and display mode.
use nap_vm_proto::DisplayMode;
use windows::Win32::Foundation::POINT;
use windows::Win32::Graphics::Dxgi::{CreateDXGIFactory1, IDXGIAdapter1, IDXGIFactory1};
use windows::Win32::Graphics::Gdi::{
    DEVMODEW, ENUM_CURRENT_SETTINGS, EnumDisplaySettingsW, MONITOR_DEFAULTTOPRIMARY,
    MonitorFromPoint,
};
use windows::Win32::UI::HiDpi::{GetDpiForMonitor, MDT_EFFECTIVE_DPI};
use windows::core::PCWSTR;

/// The adapter with the most dedicated video memory (the dGPU when attached) and its
/// description; `None` adapter means "use WARP".
pub fn best() -> (String, Option<IDXGIAdapter1>) {
    let Ok(factory) = (unsafe { CreateDXGIFactory1::<IDXGIFactory1>() }) else {
        return ("unknown".into(), None);
    };
    let mut best: (usize, String, Option<IDXGIAdapter1>) = (0, "none".into(), None);
    for i in 0.. {
        let Ok(a) = (unsafe { factory.EnumAdapters1(i) }) else {
            break;
        };
        let Ok(d) = (unsafe { a.GetDesc1() }) else {
            continue;
        };
        let name = String::from_utf16_lossy(&d.Description)
            .trim_end_matches('\0')
            .to_string();
        if best.2.is_none() || d.DedicatedVideoMemory > best.0 {
            best = (d.DedicatedVideoMemory, name, Some(a));
        }
    }
    (best.1, best.2)
}

pub fn primary_display() -> DisplayMode {
    let mut dm = DEVMODEW {
        dmSize: size_of::<DEVMODEW>() as u16,
        ..Default::default()
    };
    // `dm` stays zeroed when the call fails.
    let _ = unsafe { EnumDisplaySettingsW(PCWSTR::null(), ENUM_CURRENT_SETTINGS, &mut dm) };
    DisplayMode {
        w: dm.dmPelsWidth,
        h: dm.dmPelsHeight,
        hz: dm.dmDisplayFrequency,
        dpi: primary_dpi(),
    }
}

/// Scale of the primary monitor in percent. `GetDpiForSystem` keeps the DPI of the session start,
/// so ask the monitor the desktop actually starts on.
fn primary_dpi() -> u32 {
    let (mut x, mut y) = (0, 0);
    let monitor = unsafe { MonitorFromPoint(POINT { x: 0, y: 0 }, MONITOR_DEFAULTTOPRIMARY) };
    match unsafe { GetDpiForMonitor(monitor, MDT_EFFECTIVE_DPI, &mut x, &mut y) } {
        Ok(()) if x > 0 => x * 100 / 96,
        _ => 100,
    }
}
