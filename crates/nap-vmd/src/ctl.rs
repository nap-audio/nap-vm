//! Control socket: JSON lines, one request and one response per line (pure parts here, the
//! calloop wiring in `serve`, request handling in `wayland::App::on_ctl`).
use std::collections::VecDeque;
use std::fs::File;
use std::io::{self, Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::PathBuf;
use std::sync::{Arc, mpsc};
use std::time::{Duration, Instant};

use nap_vm_proto::HostMsg;
use serde::Deserialize;
use serde_json::json;
use smithay_client_toolkit::reexports::calloop::generic::Generic;
use smithay_client_toolkit::reexports::calloop::{Interest, LoopHandle, Mode, PostAction};

use crate::wayland::App;

/// A launch the agent does not answer within this long fails the request.
pub const RUN_TIMEOUT: Duration = Duration::from_secs(40);
/// Timeout of an `Exec` that names none: the agent reads 0 as "never", and one hung script
/// would hold the VM awake and block the other execs.
const EXEC_DEFAULT_S: u32 = 300;

pub fn exec_timeout(timeout_s: u32) -> u32 {
    if timeout_s == 0 {
        EXEC_DEFAULT_S
    } else {
        timeout_s
    }
}

/// A client that sends this much without a newline is dropped. Exec scripts carry uploaded
/// files inline (base64), hence the size.
const MAX_LINE: usize = 16 << 20;
const WRITE_TIMEOUT: Duration = Duration::from_secs(30);

#[derive(Debug, PartialEq, Deserialize)]
#[serde(tag = "cmd", rename_all = "lowercase")]
pub enum Req {
    Run {
        app: String,
        #[serde(default)]
        args: Vec<String>,
        /// The app's slug (`nap-vm run`): its profile's `keep_awake` applies.
        #[serde(default)]
        slug: String,
        #[serde(default)]
        env: std::collections::HashMap<String, String>,
    },
    State,
    Close {
        hwnd: u64,
    },
    Display {
        w: u32,
        h: u32,
        hz: u32,
        dpi: u32,
    },
    Exec {
        script: String,
        #[serde(default)]
        timeout_s: u32,
    },
    /// Destroy every window, drop the agent link and stop reconnecting.
    Pause,
    /// Reconnect to the agent again.
    Resume,
    /// The VM runs again after a pause (e.g. `nap-vm vm resume`): `cont` it and resync the
    /// guest clock.
    Wake,
    /// Clean shutdown (tests, manual use).
    Quit,
    /// Open the GUI of a running background/tray app (`nap-vm apps show`).
    Show {
        slug: String,
    },
}

pub fn parse(line: &str) -> Result<Req, String> {
    serde_json::from_str(line).map_err(|e| e.to_string())
}

pub fn ok() -> String {
    json!({"ok": true}).to_string()
}

pub fn err(msg: &str) -> String {
    json!({"ok": false, "error": msg}).to_string()
}

struct RunWait<C> {
    app: String,
    args: Vec<String>,
    env: std::collections::HashMap<String, String>,
    client: C,
    since: Instant,
    /// `Launch` went to the agent (otherwise it waits for the link).
    sent: bool,
}

/// Requests waiting for a guest answer. `C` identifies the requesting client.
pub struct Waiters<C> {
    run: Vec<RunWait<C>>,
    exec: VecDeque<ExecWait<C>>,
    inflight: Option<C>,
    /// `ShowApp` sent, waiting for `AppShown`: (process, client, since).
    show: Vec<(String, C, Instant)>,
}

struct ExecWait<C> {
    script: String,
    timeout_s: u32,
    client: C,
    since: Instant,
    /// Queued while the link was down (not behind another script): limited to `RUN_TIMEOUT`.
    link_wait: bool,
}

impl<C> Default for Waiters<C> {
    fn default() -> Self {
        Self {
            run: vec![],
            exec: VecDeque::new(),
            inflight: None,
            show: vec![],
        }
    }
}

impl<C> Waiters<C> {
    pub fn run(
        &mut self,
        app: String,
        args: Vec<String>,
        env: std::collections::HashMap<String, String>,
        client: C,
        since: Instant,
    ) {
        self.run.push(RunWait {
            app,
            args,
            env,
            client,
            since,
            sent: false,
        });
    }

    /// Launches not yet sent to the agent (marked as sent).
    pub fn unsent(&mut self) -> Vec<HostMsg> {
        self.run
            .iter_mut()
            .filter(|r| !r.sent)
            .map(|r| {
                r.sent = true;
                HostMsg::Launch {
                    app: r.app.clone(),
                    args: r.args.clone(),
                    env: r.env.clone(),
                }
            })
            .collect()
    }

    /// `Launched` arrived: the oldest sent request for that app is answered. pid 0 = launch
    /// failed; no hwnd = the process runs but showed no window within the agent's 30 s.
    pub fn launched(&mut self, app: &str, pid: u32, hwnd: Option<u64>) -> Option<(C, String)> {
        let i = self.run.iter().position(|r| r.sent && r.app == app)?;
        let c = self.run.remove(i).client;
        let reply = if pid == 0 && hwnd.is_none() {
            err("launch failed")
        } else {
            json!({"ok": true, "pid": pid, "hwnd": hwnd}).to_string()
        };
        Some((c, reply))
    }

    /// One script runs at a time; the message is `Some` when it can go out now. Without a
    /// link the script waits for one (40 s limit, like `run`).
    pub fn exec(
        &mut self,
        script: String,
        timeout_s: u32,
        client: C,
        linked: bool,
        now: Instant,
    ) -> Option<HostMsg> {
        if linked && self.inflight.is_none() {
            self.inflight = Some(client);
            return Some(HostMsg::Exec { script, timeout_s });
        }
        self.exec.push_back(ExecWait {
            script,
            timeout_s,
            client,
            since: now,
            link_wait: !linked,
        });
        None
    }

    /// The link came up: scripts that waited for it may go (the first one now).
    pub fn link_up(&mut self) -> Option<HostMsg> {
        self.exec.iter_mut().for_each(|e| e.link_wait = false);
        self.next_exec()
    }

    fn next_exec(&mut self) -> Option<HostMsg> {
        if self.inflight.is_some() {
            return None;
        }
        let e = self.exec.pop_front()?;
        self.inflight = Some(e.client);
        Some(HostMsg::Exec {
            script: e.script,
            timeout_s: e.timeout_s,
        })
    }

    /// `ExecResult` arrived: reply to the running request and start the next one.
    pub fn exec_result(
        &mut self,
        rc: i32,
        stdout: &str,
        stderr: &str,
    ) -> Option<(C, String, Option<HostMsg>)> {
        let c = self.inflight.take()?;
        let reply = json!({"ok": true, "rc": rc, "stdout": stdout, "stderr": stderr}).to_string();
        Some((c, reply, self.next_exec()))
    }

    /// `ShowApp{process}` went to the agent: `shown` answers the client.
    pub fn show(&mut self, process: String, client: C, now: Instant) {
        self.show.push((process, client, now));
    }

    /// `AppShown` arrived: the oldest request for that process is answered.
    pub fn shown(&mut self, process: &str, ok: bool, detail: &str) -> Option<(C, String)> {
        let i = self.show.iter().position(|s| s.0 == process)?;
        let c = self.show.remove(i).1;
        let reply = if ok {
            json!({"ok": true, "detail": detail}).to_string()
        } else {
            err(detail)
        };
        Some((c, reply))
    }

    /// Launches that timed out.
    pub fn expire(&mut self, now: Instant) -> Vec<(C, String)> {
        let mut out = vec![];
        let mut i = 0;
        while i < self.run.len() {
            if now.duration_since(self.run[i].since) > RUN_TIMEOUT {
                let r = self.run.remove(i);
                out.push((
                    r.client,
                    err(&format!("no answer for {} within 40 s", r.app)),
                ));
            } else {
                i += 1;
            }
        }
        let mut i = 0;
        while i < self.exec.len() {
            let e = &self.exec[i];
            if e.link_wait && now.duration_since(e.since) > RUN_TIMEOUT {
                let e = self.exec.remove(i).unwrap();
                out.push((e.client, err("no agent link within 40 s")));
            } else {
                i += 1;
            }
        }
        let (old, keep): (Vec<_>, Vec<_>) = std::mem::take(&mut self.show)
            .into_iter()
            .partition(|s| now.duration_since(s.2) > RUN_TIMEOUT);
        self.show = keep;
        out.extend(
            old.into_iter()
                .map(|(p, c, _)| (c, err(&format!("no answer for {p} within 40 s")))),
        );
        out
    }

    /// The link is gone: whatever the agent had was lost. Launches still waiting for a link
    /// stay queued.
    pub fn link_lost(&mut self, why: &str) -> Vec<(C, String)> {
        let reply = err(why);
        let mut out = vec![];
        let mut i = 0;
        while i < self.run.len() {
            if self.run[i].sent {
                out.push((self.run.remove(i).client, reply.clone()));
            } else {
                i += 1;
            }
        }
        out.extend(self.inflight.take().map(|c| (c, reply.clone())));
        out.extend(self.show.drain(..).map(|s| (s.1, reply.clone())));
        let mut i = 0;
        while i < self.exec.len() {
            if self.exec[i].link_wait {
                i += 1;
            } else {
                out.push((self.exec.remove(i).unwrap().client, reply.clone()));
            }
        }
        out
    }

    /// Nothing will be answered any more (paused).
    pub fn fail_all(&mut self, why: &str) -> Vec<(C, String)> {
        let reply = err(why);
        let mut out: Vec<_> = self
            .run
            .drain(..)
            .map(|r| (r.client, reply.clone()))
            .collect();
        out.extend(self.link_lost(why));
        out.extend(self.exec.drain(..).map(|e| (e.client, reply.clone())));
        out
    }

    /// No request waits for the guest.
    pub fn is_empty(&self) -> bool {
        self.run.is_empty()
            && self.exec.is_empty()
            && self.inflight.is_none()
            && self.show.is_empty()
    }
}

/// Clipboard bookkeeping: the payload (as on the wire) exchanged last, to never echo it back.
#[derive(Default)]
pub struct ClipSync {
    last: Vec<u8>,
    /// nap-vmd owns the Wayland selection.
    pub own: bool,
}

impl ClipSync {
    /// Guest data that becomes the Wayland selection.
    pub fn guest_data(&mut self, data: &[u8]) {
        self.last = data.to_vec();
        self.own = true;
    }

    /// Host selection data; `true` when it is new for the guest.
    pub fn host_is_new(&mut self, data: &[u8]) -> bool {
        if data.is_empty() || data == self.last {
            return false;
        }
        self.last = data.to_vec();
        true
    }
}

/// At most 1 Mi chars (like the agent), as UTF-8.
pub fn cap_text(bytes: &[u8]) -> Vec<u8> {
    let s = String::from_utf8_lossy(bytes);
    match s.char_indices().nth(1 << 20) {
        Some((i, _)) => s.as_bytes()[..i].to_vec(),
        None => s.into_owned().into_bytes(),
    }
}

/// A control client: replies go through one writer thread per client, so they arrive in order
/// and a slow reader never stalls the loop (the fd is blocking).
#[derive(Clone)]
pub struct Client {
    tx: mpsc::Sender<String>,
    sock: Arc<UnixStream>,
}

impl Client {
    pub fn new(s: UnixStream) -> io::Result<Self> {
        let sock = Arc::new(s.try_clone()?);
        let (tx, rx) = mpsc::channel::<String>();
        let mut out = s;
        std::thread::spawn(move || {
            out.set_write_timeout(Some(WRITE_TIMEOUT)).ok();
            // Ends when the last `Client` is dropped or the peer is gone.
            while let Ok(line) = rx.recv() {
                if out.write_all(line.as_bytes()).is_err() {
                    return;
                }
            }
        });
        Ok(Self { tx, sock })
    }
}

/// Queues one reply line; a client that left is not an error.
pub fn reply(c: &Client, line: &str) {
    c.tx.send(format!("{line}\n")).ok();
}

/// Blocking variant for a reply that must be out before the process ends.
pub fn reply_now(c: &Client, line: &str) {
    c.sock.set_write_timeout(Some(Duration::from_secs(2))).ok();
    (&*c.sock).write_all(format!("{line}\n").as_bytes()).ok();
}

/// Complete lines of `buf` (drained); at EOF an unterminated rest counts as a line too.
pub fn take_lines(buf: &mut Vec<u8>, eof: bool) -> Vec<String> {
    let mut out = vec![];
    while let Some(i) = buf.iter().position(|&b| b == b'\n') {
        let line: Vec<u8> = buf.drain(..=i).collect();
        out.push(String::from_utf8_lossy(&line).trim().to_string());
    }
    if eof && !buf.is_empty() {
        out.push(String::from_utf8_lossy(buf).trim().to_string());
        buf.clear();
    }
    out.retain(|l| !l.is_empty());
    out
}

pub fn socket_path() -> io::Result<PathBuf> {
    let dir = std::env::var_os("XDG_RUNTIME_DIR")
        .ok_or_else(|| io::Error::other("no XDG_RUNTIME_DIR"))?;
    Ok(PathBuf::from(dir).join("nap-vm/nap-vmd.sock"))
}

/// Removes the socket file when the daemon ends, however it ends.
pub struct RemoveOnDrop(pub PathBuf);

impl Drop for RemoveOnDrop {
    fn drop(&mut self) {
        std::fs::remove_file(&self.0).ok();
    }
}

/// Takes the single-instance lock, replaces a stale socket and listens. The lock file must stay
/// open for the process lifetime.
pub fn bind(path: &std::path::Path) -> io::Result<(UnixListener, File)> {
    let dir = path
        .parent()
        .ok_or_else(|| io::Error::other("bad socket path"))?;
    std::fs::create_dir_all(dir)?;
    let lock = File::create(dir.join("nap-vmd.lock"))?;
    lock.try_lock()
        .map_err(|_| io::Error::other("nap-vmd is already running"))?;
    std::fs::remove_file(path).ok();
    let l = UnixListener::bind(path)?;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))?;
    l.set_nonblocking(true)?;
    Ok((l, lock))
}

