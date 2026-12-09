//! App discovery is the host CLI's job: `nap-vm apps refresh` (which syncs the menu too). The
//! guest reports Start Menu changes; runs go one at a time, and the requests arriving during one
//! collapse into a single re-run.
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::mpsc::{self, Sender};
use std::time::{Duration, Instant};

/// A link up refreshes when the last refresh is older than this.
const MAX_AGE: Duration = Duration::from_secs(24 * 3600);
/// A `keep_awake` app's process is looked for this often.
const AWAKE_POLL: Duration = Duration::from_secs(30);

pub struct Refresher(Sender<()>);

impl Refresher {
    pub fn start(mut run: impl FnMut() + Send + 'static) -> Self {
        let (tx, rx) = mpsc::channel::<()>();
        std::thread::spawn(move || {
            while rx.recv().is_ok() {
                // This run covers every request so far.
                while rx.try_recv().is_ok() {}
                run();
            }
        });
        Self(tx)
    }

    pub fn request(&self) {
        self.0.send(()).ok();
    }

    /// Requests a run when the last one is a day old, or there never was one.
    pub fn request_if_stale(&self) {
        let age = discovered_dir()
            .and_then(|d| d.metadata().ok()?.modified().ok())
            .and_then(|t| t.elapsed().ok());
        if age.is_none_or(|a| a > MAX_AGE) {
            self.request();
        }
    }
}

fn data_dir() -> Option<PathBuf> {
    let base = match std::env::var_os("XDG_DATA_HOME") {
        Some(d) => PathBuf::from(d),
        None => PathBuf::from(std::env::var_os("HOME")?).join(".local/share"),
    };
    Some(base.join("nap-vm"))
}

/// `persist_discovered` stamps this tree's mtime after every real scan.
fn discovered_dir() -> Option<PathBuf> {
    Some(data_dir()?.join("discovered"))
}

/// The resource keys of an app's profile (`nap-vm apps set`).
#[derive(Debug, Default, PartialEq)]
pub struct Profile {
    /// Guest RAM while one of its windows is open; 0 = the base.
    pub ram_gb: u32,
    /// No idle pause while its process runs.
    pub keep_awake: bool,
    /// Process name of its executable (`Get-Process -Name`), "" for a packaged app.
    pub process: String,
}
impl Profile {
    /// The slug's `app.toml`: the user override (`apps/`) wins over `discovered/`. Read on
    /// demand (the set of open apps changed, a run), so edits apply without a daemon restart.
    pub fn load(slug: &str) -> Self {
        let Some(data) = data_dir().filter(|_| valid_slug(slug)) else {
            return Self::default();
        };
        ["apps", "discovered"]
            .iter()
            .find_map(|d| std::fs::read_to_string(data.join(d).join(slug).join("app.toml")).ok())
            .map_or_else(Self::default, |t| Self::parse(&t))
    }

    /// Top-level `key = value` lines only (tables like `[rdp]` end them).
    fn parse(text: &str) -> Self {
        let mut p = Self::default();
        for (key, value) in text
            .lines()
            .take_while(|l| !l.trim_start().starts_with('['))
            .filter_map(|l| l.split_once('='))
        {
            let value = value.trim();
            match key.trim() {
                "ram_gb" => p.ram_gb = value.parse().unwrap_or(0),
                "keep_awake" => p.keep_awake = value == "true",
                "executable" => {
                    let exe = serde_json::from_str::<String>(value).unwrap_or_default();
                    let base = exe.rsplit(['\\', '/']).next().unwrap_or("");
                    let cut = base.len().saturating_sub(4);
                    let exe_ext = base
                        .get(cut..)
                        .is_some_and(|e| e.eq_ignore_ascii_case(".exe"));
                    p.process = if exe_ext { &base[..cut] } else { base }.to_string();
                }
                _ => {}
            }
        }
        p
    }
}

/// Balloon target in bytes: the largest `ram_gb` of the open apps, at least `base_gb`.
pub fn ram_target(base_gb: u32, open: impl IntoIterator<Item = u32>) -> u64 {
    u64::from(open.into_iter().fold(base_gb, u32::max)) << 30
}

/// Base guest RAM from `NAP_VM_RAM_GB` (the `[vm] ram_gb` drop-in), default 8.
pub fn base_ram_gb() -> u32 {
    std::env::var("NAP_VM_RAM_GB")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(8)
}

