//! Window capture: Windows.Graphics.Capture on one D3D11 device, damage rects read straight out
//! of a CPU-readable copy of each window and written into IVSHMEM buffers owned by the host.
//!
//! One thread owns the device and every window; the WGC callbacks only post `Cmd::Frame`.
//! Each window keeps `latest`, a staging texture of its current content, updated from the dirty rects
//! of every WGC frame (so the pool never starves, a static window can still be presented after
//! new `Buffers`, and "no free buffer" simply means: latest wins, damage accumulates).
use parking_lot::Mutex;
use std::collections::{HashMap, VecDeque};
use std::ffi::c_void;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError, Sender};
use std::time::{Duration, Instant};

use nap_vm_agent::damage::{
    Baseline, BufferAges, HOLD_LIMIT, band_defined, band_probes, band_required, merge, nc_band,
    pad_edges, size_report, to_window,
};
use nap_vm_agent::geom::clip_to_monitor;
use nap_vm_proto::shm::Header;
use nap_vm_proto::{GuestMsg, HEAP_OFFSET, HostMsg, Rect, SHM_SIZE};
use windows::Foundation::{TimeSpan, TypedEventHandler};
use windows::Graphics::Capture::{
    Direct3D11CaptureFramePool, GraphicsCaptureDirtyRegionMode, GraphicsCaptureItem,
    GraphicsCaptureSession,
};
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::SizeInt32;
use windows::Win32::Devices::DeviceAndDriverInstallation::{
    CM_GET_DEVICE_INTERFACE_LIST_PRESENT, CM_Get_Device_Interface_List_SizeW,
    CM_Get_Device_Interface_ListW, CR_SUCCESS,
};
use windows::Win32::Foundation::{
    CloseHandle, E_FAIL, GENERIC_READ, GENERIC_WRITE, HMODULE, POINT, RECT,
};
use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_UNKNOWN, D3D_DRIVER_TYPE_WARP};
use windows::Win32::Graphics::Direct3D11::{
    D3D11_BOX, D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAP_FLAG_DO_NOT_WAIT,
    D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE, D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC,
    D3D11_USAGE_DEFAULT, D3D11_USAGE_STAGING, D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext,
    ID3D11Multithread, ID3D11Resource, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};
use windows::Win32::Graphics::Dxgi::{DXGI_ERROR_WAS_STILL_DRAWING, IDXGIAdapter, IDXGIDevice};
use windows::Win32::Graphics::Gdi::{
    ClientToScreen, GetMonitorInfoW, HMONITOR, MONITOR_DEFAULTTONEAREST, MONITORINFO,
    MonitorFromWindow,
};
use windows::Win32::Storage::FileSystem::{
    CreateFileW, FILE_FLAGS_AND_ATTRIBUTES, FILE_SHARE_READ, FILE_SHARE_WRITE, OPEN_EXISTING,
};
use windows::Win32::System::IO::DeviceIoControl;
use windows::Win32::System::WinRT::Direct3D11::{
    CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess,
};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;
use windows::Win32::System::WinRT::{RO_INIT_MULTITHREADED, RoInitialize};
use windows::Win32::UI::WindowsAndMessaging::{
    GetClientRect, HWND_NOTOPMOST, HWND_TOPMOST, SWP_FRAMECHANGED, SWP_NOACTIVATE, SWP_NOMOVE,
    SWP_NOSIZE, SWP_NOZORDER, SetWindowPos,
};
use windows::core::{GUID, HRESULT, IInspectable, Interface, PCWSTR, Ref};

use crate::{
    adapter,
    stats::Stats,
    windows_events::{class_name, hwnd_from, visible_rect},
};

// ---------------------------------------------------------------------------------------------
// IVSHMEM mapping (Red Hat ivshmem driver)

const IVSHMEM_GUID: GUID = GUID::from_u128(0xdf576976_569d_4672_95a0_f57e4ea0b210);
const IOCTL_REQUEST_SIZE: u32 = 0x222004;
const IOCTL_REQUEST_MMAP: u32 = 0x222008;
/// The device is single-mapper; a restarting agent races the previous process's mapping.
const ERROR_DEVICE_IN_USE: i32 = 548;

struct Shm {
    base: *mut u8,
    size: usize,
}

// The mapping lives for the whole process and is only written at host-assigned offsets.
unsafe impl Send for Shm {}
unsafe impl Sync for Shm {}

static SHM: OnceLock<Shm> = OnceLock::new();
const MAP_ATTEMPTS: u32 = 30;
/// Set once mapping has definitively failed; deferred `Buffers` are then dropped.
static SHM_GAVE_UP: AtomicBool = AtomicBool::new(false);
static SHM_ERR: Mutex<String> = Mutex::new(String::new());

struct Defer<F: FnMut()>(F);
impl<F: FnMut()> Drop for Defer<F> {
    fn drop(&mut self) {
        (self.0)()
    }
}

/// Maps the 512 MiB IVSHMEM device (the legacy 64 MiB ring device is skipped) in the
/// background; retries every 2 s and gives up after [`MAP_ATTEMPTS`] failures (~1 min).
/// A no-op while mapped or while a mapping thread runs; `Capture::start` calls it again, so a
/// device that was busy at boot is picked up on the next connection.
pub fn init_shm() {
    static RUNNING: AtomicBool = AtomicBool::new(false);
    if SHM.get().is_some() || RUNNING.swap(true, Ordering::AcqRel) {
        return;
    }
    SHM_GAVE_UP.store(false, Ordering::Release);
    std::thread::spawn(|| {
        let _reset = Defer(|| RUNNING.store(false, Ordering::Release));
        for _ in 0..MAP_ATTEMPTS {
            match map_shm() {
                Ok(s) => {
                    SHM.set(s).ok();
                    return;
                }
                Err(e) => *SHM_ERR.lock() = e,
            }
            std::thread::sleep(Duration::from_secs(2));
        }
        SHM_GAVE_UP.store(true, Ordering::Release);
    });
}

fn map_shm() -> Result<Shm, String> {
    let list = unsafe {
        let mut len = 0u32;
        let g = &IVSHMEM_GUID;
        if CM_Get_Device_Interface_List_SizeW(
            &mut len,
            g,
            PCWSTR::null(),
            CM_GET_DEVICE_INTERFACE_LIST_PRESENT,
        ) != CR_SUCCESS
            || len <= 1
        {
            return Err("ivshmem device interface not present".into());
        }
        let mut buf = vec![0u16; len as usize];
        if CM_Get_Device_Interface_ListW(
            g,
            PCWSTR::null(),
            &mut buf,
            CM_GET_DEVICE_INTERFACE_LIST_PRESENT,
        ) != CR_SUCCESS
        {
            return Err("ivshmem interface list failed".into());
        }
        buf
    };
    let mut last = "no ivshmem device has the expected size".to_string();
    for path in list.split_inclusive(|&c| c == 0).filter(|p| p.len() > 1) {
        match map_device(PCWSTR(path.as_ptr())) {
            Ok(Some(s)) => return Ok(s),
            Ok(None) => {}
            Err(e) => last = e,
        }
    }
    Err(last)
}

