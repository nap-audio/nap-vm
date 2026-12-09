//! Host theme -> Windows colour scheme: light/dark for apps and the shell, accent for DWM.
use std::ffi::c_void;

use windows::Win32::Foundation::{LPARAM, WPARAM};
use windows::Win32::System::Registry::{HKEY_CURRENT_USER, REG_DWORD, RegSetKeyValueW};
use windows::Win32::UI::WindowsAndMessaging::*;
use windows::core::{PCWSTR, w};

fn set_dword(key: PCWSTR, name: PCWSTR, v: u32) {
    unsafe {
        RegSetKeyValueW(
            HKEY_CURRENT_USER,
            key,
            name,
            REG_DWORD.0,
            Some(&v as *const u32 as *const c_void),
            4,
        )
        .ok()
        .ok();
    }
}

/// `accent` is 0xRRGGBB.
pub fn apply(dark: bool, accent: u32) {
    let light = u32::from(!dark);
    let personalize = w!(r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize");
    set_dword(personalize, w!("AppsUseLightTheme"), light);
    set_dword(personalize, w!("SystemUsesLightTheme"), light);
    let [_, r, g, b] = accent.to_be_bytes();
    let dwm = w!(r"Software\Microsoft\Windows\DWM");
    // AccentColor is 0xAABBGGRR, ColorizationColor 0xAARRGGBB.
    set_dword(dwm, w!("AccentColor"), u32::from_le_bytes([r, g, b, 0xFF]));
    set_dword(dwm, w!("ColorizationColor"), 0xC400_0000 | accent);
    // A hung top-level window must not stall the network loop.
    std::thread::spawn(|| unsafe {
        SendMessageTimeoutW(
            HWND_BROADCAST,
            WM_SETTINGCHANGE,
            WPARAM(0),
            LPARAM(w!("ImmersiveColorSet").as_ptr() as isize),
            SMTO_ABORTIFHUNG,
            1000,
            None,
        );
    });
}