/// Every `keep_awake` profile with a process name: (slug, process), user overrides first.
pub fn keep_awake_profiles() -> Vec<(String, String)> {
    let Some(data) = data_dir() else {
        return Vec::new();
    };
    let mut slugs: Vec<String> = ["apps", "discovered"]
        .iter()
        .filter_map(|d| std::fs::read_dir(data.join(d)).ok())
        .flatten()
        .filter_map(|e| e.ok()?.file_name().into_string().ok())
        .collect();
    slugs.sort();
    slugs.dedup();
    slugs
        .into_iter()
        .filter_map(|slug| {
            let p = Profile::load(&slug);
            (p.keep_awake && !p.process.is_empty()).then_some((slug, p.process))
        })
        .collect()
}

/// Running `keep_awake` apps as (slug, process): while one of them runs in the guest the VM is
/// not idle-paused, windows or not, and its `ram_gb` counts. The guest is asked (`Get-Process`,
/// via `Exec`) for every `keep_awake` profile every [`AWAKE_POLL`], which also finds apps started
/// before the daemon or from the guest's own Start menu.
#[derive(Default)]
pub struct Awake {
    running: Vec<(String, String)>,
    asked: Vec<(String, String)>,
    polled: Option<Instant>,
}

impl Awake {
    pub fn add(&mut self, slug: &str, process: &str, now: Instant) {
        if !process.is_empty() && !self.running.iter().any(|(s, _)| s == slug) {
            self.running.push((slug.to_string(), process.to_string()));
        }
        // The launch keeps the VM busy meanwhile; the first look waits for the process.
        self.polled = Some(now);
    }

    /// Blocks the idle pause.
    pub fn active(&self) -> bool {
        !self.running.is_empty()
    }

    pub fn slugs(&self) -> impl Iterator<Item = &str> {
        self.running.iter().map(|(s, _)| s.as_str())
    }

    /// Link down or up: forget, and look again right away.
    pub fn clear(&mut self) {
        self.running.clear();
        self.polled = None;
    }

    /// The poll script for `profiles` (from [`keep_awake_profiles`], only called when due), or
    /// None. The script's own PowerShell does not count.
    pub fn poll(
        &mut self,
        now: Instant,
        profiles: impl FnOnce() -> Vec<(String, String)>,
    ) -> Option<String> {
        if self.polled.is_some_and(|t| now - t < AWAKE_POLL) {
            return None;
        }
        self.polled = Some(now);
        self.asked = profiles();
        for r in &self.running {
            if !self.asked.contains(r) {
                self.asked.push(r.clone());
            }
        }
        if self.asked.is_empty() {
            return None;
        }
        let names: Vec<String> = self
            .asked
            .iter()
            .map(|(_, n)| format!("'{}'", n.replace('\'', "''")))
            .collect();
        Some(format!(
            "Get-Process -Name {} -ErrorAction SilentlyContinue | Where-Object Id -ne $PID | \
             ForEach-Object ProcessName",
            names.join(",")
        ))
    }

    /// The poll's answer: asked apps it lists run, the others are gone. A failed script changes
    /// nothing.
    pub fn result(&mut self, rc: i32, stdout: &str) {
        if rc != 0 {
            return;
        }
        let runs = |n: &str| stdout.lines().any(|l| l.trim().eq_ignore_ascii_case(n));
        let asked = std::mem::take(&mut self.asked);
        self.running.retain(|r| !asked.contains(r) || runs(&r.1));
        for r in asked {
            if runs(&r.1) && !self.running.contains(&r) {
                self.running.push(r);
            }
        }
    }
}

/// Discovered apps by lowercased executable path and AUMID, re-read whenever a refresh has
/// stamped the discovered tree.
#[derive(Default)]
pub struct Slugs {
    stamp: Option<std::time::SystemTime>,
    by_key: HashMap<String, String>,
}

impl Slugs {
    /// The app id of a window of process `exe` (packaged as `aumid`); `class` is the last resort.
    pub fn app_id(&mut self, exe: &str, aumid: Option<&str>, class: &str) -> String {
        if let Some(dir) = discovered_dir() {
            let stamp = dir.metadata().and_then(|m| m.modified()).ok();
            if stamp != self.stamp {
                self.stamp = stamp;
                self.by_key = load(&dir);
            }
        }
        format!("nap-vm.{}", resolve(&self.by_key, exe, aumid, class))
    }
}

