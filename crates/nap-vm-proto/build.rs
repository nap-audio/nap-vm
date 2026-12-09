//! Exposes `NAP_VM_BUILD_ID`: the git hash of the tree this build comes from (`-dirty` when it
//! has uncommitted changes), so a stale agent with the same `PROTO_VERSION` shows up.
use std::process::Command;

fn git(args: &[&str]) -> Option<String> {
    let out = Command::new("git").args(args).output().ok()?;
    out.status
        .success()
        .then(|| String::from_utf8_lossy(&out.stdout).trim().to_string())
}

fn main() {
    let dirty =
        git(&["status", "--porcelain", "--untracked-files=no"]).is_some_and(|s| !s.is_empty());
    let id = git(&["rev-parse", "--short=12", "HEAD"]).map_or("unknown".into(), |h| {
        if dirty { format!("{h}-dirty") } else { h }
    });
    println!("cargo:rustc-env=NAP_VM_BUILD_ID={id}");
    // A commit moves HEAD's ref; an edit does not touch .git, so `-dirty` can lag until a rebuild.
    println!("cargo:rerun-if-changed=../../.git/HEAD");
    println!("cargo:rerun-if-changed=../../.git/refs/heads");
    println!("cargo:rerun-if-changed=src");
}
