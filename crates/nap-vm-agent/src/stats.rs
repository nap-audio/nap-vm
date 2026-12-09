//! Capture cost counters, reported as one `Log` line every [`EVERY`]. Counters always
//! run (plain adds); only the report needs the flag file to exist when a host connects.
use std::time::{Duration, Instant};

use windows::Win32::Foundation::FILETIME;
use windows::Win32::System::Threading::{
    GetCurrentProcess, GetCurrentThread, GetProcessTimes, GetThreadTimes,
};

const FLAG_FILE: &str = r"C:\OEM\capture-stats";
const EVERY: Duration = Duration::from_secs(5);

#[derive(Default)]
pub struct Stats {
    since: Option<Instant>,
    cpu: (f64, f64),
    pub cmds: u32,
    pub crop_frames: u32,
    pub pool_frames: u32,
    pub no_region: u32,
    pub wgc_rects: u64,
    pub wgc_rects_max: u32,
    pub wgc_px: u64,
    pub win_px: u64,
    pub full_frames: u32,
    pub latest_px: u64,
    pub queue: Duration,
    pub on_frame: Duration,
    pub copy_latest: Duration,
    pub presents: u32,
    pub skip_nobuf: u32,
    pub job_rects: u64,
    pub job_px: u64,
    pub frames_out: u32,
    pub map: Duration,
    pub map_retry: u32,
    pub memcpy: Duration,
    pub memcpy_bytes: u64,
    pub damage_rects: u64,
    pub latency: Duration,
    pub latency_max: Duration,
}

fn ft(t: FILETIME) -> f64 {
    ((u64::from(t.dwHighDateTime) << 32) | u64::from(t.dwLowDateTime)) as f64 / 1e7
}

/// CPU seconds (thread, process) used so far.
fn cpu() -> (f64, f64) {
    let (mut c, mut e, mut k, mut u) = Default::default();
    let (mut pk, mut pu) = (FILETIME::default(), FILETIME::default());
    unsafe {
        GetThreadTimes(GetCurrentThread(), &mut c, &mut e, &mut k, &mut u).ok();
        GetProcessTimes(GetCurrentProcess(), &mut c, &mut e, &mut pk, &mut pu).ok();
    }
    (ft(k) + ft(u), ft(pk) + ft(pu))
}

impl Stats {
    pub fn new() -> Self {
        let on = std::path::Path::new(FLAG_FILE).exists();
        Self {
            since: on.then(Instant::now),
            cpu: if on { cpu() } else { (0.0, 0.0) },
            ..Default::default()
        }
    }

    /// The report line when [`EVERY`] has passed; resets the counters.
    pub fn report(&mut self) -> Option<String> {
        let since = self.since?;
        let secs = since.elapsed().as_secs_f64();
        if secs < EVERY.as_secs_f64() {
            return None;
        }
        let s = std::mem::take(self);
        let (t, p) = cpu();
        self.since = Some(Instant::now());
        self.cpu = (t, p);
        let per = |n: u64, d: u32| if d == 0 { 0.0 } else { n as f64 / f64::from(d) };
        let ms = |d: Duration, n: u32| {
            if n == 0 {
                0.0
            } else {
                d.as_secs_f64() * 1e3 / f64::from(n)
            }
        };
        let kpx = |n: u64, d: u32| per(n, d) / 1e3;
        let mb = |n: u64| n as f64 / 1e6 / secs;
        let sec_ms = |d: Duration| d.as_secs_f64() * 1e3 / secs;
        Some(format!(
            "stats {secs:.1}s | wgc {:.0}/s cmds {:.0}/s noregion {} rects/fr {:.1} max {} \
             dirty {:.0}kpx/fr ({:.1}% of win) full {} | latest {:.0}kpx/fr {:.2}ms/fr \
             onframe {:.2}ms/fr queue {:.2}ms | present {:.0}/s skipNoBuf {} crop {} | \
             job rects {:.1} px {:.0}k | \
             out {:.0}/s damage {:.1} rects/fr map {:.2}ms/fr retry {} memcpy {:.2}ms/fr {:.1}MB/s | \
             latency avg {:.1}ms max {:.1}ms | busy ms/s: onframe {:.0} copyLatest {:.0} \
             map {:.0} memcpy {:.0} | cpu worker {:.2} proc {:.2}",
            f64::from(s.pool_frames) / secs,
            f64::from(s.cmds) / secs,
            s.no_region,
            per(s.wgc_rects, s.pool_frames),
            s.wgc_rects_max,
            kpx(s.wgc_px, s.pool_frames),
            if s.win_px == 0 {
                0.0
            } else {
                s.wgc_px as f64 * 100.0 / s.win_px as f64
            },
            s.full_frames,
            kpx(s.latest_px, s.cmds),
            ms(s.copy_latest, s.cmds),
            ms(s.on_frame, s.cmds),
            ms(s.queue, s.cmds),
            f64::from(s.presents) / secs,
            s.skip_nobuf,
            s.crop_frames,
            per(s.job_rects, s.presents),
            kpx(s.job_px, s.presents),
            f64::from(s.frames_out) / secs,
            per(s.damage_rects, s.frames_out),
            ms(s.map, s.frames_out),
            s.map_retry,
            ms(s.memcpy, s.frames_out),
            mb(s.memcpy_bytes),
            ms(s.latency, s.frames_out),
            s.latency_max.as_secs_f64() * 1e3,
            sec_ms(s.on_frame),
            sec_ms(s.copy_latest),
            sec_ms(s.map),
            sec_ms(s.memcpy),
            (t - s.cpu.0) / secs,
            (p - s.cpu.1) / secs,
        ))
    }
}