/// `<slug>/app.toml` files: key (`executable`, `launch_uri`) lowercased -> slug.
fn load(dir: &Path) -> HashMap<String, String> {
    let mut slugs: Vec<_> = std::fs::read_dir(dir)
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|e| Some((e.file_name().into_string().ok()?, e.path().join("app.toml"))))
        .collect();
    // The first slug of a shared executable wins, deterministically.
    slugs.sort();
    let mut map = HashMap::new();
    for (slug, toml) in slugs {
        let Ok(text) = std::fs::read_to_string(toml) else {
            continue;
        };
        for (key, value) in text.lines().filter_map(|l| l.split_once('=')) {
            if matches!(key.trim(), "executable" | "launch_uri")
                // A TOML basic string decodes like a JSON one.
                && let Ok(v) = serde_json::from_str::<String>(value.trim())
                && !v.is_empty()
            {
                map.entry(v.to_lowercase()).or_insert_with(|| slug.clone());
            }
        }
    }
    map
}

fn resolve(
    by_key: &HashMap<String, String>,
    exe: &str,
    aumid: Option<&str>,
    class: &str,
) -> String {
    let known = |k: &str| by_key.get(&k.to_lowercase()).cloned();
    if let Some(s) = aumid.and_then(known).or_else(|| known(exe)) {
        return s;
    }
    let base = exe.rsplit(['\\', '/']).next().unwrap_or("").to_lowercase();
    let base = base.strip_suffix(".exe").unwrap_or(&base);
    let slug = slugify(base);
    if slug.is_empty() {
        slugify(class)
    } else {
        slug
    }
}

/// Lowercase alphanumeric runs joined by `-`, like the CLI's app slugs.
fn slugify(s: &str) -> String {
    s.to_lowercase()
        .split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|p| !p.is_empty())
        .collect::<Vec<_>>()
        .join("-")
}

