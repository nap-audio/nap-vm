//! Agent link thread: connects with backoff (0.1 s doubling to 2 s), waits for `Welcome`,
//! reads guest messages and reports them to the event loop. Writes happen on the event loop's
//! clone of the stream.
use std::io::{self, Read};
use std::net::TcpStream;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use nap_vm_proto::{BUILD_ID, GuestMsg, PROTO_VERSION, read_msg};
use smithay_client_toolkit::reexports::calloop::channel::Sender;

use crate::conn::handshake;

pub enum LinkEvent {
    /// Agent answered with `Welcome`; `generation` is the new shm generation.
    Up(TcpStream, u64),
    Msg(GuestMsg),
    /// The agent answered, but refused the link or speaks another protocol.
    Refused(String),
    /// A later connect failed some other way: the refusal no longer describes the link.
    Unrefused,
    Down,
}

const MIN_DELAY: Duration = Duration::from_millis(100);
const MAX_DELAY: Duration = Duration::from_secs(2);
const WELCOME_TIMEOUT: Duration = Duration::from_secs(5);

/// Next backoff delay: doubling up to the maximum.
fn next_delay(delay: Duration) -> Duration {
    (delay * 2).min(MAX_DELAY)
}

/// A forwarding proxy accepts the TCP connection even when no agent runs and then drops it:
/// only a `Welcome` makes the link up. `Log` lines before it (e.g. capture device problems)
/// are collected and not an error.
fn expect_welcome<R: Read>(r: &mut R) -> io::Result<(GuestMsg, Vec<String>)> {
    let mut logs = vec![];
    for _ in 0..16 {
        match read_msg::<_, GuestMsg>(r) {
            Ok(m @ GuestMsg::Welcome { .. }) => return Ok((m, logs)),
            Ok(GuestMsg::Log { text }) => logs.push(text),
            Ok(_) => break,
            // An agent that said why and hung up refused the link.
            Err(e) if e.kind() == io::ErrorKind::UnexpectedEof && !logs.is_empty() => {
                let why = format!("agent refused the link: {}", logs.join("; "));
                return Err(io::Error::new(io::ErrorKind::InvalidData, why));
            }
            Err(e) => return Err(e),
        }
    }
    Err(io::Error::other("agent did not answer with Welcome"))
}

/// Logs the first connect failure, then at most once per 5 minutes while it keeps failing,
/// and once when the connection recovers.
struct Quiet(Option<Instant>);

const QUIET_EVERY: Duration = Duration::from_secs(300);

impl Quiet {
    /// Whether a failure is worth a log line now.
    fn failed(&mut self, now: Instant) -> bool {
        let fresh = self.0.is_none_or(|t| now.duration_since(t) >= QUIET_EVERY);
        if fresh {
            self.0 = Some(now);
        }
        fresh
    }

    /// `true` when failures were reported before.
    fn recovered(&mut self) -> bool {
        self.0.take().is_some()
    }

    fn log(&mut self, msg: &str) {
        if self.failed(Instant::now()) {
            eprintln!("nap-vmd: agent connect failed: {msg} (repeats are not logged)");
        }
    }
}

/// Starts the link thread. While the returned flag is set it does not connect (the daemon is
/// paused); clearing it resumes at once.
pub fn spawn(addr: String, tx: Sender<LinkEvent>) -> Arc<AtomicBool> {
    let paused = Arc::new(AtomicBool::new(false));
    let flag = paused.clone();
    std::thread::spawn(move || {
        let mut delay = MIN_DELAY;
        let mut quiet = Quiet(None);
        let mut refused = false;
        loop {
            if flag.load(Ordering::Relaxed) {
                std::thread::sleep(MIN_DELAY);
                delay = MIN_DELAY;
                continue;
            }
            match connect(&addr) {
                Err(e) => {
                    quiet.log(&e.to_string());
                    let ev = if e.kind() == io::ErrorKind::InvalidData {
                        refused = true;
                        Some(LinkEvent::Refused(e.to_string()))
                    } else {
                        std::mem::take(&mut refused).then_some(LinkEvent::Unrefused)
                    };
                    if let Some(ev) = ev
                        && tx.send(ev).is_err()
                    {
                        return; // event loop is gone
                    }
                }
                Ok((out, input, welcome, generation)) => {
                    if quiet.recovered() {
                        eprintln!("nap-vmd: agent connection recovered");
                    }
                    eprintln!("nap-vmd: agent connected");
                    if tx.send(LinkEvent::Up(out, generation)).is_err()
                        || tx.send(LinkEvent::Msg(welcome)).is_err()
                    {
                        return; // event loop is gone
                    }
                    match forward(input, &tx) {
                        Ok(()) => return,
                        Err(e) => {
                            eprintln!("nap-vmd: agent connection lost: {e}");
                            // An established link ended: start over with the short delay.
                            delay = MIN_DELAY;
                        }
                    }
                }
            }
            std::thread::sleep(delay);
            delay = next_delay(delay);
        }
    });
    paused
}

