//! QEMU monitor client and the idle-pause state machine. The VM is paused (`stop`) while no
//! Windows window exists and resumed (`cont`) before anything needs the guest. Each call is one
//! short connection (QMP serves one client at a time); an absent socket (VM never started) is a
//! quiet "no".
use std::io::{self, BufRead, BufReader, Write};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::time::{Duration, Instant};

use serde_json::{Value, json};

const IO_TIMEOUT: Duration = Duration::from_secs(2);
/// Default for `NAP_VM_IDLE_PAUSE_S`.
const DEFAULT_IDLE_S: u64 = 30;

#[derive(Debug, PartialEq)]
pub enum QmpError {
    /// No socket file: the VM never ran.
    Absent,
    /// Socket file without a listener: the VM is off.
    Off,
    Other(String),
}

impl From<io::Error> for QmpError {
    fn from(e: io::Error) -> Self {
        match e.kind() {
            io::ErrorKind::NotFound => QmpError::Absent,
            io::ErrorKind::ConnectionRefused => QmpError::Off,
            _ => QmpError::Other(e.to_string()),
        }
    }
}

impl std::fmt::Display for QmpError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            QmpError::Absent => f.write_str("no QMP socket"),
            QmpError::Off => f.write_str("QMP socket without listener"),
            QmpError::Other(e) => f.write_str(e),
        }
    }
}

/// One QMP line from the server.
#[derive(Debug, PartialEq)]
enum Line {
    Greeting,
    Return(Value),
    Error(String),
    Event,
}

fn request(cmd: &str) -> String {
    format!("{}\n", json!({ "execute": cmd }))
}

fn parse_line(line: &str) -> Result<Line, QmpError> {
    let v: Value = serde_json::from_str(line).map_err(|e| QmpError::Other(e.to_string()))?;
    Ok(if v.get("QMP").is_some() {
        Line::Greeting
    } else if let Some(r) = v.get("return") {
        Line::Return(r.clone())
    } else if let Some(e) = v.get("error") {
        Line::Error(e["desc"].as_str().unwrap_or("QMP error").to_string())
    } else {
        Line::Event
    })
}

/// `query-status` status string to the `state` reply's `vm` value.
pub fn vm_state(status: &str) -> &'static str {
    match status {
        "running" => "running",
        "paused" | "suspended" | "prelaunch" | "postmigrate" | "finish-migrate" | "inmigrate" => {
            "paused"
        }
        "shutdown" | "guest-panicked" => "off",
        _ => "unknown",
    }
}

/// Runs one request line on a fresh session: greeting, `qmp_capabilities`, the request; events
/// in between are skipped.
fn talk(s: &UnixStream, req: &str) -> Result<Value, QmpError> {
    s.set_read_timeout(Some(IO_TIMEOUT))?;
    s.set_write_timeout(Some(IO_TIMEOUT))?;
    let (mut r, mut w) = (BufReader::new(s), s);
    let mut next = |sent: &str| -> Result<Value, QmpError> {
        w.write_all(sent.as_bytes())?;
        loop {
            let mut line = String::new();
            if r.read_line(&mut line)? == 0 {
                return Err(QmpError::Other("QMP closed the connection".into()));
            }
            match parse_line(&line)? {
                Line::Return(v) => return Ok(v),
                Line::Error(e) => return Err(QmpError::Other(e)),
                Line::Greeting | Line::Event => {}
            }
        }
    };
    next(&request("qmp_capabilities"))?;
    next(req)
}

pub fn socket_path() -> Option<PathBuf> {
    let dir = std::env::var_os("XDG_RUNTIME_DIR")?;
    Some(PathBuf::from(dir).join("nap-vm/qmp.sock"))
}

fn command(cmd: &str) -> Result<Value, QmpError> {
    send(&request(cmd))
}

fn send(req: &str) -> Result<Value, QmpError> {
    let path = socket_path().ok_or(QmpError::Absent)?;
    talk(&UnixStream::connect(path)?, req)
}

/// Sets the virtio-balloon target: the RAM the guest may use (QEMU caps it at `-m`).
pub fn balloon(bytes: u64) -> Result<(), QmpError> {
    let req = json!({ "execute": "balloon", "arguments": { "value": bytes } });
    send(&format!("{req}\n")).map(drop)
}

/// `vm:` value for `state`: `running|paused|off|unknown`.
pub fn status() -> &'static str {
    match command("query-status") {
        Ok(v) => vm_state(v["status"].as_str().unwrap_or("")),
        Err(QmpError::Off) => "off",
        Err(_) => "unknown",
    }
}

pub fn stop() -> Result<(), QmpError> {
    command("stop").map(drop)
}

pub fn cont() -> Result<(), QmpError> {
    command("cont").map(drop)
}

/// Idle limit from `NAP_VM_IDLE_PAUSE_S`; 0 turns idle pausing off.
pub fn idle_limit() -> Duration {
    let s = std::env::var("NAP_VM_IDLE_PAUSE_S")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(DEFAULT_IDLE_S);
    Duration::from_secs(s)
}

/// Idle timer: busy cancels it, `limit` without busy asks for a pause.
pub struct Idle {
    limit: Duration,
    since: Option<Instant>,
    paused: bool,
}

impl Idle {
    pub fn new(limit: Duration) -> Self {
        Idle {
            limit,
            since: None,
            paused: false,
        }
    }

    pub fn paused(&self) -> bool {
        self.paused
    }

    /// Feed the current situation; `true` means: pause the VM now, then call `pause_done`.
    pub fn tick(&mut self, now: Instant, busy: bool) -> bool {
        if self.paused || self.limit.is_zero() || busy {
            self.since = None;
            return false;
        }
        now.duration_since(*self.since.get_or_insert(now)) >= self.limit
    }