/// `Ok(None)` when the device's BAR is not [`SHM_SIZE`].
fn map_device(path: PCWSTR) -> Result<Option<Shm>, String> {
    unsafe {
        let h = CreateFileW(
            path,
            GENERIC_READ.0 | GENERIC_WRITE.0,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_FLAGS_AND_ATTRIBUTES(0),
            None,
        )
        .map_err(|e| format!("ivshmem open failed: {e}"))?;
        let mut size = 0u64;
        let mut ret = 0u32;
        if let Err(e) = DeviceIoControl(
            h,
            IOCTL_REQUEST_SIZE,
            None,
            0,
            Some(&mut size as *mut u64 as *mut c_void),
            8,
            Some(&mut ret),
            None,
        ) {
            CloseHandle(h).ok();
            return Err(format!("ivshmem size ioctl failed: {e}"));
        }
        if size != SHM_SIZE {
            CloseHandle(h).ok();
            return Ok(None);
        }
        let want_cached = 1u8;
        let mut out = [0u64; 4];
        let mut err = String::new();
        for _ in 0..20 {
            match DeviceIoControl(
                h,
                IOCTL_REQUEST_MMAP,
                Some(&want_cached as *const u8 as *const c_void),
                1,
                Some(out.as_mut_ptr() as *mut c_void),
                32,
                Some(&mut ret),
                None,
            ) {
                Ok(()) => {
                    // Output: [0] reserved, [1] size, [2] pointer. The handle stays open: the
                    // mapping lives as long as it does.
                    // cacheMode=1 == cached; BAR bw low means the driver gives WC anyway.
                    return Ok(Some(Shm {
                        base: out[2] as *mut u8,
                        size: out[1] as usize,
                    }));
                }
                Err(e) if e.code() == HRESULT::from_win32(ERROR_DEVICE_IN_USE as u32) => {
                    err = format!("ivshmem mmap ioctl failed: {e}");
                    std::thread::sleep(Duration::from_millis(500));
                }
                Err(e) => {
                    CloseHandle(h).ok();
                    return Err(format!("ivshmem mmap ioctl failed: {e}"));
                }
            }
        }
        CloseHandle(h).ok();
        Err(err)
    }
}

impl Shm {
    /// The host's header must match this connection's generation and the mapped size before
    /// anything is written.
    fn check_header(&self, generation: u64) -> Result<(), String> {
        let page = unsafe { std::slice::from_raw_parts(self.base, HEAP_OFFSET as usize) };
        let h = Header::read(page).ok_or("shm header invalid")?;
        if h.size != self.size as u64 || h.generation != generation {
            return Err(format!(
                "shm header mismatch (size {}, generation {}; expected {}, {generation})",
                h.size, h.generation, self.size
            ));
        }
        Ok(())
    }

    fn fits(&self, offset: u64, len: u64) -> bool {
        offset >= HEAP_OFFSET
            && offset
                .checked_add(len)
                .is_some_and(|e| e <= self.size as u64)
    }
}

// ---------------------------------------------------------------------------------------------
// Worker

pub enum Cmd {
    Host(HostMsg),
    /// A frame arrived for `hwnd`'s own capture session.
    Frame(u64, Instant),
    /// A frame arrived for the monitor capture `isize`.
    Monitor(isize),
    Stop,
}

/// Handle of the capture thread of one host connection; dropping it stops all capture.
pub struct Capture(Sender<Cmd>);

impl Capture {
    /// Starts the capture thread; returns the handle and the description of the device
    /// capture actually runs on (for `Welcome`).
    pub fn start(out: Sender<GuestMsg>, generation: u64) -> (Capture, String) {
        init_shm();
        let (tx, rx) = mpsc::channel();
        let (name_tx, name_rx) = mpsc::sync_channel(1);
        let wtx = tx.clone();
        std::thread::spawn(move || {
            unsafe { RoInitialize(RO_INIT_MULTITHREADED).ok() };
            match Worker::new(out.clone(), wtx, generation) {
                Ok((w, name)) => {
                    name_tx.send(name).ok();
                    w.run(rx)
                }
                Err(e) => {
                    name_tx.send("none".into()).ok();
                    out.send(GuestMsg::Log {
                        text: format!("capture device: {e}"),
                    })
                    .ok();
                    // Drain so senders do not fail noisily; nothing can be captured.
                    for _ in rx {}
                }
            }
        });
        let name = name_rx.recv().unwrap_or_else(|_| "none".into());
        (Capture(tx), name)
    }

    pub fn send(&self, c: Cmd) {
        self.0.send(c).ok();
    }
}

impl Drop for Capture {
    fn drop(&mut self) {
        self.0.send(Cmd::Stop).ok();
    }
}

struct Gpu {
    dev: ID3D11Device,
    ctx: ID3D11DeviceContext,
    winrt: IDirect3DDevice,
    /// One texel per band probe, reused by every `band_alpha`.
    probe: ID3D11Texture2D,
}

/// The device and its description; a fallback to WARP is reported as `WARP (...)`.
fn create_gpu() -> windows::core::Result<(Gpu, String)> {
    let (hw_name, adapter) = adapter::best();
    let mut dev = None;
    let mut ctx = None;
    let flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
    let hw = adapter
        .as_ref()
        .map(|a| a.cast::<IDXGIAdapter>())
        .transpose()?;
    let first = unsafe {
        D3D11CreateDevice(
            hw.as_ref(),
            D3D_DRIVER_TYPE_UNKNOWN,
            HMODULE::default(),
            flags,
            None,
            D3D11_SDK_VERSION,
            Some(&mut dev),
            None,
            Some(&mut ctx),
        )
    };
    let name = match &first {
        Ok(()) if hw.is_some() => hw_name,
        Ok(()) => "WARP (no hardware adapter)".into(),
        Err(e) => format!("WARP (device on {hw_name} failed: {e})"),
    };
    if hw.is_none() || first.is_err() {
        unsafe {
            D3D11CreateDevice(
                None::<&IDXGIAdapter>,
                D3D_DRIVER_TYPE_WARP,
                HMODULE::default(),
                flags,
                None,
                D3D11_SDK_VERSION,
                Some(&mut dev),
                None,
                Some(&mut ctx),
            )?;
        }
    }
    let (dev, ctx) = (dev.unwrap(), ctx.unwrap());
    // The WGC frame pool touches the device from its own threads.
    unsafe {
        dev.cast::<ID3D11Multithread>()?
            .SetMultithreadProtected(true)
            .as_bool()
    };
    let winrt = unsafe { CreateDirect3D11DeviceFromDXGIDevice(&dev.cast::<IDXGIDevice>()?)? }
        .cast::<IDirect3DDevice>()?;
    let probe = texture(&dev, (9, 1), true)?;
    Ok((
        Gpu {
            dev,
            ctx,
            winrt,
            probe,
        },
        name,
    ))
}

struct Bufs {
    w: u32,
    h: u32,
    stride: u32,
    offsets: [u64; 3],
    /// Edge columns/rows past `w`/`h` the agent fills (see `HostMsg::Buffers`).
    pad: (u32, u32),
}

struct Job {
    epoch: u64,
    serial: u32,
    buf: usize,
    rects: Vec<Rect>,
    damage: Vec<Rect>,
    /// Arrival of the oldest damage this job carries (stats only).
    t0: Option<Instant>,
}

