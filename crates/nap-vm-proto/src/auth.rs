//! Mutual challenge-response authentication of the host-agent link.
//!
//! Both sides know a shared secret (the agent token) and prove it with
//! HMAC-SHA256 over fresh random nonces; the token itself never crosses the
//! wire. The agent proves itself first, so a stranger listening on the
//! agent's address learns nothing usable; the host proves itself before the
//! agent sends `Welcome` or accepts any command. Labels differ per direction,
//! so one side's proof can never be reflected back as the other's.
//!
//! 1. host  -> `Hello { proto, generation, nonce: hn }`
//! 2. agent -> `Challenge { nonce: gn, proof: HMAC(t, "nap-vm agent" | hn | gn) }`
//! 3. host  -> `Auth { proof: HMAC(t, "nap-vm host" | gn | hn) }`  (only if 2 verified)
//! 4. agent -> `Welcome` (only if 3 verified)
use std::io::{self, Read, Write};

use hmac::{Hmac, Mac};
use sha2::Sha256;

use crate::{GuestMsg, HostMsg, MAX_HELLO_LEN, PROTO_VERSION, read_msg_max, write_msg};

pub type Nonce = [u8; 32];

/// The address the host's connections come from inside the guest: QEMU's user-mode network
/// forwards `127.0.0.1:8768` on the host from its gateway 10.0.2.2.
pub const QEMU_HOST: std::net::Ipv4Addr = std::net::Ipv4Addr::new(10, 0, 2, 2);

/// The agent accepts connections only from `QEMU_HOST`.
pub fn host_peer_allowed(ip: std::net::IpAddr) -> bool {
    ip == std::net::IpAddr::V4(QEMU_HOST)
}
pub type Proof = [u8; 32];

const AGENT_LABEL: &[u8] = b"nap-vm agent";
const HOST_LABEL: &[u8] = b"nap-vm host";

/// A fresh random nonce from the operating system.
pub fn nonce() -> io::Result<Nonce> {
    let mut n = [0u8; 32];
    getrandom::fill(&mut n).map_err(|e| io::Error::other(format!("no randomness: {e}")))?;
    Ok(n)
}

fn mac(token: &str, label: &[u8], first: &Nonce, second: &Nonce) -> Hmac<Sha256> {
    let mut m = Hmac::<Sha256>::new_from_slice(token.as_bytes()).expect("HMAC takes any key");
    m.update(label);
    m.update(first);
    m.update(second);
    m
}

pub fn agent_proof(token: &str, host_nonce: &Nonce, guest_nonce: &Nonce) -> Proof {
    mac(token, AGENT_LABEL, host_nonce, guest_nonce)
        .finalize()
        .into_bytes()
        .into()
}

pub fn host_proof(token: &str, host_nonce: &Nonce, guest_nonce: &Nonce) -> Proof {
    mac(token, HOST_LABEL, guest_nonce, host_nonce)
        .finalize()
        .into_bytes()
        .into()
}

fn verify(m: Hmac<Sha256>, proof: &Proof) -> bool {
    m.verify_slice(proof).is_ok() // constant time
}

fn denied(text: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::PermissionDenied, text.into())
}

/// Host side: Hello, check the agent's proof, then prove ourselves. The caller sets a read
/// timeout on the stream. A refusal the agent explains (`Log`) comes back as the error text.
pub fn host_handshake<S: Read + Write>(s: &mut S, token: &str, generation: u64) -> io::Result<()> {
    let token = token.trim();
    if token.is_empty() {
        return Err(denied("the agent token is empty"));
    }
    let hn = nonce()?;
    write_msg(
        s,
        &HostMsg::Hello {
            proto: PROTO_VERSION,
            generation,
            nonce: hn,
        },
    )?;
    s.flush()?;
    match read_msg_max::<_, GuestMsg>(s, MAX_HELLO_LEN)? {
        GuestMsg::Challenge { nonce: gn, proof } => {
            if !verify(mac(token, AGENT_LABEL, &hn, &gn), &proof) {
                return Err(denied(
                    "the agent could not prove it knows the token; not authenticating",
                ));
            }
            write_msg(
                s,
                &HostMsg::Auth {
                    proof: host_proof(token, &hn, &gn),
                },
            )?;
            s.flush()
        }
        GuestMsg::Log { text } => Err(denied(format!("agent refused: {text}"))),
        _ => Err(denied("the agent did not answer Hello with a challenge")),
    }
}

