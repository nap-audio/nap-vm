//! Parser for Hyprland socket2 event lines (`EVENT>>DATA`).

/// The events the presenter acts on; everything else is ignored.
#[derive(Debug, PartialEq, Eq)]
pub enum HyprEvent {
    Open {
        addr: String,
        title: String,
    },
    /// Moved to another workspace or switched between floating and tiled.
    Moved {
        addr: String,
    },
}

pub fn parse(line: &str) -> Option<HyprEvent> {
    let (event, data) = line.split_once(">>")?;
    Some(match event {
        "openwindow" => {
            // `addr,workspace,class,title`; the title is last and may contain commas.
            let mut p = data.splitn(4, ',');
            let addr = p.next()?.into();
            let title = p.nth(2)?.into();
            HyprEvent::Open { addr, title }
        }
        "movewindowv2" | "changefloatingmode" => HyprEvent::Moved {
            addr: data.split(',').next()?.into(),
        },
        _ => return None,
    })
}

/// Placement of one Hyprland client in guest pixels (monitor-relative, physical).
#[derive(Debug, PartialEq)]
pub struct Geom {
    pub origin: (i32, i32),
    pub size: (u32, u32),
    pub scale: f64,
}

fn bare(addr: &str) -> &str {
    addr.strip_prefix("0x").unwrap_or(addr)
}

/// Pure part of [`geometry`]: `clients`/`monitors` are the `j/clients` and `j/monitors` replies.
pub fn parse_geom(clients: &str, monitors: &str, addr: &str) -> Option<Geom> {
    let clients: serde_json::Value = serde_json::from_str(clients).ok()?;
    let c = clients
        .as_array()?
        .iter()
        .find(|c| c["address"].as_str().map(bare) == Some(bare(addr)))?;
    let monitors: serde_json::Value = serde_json::from_str(monitors).ok()?;
    let m = monitors
        .as_array()?
        .iter()
        .find(|m| m["id"] == c["monitor"])?;
    let scale = m["scale"].as_f64()?;
    let pair = |v: &serde_json::Value| Some((v[0].as_f64()?, v[1].as_f64()?));
    let (ax, ay) = pair(&c["at"])?;
    let (w, h) = pair(&c["size"])?;
    let phys = |logical: f64| (logical * scale).round();
    Some(Geom {
        origin: (
            phys(ax - m["x"].as_f64()?) as i32,
            phys(ay - m["y"].as_f64()?) as i32,
        ),
        size: (phys(w) as u32, phys(h) as u32),
        scale,
    })
}

/// Guest pixel size of a window the compositor configured to `logical` host logical pixels on a
/// monitor of `scale`: the guest renders one pixel per host physical pixel, so its window is
/// `logical * scale` guest pixels.
pub fn guest_size(logical: (u32, u32), scale: f64) -> (u32, u32) {
    let px = |l: u32| (f64::from(l) * scale).round().max(1.0) as u32;
    (px(logical.0), px(logical.1))
}

fn dir() -> Option<std::path::PathBuf> {
    let rt = std::env::var_os("XDG_RUNTIME_DIR")?;
    let sig = std::env::var_os("HYPRLAND_INSTANCE_SIGNATURE")?;
    Some(std::path::Path::new(&rt).join("hypr").join(sig))
}

/// The event socket, when running under Hyprland.
pub fn events() -> Option<std::os::unix::net::UnixStream> {
    std::os::unix::net::UnixStream::connect(dir()?.join(".socket2.sock")).ok()
}

/// One request on the command socket (what `hyprctl` does, without the process).
fn request(cmd: &str) -> std::io::Result<String> {
    use std::io::{Read, Write};
    let path = dir()
        .ok_or(std::io::ErrorKind::NotFound)?
        .join(".socket.sock");
    let mut s = std::os::unix::net::UnixStream::connect(path)?;
    let t = Some(std::time::Duration::from_millis(500));
    s.set_write_timeout(t)?;
    s.set_read_timeout(t)?;
    s.write_all(cmd.as_bytes())?;
    let mut out = String::new();
    s.read_to_string(&mut out)?;
    Ok(out)
}