/// The window's own capture: what Windows.Graphics.Capture hands out for a window that would
/// appear in Alt+Tab.
struct Own {
    pool: Direct3D11CaptureFramePool,
    session: GraphicsCaptureSession,
    token: i64,
    /// Size the frame pool was created with; a frame of another content size recreates it.
    size: SizeInt32,
}

/// How a window's content reaches the worker.
enum Source {
    /// Its own `GraphicsCaptureItem`.
    Own(Own),
    /// Cropped out of a monitor captured once for every window WGC refuses.
    Crop(Crop),
}

/// A window cropped out of the monitor it is on: WGC makes items only for windows that would
/// appear in Alt+Tab, so an owned dialog, a `#32768` menu, a tooltip, a tool window or a UWP frame
/// has no window capture and is taken out of the composed monitor image instead.
struct Crop {
    /// Monitor this window is cropped out of ([`isize`] of its `HMONITOR`).
    monitor: isize,
    /// That monitor's origin in guest pixels.
    origin: (i32, i32),
    /// The window must stay on top of the guest desktop: a UWP frame renders through its
    /// `ApplicationFrameHost` and is only composed while it is.
    topmost: bool,
}

/// One monitor capture, shared by every cropped window on that monitor.
struct Monitor {
    pool: Direct3D11CaptureFramePool,
    session: GraphicsCaptureSession,
    token: i64,
    size: SizeInt32,
}

struct Win {
    id: u64,
    /// The window's own capture session; `None` when it is cropped out of a monitor.
    own: Option<Own>,
    /// The monitor this window is cropped out of; `None` when it has its own capture.
    crop: Option<Crop>,
    last_topmost: Instant,
    bufs: Option<Bufs>,
    /// Incremented whenever `bufs` changes; jobs of an older epoch are discarded.
    epoch: u64,
    /// Serial of the current (or last detached) `Buffers`.
    serial: u32,
    ages: BufferAges,
    free: [bool; 3],
    latest: Option<(ID3D11Texture2D, (u32, u32))>,
    /// Captured size last reported to the host because the buffers had another ([`size_report`]).
    reported: Option<(u32, u32)>,
    /// Damage of `latest` not yet reported in a `Frame` (window space).
    unsent: Vec<Rect>,
    /// Caption/menu rows at the window's top, sampled while the baseline is missing.
    nc: u32,
    /// Frames may be presented once a frame showed a painted baseline.
    trusted: bool,
    /// Frame admission while a baseline is being acquired.
    baseline: Baseline,
    /// Since when an untrusted window has had no frame: after [`HOLD_LIMIT`] the silence decides
    /// ([`Baseline::idle`]), so a window that does not repaint is not held back for good.
    held: Option<Instant>,
    pending: VecDeque<Job>,
    /// Arrival of the oldest damage in `unsent` (stats only).
    unsent_since: Option<Instant>,
}

impl Win {
    /// Installs a fresh capture: a window is tracked with one and gets a new one when its session
    /// has to be rebuilt.
    fn adopt(&mut self, cap: Source) {
        match cap {
            Source::Own(o) => {
                self.own = Some(o);
                self.crop = None;
            }
            Source::Crop(c) => {
                self.crop = Some(c);
                self.own = None;
            }
        }
    }

    /// Rebuilds the capture of a window that changed size: a session that saw the resize stops
    /// delivering the window's caption, while a fresh session delivers it again. Buffers, the
    /// baseline and the in-flight jobs are stale afterwards.
    fn restart(&mut self, cap: Source) {
        self.stop();
        self.adopt(cap);
        self.last_topmost = Instant::now();
        self.nc = non_client_rows(self.id);
        self.latest = None;
        self.epoch += 1;
        // In-flight jobs are dropped: their buffers go back to the pool (`complete` never sees them).
        for j in self.pending.drain(..) {
            if j.serial == self.serial
                && let Some(f) = self.free.get_mut(j.buf)
            {
                *f = true;
            }
        }
        self.unsent.clear();
        if let Some(b) = &self.bufs {
            let size = (b.w, b.h);
            self.ages.reset(size);
            self.unsent = vec![Rect {
                x: 0,
                y: 0,
                w: size.0,
                h: size.1,
            }];
        }
        self.baseline.rewind();
        self.held = Some(Instant::now());
    }

    fn stop(&self) {
        if let Some(o) = &self.own {
            o.pool.RemoveFrameArrived(o.token).ok();
            o.session.Close().ok();
            o.pool.Close().ok();
        }
        if self.crop.as_ref().is_some_and(|c| c.topmost) {
            set_topmost(self.id, false);
        }
    }
}

fn set_topmost(id: u64, on: bool) {
    let after = if on { HWND_TOPMOST } else { HWND_NOTOPMOST };
    unsafe {
        SetWindowPos(
            hwnd_from(id),
            Some(after),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
        )
        .ok()
    };
}

/// One capture session over `item`, set up the way this pipeline reads it.
fn start_session(
    pool: &Direct3D11CaptureFramePool,
    item: &GraphicsCaptureItem,
) -> windows::core::Result<GraphicsCaptureSession> {
    let session = pool.CreateCaptureSession(item)?;
    session.SetIsCursorCaptureEnabled(false).ok();
    session.SetIsBorderRequired(false).ok();
    session
        .SetDirtyRegionMode(GraphicsCaptureDirtyRegionMode::ReportAndRender)
        .ok();
    // Without this WGC paces delivery at 60 fps on recent builds.
    session
        .SetMinUpdateInterval(TimeSpan { Duration: 10_000 })
        .ok();
    session.StartCapture()?;
    Ok(session)
}

/// The window's own capture of `item`: a frame pool that hands every frame to the worker.
fn own_capture(
    gpu: &Gpu,
    tx: &Sender<Cmd>,
    id: u64,
    item: GraphicsCaptureItem,
) -> windows::core::Result<Own> {
    let size = item.Size()?;
    let pool = Direct3D11CaptureFramePool::CreateFreeThreaded(
        &gpu.winrt,
        DirectXPixelFormat::B8G8R8A8UIntNormalized,
        2,
        size,
    )?;
    let tx = tx.clone();
    let token = pool.FrameArrived(&TypedEventHandler::new(
        move |_: Ref<Direct3D11CaptureFramePool>, _: Ref<IInspectable>| {
            tx.send(Cmd::Frame(id, Instant::now())).ok();
            Ok(())
        },
    ))?;
    let session = start_session(&pool, &item)?;
    Ok(Own {
        pool,
        session,
        token,
        size,
    })
}

/// Rows of the caption/menu band at the window's top: its visible top to its client top.
fn non_client_rows(id: u64) -> u32 {
    let h = hwnd_from(id);
    let v = visible_rect(h);
    let (mut client, mut top) = (RECT::default(), POINT::default());
    let ok = unsafe { GetClientRect(h, &mut client) }.is_ok()
        && unsafe { ClientToScreen(h, &mut top) }.as_bool();
    nc_band(if ok { top.y } else { v.y }, v.y)
}

/// Asks DWM to recompose the whole window, non-client band included, after a size change.
fn nudge(id: u64) {
    unsafe {
        SetWindowPos(
            hwnd_from(id),
            None,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED | SWP_NOACTIVATE,
        )
        .ok()
    };
}