/// Accepts clients on the loop; every complete line becomes `App::on_ctl`.
pub fn serve(handle: &LoopHandle<'static, App>, l: UnixListener) -> io::Result<()> {
    let h = handle.clone();
    handle
        .insert_source(
            Generic::new(l, Interest::READ, Mode::Level),
            move |_, l, _| {
                // SAFETY of API: Generic hands out a NoIoDrop wrapper, accept through it.
                while let Ok((s, _)) = unsafe { l.get_mut() }.accept() {
                    if let Err(e) = add_client(&h, s) {
                        eprintln!("nap-vmd: control client: {e}");
                    }
                }
                Ok(PostAction::Continue)
            },
        )
        .map_err(|e| io::Error::other(e.to_string()))?;
    Ok(())
}

fn add_client(handle: &LoopHandle<'static, App>, s: UnixStream) -> io::Result<()> {
    // Blocking fds (a dup shares O_NONBLOCK): reads happen once per readiness wake-up, replies
    // go out from threads.
    let out = Client::new(s.try_clone()?)?;
    let mut buf = Vec::new();
    handle
        .insert_source(
            Generic::new(s, Interest::READ, Mode::Level),
            move |_, s, app| {
                let mut chunk = [0u8; 65536];
                let eof = match unsafe { s.get_mut() }.read(&mut chunk) {
                    Ok(0) | Err(_) => true,
                    Ok(n) => {
                        buf.extend_from_slice(&chunk[..n]);
                        false
                    }
                };
                // Lines that arrived together with the EOF are still requests.
                for line in take_lines(&mut buf, eof) {
                    let c = out.clone();
                    match parse(&line) {
                        Ok(req) => app.on_ctl(req, c),
                        Err(e) => reply(&c, &err(&e)),
                    }
                }
                if eof || buf.len() > MAX_LINE {
                    return Ok(PostAction::Remove);
                }
                Ok(PostAction::Continue)
            },
        )
        .map_err(|e| io::Error::other(e.to_string()))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::BufRead;

    #[test]
    fn exec_without_timeout_gets_the_default() {
        assert_eq!(exec_timeout(0), 300);
        assert_eq!(exec_timeout(7), 7);
    }

    #[test]
    fn parses_every_command() {
        assert_eq!(
            parse(r#"{"cmd":"run","app":"C:\\a.exe"}"#),
            Ok(Req::Run {
                app: "C:\\a.exe".into(),
                args: vec![],
                slug: String::new(),
                env: std::collections::HashMap::new()
            })
        );
        assert_eq!(
            parse(r#"{"cmd":"run","app":"a","args":["/7","b c"],"slug":"a-b"}"#),
            Ok(Req::Run {
                app: "a".into(),
                args: vec!["/7".into(), "b c".into()],
                slug: "a-b".into(),
                env: std::collections::HashMap::new()
            })
        );
        assert_eq!(parse(r#"{"cmd":"pause"}"#), Ok(Req::Pause));
        assert_eq!(parse(r#"{"cmd":"resume"}"#), Ok(Req::Resume));
        assert_eq!(parse(r#"{"cmd":"wake"}"#), Ok(Req::Wake));
        assert_eq!(parse(r#"{"cmd":"state"}"#), Ok(Req::State));
        assert_eq!(
            parse(r#"{"cmd":"close","hwnd":42}"#),
            Ok(Req::Close { hwnd: 42 })
        );
        assert_eq!(
            parse(r#"{"cmd":"display","w":1,"h":2,"hz":3,"dpi":4}"#),
            Ok(Req::Display {
                w: 1,
                h: 2,
                hz: 3,
                dpi: 4
            })
        );
        assert_eq!(
            parse(r#"{"cmd":"exec","script":"x"}"#),
            Ok(Req::Exec {
                script: "x".into(),
                timeout_s: 0
            })
        );
        assert_eq!(parse(r#"{"cmd":"quit"}"#), Ok(Req::Quit));
        assert_eq!(
            parse(r#"{"cmd":"show","slug":"audiogridder"}"#),
            Ok(Req::Show {
                slug: "audiogridder".into()
            })
        );
        assert!(parse(r#"{"cmd":"nope"}"#).is_err());
        assert!(parse("not json").is_err());
        assert!(parse(r#"{"cmd":"close"}"#).is_err());
    }

    #[test]
    fn run_is_answered_by_matching_launch() {
        let mut w = Waiters::default();
        let t = Instant::now();
        w.run(
            "a".into(),
            vec!["/7".into()],
            std::collections::HashMap::new(),
            1,
            t,
        );
        w.run("b".into(), vec![], std::collections::HashMap::new(), 2, t);
        // Nothing is answered before the launch went out.
        assert_eq!(w.launched("a", 7, Some(1)), None);
        assert_eq!(
            w.unsent(),
            vec![
                HostMsg::Launch {
                    app: "a".into(),
                    args: vec!["/7".into()],
                    env: std::collections::HashMap::new(),
                },
                HostMsg::Launch {
                    app: "b".into(),
                    args: vec![],
                    env: std::collections::HashMap::new(),
                }
            ]
        );
        assert!(w.unsent().is_empty());
        assert_eq!(w.launched("zzz", 1, Some(1)), None);
        let (c, r) = w.launched("b", 7, Some(9)).unwrap();
        assert_eq!(c, 2);
        assert_eq!(r, r#"{"hwnd":9,"ok":true,"pid":7}"#);
        let (c, r) = w.launched("a", 7, None).unwrap();
        assert_eq!((c, r.as_str()), (1, r#"{"hwnd":null,"ok":true,"pid":7}"#));
        w.run("c".into(), vec![], std::collections::HashMap::new(), 3, t);
        w.unsent();
        assert_eq!(w.launched("c", 0, None).unwrap().1, err("launch failed"));
    }

    #[test]
    fn run_times_out() {
        let mut w = Waiters::default();
        let t = Instant::now();
        w.run("a".into(), vec![], std::collections::HashMap::new(), 1, t);
        assert!(w.expire(t + Duration::from_secs(39)).is_empty());
        assert_eq!(w.expire(t + Duration::from_secs(41)).len(), 1);
        assert!(w.expire(t + Duration::from_secs(99)).is_empty());
    }

    #[test]
    fn show_is_answered_per_process_and_fails_with_the_link() {
        let mut w = Waiters::default();
        let t = Instant::now();
        w.show("A".into(), 1, t);
        w.show("B".into(), 2, t);
        assert!(!w.is_empty());
        assert_eq!(w.shown("Z", true, ""), None);
        assert_eq!(
            w.shown("B", false, "B is not running"),
            Some((2, err("B is not running")))
        );
        assert_eq!(
            w.shown("A", true, "clicked its tray icon"),
            Some((1, r#"{"detail":"clicked its tray icon","ok":true}"#.into()))
        );
        assert!(w.is_empty());
        w.show("A".into(), 3, t);
        assert!(w.expire(t + Duration::from_secs(39)).is_empty());
        assert_eq!(
            w.link_lost("agent link down"),
            vec![(3, err("agent link down"))]
        );
        w.show("A".into(), 4, t);
        assert_eq!(w.expire(t + Duration::from_secs(41)).len(), 1);
        assert!(w.is_empty());
    }

    #[test]
    fn exec_runs_one_at_a_time() {
        let mut w = Waiters::default();
        assert_eq!(
            w.exec("one".into(), 5, 1, true, Instant::now()),
            Some(HostMsg::Exec {
                script: "one".into(),
                timeout_s: 5
            })
        );
        assert_eq!(w.exec("two".into(), 0, 2, true, Instant::now()), None);
        let (c, r, next) = w.exec_result(0, "out", "").unwrap();
        assert_eq!(c, 1);
        assert_eq!(r, r#"{"ok":true,"rc":0,"stderr":"","stdout":"out"}"#);
        assert_eq!(
            next,
            Some(HostMsg::Exec {
                script: "two".into(),
                timeout_s: 0
            })
        );
        let (c, _, next) = w.exec_result(1, "", "e").unwrap();
        assert_eq!((c, next), (2, None));
        assert!(w.exec_result(0, "", "").is_none());
    }

    #[test]
    fn link_loss_keeps_launches_waiting_for_a_link() {
        let mut w = Waiters::default();
        w.run(
            "sent".into(),
            vec![],
            std::collections::HashMap::new(),
            1,
            Instant::now(),
        );
        w.unsent();
        w.run(
            "queued".into(),
            vec![],
            std::collections::HashMap::new(),
            4,
            Instant::now(),
        );
        w.exec("x".into(), 0, 2, true, Instant::now());
        w.exec("y".into(), 0, 3, true, Instant::now());
        let failed = w.link_lost("agent link down");
        assert_eq!(failed.len(), 3);
        assert!(failed.iter().all(|(_, r)| *r == err("agent link down")));
        assert!(w.link_lost("again").is_empty());
        assert_eq!(w.unsent().len(), 1);
        assert_eq!(w.fail_all("paused").len(), 1);
        assert!(w.fail_all("again").is_empty());
    }

    #[test]
    fn lines_survive_eof_and_partial_input() {
        let mut b = b"{\"cmd\":\"state\"}\n{\"cmd\":".to_vec();
        assert_eq!(take_lines(&mut b, false), vec![r#"{"cmd":"state"}"#]);
        assert_eq!(b, b"{\"cmd\":");
        b.extend_from_slice(b"\"quit\"}");
        assert_eq!(take_lines(&mut b, true), vec![r#"{"cmd":"quit"}"#]);
        assert!(b.is_empty());
        assert!(take_lines(&mut b"\n \n".to_vec(), true).is_empty());
    }

    #[test]
    fn exec_waits_for_the_link_and_times_out() {
        let mut w = Waiters::default();
        let t = Instant::now();
        assert_eq!(w.exec("a".into(), 3, 1, false, t), None);
        assert_eq!(w.exec("b".into(), 0, 2, false, t), None);
        assert_eq!(w.expire(t + Duration::from_secs(30)).len(), 0);
        // Still waiting for a link after a loss.
        assert!(w.link_lost("down").is_empty());
        assert_eq!(
            w.link_up(),
            Some(HostMsg::Exec {
                script: "a".into(),
                timeout_s: 3
            })
        );
        // `b` is now behind `a` and does not expire.
        assert!(w.expire(t + Duration::from_secs(99)).is_empty());
        let (c, _, next) = w.exec_result(0, "", "").unwrap();
        assert_eq!(c, 1);
        assert!(next.is_some());
        let mut w = Waiters::default();
        w.exec("a".into(), 0, 1, false, t);
        assert_eq!(w.expire(t + Duration::from_secs(41)).len(), 1);
        w.exec("a".into(), 0, 1, false, t);
        assert_eq!(w.fail_all("paused").len(), 1);
    }

    #[test]
    fn replies_keep_their_order() {
        let (a, b) = UnixStream::pair().unwrap();
        let c = Client::new(a).unwrap();
        for i in 0..200 {
            reply(&c, &format!("{i}"));
        }
        drop(c);
        let got: Vec<String> = std::io::BufReader::new(b)
            .lines()
            .map(Result::unwrap)
            .collect();
        assert_eq!(got, (0..200).map(|i| i.to_string()).collect::<Vec<_>>());
    }

    #[test]
    fn large_reply_arrives_complete() {
        let (a, mut b) = UnixStream::pair().unwrap();
        let big = "x".repeat(2 << 20);
        let c = Client::new(a).unwrap();
        reply(&c, &big);
        drop(c);
        let mut got = String::new();
        b.read_to_string(&mut got).unwrap();
        assert_eq!(got.len(), big.len() + 1);
    }

    #[test]
    fn clipboard_is_not_echoed() {
        let mut s = ClipSync::default();
        assert!(!s.host_is_new(b""));
        s.guest_data(b"from guest");
        assert!(s.own);
        assert!(!s.host_is_new(b"from guest"));
        assert!(s.host_is_new(b"from host"));
        assert!(!s.host_is_new(b"from host"));
        assert!(s.host_is_new(b"from guest"));
    }

    #[test]
    fn text_is_capped_in_chars() {
        let big = "é".repeat((1 << 20) + 5);
        let capped = cap_text(big.as_bytes());
        assert_eq!(String::from_utf8(capped).unwrap().chars().count(), 1 << 20);
        assert_eq!(cap_text(b"short"), b"short");
    }

    #[test]
    fn bind_is_exclusive_and_replaces_stale_socket() {
        let dir = std::env::temp_dir().join(format!("nap-vmd-test-{}", std::process::id()));
        let path = dir.join("nap-vmd.sock");
        let (_l, lock) = bind(&path).unwrap();
        assert_eq!(
            std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert!(bind(&path).is_err());
        drop(lock);
        drop(_l);
        // The dead listener left its file behind: a new instance takes it over.
        assert!(bind(&path).is_ok());
        std::fs::remove_dir_all(&dir).ok();
    }
}