/// Agent side: read Hello, prove ourselves, check the host's proof. Returns the shm generation,
/// or the refusal text the caller sends back (as `Log`) before hanging up.
pub fn guest_handshake<S: Read + Write>(s: &mut S, token: &str) -> Result<u64, String> {
    let token = token.trim();
    let (hn, generation) = match read_msg_max::<_, HostMsg>(s, MAX_HELLO_LEN) {
        Ok(HostMsg::Hello {
            proto,
            generation,
            nonce,
        }) => {
            if proto != PROTO_VERSION {
                return Err(format!(
                    "refusing hello: nap-vmd speaks protocol {proto}, this agent {PROTO_VERSION}"
                ));
            }
            (nonce, generation)
        }
        Ok(_) => return Err("refusing: first message is not Hello".into()),
        Err(e) => {
            return Err(format!(
                "refusing hello: undecodable ({e}); host and agent protocols differ"
            ));
        }
    };
    if token.is_empty() {
        return Err("refusing hello: the agent token file is missing or empty".into());
    }
    let gn = nonce().map_err(|e| e.to_string())?;
    let challenge = GuestMsg::Challenge {
        nonce: gn,
        proof: agent_proof(token, &hn, &gn),
    };
    write_msg(s, &challenge)
        .and_then(|()| s.flush())
        .map_err(|e| e.to_string())?;
    match read_msg_max::<_, HostMsg>(s, MAX_HELLO_LEN) {
        Ok(HostMsg::Auth { proof }) if verify(mac(token, HOST_LABEL, &gn, &hn), &proof) => {
            Ok(generation)
        }
        Ok(HostMsg::Auth { .. }) => Err("refusing: wrong token".into()),
        Ok(_) => Err("refusing: expected Auth after the challenge".into()),
        Err(e) => Err(format!("refusing: no Auth ({e})")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::{TcpListener, TcpStream};
    use std::thread;

    fn pair(
        host_token: &'static str,
        agent_token: &'static str,
    ) -> (io::Result<()>, Result<u64, String>) {
        let l = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = l.local_addr().unwrap();
        let agent = thread::spawn(move || {
            let (mut s, _) = l.accept().unwrap();
            let r = guest_handshake(&mut s, agent_token);
            if let Err(text) = &r {
                write_msg(&mut s, &GuestMsg::Log { text: text.clone() }).ok();
            }
            r
        });
        let mut s = TcpStream::connect(addr).unwrap();
        s.set_read_timeout(Some(std::time::Duration::from_secs(5)))
            .unwrap();
        let host = host_handshake(&mut s, host_token, 7);
        drop(s);
        (host, agent.join().unwrap())
    }

    #[test]
    fn same_token_authenticates_both_ways() {
        let (host, agent) = pair("secret", "secret");
        host.unwrap();
        assert_eq!(agent.unwrap(), 7);
    }

    #[test]
    fn a_fake_agent_without_the_token_is_detected_before_the_host_proves_anything() {
        let (host, agent) = pair("secret", "guess");
        let e = host.unwrap_err();
        assert_eq!(e.kind(), io::ErrorKind::PermissionDenied);
        assert!(e.to_string().contains("could not prove"));
        assert!(agent.is_err()); // the host never sent Auth
    }

    #[test]
    fn the_token_never_crosses_the_wire() {
        let mut wire = Vec::new();
        let hn = [1u8; 32];
        let gn = [2u8; 32];
        write_msg(
            &mut wire,
            &HostMsg::Hello {
                proto: PROTO_VERSION,
                generation: 1,
                nonce: hn,
            },
        )
        .unwrap();
        write_msg(
            &mut wire,
            &GuestMsg::Challenge {
                nonce: gn,
                proof: agent_proof("tok3n-secret", &hn, &gn),
            },
        )
        .unwrap();
        write_msg(
            &mut wire,
            &HostMsg::Auth {
                proof: host_proof("tok3n-secret", &hn, &gn),
            },
        )
        .unwrap();
        assert!(!wire.windows(12).any(|w| w == b"tok3n-secret"));
    }

    #[test]
    fn proofs_are_direction_bound() {
        let (hn, gn) = ([3u8; 32], [4u8; 32]);
        assert_ne!(agent_proof("t", &hn, &gn), host_proof("t", &hn, &gn));
        // reflecting the agent's proof back as the host's must fail
        assert!(!verify(
            mac("t", HOST_LABEL, &gn, &hn),
            &agent_proof("t", &hn, &gn)
        ));
    }

    #[test]
    fn an_empty_token_never_authenticates() {
        let (host, _) = pair("", "");
        assert!(host.unwrap_err().to_string().contains("empty"));
    }

    #[test]
    fn a_recorded_proof_does_not_open_another_session() {
        // An observer replays the host's proof from one handshake in the next one: the agent's
        // fresh nonce makes it worthless.
        let (hn, gn1, gn2) = ([1u8; 32], [2u8; 32], [3u8; 32]);
        let recorded = host_proof("secret", &hn, &gn1);
        assert!(verify(mac("secret", HOST_LABEL, &gn1, &hn), &recorded));
        assert!(!verify(mac("secret", HOST_LABEL, &gn2, &hn), &recorded));
        // and a proof made with another token never verifies
        assert!(!verify(mac("secret", HOST_LABEL, &gn1, &hn), &host_proof("guess", &hn, &gn1)));
    }

    #[test]
    fn only_qemus_host_address_may_connect() {
        assert!(host_peer_allowed("10.0.2.2".parse().unwrap()));
        for other in ["10.0.2.15", "192.168.1.5", "127.0.0.1", "::1"] {
            assert!(!host_peer_allowed(other.parse().unwrap()), "{other}");
        }
    }

    #[test]
    fn nonces_differ() {
        assert_ne!(nonce().unwrap(), nonce().unwrap());
    }
}