/// Alpha of the non-client band of `tex` at [`band_probes`], in frame coordinates. `None` when the
/// readback fails: a check that cannot look must not hold the window back.
fn band_alpha(
    gpu: &Gpu,
    tex: &ID3D11Texture2D,
    size: (u32, u32),
    src: (i32, i32),
    nc: u32,
) -> Option<[u8; 9]> {
    let dst: ID3D11Resource = gpu.probe.cast().ok()?;
    let source: ID3D11Resource = tex.cast().ok()?;
    let (dx, dy) = (
        u32::try_from(src.0).unwrap_or(0),
        u32::try_from(src.1).unwrap_or(0),
    );
    for (i, (row, x)) in band_probes(nc, size.0).iter().enumerate() {
        let y = (dy + row).min(size.1.saturating_sub(1));
        let x = (dx + x).min(size.0.saturating_sub(1));
        let b = D3D11_BOX {
            left: x,
            top: y,
            front: 0,
            right: x + 1,
            bottom: y + 1,
            back: 1,
        };
        unsafe {
            gpu.ctx
                .CopySubresourceRegion(&dst, 0, i as u32, 0, 0, &source, 0, Some(&b))
        };
    }
    unsafe { gpu.ctx.Flush() };
    let mut m = D3D11_MAPPED_SUBRESOURCE::default();
    map_stage(gpu, &dst, &mut m).ok()?;
    // BGRA texels side by side: alpha is the fourth byte of each.
    let mut out = [0u8; 9];
    for (i, o) in out.iter_mut().enumerate() {
        *o = unsafe { *(m.pData as *const u8).add(i * 4 + 3) };
    }
    unsafe { gpu.ctx.Unmap(&dst, 0) };
    Some(out)
}

/// Drops the current buffer set (in-flight jobs are discarded) and adopts `serial`.
fn detach(win: &mut Win, serial: u32) {
    win.serial = serial;
    win.epoch += 1;
    win.pending.clear();
    win.bufs = None;
}

struct Worker {
    gpu: Gpu,
    out: Sender<GuestMsg>,
    tx: Sender<Cmd>,
    generation: u64,
    wins: HashMap<u64, Win>,
    /// Newest `Buffers` per window that arrived before the shared memory was mapped.
    deferred: HashMap<u64, HostMsg>,
    /// This worker holds a `timeBeginPeriod(1)` (while >=1 window is tracked).
    timer_held: bool,
    /// Monitor captures, one per monitor that has a window WGC refuses; started on first use and
    /// stopped with the last cropped window on that monitor.
    monitors: HashMap<isize, Monitor>,
    stats: Stats,
}

fn texture(
    dev: &ID3D11Device,
    size: (u32, u32),
    staging: bool,
) -> windows::core::Result<ID3D11Texture2D> {
    let desc = D3D11_TEXTURE2D_DESC {
        Width: size.0,
        Height: size.1,
        MipLevels: 1,
        ArraySize: 1,
        Format: DXGI_FORMAT_B8G8R8A8_UNORM,
        SampleDesc: DXGI_SAMPLE_DESC {
            Count: 1,
            Quality: 0,
        },
        Usage: if staging {
            D3D11_USAGE_STAGING
        } else {
            D3D11_USAGE_DEFAULT
        },
        BindFlags: 0,
        CPUAccessFlags: if staging {
            D3D11_CPU_ACCESS_READ.0 as u32
        } else {
            0
        },
        MiscFlags: 0,
    };
    let mut t = None;
    unsafe { dev.CreateTexture2D(&desc, None, Some(&mut t))? };
    Ok(t.unwrap())
}

/// Copies `rects` (window pixels) from `src` at `src_origin` to the same place in `dst`.
fn copy_rects(
    ctx: &ID3D11DeviceContext,
    dst: &ID3D11Texture2D,
    src: &ID3D11Texture2D,
    src_origin: (i32, i32),
    rects: &[Rect],
) {
    let dst_r: ID3D11Resource = dst.cast().unwrap();
    let src_r: ID3D11Resource = src.cast().unwrap();
    for r in rects {
        let left = (src_origin.0 + r.x) as u32;
        let top = (src_origin.1 + r.y) as u32;
        let b = D3D11_BOX {
            left,
            top,
            front: 0,
            right: left + r.w,
            bottom: top + r.h,
            back: 1,
        };
        unsafe {
            ctx.CopySubresourceRegion(&dst_r, 0, r.x as u32, r.y as u32, 0, &src_r, 0, Some(&b))
        };
    }
}

impl Worker {
    fn new(
        out: Sender<GuestMsg>,
        tx: Sender<Cmd>,
        generation: u64,
    ) -> windows::core::Result<(Self, String)> {
        let (gpu, name) = create_gpu()?;
        let w = Self {
            gpu,
            out,
            tx,
            generation,
            wins: HashMap::new(),
            deferred: HashMap::new(),
            timer_held: false,
            monitors: HashMap::new(),
            stats: Stats::new(),
        };
        Ok((w, name))
    }

