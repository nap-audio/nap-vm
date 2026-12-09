//! Host suspend (logind `PrepareForSleep`): a running VM is paused before the host sleeps (a
//! delay inhibitor holds the suspend until the QMP `stop` is done) and resumed on wake, with the
//! guest clock resynced. A VM that was already paused (idle, `nap-vm vm pause`) stays paused.
use std::os::fd::OwnedFd;

use smithay_client_toolkit::reexports::calloop::{LoopHandle, channel};
use zbus::blocking::{Connection, MessageIterator};
use zbus::message::Type;
use zbus::{MatchRule, zvariant};

use crate::qmp;
use crate::wayland::App;

enum Event {
    /// `PrepareForSleep(true)`, after the watcher thread read the VM state and paused a running
    /// VM (blocking QMP stays off the loop; the delay inhibitor is held meanwhile).
    Slept(&'static str),
    /// `PrepareForSleep(false)`.
    Wake,
}

/// What the suspend did to the VM, so the wake undoes exactly that.
#[derive(Default)]
struct Suspend {
    paused: bool,
}

impl Suspend {
    /// Before suspend, with the VM's `qmp::status()`: `true` means pause it now.
    fn sleep(&mut self, vm: &str) -> bool {
        let running = vm == "running";
        self.paused |= running;
        running
    }

    /// After wake: `true` means the suspend paused the VM: resume it and resync its clock.
    fn wake(&mut self) -> bool {
        std::mem::take(&mut self.paused)
    }
}

fn inhibit(c: &Connection) -> zbus::Result<OwnedFd> {
    let reply = c.call_method(
        Some("org.freedesktop.login1"),
        "/org/freedesktop/login1",
        Some("org.freedesktop.login1.Manager"),
        "Inhibit",
        &(
            "sleep",
            "nap-vmd",
            "Pause the Windows VM before suspend",
            "delay",
        ),
    )?;
    Ok(reply.body().deserialize::<zvariant::OwnedFd>()?.into())
}

/// Watches `PrepareForSleep` on the system bus; the event loop pauses and resumes the VM.
pub fn spawn(handle: &LoopHandle<'static, App>) {
    let conn = match Connection::system() {
        Ok(c) => c,
        Err(e) => return eprintln!("nap-vmd: no system bus, no sleep handling: {e}"),
    };
    let (tx, rx) = channel::channel();
    let mut suspend = Suspend::default();
    let inserted = handle.insert_source(rx, move |ev, _, app| {
        let channel::Event::Msg(ev) = ev else { return };
        match ev {
            Event::Slept(vm) => {
                suspend.sleep(vm);
            }
            Event::Wake => {
                if suspend.wake() {
                    app.wake_vm();
                }
            }
        }
    });
    if let Err(e) = inserted {
        return eprintln!("nap-vmd: no sleep handling: {e}");
    }
    std::thread::spawn(move || {
        let rule = MatchRule::builder()
            .msg_type(Type::Signal)
            .interface("org.freedesktop.login1.Manager")
            .and_then(|b| b.member("PrepareForSleep"))
            .map(|b| b.build());
        let Ok(it) = rule.and_then(|r| MessageIterator::for_match_rule(r, &conn, None)) else {
            return eprintln!("nap-vmd: cannot watch PrepareForSleep");
        };
        // One delay inhibitor per suspend: handed over before it, taken again after it.
        let mut held = inhibit(&conn).ok();
        for msg in it.flatten() {
            let ev = match msg.body().deserialize::<bool>() {
                Ok(true) => {
                    let vm = qmp::status();
                    if vm == "running"
                        && let Err(e) = qmp::stop()
                    {
                        eprintln!("nap-vmd: cannot pause the VM before suspend: {e}");
                    }
                    // Dropping the inhibitor lets the suspend go on.
                    drop(held.take());
                    Event::Slept(vm)
                }
                Ok(false) => {
                    held = inhibit(&conn).ok();
                    Event::Wake
                }
                Err(_) => continue,
            };
            if tx.send(ev).is_err() {
                return; // event loop is gone
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn running_vm_is_paused_and_resumed_once() {
        let mut s = Suspend::default();
        assert!(s.sleep("running"));
        assert!(s.wake());
        assert!(!s.wake());
    }

    #[test]
    fn paused_or_off_vm_is_left_alone() {
        let mut s = Suspend::default();
        for vm in ["paused", "off", "unknown"] {
            assert!(!s.sleep(vm));
            assert!(!s.wake());
        }
    }

    #[test]
    fn repeated_sleep_signal_still_resumes() {
        // The second `PrepareForSleep(true)` sees the VM paused by the first one.
        let mut s = Suspend::default();
        assert!(s.sleep("running"));
        assert!(!s.sleep("paused"));
        assert!(s.wake());
    }
}