/// Pure part of [`focused_mode`]: `monitors` is the `j/monitors` reply.
pub fn parse_mode(monitors: &str) -> Option<(u32, u32, u32, u32)> {
    let monitors: serde_json::Value = serde_json::from_str(monitors).ok()?;
    let list = monitors.as_array()?;
    let m = list
        .iter()
        .find(|m| m["focused"] == serde_json::Value::Bool(true))
        .or_else(|| list.first())?;
    Some((
        m["width"].as_u64()?.try_into().ok()?,
        m["height"].as_u64()?.try_into().ok()?,
        m["refreshRate"].as_f64()?.round() as u32,
        (m["scale"].as_f64()? * 100.0).round() as u32,
    ))
}

/// Guest display mode for the focused monitor: its physical pixels, refresh rate and Hyprland
/// scale in percent (the guest DPI that shows one guest pixel per physical pixel).
pub fn focused_mode() -> Option<(u32, u32, u32, u32)> {
    parse_mode(&request("j/monitors").ok()?)
}

/// Where Hyprland put the client `addr` (event address, with or without `0x`).
pub fn geometry(addr: &str) -> Option<Geom> {
    parse_geom(
        &request("j/clients").ok()?,
        &request("j/monitors").ok()?,
        addr,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn events() {
        assert_eq!(
            parse("openwindow>>80a6f50,2,notepad.exe,a, b, c"),
            Some(HyprEvent::Open {
                addr: "80a6f50".into(),
                title: "a, b, c".into()
            })
        );
        for line in [
            "movewindowv2>>80a6f50,3,three",
            "changefloatingmode>>80a6f50,1",
        ] {
            assert_eq!(
                parse(line),
                Some(HyprEvent::Moved {
                    addr: "80a6f50".into()
                })
            );
        }
    }

    #[test]
    fn rejects() {
        for line in [
            "monitoradded>>1",
            "garbage",
            "openwindow>>a,b,c",
            "closewindow>>80a6f50",
            "workspacev2>>4,work",
        ] {
            assert_eq!(parse(line), None, "{line}");
        }
    }
    #[test]
    fn guest_size_maps_logical_to_physical() {
        // Monitor scale 2: one guest pixel per host physical pixel.
        assert_eq!(guest_size((793, 959), 2.0), (1586, 1918));
        assert_eq!(guest_size((827, 1000), 2.0), (1654, 2000));
        // Fractional scale rounds, a zero-size window never does.
        assert_eq!(guest_size((100, 100), 1.5), (150, 150));
        assert_eq!(guest_size((1, 1), 0.4), (1, 1));
        assert_eq!(guest_size((0, 0), 2.0), (1, 1));
    }

    #[test]
    fn mode_comes_from_the_focused_monitor() {
        let monitors = r#"[{"id":0,"width":2560,"height":1440,"refreshRate":59.95,"scale":1.0,
            "focused":false},{"id":1,"width":3200,"height":2000,"refreshRate":120.0,"scale":2,
            "focused":true}]"#;
        assert_eq!(parse_mode(monitors), Some((3200, 2000, 120, 200)));
        // No monitor focused: the first one.
        let one = r#"[{"width":1920,"height":1080,"refreshRate":60.0,"scale":1.5}]"#;
        assert_eq!(parse_mode(one), Some((1920, 1080, 60, 150)));
        assert_eq!(parse_mode("[]"), None);
        assert_eq!(parse_mode("garbage"), None);
    }

    #[test]
    fn geometry_is_monitor_relative_and_physical() {
        let clients = r#"[{"address":"0xabc","at":[2000,100],"size":[400,300],"monitor":1},
            {"address":"0xdef","at":[0,0],"size":[1,1],"monitor":0}]"#;
        let monitors = r#"[{"id":0,"x":0,"y":0,"scale":1.0},{"id":1,"x":1920,"y":0,"scale":1.5}]"#;
        assert_eq!(
            parse_geom(clients, monitors, "abc"),
            Some(Geom {
                origin: (120, 150),
                size: (600, 450),
                scale: 1.5
            })
        );
        assert_eq!(parse_geom(clients, monitors, "nope"), None);
        assert_eq!(parse_geom("garbage", monitors, "abc"), None);
    }
}
