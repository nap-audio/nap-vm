//! TCP server: one host client at a time, mutual authentication first, then messages both ways.
use std::ffi::c_void;
use std::io::{self, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::os::windows::io::AsRawHandle;
use std::os::windows::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

use nap_vm_proto::{DisplayMode, GuestMsg, HostMsg, PROTO_VERSION, read_msg, write_msg};
use windows::Win32::Foundation::{CloseHandle, HANDLE};
use windows::Win32::System::JobObjects::*;
use windows::core::PCWSTR;

use crate::capture::{Capture, Cmd};
use crate::cursor::CursorWatcher;
use crate::input::{self, InputWorker};
use crate::place::Placer;
use crate::{adapter, clipboard, display, launch, show, startmenu, systime, theme, windows_events};

const PORT: u16 = 8766;
const TOKEN_FILE: &str = r"C:\OEM\agent_token.txt";

pub fn serve() -> ! {
    let token = std::fs::read_to_string(TOKEN_FILE)
        .unwrap_or_default()
        .trim()
        .to_string();
    let listener = TcpListener::bind(("0.0.0.0", PORT)).expect("bind 8766");
    loop {
        let Ok((stream, peer)) = listener.accept() else {
            continue;
        };
        // Only QEMU's user-mode network delivers the host's connections (from 10.0.2.2); the
        // firewall rule says the same (agent-restart.ps1). Anything else is dropped unanswered.
        if !nap_vm_proto::auth::host_peer_allowed(peer.ip()) {
            continue;
        }
        // A dropped connection is routine; the next accept takes over.
        handle(stream, &token).ok();
        windows_events::set_sink(None);
        clipboard::set_sink(None);
        startmenu::set_sink(None);
    }
}

/// Says why before hanging up: a silent close looks like a wrong token, and closing with unread
/// host data can reset the connection and discard the log.
fn refuse(stream: &mut TcpStream, text: String) -> io::Result<()> {
    write_msg(stream, &GuestMsg::Log { text })?;
    stream.flush()?;
    stream.shutdown(std::net::Shutdown::Write)?;
    stream.set_read_timeout(Some(Duration::from_millis(300)))?;
    let mut sink = [0u8; 4096];
    while matches!(stream.read(&mut sink), Ok(n) if n > 0) {}
    Ok(())
}

fn handle(mut stream: TcpStream, token: &str) -> io::Result<()> {
    stream.set_nodelay(true)?;
    // A half-open connection (host gone without FIN) must not block the single-client server.
    socket2::SockRef::from(&stream).set_tcp_keepalive(
        &socket2::TcpKeepalive::new()
            .with_time(Duration::from_secs(30))
            .with_interval(Duration::from_secs(5)),
    )?;
    // A silent client must not block the next one.
    stream.set_read_timeout(Some(Duration::from_secs(5)))?;
    // Mutual challenge-response (nap_vm_proto::auth): small pre-auth messages, no token on the
    // wire, nothing is accepted before the host has proven it knows the token.
    let generation = match nap_vm_proto::auth::guest_handshake(&mut stream, token) {
        Ok(generation) => generation,
        Err(text) => return refuse(&mut stream, text),
    };
    stream.set_read_timeout(None)?;
    let (tx, rx) = mpsc::channel::<GuestMsg>();
    let mut out = stream.try_clone()?;
    std::thread::spawn(move || {
        for m in rx {
            if write_msg(&mut out, &m).and_then(|_| out.flush()).is_err() {
                break;
            }
        }
        out.shutdown(std::net::Shutdown::Both).ok();
    });
    // Dropped (and so stopped) when the connection ends.
    let (capture, adapter) = Capture::start(tx.clone(), generation);
    tx.send(GuestMsg::Welcome {
        proto: PROTO_VERSION,
        agent_version: env!("CARGO_PKG_VERSION").into(),
        build: nap_vm_proto::BUILD_ID.into(),
        adapter: adapter.clone(),
        display: adapter::primary_display(),
    })
    .ok();
    windows_events::set_sink(Some(tx.clone()));
    clipboard::set_sink(Some(tx.clone()));
    startmenu::set_sink(Some(tx.clone()));
    // Dropped (and so stopped) when the connection ends.
    let _cursor = CursorWatcher::start(tx.clone());
    let placer = Placer::new();
    let displays = DisplayWorker::new(tx.clone(), adapter);
    let input = InputWorker::new();
    loop {
        match read_msg(&mut stream)? {
            HostMsg::Exec { script, timeout_s } => exec(script, timeout_s, tx.clone()),
            HostMsg::Launch { app, args, env } => launch::launch(app, args, env, tx.clone()),
            HostMsg::ShowApp { process } => show::show(process, tx.clone()),
            HostMsg::Place { hwnd, rect, state } => placer.place(hwnd, rect, state),
            HostMsg::Pointer { x, y } => input.run(move |i| i.pointer(x, y)),
            HostMsg::Button { button, down, hwnd } => {
                input.run(move |i| i.button(button, down, hwnd));
            }
            HostMsg::Wheel { dx, dy } => input.run(move |i| i.wheel(dx, dy)),
            HostMsg::Key {
                scancode,
                extended,
                down,
            } => input.run(move |i| i.key(scancode, extended, down)),
            HostMsg::Text { text } => input.run(move |_| input::text(&text)),
            HostMsg::Theme { dark, accent } => theme::apply(dark, accent),
            HostMsg::Close { hwnd } => input.run(move |_| input::close(hwnd)),
            HostMsg::Focus { hwnd } => input.run(move |_| input::focus(hwnd)),
            HostMsg::Clipboard { mime, data } => clipboard::set_host_async(mime, data),
            HostMsg::Clock { unix_ms } => systime::set(unix_ms, &tx),
            HostMsg::QueryLocks => {
                // Behind the queued keys, so the state includes them.
                let tx = tx.clone();
                input.run(move |_| {
                    let (caps, num) = input::locks();
                    tx.send(GuestMsg::Locks { caps, num }).ok();
                });
            }
            HostMsg::Display(mode) => {
                displays.0.send(mode).ok();
            }
            m @ (HostMsg::Track { .. }
            | HostMsg::Untrack { .. }
            | HostMsg::Buffers { .. }
            | HostMsg::Release { .. }) => capture.send(Cmd::Host(m)),
            _ => {}
        }
    }
}

/// Reads the script from stdin as UTF-8: the command line is limited to 32 KiB.
const EXEC_WRAPPER: &str = "[Console]::InputEncoding=[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); & ([scriptblock]::Create([Console]::In.ReadToEnd()))";

/// Display changes run one at a time on a worker (a replug blocks for seconds); a queued burst
/// collapses to its newest request.
struct DisplayWorker(Sender<DisplayMode>);

impl DisplayWorker {
    fn new(log: Sender<GuestMsg>, adapter: String) -> DisplayWorker {
        let (tx, rx) = mpsc::channel::<DisplayMode>();
        std::thread::spawn(move || {
            while let Ok(mut req) = rx.recv() {
                while let Ok(newer) = rx.try_recv() {
                    req = newer;
                }
                let DisplayMode { w, h, hz, dpi } = req;
                log.send(GuestMsg::Log {
                    text: format!(
                        "display {w}x{h}@{hz} {dpi}%: {}",
                        display::apply(w, h, hz, dpi)
                    ),
                })
                .ok();
                // What the desktop is now (the mode may not have been available); the host uses
                // it to bound `Place`.
                log.send(GuestMsg::Welcome {
                    proto: PROTO_VERSION,
                    agent_version: env!("CARGO_PKG_VERSION").into(),
                    build: nap_vm_proto::BUILD_ID.into(),
                    adapter: adapter.clone(),
                    display: adapter::primary_display(),
                })
                .ok();
            }
        });
        DisplayWorker(tx)
    }
}

/// Longest stdout/stderr returned to the host (a message over the frame limit kills the link).
const OUTPUT_CAP: usize = 1 << 20;

/// Collects a pipe on a thread; `wait` bounds how long the caller waits for EOF, since a
/// surviving grandchild can keep the write end open indefinitely.
struct Reader {
    buf: Arc<Mutex<Vec<u8>>>,
    done: Receiver<()>,
}

impl Reader {
    fn new(mut r: impl Read + Send + 'static) -> Reader {
        let buf = Arc::new(Mutex::new(Vec::new()));
        let (tx, done) = mpsc::channel();
        let shared = buf.clone();
        std::thread::spawn(move || {
            let mut chunk = [0u8; 8192];
            while let Ok(n) = r.read(&mut chunk) {
                if n == 0 {
                    break;
                }
                // Past the cap the pipe is still drained, so the script does not block on it.
                let mut v = shared.lock().unwrap_or_else(PoisonError::into_inner);
                let room = OUTPUT_CAP.saturating_sub(v.len()).min(n);
                v.extend_from_slice(&chunk[..room]);
            }
            tx.send(()).ok();
        });
        Reader { buf, done }
    }

    fn take(self, wait: Duration) -> String {
        self.done.recv_timeout(wait).ok();
        let v = self.buf.lock().unwrap_or_else(PoisonError::into_inner);
        String::from_utf8_lossy(&v).into_owned()
    }
}

/// Job object holding the script's process tree. Closing it kills the tree (so a dying agent
/// leaves no stray children); `release` lets the tree outlive the job instead.
struct Job(HANDLE);

impl Job {
    fn new() -> io::Result<Job> {
        let job = unsafe { CreateJobObjectW(None, PCWSTR::null()) }.map_err(io::Error::other)?;
        let job = Job(job);
        job.limit(JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)?;
        Ok(job)
    }

    fn limit(&self, flags: JOB_OBJECT_LIMIT) -> io::Result<()> {
        let info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION {
            BasicLimitInformation: JOBOBJECT_BASIC_LIMIT_INFORMATION {
                LimitFlags: flags,
                ..Default::default()
            },
            ..Default::default()
        };
        unsafe {
            SetInformationJobObject(
                self.0,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const c_void,
                size_of_val(&info) as u32,
            )
        }
        .map_err(io::Error::other)
    }

    fn assign(&self, child: &Child) -> io::Result<()> {
        unsafe { AssignProcessToJobObject(self.0, HANDLE(child.as_raw_handle())) }
            .map_err(io::Error::other)
    }

    fn terminate(&self) {
        unsafe { TerminateJobObject(self.0, 1).ok() };
    }

    /// The tree keeps running after the job handle is gone (e.g. a started probe window).
    fn release(self) {
        self.limit(JOB_OBJECT_LIMIT(0)).ok();
    }
}

impl Drop for Job {
    fn drop(&mut self) {
        unsafe { CloseHandle(self.0).ok() };
    }
}

/// How long to wait for pipe EOF once the script is over.
const PIPE_GRACE: Duration = Duration::from_secs(2);

/// Runs the script, killing its whole process tree after `timeout_s` seconds (0 = never).
fn run_script(script: String, timeout_s: u32) -> io::Result<GuestMsg> {
    let mut child = Command::new("powershell")
        .args([
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            EXEC_WRAPPER,
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .creation_flags(windows::Win32::System::Threading::CREATE_NO_WINDOW.0)
        .spawn()?;
    let job = Job::new().and_then(|j| j.assign(&child).map(|()| j));
    if let Err(e) = &job {
        child.kill().ok();
        child.wait().ok();
        return Err(io::Error::other(format!("job object: {e}")));
    }
    let job = job?;
    let mut stdin = child.stdin.take().unwrap();
    std::thread::spawn(move || stdin.write_all(script.as_bytes()).ok());
    let out = Reader::new(child.stdout.take().unwrap());
    let err = Reader::new(child.stderr.take().unwrap());
    let start = Instant::now();
    let (rc, timed_out) = loop {
        if let Some(st) = child.try_wait()? {
            break (st.code().unwrap_or(-1), false);
        }
        if timeout_s != 0 && start.elapsed() >= Duration::from_secs(timeout_s.into()) {
            job.terminate();
            child.wait().ok();
            break (-1, true);
        }
        std::thread::sleep(Duration::from_millis(10));
    };
    if !timed_out {
        job.release();
    }
    let stdout = out.take(PIPE_GRACE);
    let mut stderr = err.take(PIPE_GRACE);
    if timed_out {
        stderr += &format!("\ntimed out after {timeout_s}s");
    }
    Ok(GuestMsg::ExecResult { rc, stdout, stderr })
}

fn exec(script: String, timeout_s: u32, tx: Sender<GuestMsg>) {
    std::thread::spawn(move || {
        let m = run_script(script, timeout_s).unwrap_or_else(|e| GuestMsg::ExecResult {
            rc: -1,
            stdout: String::new(),
            stderr: e.to_string(),
        });
        tx.send(m).ok();
    });
}