    /// Opens a capture for window `id`: its own `GraphicsCaptureItem`, or a crop out of its
    /// monitor when WGC refuses the window. Items exist only for windows that would appear in
    /// Alt+Tab (unowned, no tool style), so an owned dialog, a `#32768` menu, a tooltip or a tool
    /// window comes back as `E_INVALIDARG`; a UWP frame has no window capture at all.
    fn open(&mut self, id: u64) -> windows::core::Result<Source> {
        let h = hwnd_from(id);
        let interop = windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>()?;
        let topmost = class_name(h) == "ApplicationFrameWindow";
        if topmost {
            set_topmost(id, true);
        } else if let Ok(item) = unsafe { interop.CreateForWindow::<GraphicsCaptureItem>(h) } {
            return own_capture(&self.gpu, &self.tx, id, item).map(Source::Own);
        }
        let mon = unsafe { MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST) };
        let (monitor, origin) = match self.monitor_capture(mon) {
            Ok(m) => m,
            Err(e) => {
                if topmost {
                    set_topmost(id, false);
                }
                return Err(e);
            }
        };
        Ok(Source::Crop(Crop {
            monitor,
            origin,
            topmost,
        }))
    }

    /// The capture of monitor `mon`, started on first use, with its key and origin in guest pixels.
    fn monitor_capture(&mut self, mon: HMONITOR) -> windows::core::Result<(isize, (i32, i32))> {
        let mut mi = MONITORINFO {
            cbSize: size_of::<MONITORINFO>() as u32,
            ..Default::default()
        };
        if !unsafe { GetMonitorInfoW(mon, &mut mi) }.as_bool() {
            return Err(E_FAIL.into());
        }
        let key = mon.0 as isize;
        let origin = (mi.rcMonitor.left, mi.rcMonitor.top);
        if self.monitors.contains_key(&key) {
            return Ok((key, origin));
        }
        let interop = windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>()?;
        let item = unsafe { interop.CreateForMonitor::<GraphicsCaptureItem>(mon)? };
        let size = item.Size()?;
        let pool = Direct3D11CaptureFramePool::CreateFreeThreaded(
            &self.gpu.winrt,
            DirectXPixelFormat::B8G8R8A8UIntNormalized,
            2,
            size,
        )?;
        let tx = self.tx.clone();
        let token = pool.FrameArrived(&TypedEventHandler::new(
            move |_: Ref<Direct3D11CaptureFramePool>, _: Ref<IInspectable>| {
                tx.send(Cmd::Monitor(key)).ok();
                Ok(())
            },
        ))?;
        let session = start_session(&pool, &item)?;
        self.monitors.insert(
            key,
            Monitor {
                pool,
                session,
                token,
                size,
            },
        );
        Ok((key, origin))
    }

    /// Stops the monitor captures no cropped window needs any more.
    fn reap_monitors(&mut self) {
        if self.monitors.is_empty() {
            return;
        }
        let live: Vec<isize> = self
            .wins
            .values()
            .filter_map(|w| w.crop.as_ref().map(|c| c.monitor))
            .collect();
        self.monitors.retain(|key, m| {
            if live.contains(key) {
                return true;
            }
            m.pool.RemoveFrameArrived(m.token).ok();
            m.session.Close().ok();
            m.pool.Close().ok();
            false
        });
    }

    fn run(mut self, rx: mpsc::Receiver<Cmd>) {
        loop {
            if !self.deferred.is_empty() {
                if SHM.get().is_some() {
                    for (_, m) in std::mem::take(&mut self.deferred) {
                        self.set_buffers(m);
                    }
                } else if SHM_GAVE_UP.load(Ordering::Acquire) {
                    let e = SHM_ERR.lock().clone();
                    self.err(format!(
                        "ivshmem mapping failed for good ({e}), dropping deferred Buffers for {} window(s)",
                        self.deferred.len()
                    ));
                    self.deferred.clear();
                }
            }
            // A readback in flight is polled in a tight spin first (`map_stage`); this timer
            // is the fallback for one that is not done after that, and it relies on
            // timeBeginPeriod(1). `Buffers` waiting for the shared-memory mapping wait longer; a
            // window held back without frames waits for its [`HOLD_LIMIT`].
            let wait = if self.wins.values().any(|w| !w.pending.is_empty()) {
                Some(Duration::from_millis(1))
            } else if !self.deferred.is_empty() {
                Some(Duration::from_millis(100))
            } else {
                None
            };
            let hold = self.wins.values().filter_map(|w| w.held).min();
            let hold = hold.map(|t| HOLD_LIMIT.saturating_sub(t.elapsed()));
            let wait = [wait, hold].into_iter().flatten().min();
            let r = match wait {
                Some(d) => rx.recv_timeout(d),
                None => rx.recv().map_err(|_| RecvTimeoutError::Disconnected),
            };
            match r {
                Ok(Cmd::Stop) | Err(RecvTimeoutError::Disconnected) => break,
                Ok(c) => self.handle(c),
                Err(RecvTimeoutError::Timeout) => {}
            }
            let ids: Vec<u64> = self.wins.keys().copied().collect();
            for id in ids {
                self.complete_ready(id);
            }
            self.expire_holds();
            if let Some(text) = self.stats.report() {
                self.err(text);
            }
        }
        for w in self.wins.values() {
            w.stop();
        }
        self.wins.clear();
        self.sync_timer();
    }

    fn err(&self, text: String) {
        self.out.send(GuestMsg::Log { text }).ok();
    }

    fn handle(&mut self, c: Cmd) {
        match c {
            Cmd::Host(HostMsg::Track { hwnd: id }) => {
                if let Err(e) = self.track(id) {
                    self.err(format!("track {id:#x}: {e}"));
                }
            }
            Cmd::Host(HostMsg::Untrack { hwnd: id }) => {
                self.deferred.remove(&id);
                if let Some(w) = self.wins.remove(&id) {
                    w.stop();
                    self.sync_timer();
                }
            }
            Cmd::Host(
                m @ HostMsg::Buffers {
                    hwnd,
                    serial,
                    offsets,
                    ..
                },
            ) => {
                self.deferred.remove(&hwnd);
                if offsets != [0; 3] && SHM.get().is_none() {
                    let e = SHM_ERR.lock().clone();
                    let gave_up = SHM_GAVE_UP.load(Ordering::Acquire);
                    // Mapping still in progress: applied by `run` once it exists.
                    if let Some(win) = self.wins.get_mut(&hwnd) {
                        detach(win, serial);
                        if gave_up {
                            self.err(format!(
                                "ivshmem mapping failed for good ({e}), Buffers for {hwnd:#x} dropped"
                            ));
                        } else {
                            self.err(format!(
                                "ivshmem not mapped yet ({e}), Buffers for {hwnd:#x} deferred"
                            ));
                            self.deferred.insert(hwnd, m);
                        }
                    }
                } else {
                    self.set_buffers(m);
                }
            }
            Cmd::Host(HostMsg::Release { hwnd, buf, serial }) => {
                if let Some(win) = self.wins.get_mut(&hwnd)
                    && win.serial == serial
                    && let Some(f) = win.free.get_mut(buf as usize)
                {
                    *f = true;
                    self.try_present(hwnd);
                    self.try_present(hwnd);
                }
            }
            Cmd::Host(_) => {}
            Cmd::Frame(id, t) => self.on_frame(id, t),
            Cmd::Monitor(key) => self.on_monitor(key),
            Cmd::Stop => {}
        }
        self.reap_monitors();
    }
    fn track(&mut self, id: u64) -> windows::core::Result<()> {
        if self.wins.contains_key(&id) {
            return Ok(());
        }
        let cap = self.open(id)?;
        let mut win = Win {
            id,
            own: None,
            crop: None,
            last_topmost: Instant::now(),
            bufs: None,
            epoch: 0,
            serial: 0,
            ages: BufferAges::new(3),
            free: [true; 3],
            latest: None,
            reported: None,
            unsent: Vec::new(),
            nc: non_client_rows(id),
            trusted: false,
            baseline: Baseline::default(),
            held: None,
            pending: VecDeque::new(),
            unsent_since: None,
        };
        win.adopt(cap);
        self.wins.insert(id, win);
        self.sync_timer();
        Ok(())
    }

    /// 1 ms timer resolution only while something is tracked; one hold per worker, released on
    /// every exit path of `run`.
    fn sync_timer(&mut self) {
        let want = !self.wins.is_empty();
        if want != self.timer_held {
            self.timer_held = want;
            unsafe {
                if want {
                    windows::Win32::Media::timeBeginPeriod(1);
                } else {
                    windows::Win32::Media::timeEndPeriod(1);
                }
            }
        }
    }

    fn set_buffers(&mut self, m: HostMsg) {
        let HostMsg::Buffers {
            hwnd: id,
            serial,
            w,
            h,
            stride,
            offsets,
            pad,
        } = m
        else {
            return;
        };
        let Some(win) = self.wins.get_mut(&id) else {
            return;
        };
        detach(win, serial);
        if offsets == [0; 3] {
            return;
        }
        let Some(shm) = SHM.get() else {
            return;
        };
        if let Err(e) = shm.check_header(self.generation) {
            self.err(e);
            return;
        }
        let len = u64::from(stride) * (u64::from(h) + u64::from(pad.1));
        if u64::from(stride) < (u64::from(w) + u64::from(pad.0)) * 4
            || offsets.iter().any(|&o| o != 0 && !shm.fits(o, len))
        {
            self.err(format!("rejected Buffers for {id:#x}: out of range"));
            return;
        }
        win.bufs = Some(Bufs {
            w,
            h,
            stride,
            offsets,
            pad,
        });
        win.ages.reset((w, h));
        win.free = [true; 3];
        win.unsent = vec![Rect { x: 0, y: 0, w, h }];
        // Fresh buffers hold nothing: the next present must be a painted whole frame.
        win.baseline.reset();
        win.trusted = false;
        win.held = Some(Instant::now());
        win.nc = non_client_rows(id);
        self.try_present(id);
    }

    /// Folds the newest WGC frame into `latest`, then presents if a buffer is free.
    fn on_frame(&mut self, id: u64, t0: Instant) {
        let t_start = Instant::now();
        self.stats.queue += t_start.duration_since(t0);
        let gpu = &self.gpu;
        let Some(win) = self.wins.get_mut(&id) else {
            return;
        };
        // A cropped window has no pool of its own: its frames arrive with its monitor's.
        let Some(own) = win.own.as_ref() else { return };
        let (pool, pool_size) = (own.pool.clone(), own.size);
        let mut dirty: Vec<Rect> = Vec::new();
        let mut full = false;
        let mut last = None;
        // Drain the pool: only the newest content matters, damage is the union.
        while let Ok(f) = pool.TryGetNextFrame() {
            self.stats.pool_frames += 1;
            match f.DirtyRegions() {
                Ok(v) if v.Size().unwrap_or(0) > 0 => {
                    let n = v.Size().unwrap_or(0);
                    self.stats.wgc_rects += u64::from(n);
                    self.stats.wgc_rects_max = self.stats.wgc_rects_max.max(n);
                    for i in 0..v.Size().unwrap_or(0) {
                        if let Ok(r) = v.GetAt(i) {
                            dirty.push(Rect {
                                x: r.X,
                                y: r.Y,
                                w: r.Width.max(0) as u32,
                                h: r.Height.max(0) as u32,
                            });
                        }
                    }
                }
                // No region information: treat the frame as fully damaged.
                _ => {
                    full = true;
                    self.stats.no_region += 1;
                }
            }
            if let Some(prev) = last.replace(f) {
                prev.Close().ok();
            }
        }
        let Some(frame) = last else { return };
        let mut rebuild = false;
        let result = (|| -> windows::core::Result<()> {
            let content = frame.ContentSize()?;
            if content.Width != pool_size.Width || content.Height != pool_size.Height {
                // The window changed size: the pool follows it and the old baseline is stale.
                win.baseline.reset();
                win.trusted = false;
                win.nc = non_client_rows(win.id);
                pool.Recreate(
                    &gpu.winrt,
                    DirectXPixelFormat::B8G8R8A8UIntNormalized,
                    2,
                    content,
                )?;
                if let Some(o) = win.own.as_mut() {
                    o.size = content;
                }
                return Ok(());
            }
            let (size, src) = (
                (content.Width.max(0) as u32, content.Height.max(0) as u32),
                (0, 0),
            );
            if size.0 == 0 || size.1 == 0 {
                return Ok(());
            }
            let access = frame.Surface()?.cast::<IDirect3DDxgiInterfaceAccess>()?;
            let tex: ID3D11Texture2D = unsafe { access.GetInterface()? };
            let mut desc = D3D11_TEXTURE2D_DESC::default();
            unsafe { tex.GetDesc(&mut desc) };
            if desc.Width < size.0 || desc.Height < size.1 {
                // The frame's texture still has the previous size while `ContentSize` already
                // reports the new one: its content cannot be copied whole, so wait for the next,
                // which must then be copied whole (queued rects would read stale `latest` pixels).
                win.latest = None;
                return Ok(());
            }
            let whole = Rect {
                x: 0,
                y: 0,
                w: size.0,
                h: size.1,
            };
            let resized = win.latest.as_ref().is_none_or(|(_, s)| *s != size);
            if resized {
                win.latest = Some((texture(&gpu.dev, size, true)?, size));
                // Damage of the previous size is meaningless now.
                win.unsent.clear();
            }
            // WGC hands out the first frame at a new size with an unpainted (fully transparent)
            // caption/menu band and never reports damage there again, so hold the window back
            // until a frame shows a painted band (or the nudges ran out). A window without a band
            // (a menu, a tooltip, a caption-less popup) has none to acquire: no readback at all.
            let fresh = if win.trusted {
                None
            } else {
                let alpha = if band_required(win.nc) {
                    band_alpha(gpu, &tex, size, src, win.nc)
                } else {
                    None
                };
                Some(win.baseline.step(win.nc, alpha))
            };
            if let Some(d) = fresh {
                rebuild = d.restart;
                if d.nudge {
                    nudge(win.id);
                }
                if d.present {
                    win.trusted = true;
                }
            }
            // While the window has no painted baseline every frame is copied whole.
            let rects: Vec<Rect> = if resized || full || fresh.is_some() {
                vec![whole]
            } else {
                dirty
                    .iter()
                    .filter_map(|r| to_window(*r, src, size))
                    .collect()
            };
            let t = Instant::now();
            let (lt, _) = win.latest.as_ref().unwrap();
            copy_rects(&gpu.ctx, lt, &tex, src, &rects);
            // The readback of `latest` has to find its copies started.
            unsafe { gpu.ctx.Flush() };
            let area = |r: &Rect| u64::from(r.w) * u64::from(r.h);
            let st = &mut self.stats;
            st.copy_latest += t.elapsed();
            st.latest_px += rects.iter().map(area).sum::<u64>();
            st.wgc_px += dirty.iter().map(area).sum::<u64>();
            st.win_px += area(&whole);
            if resized || full || fresh.is_some() {
                st.full_frames += 1;
            }
            if win.unsent.is_empty() {
                win.unsent_since = Some(t0);
            }
            win.unsent.extend(rects);
            merge(&mut win.unsent);
            Ok(())
        })();
        frame.Close().ok();
        self.stats.cmds += 1;
        self.stats.on_frame += t_start.elapsed();
        win.held = (!win.trusted).then(Instant::now);
        if let Err(e) = result {
            self.err(format!("capture frame {id:#x}: {e}"));
            return;
        }
        if rebuild {
            // This session cannot deliver the caption any more: rebuild it before presenting.
            self.rebuild(id);
            return;
        }
        self.try_present(id);
    }

    /// Rebuilds the capture of a window whose session can no longer deliver its caption. A cropped
    /// window needs none: the composed monitor image is complete either way.
    fn rebuild(&mut self, id: u64) {
        if self.wins.get(&id).is_none_or(|w| w.crop.is_some()) {
            return;
        }
        let cap = match self.open(id) {
            Ok(c) => c,
            Err(e) => {
                self.err(format!("restart capture {id:#x}: {e}"));
                return;
            }
        };
        if let Some(win) = self.wins.get_mut(&id) {
            win.restart(cap);
        }
    }

    /// Settles every window held back for [`HOLD_LIMIT`] without a frame ([`Baseline::idle`]):
    /// a held frame of the capture's size with a painted band is shown, anything else gets a
    /// fresh session once.
    fn expire_holds(&mut self) {
        let due: Vec<u64> = self
            .wins
            .iter()
            .filter(|(_, w)| w.held.is_some_and(|t| t.elapsed() >= HOLD_LIMIT))
            .map(|(id, _)| *id)
            .collect();
        for id in due {
            let gpu = &self.gpu;
            let Some(win) = self.wins.get_mut(&id) else {
                continue;
            };
            win.held = None;
            let painted = match (&win.latest, &win.own) {
                (Some((tex, size)), Some(o)) => {
                    *size == (o.size.Width.max(0) as u32, o.size.Height.max(0) as u32)
                        && (!band_required(win.nc)
                            || band_alpha(gpu, tex, *size, (0, 0), win.nc)
                                .is_none_or(|a| band_defined(&a)))
                }
                // Cut out of the composed monitor image: nothing can be unpainted.
                (Some(_), None) => true,
                (None, _) => false,
            };
            let d = win.baseline.idle(painted);
            if d.restart {
                self.rebuild(id);
            } else {
                win.trusted = true;
                self.try_present(id);
            }
        }
    }

    /// A frame of a shared monitor capture: every window cropped out of that monitor takes its own
    /// rect out of it. Windows WGC refuses (an owned dialog, a `#32768` menu, a tooltip, a tool
    /// window, a UWP frame) are all composed into the monitor image, so one session serves them.
    fn on_monitor(&mut self, key: isize) {
        let ids: Vec<u64> = self
            .wins
            .iter()
            .filter(|(_, w)| w.crop.as_ref().is_some_and(|c| c.monitor == key))
            .map(|(id, _)| *id)
            .collect();
        let (pool, size) = match self.monitors.get(&key) {
            Some(m) if !ids.is_empty() => (m.pool.clone(), m.size),
            _ => return,
        };
        let mut last = None;
        // Drain the pool: only the newest content matters, damage is the union.
        while let Ok(f) = pool.TryGetNextFrame() {
            if let Some(prev) = last.replace(f) {
                prev.Close().ok();
            }
        }
        let Some(frame) = last else { return };
        let mut dirty: Vec<Rect> = Vec::new();
        let mut whole = false;
        match frame.DirtyRegions() {
            Ok(v) if v.Size().unwrap_or(0) > 0 => {
                for i in 0..v.Size().unwrap_or(0) {
                    if let Ok(r) = v.GetAt(i) {
                        dirty.push(Rect {
                            x: r.X,
                            y: r.Y,
                            w: r.Width.max(0) as u32,
                            h: r.Height.max(0) as u32,
                        });
                    }
                }
            }
            // No region information: treat the frame as fully damaged.
            Err(_) => whole = true,
            // Nothing on the monitor changed: nothing to take out of the frame.
            Ok(_) => {
                frame.Close().ok();
                return;
            }
        }
        let content = match frame.ContentSize() {
            Ok(c) => c,
            Err(e) => {
                self.err(format!("monitor frame: {e}"));
                frame.Close().ok();
                return;
            }
        };
        if content != size {
            // The display changed size: follow it, every crop is computed per frame anyway.
            match pool.Recreate(
                &self.gpu.winrt,
                DirectXPixelFormat::B8G8R8A8UIntNormalized,
                2,
                content,
            ) {
                Ok(()) => {
                    if let Some(m) = self.monitors.get_mut(&key) {
                        m.size = content;
                    }
                }
                Err(e) => self.err(format!("monitor pool: {e}")),
            }
            frame.Close().ok();
            return;
        }
        let tex = (|| -> windows::core::Result<ID3D11Texture2D> {
            let access = frame.Surface()?.cast::<IDirect3DDxgiInterfaceAccess>()?;
            unsafe { access.GetInterface() }
        })();
        match tex {
            Ok(tex) => {
                let mon = (content.Width.max(0) as u32, content.Height.max(0) as u32);
                for id in ids {
                    self.crop_frame(id, &tex, &dirty, whole, mon);
                }
            }
            Err(e) => self.err(format!("monitor frame: {e}")),
        }
        frame.Close().ok();
    }

    /// Writes one cropped window's rect out of a monitor frame into its `latest`: the monitor's
    /// dirty regions intersected with the window rect, or the whole rect.
    fn crop_frame(
        &mut self,
        id: u64,
        tex: &ID3D11Texture2D,
        dirty: &[Rect],
        whole: bool,
        mon: (u32, u32),
    ) {
        let (gpu, out) = (&self.gpu, &self.out);
        self.stats.crop_frames += 1;
        let Some(win) = self.wins.get_mut(&id) else {
            return;
        };
        let Some(crop) = win.crop.as_ref() else {
            return;
        };
        let (origin, topmost) = (crop.origin, crop.topmost);
        // The window's visible rect in guest pixels, relative to the captured monitor.
        let v = visible_rect(hwnd_from(id));
        let (src, size) = clip_to_monitor(
            Rect {
                x: v.x - origin.0,
                y: v.y - origin.1,
                ..v
            },
            mon,
        );
        if size.0 == 0 || size.1 == 0 {
            return;
        }
        let resized = win.latest.as_ref().is_none_or(|(_, s)| *s != size);
        if resized {
            match texture(&gpu.dev, size, true) {
                Ok(t) => {
                    win.latest = Some((t, size));
                    // Damage of the previous size is meaningless now.
                    win.unsent.clear();
                }
                Err(e) => {
                    out.send(GuestMsg::Log {
                        text: format!("crop texture {id:#x}: {e}"),
                    })
                    .ok();
                    return;
                }
            }
        }
        let rects: Vec<Rect> = if resized || whole {
            vec![Rect {
                x: 0,
                y: 0,
                w: size.0,
                h: size.1,
            }]
        } else {
            dirty
                .iter()
                .filter_map(|r| to_window(*r, src, size))
                .collect()
        };
        if rects.is_empty() {
            return;
        }
        let Some((lt, _)) = win.latest.as_ref() else {
            return;
        };
        copy_rects(&gpu.ctx, lt, tex, src, &rects);
        unsafe { gpu.ctx.Flush() };
        win.unsent.extend(rects);
        merge(&mut win.unsent);
        // The composed monitor image is painted: there is no blank caption band to wait for.
        win.trusted = true;
        if topmost && win.last_topmost.elapsed() > Duration::from_secs(2) {
            win.last_topmost = Instant::now();
            set_topmost(id, true);
        }
        self.try_present(id);
    }

    /// Submits `latest` into a free buffer when it has unreported damage.
    fn try_present(&mut self, id: u64) {
        let Worker {
            wins, out, stats, ..
        } = self;
        let Some(win) = wins.get_mut(&id) else { return };
        let (Some(bufs), Some((_, lsize))) = (&win.bufs, &win.latest) else {
            return;
        };
        if let Some((w, h)) = size_report(*lsize, (bufs.w, bufs.h), &mut win.reported) {
            let v = visible_rect(hwnd_from(id));
            let rect = Some(Rect {
                x: v.x,
                y: v.y,
                w,
                h,
            });
            out.send(GuestMsg::WindowChanged {
                hwnd: id,
                title: None,
                rect,
                minimized: None,
            })
            .ok();
        }
        // A buffer without a painted baseline would show a blank caption/menu strip.
        if !win.trusted || win.unsent.is_empty() || *lsize != (bufs.w, bufs.h) {
            return;
        }
        let Some(buf) = (0..3).find(|&i| win.free[i] && bufs.offsets[i] != 0) else {
            stats.skip_nobuf += 1;
            return;
        };
        let t0 = win.unsent_since.take();
        let damage = std::mem::take(&mut win.unsent);
        win.ages.record(&damage);
        let rects = win.ages.take_for(buf);
        stats.presents += 1;
        stats.job_rects += rects.len() as u64;
        stats.job_px += rects
            .iter()
            .map(|r| u64::from(r.w) * u64::from(r.h))
            .sum::<u64>();
        win.free[buf] = false;
        win.pending.push_back(Job {
            epoch: win.epoch,
            serial: win.serial,
            buf,
            rects,
            damage,
            t0,
        });
    }

    fn complete_ready(&mut self, id: u64) {
        let Worker {
            gpu,
            wins,
            out,
            generation,
            stats,
            ..
        } = self;
        let Some(win) = wins.get_mut(&id) else { return };
        let mut any = false;
        while !win.pending.is_empty() {
            if complete(gpu, win, out, *generation, stats).is_none() {
                break;
            }
            any = true;
        }
        if any {
            // A frame may have been waiting for the in-flight limit.
            self.try_present(id);
        }
    }
}