/// Slugs are `[a-z0-9-]+` (see [`slugify`]); anything else would leave the apps directory.
fn valid_slug(s: &str) -> bool {
    !s.is_empty()
        && s.bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

/// `nap-vm apps refresh` runs at most this long; a hung one must not block later refreshes.
const REFRESH_LIMIT: Duration = Duration::from_secs(120);

/// Runs `nap-vm apps refresh`: `~/.local/bin/nap-vm` (the user manager's PATH may lack it),
/// else `$PATH`.
pub fn refresh() {
    let bin = std::env::var_os("HOME")
        .map(|h| PathBuf::from(h).join(".local/bin/nap-vm"))
        .filter(|p| p.exists())
        .unwrap_or_else(|| "nap-vm".into());
    let mut child = match Command::new(bin).args(["apps", "refresh"]).spawn() {
        Ok(c) => c,
        Err(e) => return eprintln!("nap-vmd: cannot run `nap-vm apps refresh`: {e}"),
    };
    let end = Instant::now() + REFRESH_LIMIT;
    loop {
        match child.try_wait() {
            Ok(Some(s)) if s.success() => return,
            Ok(Some(s)) => return eprintln!("nap-vmd: `nap-vm apps refresh` failed: {s}"),
            Ok(None) if Instant::now() < end => std::thread::sleep(Duration::from_millis(200)),
            Ok(None) => {
                child.kill().ok();
                child.wait().ok();
                return eprintln!("nap-vmd: `nap-vm apps refresh` timed out, killed");
            }
            Err(e) => return eprintln!("nap-vmd: `nap-vm apps refresh`: {e}"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn slug_resolution() {
        let dir = std::env::temp_dir().join(format!("nap-vmd-slugs-{}", std::process::id()));
        for (slug, body) in [
            (
                "microsoft-edge",
                r#"executable = "C:\\Program Files\\Edge\\msedge.exe""#,
            ),
            (
                "calculator",
                "executable = \"c:\\\\x\\\\calc.exe\"\nlaunch_uri = \"Pkg_1!App\"",
            ),
        ] {
            std::fs::create_dir_all(dir.join(slug)).unwrap();
            std::fs::write(dir.join(slug).join("app.toml"), body).unwrap();
        }
        let m = load(&dir);
        std::fs::remove_dir_all(&dir).ok();
        let r = |exe, aumid, class| resolve(&m, exe, aumid, class);
        assert_eq!(
            r(
                r"c:\program files\edge\msedge.exe",
                None,
                "Chrome_WidgetWin_1"
            ),
            "microsoft-edge"
        );
        assert_eq!(
            r(r"C:\PROGRAM FILES\EDGE\MSEDGE.EXE", None, "x"),
            "microsoft-edge"
        );
        assert_eq!(
            r(r"c:\windows\host.exe", Some("pkg_1!app"), "x"),
            "calculator"
        );
        assert_eq!(
            r(r"c:\dl\Npp.8.6_Installer.EXE", None, "TWizardForm"),
            "npp-8-6-installer"
        );
        assert_eq!(r("", None, "Chrome_WidgetWin_1"), "chrome-widgetwin-1");
    }

    #[test]
    fn only_plain_slugs_are_paths() {
        assert!(valid_slug("microsoft-edge-2"));
        for bad in ["", "../x", "a/b", "A", "a b", ".."] {
            assert!(!valid_slug(bad), "{bad:?}");
        }
    }

    #[test]
    fn profile_keys_and_ram_target() {
        let p = Profile::parse(
            "name = \"notator\"\nexecutable = \"C:\\\\Program Files\\\\ExampleVendor\\\\Notator5.EXE\"\n\
             ram_gb = 16\nkeep_awake = true\n[rdp]\nram_gb = 99\n",
        );
        assert_eq!(
            p,
            Profile {
                ram_gb: 16,
                keep_awake: true,
                process: "Notator5".into(),
            }
        );
        assert_eq!(Profile::parse("ram_gb = \"x\"\n"), Profile::default());
        assert_eq!(ram_target(8, []), 8 << 30);
        assert_eq!(ram_target(8, [0, 16, 4]), 16 << 30);
        assert_eq!(ram_target(8, [4]), 8 << 30);
    }

    #[test]
    fn keep_awake_blocks_the_idle_pause_until_its_process_is_gone() {
        const S: Duration = Duration::from_secs(1);
        let t = Instant::now();
        let none = Vec::new;
        let mut idle = crate::qmp::Idle::new(30 * S);
        let mut a = Awake::default();
        a.add("notator", "Notator5", t);
        a.add("notator", "Notator5", t); // one entry per app
        assert!(a.poll(t + 29 * S, none).is_none());
        let script = a.poll(t + 30 * S, none).unwrap();
        assert!(
            script.starts_with("Get-Process -Name 'Notator5' "),
            "{script}"
        );
        assert!(script.contains("Id -ne $PID"));
        assert!(a.poll(t + 31 * S, none).is_none());
        // No windows: only keep_awake keeps the VM up.
        assert!(!idle.tick(t, a.active()));
        assert!(!idle.tick(t + 100 * S, a.active()));
        a.result(1, ""); // a failed poll proves nothing
        a.result(0, "Notator5\r\n");
        assert!(!idle.tick(t + 200 * S, a.active()));
        assert!(a.poll(t + 60 * S, none).is_some());
        a.result(0, "");
        assert!(!a.active() && a.poll(t + 999 * S, none).is_none());
        assert!(!idle.tick(t + 300 * S, a.active()));
        assert!(idle.tick(t + 330 * S, a.active()));
    }

    #[test]
    fn poll_finds_running_keep_awake_apps_and_their_ram_counts() {
        let t = Instant::now();
        let profiles = || {
            vec![
                (
                    "audiogridderserver".to_string(),
                    "AudioGridderServer".to_string(),
                ),
                ("notator".to_string(), "Notator5".to_string()),
            ]
        };
        let mut a = Awake::default();
        let script = a.poll(t, profiles).unwrap();
        assert!(
            script.contains("'AudioGridderServer','Notator5'"),
            "{script}"
        );
        a.result(0, "audiogridderserver\r\n");
        assert_eq!(a.slugs().collect::<Vec<_>>(), ["audiogridderserver"]);
        assert!(a.active());
        let ram = |s: &str| if s == "audiogridderserver" { 16 } else { 0 };
        assert_eq!(ram_target(8, a.slugs().map(ram)), 16 << 30);
        a.poll(t + AWAKE_POLL, profiles).unwrap();
        a.result(0, "");
        assert!(!a.active());
        assert_eq!(ram_target(8, a.slugs().map(ram)), 8 << 30);
    }

    #[test]
    fn requests_during_a_run_collapse_into_one_more() {
        let (ran_tx, ran) = mpsc::channel();
        let (go, go_rx) = mpsc::channel::<()>();
        let r = Refresher::start(move || {
            ran_tx.send(()).unwrap();
            go_rx.recv().unwrap();
        });
        r.request();
        ran.recv().unwrap();
        for _ in 0..5 {
            r.request();
        }
        go.send(()).unwrap();
        ran.recv().unwrap();
        go.send(()).unwrap();
        assert!(ran.recv_timeout(Duration::from_millis(200)).is_err());
    }
}
