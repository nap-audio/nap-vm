//! Window placement. `Place` carries the VISIBLE rect (what capture shows and the host tiles);
//! `MoveWindow` takes the outer rect, so the invisible resize borders are compensated (ported
//! from `ResizeForHost` in agent.ps1). A worker thread keeps requests in order and keeps a hung
//! app from stalling the network loop.
use std::ffi::c_void;
use std::sync::mpsc::{self, Sender};

use nap_vm_agent::geom::{clamp_origin, frame_pad};
use nap_vm_proto::{Rect, WinState};
use windows::Win32::Foundation::{HANDLE, HWND, RECT};
use windows::Win32::UI::WindowsAndMessaging::*;
use windows::core::w;

use crate::windows_events::{hwnd_from, rect, visible_rect};

/// Dropping the placer stops its thread.
pub struct Placer(Sender<(u64, Rect, WinState)>);

impl Placer {
    pub fn new() -> Placer {
        let (tx, rx) = mpsc::channel::<(u64, Rect, WinState)>();
        std::thread::spawn(move || {
            for (id, r, s) in rx {
                place(hwnd_from(id), r, s);
            }
        });
        Placer(tx)
    }

    pub fn place(&self, hwnd: u64, r: Rect, state: WinState) {
        self.0.send((hwnd, r, state)).ok();
    }
}

/// Window property holding the style a borderless-fullscreen window had before; it dies with
/// the window.
const SAVED_STYLE: windows::core::PCWSTR = w!("nap-vm.style");

/// Borderless fullscreen strips caption and frame; any other state puts them back.
unsafe fn set_borderless(h: HWND, on: bool) {
    unsafe {
        let saved = GetPropW(h, SAVED_STYLE).0 as isize;
        let style = if on && saved == 0 {
            let style = GetWindowLongPtrW(h, GWL_STYLE);
            SetPropW(h, SAVED_STYLE, Some(HANDLE(style as *mut c_void))).ok();
            style & !((WS_CAPTION | WS_THICKFRAME).0 as isize)
        } else if !on && saved != 0 {
            RemovePropW(h, SAVED_STYLE).ok();
            saved
        } else {
            return;
        };
        SetWindowLongPtrW(h, GWL_STYLE, style);
        let flags = SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE;
        SetWindowPos(h, None, 0, 0, 0, 0, flags).ok();
    }
}

fn place(h: HWND, r: Rect, state: WinState) {
    unsafe {
        // The host compositor owns the window state; the guest mirrors it on `r`. A window
        // minimized or maximized in the guest is restored first: a maximized one keeps its
        // maximized layout at any rect, and its own maximize is not the host's.
        set_borderless(h, state == WinState::Fullscreen);
        if IsIconic(h).as_bool() || IsZoomed(h).as_bool() {
            ShowWindow(h, SW_RESTORE).ok().ok();
        }
        let mut outer = RECT::default();
        if GetWindowRect(h, &mut outer).is_err() {
            return;
        }
        let pad = frame_pad(rect(outer), visible_rect(h));
        let (sw, sh) = (GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN));
        let x = clamp_origin(r.x, sw, r.w as i32);
        let y = clamp_origin(r.y, sh, r.h as i32);
        MoveWindow(
            h,
            x - pad.left,
            y - pad.top,
            r.w as i32 + pad.w,
            r.h as i32 + pad.h,
            true,
        )
        .ok();
    }
}