/// How long a readback spins on a staging texture the GPU has not finished copying into. The
/// worker thread also serves input, so it hands back to the run loop's 1 ms timer after this.
// ponytail: the spin runs on the thread that serves input, which therefore waits behind it for
// at most this long. A readback thread owning the blocking `Map` would make that delay zero; add
// it if 2 ms of input delay ever shows up in a measurement.
const SPIN_LIMIT: Duration = Duration::from_millis(2);
/// A spin step before yielding the CPU: the guest may be the one that has to finish the copy.
const SPIN_STEP: Duration = Duration::from_micros(50);

/// Maps the readback target, waiting for the GPU's copy into it to land: the texture is mapped
/// with `D3D11_MAP_FLAG_DO_NOT_WAIT` in a tight loop for at most [`SPIN_LIMIT`].
///
/// A blocking `Map` would be the one wait with no bound, and the thread that serves input is the
/// one waiting here — the 1 ms `sleep` this replaced was a whole millisecond of the
/// input-to-frame budget, and a stuck `Map` would be far worse than a frame retried by the timer.
fn map_stage(
    gpu: &Gpu,
    stage: &ID3D11Resource,
    m: &mut D3D11_MAPPED_SUBRESOURCE,
) -> windows::core::Result<()> {
    let flags = D3D11_MAP_FLAG_DO_NOT_WAIT.0 as u32;
    let start = Instant::now();
    loop {
        if let Err(e) = unsafe { gpu.ctx.Map(stage, 0, D3D11_MAP_READ, flags, Some(m)) } {
            if e.code() != DXGI_ERROR_WAS_STILL_DRAWING || start.elapsed() >= SPIN_LIMIT {
                return Err(e);
            }
            if start.elapsed() < SPIN_STEP {
                std::hint::spin_loop();
            } else {
                std::thread::yield_now();
            }
            continue;
        }
        return Ok(());
    }
}

