//! Agent address, heap path, token path and the authenticated handshake of the link.
use std::io;
use std::net::{TcpStream, ToSocketAddrs};
use std::path::PathBuf;
use std::time::Duration;

use nap_vm_proto::SHM_SIZE;
use nap_vm_proto::auth::host_handshake;

use crate::session::bump_generation;

/// `NAP_VM_AGENT=host:port` overrides the default agent address.
pub fn agent_addr() -> String {
    std::env::var("NAP_VM_AGENT").unwrap_or_else(|_| "127.0.0.1:8768".into())
}

pub fn shm_path() -> PathBuf {
    std::env::var_os("NAP_VM_SHM").map_or_else(|| "/dev/shm/nap-vm/ivshmem".into(), Into::into)
}

/// The agent token file: `NAP_VM_TOKEN_FILE` (set by nap-vm in the unit drop-in), else
/// `$XDG_CONFIG_HOME/nap-vm/agent_token.txt` when absolute, else `~/.config/nap-vm/...`.
/// The same rule as nap-vm's Python side, so both always read the same file.
pub fn token_path() -> io::Result<PathBuf> {
    let abs = |v: Option<std::ffi::OsString>| v.map(PathBuf::from).filter(|p| p.is_absolute());
    if let Some(p) = abs(std::env::var_os("NAP_VM_TOKEN_FILE")) {
        return Ok(p);
    }
    let base = match abs(std::env::var_os("XDG_CONFIG_HOME")) {
        Some(p) => p,
        None => abs(std::env::var_os("HOME"))
            .ok_or_else(|| io::Error::other("HOME is not an absolute path"))?
            .join(".config"),
    };
    Ok(base.join("nap-vm").join("agent_token.txt"))
}

/// Bumps the shm generation, connects to the agent and authenticates both ways
/// (`nap_vm_proto::auth`): the token never goes over the wire. The next message the agent
/// sends is `Welcome`.
pub fn handshake(addr: &str) -> io::Result<(TcpStream, u64)> {
    let token = std::fs::read_to_string(token_path()?)?;
    let len = std::fs::metadata(shm_path())?.len();
    if len < SHM_SIZE {
        return Err(io::Error::other(format!(
            "heap file is {len} bytes, need {SHM_SIZE}"
        )));
    }
    let generation = bump_generation(&shm_path())?;
    let target = addr
        .to_socket_addrs()?
        .next()
        .ok_or_else(|| io::Error::other("agent address does not resolve"))?;
    let mut out = TcpStream::connect_timeout(&target, Duration::from_secs(2))?;
    out.set_nodelay(true)?;
    // A paused guest must not freeze the presenter once the socket buffer is full.
    out.set_write_timeout(Some(Duration::from_secs(2)))?;
    out.set_read_timeout(Some(Duration::from_secs(5)))?;
    host_handshake(&mut out, &token, generation)?;
    out.set_read_timeout(None)?;
    Ok((out, generation))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn token_path_follows_the_python_rule() {
        // SAFETY: tests in this module are the only ones touching these variables.
        unsafe {
            std::env::set_var("HOME", "/home/u");
            std::env::remove_var("NAP_VM_TOKEN_FILE");
            std::env::set_var("XDG_CONFIG_HOME", "relative");
            assert_eq!(
                token_path().unwrap(),
                PathBuf::from("/home/u/.config/nap-vm/agent_token.txt")
            );
            std::env::set_var("XDG_CONFIG_HOME", "/x/cfg");
            assert_eq!(
                token_path().unwrap(),
                PathBuf::from("/x/cfg/nap-vm/agent_token.txt")
            );
            std::env::set_var("NAP_VM_TOKEN_FILE", "/run/t.txt");
            assert_eq!(token_path().unwrap(), PathBuf::from("/run/t.txt"));
            std::env::remove_var("NAP_VM_TOKEN_FILE");
            std::env::remove_var("XDG_CONFIG_HOME");
        }
    }
}
