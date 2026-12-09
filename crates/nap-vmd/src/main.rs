mod apps;
mod bg;
mod conn;
mod ctl;
mod cursor;
mod heap;
mod hypr;
mod input;
mod keymap;
mod link;
mod qmp;
mod session;
mod share;
mod sleep;
mod theme;
mod wayland;

fn main() {
    if let Err(e) = wayland::run(conn::agent_addr()) {
        eprintln!("nap-vmd: {e}");
        std::process::exit(1);
    }
}
