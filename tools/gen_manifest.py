#!/usr/bin/env python3
"""Print the MANIFEST: the files install.sh copies into the bundle.

Run `python3 -I tools/gen_manifest.py > MANIFEST` after adding or removing a
file; tests/test_install_sh.py fails while MANIFEST is out of date.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TREES = ("src/nap_vm", "data", "guest", "crates")
FILES = (
    "libexec/nap-vm",
    "Cargo.toml",
    "Cargo.lock",
    "uninstall.sh",
    "LICENSE",
    "NOTICE.md",
    "upstream/PROVENANCE.toml",
)
SKIP_PARTS = {"__pycache__", "target", ".pytest_cache", ".ruff_cache"}


def manifest(root: Path = ROOT) -> list[str]:
    out = set(FILES)
    for tree in TREES:
        for path in (root / tree).rglob("*"):
            rel = path.relative_to(root)
            if path.is_file() and not SKIP_PARTS & set(rel.parts) and path.suffix != ".pyc":
                out.add(rel.as_posix())
    return sorted(out)


if __name__ == "__main__":
    print("# Files install.sh copies to PREFIX/share/nap-vm/bundle (tools/gen_manifest.py).")
    print("\n".join(manifest()))
