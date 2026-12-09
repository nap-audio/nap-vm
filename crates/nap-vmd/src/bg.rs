//! Blocking IPC (QMP, Hyprland's command socket) off the Wayland loop. A hung
//! QEMU or compositor must stall a worker, never the presenter. Results come back as [`Done`]
//! events on the loop; the VM status lives on a polling thread.
use std::collections::BTreeSet;
use std::sync::atomic::{AtomicU8, Ordering};
use std::sync::{Arc, mpsc};
use std::time::{Duration, Instant};

use smithay_client_toolkit::reexports::calloop::channel::Sender;

use crate::hypr::{self, Geom};
use crate::qmp::{self, QmpError};

/// Answers of the workers to the event loop.
pub enum Done {
    Geometry {
        hwnd: u64,
        geom: Option<Geom>,
    },
    Mode(Option<(u32, u32, u32, u32)>),
    /// `done`: the balloon is at `target` (or there is no VM to ask); `false` = failed, retry.
    Balloon {
        open: BTreeSet<String>,
        target: u64,
        done: bool,
    },
    /// Result of an idle `stop`; `epoch` ties it to the idle state it was issued in.
    Paused {
        epoch: u64,
        ok: bool,
    },
}

type Job = Box<dyn FnOnce() + Send>;

/// One thread running closures in order.
struct Worker(mpsc::Sender<Job>);

impl Worker {
    fn new(name: &str) -> Self {
        let (tx, rx) = mpsc::channel::<Job>();
        std::thread::Builder::new()
            .name(name.into())
            .spawn(move || rx.into_iter().for_each(|job| job()))
            .expect("spawn worker thread");
        Worker(tx)
    }

    fn run(&self, job: impl FnOnce() + Send + 'static) {
        self.0.send(Box::new(job)).ok();
    }
}

/// The `vm:` values of `qmp::status()`, by index.
const STATES: [&str; 4] = ["running", "paused", "off", "unknown"];

pub struct Vm {
    status: AtomicU8,
}

impl Vm {
    /// Last polled `running|paused|off|unknown` (at most about a second old).
    pub fn status(&self) -> &'static str {
        STATES[self.status.load(Ordering::Relaxed) as usize % STATES.len()]
    }

    pub fn set_status(&self, s: &str) {
        let i = STATES.iter().position(|x| *x == s).unwrap_or(3);
        self.status.store(i as u8, Ordering::Relaxed);
    }
}

pub struct Bg {
    hypr: Worker,
    qmp: Worker,
    pub vm: Arc<Vm>,
    done: Sender<Done>,
}

const POLL: Duration = Duration::from_millis(250);
const STATUS_EVERY: Duration = Duration::from_secs(1);

impl Bg {
    pub fn new(done: Sender<Done>) -> Self {
        let vm = Arc::new(Vm {
            status: AtomicU8::new(3),
        });
        vm.set_status(qmp::status());
        let v = vm.clone();
        std::thread::Builder::new()
            .name("poll".into())
            .spawn(move || poll(&v))
            .expect("spawn poll thread");
        Bg {
            hypr: Worker::new("hypr-ipc"),
            qmp: Worker::new("qmp"),
            vm,
            done,
        }
    }

    pub fn geometry(&self, hwnd: u64, addr: String) {
        let tx = self.done.clone();
        self.hypr.run(move || {
            tx.send(Done::Geometry {
                hwnd,
                geom: hypr::geometry(&addr),
            })
            .ok();
        });
    }

    pub fn mode(&self) {
        let tx = self.done.clone();
        self.hypr.run(move || {
            tx.send(Done::Mode(hypr::focused_mode())).ok();
        });
    }

    pub fn balloon(&self, open: BTreeSet<String>, target: u64) {
        let tx = self.done.clone();
        self.qmp.run(move || {
            let done = match qmp::balloon(target) {
                Ok(()) => {
                    eprintln!("nap-vmd: guest RAM target {} GiB", target >> 30);
                    true
                }
                Err(QmpError::Absent | QmpError::Off) => true,
                Err(e) => {
                    eprintln!("nap-vmd: cannot set the guest RAM: {e}");
                    false
                }
            };
            tx.send(Done::Balloon { open, target, done }).ok();
        });
    }

    pub fn stop(&self, epoch: u64) {
        let tx = self.done.clone();
        self.qmp.run(move || {
            let ok = match qmp::stop() {
                Ok(()) => true,
                Err(QmpError::Absent | QmpError::Off) => false,
                Err(e) => {
                    eprintln!("nap-vmd: cannot pause the VM: {e}");
                    false
                }
            };
            tx.send(Done::Paused { epoch, ok }).ok();
        });
    }

    pub fn cont(&self) {
        self.vm.set_status("running");
        self.qmp.run(|| match qmp::cont() {
            Ok(()) | Err(QmpError::Absent | QmpError::Off) => {}
            Err(e) => eprintln!("nap-vmd: cannot resume the VM: {e}"),
        });
    }
}

fn poll(vm: &Vm) {
    let mut last = Instant::now();
    loop {
        std::thread::sleep(POLL);
        if last.elapsed() >= STATUS_EVERY {
            last = Instant::now();
            vm.set_status(qmp::status());
        }
    }
}
