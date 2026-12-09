//! Host side of what the guest hands over: file paths on the virtiofs shares (clipboard) and
//! links it opens (`GuestMsg::OpenUrl`).
use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};

/// A share as the guest sees it: drive `letter` shows host `dir`.
#[derive(Debug, Clone, PartialEq)]
pub struct Share {
    pub letter: char,
    pub dir: PathBuf,
}

/// Shares from `NAP_VM_SHARES` (the drop-in, `N=/home/u/Downloads;M=/srv/media`).
pub fn from_env() -> Vec<Share> {
    std::env::var("NAP_VM_SHARES")
        .map(|v| parse(&v))
        .unwrap_or_default()
}

fn parse(spec: &str) -> Vec<Share> {
    spec.split(';')
        .filter_map(|s| {
            let (l, dir) = s.split_once('=')?;
            let mut l = l.chars();
            let letter = l.next().filter(char::is_ascii_alphabetic)?;
            (l.next().is_none() && dir.starts_with('/')).then(|| Share {
                letter: letter.to_ascii_uppercase(),
                dir: dir.into(),
            })
        })
        .collect()
}

/// Host `text/uri-list` -> guest paths, one per line; None unless every file is on a share.
pub fn uris_to_guest(list: &[u8], shares: &[Share]) -> Option<String> {
    let mut out = Vec::new();
    for line in String::from_utf8_lossy(list).lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let rest = line.strip_prefix("file://")?;
        // file:///p or file://localhost/p; other hosts are not local files.
        let rest = rest.strip_prefix("localhost").unwrap_or(rest);
        if !rest.starts_with('/') {
            return None;
        }
        let path = PathBuf::from(OsStr::from_bytes(&percent_decode(rest)?));
        out.push(to_guest(&path, shares)?);
    }
    (!out.is_empty()).then(|| out.join("\n"))
}

fn to_guest(path: &Path, shares: &[Share]) -> Option<String> {
    let s = shares.iter().find(|s| path.starts_with(&s.dir))?;
    let mut win = format!("{}:", s.letter);
    for c in path.strip_prefix(&s.dir).ok()?.components() {
        let Component::Normal(c) = c else { return None };
        win.push('\\');
        win.push_str(c.to_str()?);
    }
    if win.len() == 2 {
        win.push('\\');
    }
    Some(win)
}

/// Guest paths (one per line) -> host `text/uri-list`; None unless every path is on a share.
pub fn guest_to_uris(paths: &str, shares: &[Share]) -> Option<Vec<u8>> {
    let mut out = Vec::new();
    for p in paths.lines().map(str::trim).filter(|p| !p.is_empty()) {
        let mut chars = p.chars();
        let letter = chars.next()?.to_ascii_uppercase();
        let rest = chars.as_str().strip_prefix(':')?;
        let mut host = shares.iter().find(|s| s.letter == letter)?.dir.clone();
        for part in rest.split(['\\', '/']).filter(|c| !c.is_empty()) {
            if part == "." || part == ".." {
                return None;
            }
            host.push(part);
        }
        out.extend_from_slice(b"file://");
        percent_encode(host.as_os_str().as_bytes(), &mut out);
        out.extend_from_slice(b"\r\n");
    }
    (!out.is_empty()).then_some(out)
}

fn percent_encode(bytes: &[u8], out: &mut Vec<u8>) {
    for &b in bytes {
        if b.is_ascii_alphanumeric() || b"/-._~".contains(&b) {
            out.push(b);
        } else {
            out.extend_from_slice(format!("%{b:02X}").as_bytes());
        }
    }
}

fn percent_decode(s: &str) -> Option<Vec<u8>> {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' {
            out.push(u8::from_str_radix(s.get(i + 1..i + 3)?, 16).ok()?);
            i += 3;
        } else {
            out.push(b[i]);
            i += 1;
        }
    }
    Some(out)
}

/// The URL when the host may open it: http(s) or mailto, no whitespace or control characters.
pub fn safe_url(url: &str) -> Option<&str> {
    let (scheme, rest) = url.split_once(':')?;
    let ok_scheme = match scheme.to_ascii_lowercase().as_str() {
        "http" | "https" => rest.starts_with("//") && rest.len() > 2,
        "mailto" => !rest.is_empty(),
        _ => false,
    };
    (ok_scheme && url.len() <= 8192 && !url.chars().any(|c| c.is_whitespace() || c.is_control()))
        .then_some(url)
}