/// Reads back the oldest job into its IVSHMEM buffer and reports it. `None` when the GPU is not
/// done yet: the run loop's timer calls again.
fn complete(
    gpu: &Gpu,
    win: &mut Win,
    out: &Sender<GuestMsg>,
    generation: u64,
    stats: &mut Stats,
) -> Option<()> {
    let job = win.pending.front()?;
    if job.epoch != win.epoch || job.serial != win.serial {
        win.pending.pop_front();
        return Some(());
    }
    let latest: ID3D11Resource = win.latest.as_ref()?.0.cast().ok()?;
    if win.latest.as_ref().map(|l| l.1) != win.bufs.as_ref().map(|b| (b.w, b.h)) {
        // The window resized while the job waited: its buffers are replaced.
        let job = win.pending.pop_front()?;
        win.free[job.buf] = true;
        return Some(());
    }
    let mut m = D3D11_MAPPED_SUBRESOURCE::default();
    let t_map = Instant::now();
    let mapped = map_stage(gpu, &latest, &mut m);
    stats.map += t_map.elapsed();
    if let Err(e) = mapped {
        if e.code() == DXGI_ERROR_WAS_STILL_DRAWING {
            stats.map_retry += 1;
            return None;
        }
        out.send(GuestMsg::Log {
            text: format!("map staging: {e}"),
        })
        .ok();
        // Give the buffer back; everything it was missing is damaged again.
        let job = win.pending.pop_front()?;
        win.free[job.buf] = true;
        win.unsent.extend(job.rects);
        merge(&mut win.unsent);
        return Some(());
    }
    let job = win.pending.pop_front()?;
    let bufs = win.bufs.as_ref()?;
    let shm = SHM.get()?;
    let base = bufs.offsets[job.buf];
    let len = u64::from(bufs.stride) * (u64::from(bufs.h) + u64::from(bufs.pad.1));
    let end = base.saturating_add(len);
    if base < HEAP_OFFSET || end > shm.size as u64 {
        unsafe { gpu.ctx.Unmap(&latest, 0) };
        return Some(());
    }
    let dst = unsafe { shm.base.add(base as usize) };
    let src = m.pData as *const u8;
    // Trust boundary: whatever the rects say, stay inside this buffer and the texture.
    let clipped: Vec<Rect> = job
        .rects
        .iter()
        .filter_map(|r| to_window(*r, (0, 0), (bufs.w, bufs.h)))
        .collect();
    let t_copy = Instant::now();
    for r in &clipped {
        let row_bytes = r.w as usize * 4;
        let rp = m.RowPitch as usize;
        let ds = bufs.stride as usize;
        let (x, y) = (r.x as usize, r.y as usize);
        if x == 0 && row_bytes == ds && rp == ds {
            let len = r.h as usize * ds;
            unsafe { std::ptr::copy_nonoverlapping(src.add(y * rp), dst.add(y * ds), len) };
        } else {
            for row in y..y + r.h as usize {
                unsafe {
                    std::ptr::copy_nonoverlapping(
                        src.add(row * rp + x * 4),
                        dst.add(row * ds + x * 4),
                        row_bytes,
                    );
                }
            }
        }
    }
    unsafe { gpu.ctx.Unmap(&latest, 0) };
    if bufs.pad != (0, 0) {
        // In bounds: checked against the mapping above; only this agent writes the buffer.
        let buf = unsafe { std::slice::from_raw_parts_mut(dst, len as usize) };
        pad_edges(
            buf,
            bufs.stride as usize,
            (bufs.w, bufs.h),
            bufs.pad,
            &clipped,
        );
    }
    stats.memcpy += t_copy.elapsed();
    stats.memcpy_bytes += clipped
        .iter()
        .map(|r| u64::from(r.w) * u64::from(r.h) * 4)
        .sum::<u64>();
    stats.frames_out += 1;
    stats.damage_rects += job.damage.len() as u64;
    if let Some(t0) = job.t0 {
        let l = t0.elapsed();
        stats.latency += l;
        stats.latency_max = stats.latency_max.max(l);
    }
    out.send(GuestMsg::Frame {
        hwnd: win.id,
        buf: job.buf as u8,
        generation,
        serial: job.serial,
        w: bufs.w,
        h: bufs.h,
        damage: job.damage,
    })
    .ok();
    Some(())
}
