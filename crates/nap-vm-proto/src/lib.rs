//! Wire protocol and shared-memory header shared by nap-vmd and nap-vm-agent.
pub mod auth;
pub mod frame;
pub mod msg;
pub mod shm;

pub use frame::{read_msg, read_msg_max, write_msg};
pub use msg::*;

/// Protocol version carried in `HostMsg::Hello`. Bump on any wire or shm layout change; the
/// golden-bytes test in `msg.rs` fails until it is.
pub const PROTO_VERSION: u32 = 12;
/// Git hash of the tree this binary was built from (`Welcome.build`).
pub const BUILD_ID: &str = env!("NAP_VM_BUILD_ID");
/// Largest pre-authentication message (`Hello`, `Challenge`, `Auth`): neither side allocates more
/// for a peer it has not authenticated.
pub const MAX_HELLO_LEN: u32 = 4096;
/// Clipboard mime for files: guest paths (`N:\a\b.txt`), one per line.
pub const MIME_PATHS: &str = "application/x-nap-vm-paths";
/// Byte offset of the buffer heap in the shared-memory file (page 0 is the header).
pub const HEAP_OFFSET: u64 = 4096;
/// Size of the shared-memory file / IVSHMEM BAR (512 MiB).
pub const SHM_SIZE: u64 = 512 << 20;