/// Opens a guest link in the host browser; anything but http(s)/mailto is refused.
pub fn open_url(url: &str) {
    let Some(url) = safe_url(url) else {
        eprintln!(
            "nap-vmd: refused to open guest URL {:?}",
            url.chars().take(200).collect::<String>()
        );
        return;
    };
    match Command::new("xdg-open")
        .arg(url)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .spawn()
    {
        // xdg-open may run until the browser exits: reap it off the loop.
        Ok(mut child) => drop(std::thread::spawn(move || child.wait())),
        Err(e) => eprintln!("nap-vmd: xdg-open: {e}"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn shares() -> Vec<Share> {
        parse("N=/home/u/Downloads;m=/srv/media;bad;XY=/x;Q=rel")
    }

    #[test]
    fn parses_spec() {
        assert_eq!(
            shares(),
            [
                Share {
                    letter: 'N',
                    dir: "/home/u/Downloads".into()
                },
                Share {
                    letter: 'M',
                    dir: "/srv/media".into()
                },
            ]
        );
    }

    #[test]
    fn host_uris_to_guest_paths() {
        let s = shares();
        let list = b"# comment\r\nfile:///home/u/Downloads/a%20b/x.txt\r\nfile://localhost/srv/media/Samples\r\n";
        assert_eq!(
            uris_to_guest(list, &s).as_deref(),
            Some("N:\\a b\\x.txt\nM:\\Samples")
        );
        assert_eq!(
            uris_to_guest(b"file:///home/u/Downloads", &s).as_deref(),
            Some("N:\\")
        );
        // Every file must be on a share; no traversal, no remote hosts, no other schemes.
        assert_eq!(
            uris_to_guest(b"file:///home/u/Downloads/a\nfile:///etc/passwd", &s),
            None
        );
        assert_eq!(
            uris_to_guest(b"file:///home/u/Downloads/../.ssh/id", &s),
            None
        );
        assert_eq!(uris_to_guest(b"file://other/home/u/Downloads/a", &s), None);
        assert_eq!(uris_to_guest(b"https://example.org/a", &s), None);
        assert_eq!(uris_to_guest(b"file:///home/u/Downloadsx/a", &s), None);
        assert_eq!(uris_to_guest(b"", &s), None);
    }

    #[test]
    fn guest_paths_to_host_uris() {
        let s = shares();
        assert_eq!(
            guest_to_uris("N:\\a b\\ü.txt\r\nm:/Samples\\Lib\n", &s).as_deref(),
            Some(
                &b"file:///home/u/Downloads/a%20b/%C3%BC.txt\r\nfile:///srv/media/Samples/Lib\r\n"
                    [..]
            )
        );
        assert_eq!(guest_to_uris("C:\\Windows", &s), None);
        assert_eq!(guest_to_uris("N:\\..\\.ssh", &s), None);
        assert_eq!(guest_to_uris("\\\\server\\x", &s), None);
        assert_eq!(guest_to_uris("", &s), None);
        // Both directions agree.
        let uris = guest_to_uris("N:\\a b\\ü.txt", &s).unwrap();
        assert_eq!(uris_to_guest(&uris, &s).as_deref(), Some("N:\\a b\\ü.txt"));
    }

    #[test]
    fn url_sanitizer() {
        for ok in ["https://example.org/a?b=c#d", "HTTP://x", "mailto:a@b.c"] {
            assert_eq!(safe_url(ok), Some(ok));
        }
        for bad in [
            "file:///etc/passwd",
            "javascript:alert(1)",
            "ms-settings:display",
            "http:x",
            "https://",
            "mailto:",
            "https://a b",
            "https://a\nb",
            "-https://x",
            "C:\\x.htm",
            "",
        ] {
            assert_eq!(safe_url(bad), None, "{bad}");
        }
        assert_eq!(safe_url(&format!("https://x/{}", "a".repeat(9000))), None);
    }
}