/// The agent's protocol must be ours; a mismatch is a refusal the daemon reports in `state`.
fn check_proto(agent: u32) -> io::Result<()> {
    if agent == PROTO_VERSION {
        return Ok(());
    }
    let why =
        format!("agent speaks protocol {agent}, nap-vmd {PROTO_VERSION}: install matching builds");
    Err(io::Error::new(io::ErrorKind::InvalidData, why))
}

/// Handshake and `Welcome`: the stream the event loop writes to, the one to read from, the
/// `Welcome` itself and the new shm generation.
fn connect(addr: &str) -> io::Result<(TcpStream, TcpStream, GuestMsg, u64)> {
    let (out, generation) = handshake(addr)?;
    let mut input = out.try_clone()?;
    input.set_read_timeout(Some(WELCOME_TIMEOUT))?;
    let (welcome, logs) = expect_welcome(&mut input)?;
    if let GuestMsg::Welcome { proto, build, .. } = &welcome {
        check_proto(*proto)?;
        if build != BUILD_ID {
            eprintln!("nap-vmd: agent build {build}, nap-vmd {BUILD_ID}: not the same tree");
        }
    }
    logs.iter().for_each(|t| eprintln!("nap-vmd: agent: {t}"));
    input.set_read_timeout(None)?;
    Ok((out, input, welcome, generation))
}

/// Forwards guest messages to the event loop: `Ok` when it is gone, `Err` (after `Down`) when
/// the connection broke.
fn forward(mut input: TcpStream, tx: &Sender<LinkEvent>) -> io::Result<()> {
    loop {
        match read_msg::<_, GuestMsg>(&mut input) {
            Ok(m) => {
                if tx.send(LinkEvent::Msg(m)).is_err() {
                    return Ok(());
                }
            }
            Err(e) => {
                tx.send(LinkEvent::Down).ok();
                return Err(e);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use nap_vm_proto::{DisplayMode, write_msg};

    fn bytes(m: &GuestMsg) -> Vec<u8> {
        let mut v = vec![];
        write_msg(&mut v, m).unwrap();
        v
    }

    #[test]
    fn failures_are_logged_first_then_every_five_minutes() {
        let t = Instant::now();
        let mut q = Quiet(None);
        assert!(!q.recovered());
        assert!(q.failed(t));
        assert!(!q.failed(t + Duration::from_secs(299)));
        assert!(q.failed(t + Duration::from_secs(301)));
        assert!(q.recovered());
        assert!(q.failed(t + Duration::from_secs(302)));
    }

    #[test]
    fn up_only_after_welcome() {
        let welcome = GuestMsg::Welcome {
            proto: PROTO_VERSION,
            agent_version: "t".into(),
            build: "b".into(),
            adapter: "a".into(),
            display: DisplayMode {
                w: 1,
                h: 1,
                hz: 1,
                dpi: 100,
            },
        };
        assert!(expect_welcome(&mut bytes(&welcome).as_slice()).is_ok());
        // Log lines before Welcome are tolerated and kept.
        let log0 = GuestMsg::Log { text: "gpu".into() };
        let mut v = bytes(&log0);
        v.extend(bytes(&welcome));
        assert_eq!(
            expect_welcome(&mut v.as_slice()).unwrap().1,
            vec!["gpu".to_string()]
        );
        // Proxy that accepts and closes: EOF, no Welcome.
        assert!(expect_welcome(&mut [].as_slice()).is_err());
        // Anything else first is not an agent we know.
        let other = GuestMsg::WindowGone { hwnd: 1 };
        assert!(expect_welcome(&mut bytes(&other).as_slice()).is_err());
    }

    #[test]
    fn an_agent_that_says_why_and_hangs_up_refused_the_link() {
        let log = GuestMsg::Log {
            text: "refusing hello: protocol".into(),
        };
        let e = expect_welcome(&mut bytes(&log).as_slice()).unwrap_err();
        assert_eq!(e.kind(), io::ErrorKind::InvalidData);
        assert!(e.to_string().contains("refusing hello: protocol"));
        // Silence is not a refusal: a proxy without an agent behind it.
        let e = expect_welcome(&mut [].as_slice()).unwrap_err();
        assert_ne!(e.kind(), io::ErrorKind::InvalidData);
    }

    #[test]
    fn only_the_same_protocol_is_accepted() {
        assert!(check_proto(PROTO_VERSION).is_ok());
        for other in [PROTO_VERSION - 1, PROTO_VERSION + 1, 0] {
            let e = check_proto(other).unwrap_err();
            assert_eq!(e.kind(), io::ErrorKind::InvalidData, "refusal, not a retry");
            assert!(e.to_string().contains(&other.to_string()));
        }
    }

    #[test]
    fn backoff_doubles_up_to_two_seconds() {
        let mut d = MIN_DELAY;
        let mut seen = vec![];
        for _ in 0..7 {
            seen.push(d.as_millis());
            d = next_delay(d);
        }
        assert_eq!(seen, [100, 200, 400, 800, 1600, 2000, 2000]);
    }
}
