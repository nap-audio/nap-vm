//! Omarchy theme -> guest colour scheme. `omarchy theme set` swaps
//! `~/.local/state/omarchy/current/theme` in and then writes `theme.name` next to it; both land
//! in the watched `current` directory, after which `theme/colors.toml` is the new one.
use std::io;
use std::os::fd::OwnedFd;
use std::path::PathBuf;

use rustix::fs::inotify;

fn current() -> PathBuf {
    std::env::var_os("XDG_STATE_HOME")
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".local/state")))
        .unwrap_or_default()
        .join("omarchy/current")
}

/// `(dark, accent 0xRRGGBB)` from a theme's `colors.toml` (`mode = "light"|"dark"`,
/// `accent = "#rrggbb"`). No `mode` means dark, as Omarchy's own themes default.
pub fn parse(colors: &str) -> Option<(bool, u32)> {
    let value = |key: &str| {
        colors.lines().find_map(|l| {
            let (k, v) = l.split_once('=')?;
            (k.trim() == key).then(|| v.trim().trim_matches('"'))
        })
    };
    let accent = value("accent")?.strip_prefix('#')?;
    let accent = u32::from_str_radix(accent.get(..6)?, 16).ok()?;
    Some((value("mode") != Some("light"), accent))
}

/// The current Omarchy theme, None off Omarchy.
pub fn read() -> Option<(bool, u32)> {
    parse(&std::fs::read_to_string(current().join("theme/colors.toml")).ok()?)
}

/// A non-blocking inotify fd that turns readable when the theme changes.
pub fn watch() -> io::Result<OwnedFd> {
    let fd = inotify::init(inotify::CreateFlags::NONBLOCK | inotify::CreateFlags::CLOEXEC)?;
    inotify::add_watch(
        &fd,
        current(),
        inotify::WatchFlags::CLOSE_WRITE | inotify::WatchFlags::MOVED_TO,
    )?;
    Ok(fd)
}

/// Empties the inotify queue; which file changed does not matter.
pub fn drain(fd: &impl std::os::fd::AsFd) {
    let mut buf = [0u8; 4096];
    while matches!(rustix::io::read(fd, &mut buf), Ok(n) if n > 0) {}
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn colors_toml() {
        let t = "# Generated\nmode = \"dark\"\n\naccent = \"#f7768e\"\nselection = \"#283457\"\n";
        assert_eq!(parse(t), Some((true, 0xf7768e)));
        assert_eq!(
            parse("mode = \"light\"\naccent = \"#205EA6\""),
            Some((false, 0x205ea6))
        );
        assert_eq!(
            parse("accent=\"#89b4fa\""),
            Some((true, 0x89b4fa)),
            "no mode: dark"
        );
        assert_eq!(parse("mode = \"dark\""), None, "no accent");
        assert_eq!(parse("accent = \"blue\""), None);
    }
}