    /// Result of the pause attempt. A failure restarts the timer: next try after `limit`.
    pub fn pause_done(&mut self, now: Instant, ok: bool) {
        self.paused = ok;
        self.since = (!ok).then_some(now);
    }

    /// Before forwarding anything to the guest: `true` when the VM must be resumed first.
    pub fn resume(&mut self) -> bool {
        self.since = None;
        std::mem::take(&mut self.paused)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const S: Duration = Duration::from_secs(1);

    #[test]
    fn pauses_after_the_idle_limit_only() {
        let t = Instant::now();
        let mut i = Idle::new(120 * S);
        assert!(!i.tick(t, false));
        assert!(!i.tick(t + 119 * S, false));
        assert!(i.tick(t + 120 * S, false));
        i.pause_done(t + 120 * S, true);
        assert!(i.paused());
        // Paused: no second request.
        assert!(!i.tick(t + 500 * S, false));
    }

    #[test]
    fn window_or_request_cancels_the_timer() {
        let t = Instant::now();
        let mut i = Idle::new(120 * S);
        i.tick(t, false);
        assert!(!i.tick(t + 100 * S, true));
        // The timer starts over when idle again.
        assert!(!i.tick(t + 110 * S, false));
        assert!(!i.tick(t + 229 * S, false));
        assert!(i.tick(t + 230 * S, false));
    }

    #[test]
    fn resume_reports_once_and_rearms() {
        let t = Instant::now();
        let mut i = Idle::new(S);
        assert!(!i.resume());
        i.tick(t, false);
        assert!(i.tick(t + S, false));
        i.pause_done(t + S, true);
        assert!(i.resume());
        assert!(!i.resume());
        assert!(!i.paused());
        assert!(!i.tick(t + 2 * S, false));
        assert!(i.tick(t + 3 * S, false));
    }

    #[test]
    fn failed_pause_retries_after_a_full_limit() {
        let t = Instant::now();
        let mut i = Idle::new(10 * S);
        i.tick(t, false);
        assert!(i.tick(t + 10 * S, false));
        i.pause_done(t + 10 * S, false);
        assert!(!i.paused());
        assert!(!i.tick(t + 19 * S, false));
        assert!(i.tick(t + 20 * S, false));
    }

    #[test]
    fn zero_limit_never_pauses() {
        let t = Instant::now();
        let mut i = Idle::new(Duration::ZERO);
        assert!(!i.tick(t, false));
        assert!(!i.tick(t + 1000 * S, false));
    }

    #[test]
    fn frames_requests_and_replies() {
        assert_eq!(request("stop"), "{\"execute\":\"stop\"}\n");
        let g = r#"{"QMP":{"version":{},"capabilities":["oob"]}}"#;
        assert_eq!(parse_line(g), Ok(Line::Greeting));
        assert_eq!(parse_line(r#"{"return":{}}"#), Ok(Line::Return(json!({}))));
        assert_eq!(
            parse_line(r#"{"error":{"class":"GenericError","desc":"nope"}}"#),
            Ok(Line::Error("nope".into()))
        );
        let ev = r#"{"event":"STOP","timestamp":{"seconds":1,"microseconds":2}}"#;
        assert_eq!(parse_line(ev), Ok(Line::Event));
        assert!(parse_line("garbage").is_err());
    }

    #[test]
    fn maps_status_strings() {
        assert_eq!(vm_state("running"), "running");
        assert_eq!(vm_state("paused"), "paused");
        assert_eq!(vm_state("shutdown"), "off");
        assert_eq!(vm_state("weird"), "unknown");
    }

    #[test]
    fn talk_negotiates_then_runs_and_skips_events() {
        let (client, server) = UnixStream::pair().unwrap();
        let srv = std::thread::spawn(move || {
            let mut r = BufReader::new(&server);
            let mut w = &server;
            w.write_all(b"{\"QMP\":{}}\n").unwrap();
            let mut seen = vec![];
            for reply in [
                "{\"return\":{}}\n",
                "{\"event\":\"STOP\"}\n{\"return\":{\"status\":\"paused\"}}\n",
            ] {
                let mut l = String::new();
                r.read_line(&mut l).unwrap();
                seen.push(l);
                w.write_all(reply.as_bytes()).unwrap();
            }
            seen
        });
        let v = talk(&client, &request("query-status")).unwrap();
        assert_eq!(v["status"], "paused");
        assert_eq!(
            srv.join().unwrap(),
            [
                "{\"execute\":\"qmp_capabilities\"}\n",
                "{\"execute\":\"query-status\"}\n"
            ]
        );
    }

    #[test]
    fn talk_reports_qmp_errors_and_eof() {
        let (client, server) = UnixStream::pair().unwrap();
        let srv = std::thread::spawn(move || {
            let mut r = BufReader::new(&server);
            let mut w = &server;
            w.write_all(b"{\"QMP\":{}}\n").unwrap();
            let mut l = String::new();
            r.read_line(&mut l).unwrap();
            w.write_all(b"{\"return\":{}}\n").unwrap();
            r.read_line(&mut l).unwrap();
            w.write_all(b"{\"error\":{\"desc\":\"bad\"}}\n").unwrap();
        });
        assert_eq!(
            talk(&client, &request("cont")),
            Err(QmpError::Other("bad".into()))
        );
        srv.join().unwrap();
        let (client, server) = UnixStream::pair().unwrap();
        drop(server);
        assert!(talk(&client, &request("cont")).is_err());
    }

    #[test]
    fn missing_socket_is_absent_not_an_error_message() {
        let e = UnixStream::connect("/nonexistent/nap-vm-qmp.sock").unwrap_err();
        assert_eq!(QmpError::from(e), QmpError::Absent);
    }
}
