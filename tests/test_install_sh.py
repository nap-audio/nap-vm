# SPDX-License-Identifier: MIT
"""install.sh / uninstall.sh: ownership-safe, idempotent, clean-PATH, exec'ing wrapper."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CLEAN_PATH = "/usr/bin:/bin"


def sh(
    script: str, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(ROOT / script), *args], capture_output=True, text=True, env=env, timeout=120
    )


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    return {"HOME": str(home), "PATH": CLEAN_PATH, "TMPDIR": str(tmp_path)}


def tree(root: Path) -> dict[str, bytes | str]:
    out: dict[str, bytes | str] = {}
    for p in sorted(root.rglob("*")):
        out[str(p.relative_to(root))] = (
            "-> link" if p.is_symlink() else (p.read_bytes() if p.is_file() else "dir")
        )
    return out


def test_manifest_is_up_to_date() -> None:
    sys.path.insert(0, str(ROOT / "tools"))
    from gen_manifest import manifest

    listed = [
        ln for ln in (ROOT / "MANIFEST").read_text().splitlines() if ln and not ln.startswith("#")
    ]
    assert listed == manifest(), "run: python3 -I tools/gen_manifest.py > MANIFEST"


def test_install_on_a_clean_path_then_the_command_runs(env: dict[str, str]) -> None:
    home = Path(env["HOME"])
    done = sh("install.sh", env=env)
    assert done.returncode == 0, done.stderr
    cmd = home / ".local" / "bin" / "nap-vm"
    assert f"is not on your PATH; run nap-vm as '{cmd}'" in done.stdout
    out = subprocess.run([str(cmd), "--version"], capture_output=True, text=True, env=env)
    assert out.returncode == 0 and out.stdout.strip() == "nap-vm 0.1.0"
    again = sh("install.sh", env=env)
    assert again.returncode == 0 and "nothing changed" in again.stdout


def test_dry_run_writes_nothing(env: dict[str, str]) -> None:
    home = Path(env["HOME"])
    done = sh("install.sh", "--dry-run", env=env)
    assert done.returncode == 0 and "would create" in done.stdout
    assert tree(home) == {}


def test_a_foreign_file_stops_the_install_before_any_change(env: dict[str, str]) -> None:
    home = Path(env["HOME"])
    cmd = home / ".local" / "bin" / "nap-vm"
    cmd.parent.mkdir(parents=True)
    cmd.write_text("my own script")
    before = tree(home)
    for args in ((), ("--dry-run",)):
        done = sh("install.sh", *args, env=env)
        assert done.returncode == 1 and f"conflict: {cmd} exists" in done.stdout
        assert tree(home) == before
    cmd.unlink()
    cmd.symlink_to(home / "elsewhere")
    done = sh("install.sh", env=env)
    assert done.returncode == 1 and "is a symlink nap-vm did not create" in done.stdout


@pytest.mark.parametrize("prefix", ["", "relative/dir", "/"])
def test_bad_prefixes_are_refused(env: dict[str, str], prefix: str) -> None:
    done = sh("install.sh", "--prefix", prefix, env=env)
    assert done.returncode == 1 and "prefix" in done.stderr
    assert tree(Path(env["HOME"])) == {}


def test_a_prefix_with_spaces_and_quotes_works(env: dict[str, str], tmp_path: Path) -> None:
    prefix = tmp_path / "my apps' dir"
    done = sh("install.sh", "--prefix", str(prefix), env=env)
    assert done.returncode == 0, done.stderr
    out = subprocess.run(
        [str(prefix / "bin" / "nap-vm"), "--version"], capture_output=True, text=True, env=env
    )
    assert out.stdout.strip() == "nap-vm 0.1.0", out.stderr
    gone = sh("uninstall.sh", env=env)
    assert gone.returncode == 0 and not (prefix / "bin" / "nap-vm").exists()


def test_uninstall_removes_only_unchanged_files_it_wrote(env: dict[str, str]) -> None:
    home = Path(env["HOME"])
    sh("install.sh", env=env)
    bundle = home / ".local" / "share" / "nap-vm" / "bundle"
    edited = bundle / "data" / "config.example"
    edited.write_text("edited by hand")
    neighbour = home / ".local" / "bin" / "other-tool"
    neighbour.write_text("not ours")
    assert sh("uninstall.sh", "--prefix", "/elsewhere", env=env).returncode == 1  # wrong prefix
    assert sh("uninstall.sh", "--prefix", "", env=env).returncode == 1
    dry = sh("uninstall.sh", "--dry-run", env=env)
    assert dry.returncode == 0 and (home / ".local" / "bin" / "nap-vm").exists()
    done = sh("uninstall.sh", env=env)
    assert done.returncode == 0, done.stderr
    assert f"left {edited}: changed since install.sh wrote it" in done.stdout
    assert not (home / ".local" / "bin" / "nap-vm").exists() and neighbour.exists()
    assert edited.read_text() == "edited by hand"
    assert set(tree(home)) <= {".local", ".local/bin", ".local/bin/other-tool", ".local/share",
                               ".local/share/nap-vm", ".local/share/nap-vm/bundle",
                               ".local/share/nap-vm/bundle/data", ".local/share/nap-vm/bundle/data/config.example",
                               ".local/state"}  # fmt: skip


def test_uninstall_refuses_while_the_integration_is_installed(env: dict[str, str]) -> None:
    home = Path(env["HOME"])
    sh("install.sh", env=env)
    owned = home / ".local" / "state" / "nap-vm" / "owned.json"
    owned.write_text("{}")
    done = sh("uninstall.sh", env=env)
    assert done.returncode == 1 and "nap-vm uninstall" in done.stderr
    assert (home / ".local" / "bin" / "nap-vm").exists()
    assert sh("uninstall.sh", "--command-only", env=env).returncode == 0


def test_uninstall_without_an_install_is_a_no_op(env: dict[str, str]) -> None:
    done = sh("uninstall.sh", env=env)
    assert done.returncode == 0 and "Nothing to do" in done.stdout


def test_the_wrapper_execs_python_in_place(env: dict[str, str], tmp_path: Path) -> None:
    """The command replaces itself with Python (same PID): signals and exit codes pass through."""
    sh("install.sh", env=env)
    fake = tmp_path / "fakepy"
    fake.mkdir()
    (fake / "python3").write_text('#!/bin/sh\necho "pid=$$ args=$*"\nexit 7\n')
    (fake / "python3").chmod(0o755)
    cmd = Path(env["HOME"]) / ".local" / "bin" / "nap-vm"
    proc = subprocess.Popen([str(cmd), "a b", "c"], stdout=subprocess.PIPE, text=True,
                            env={**env, "PATH": f"{fake}:{CLEAN_PATH}"})  # fmt: skip
    out, _ = proc.communicate(timeout=30)
    assert proc.returncode == 7
    assert out.startswith(f"pid={proc.pid} args=-I -B ") and out.rstrip().endswith(
        "libexec/nap-vm a b c"
    )


def test_old_python_is_reported_before_anything_happens(
    env: dict[str, str], tmp_path: Path
) -> None:
    fake = tmp_path / "oldpy"
    fake.mkdir()
    (fake / "python3").write_text('#!/bin/sh\ncase "$*" in *exit*) exit 1;; *) echo 3.9;; esac\n')
    (fake / "python3").chmod(0o755)
    done = sh("install.sh", env={**env, "PATH": f"{fake}:{CLEAN_PATH}"})
    assert done.returncode == 1 and "needs 3.11 or newer" in done.stderr
    assert tree(Path(env["HOME"])) == {}


def test_scripts_pass_shellcheck() -> None:
    import shutil

    tool = shutil.which("shellcheck") or os.path.join(os.path.dirname(sys.executable), "shellcheck")
    if not os.path.exists(tool):
        pytest.skip("shellcheck not installed")
    scripts = ["install.sh", "uninstall.sh", "tests/smoke-quickstart.sh", "tests/containers.sh",
               "tests/ci-deps.sh", "tools/release.sh"]  # fmt: skip
    done = subprocess.run(
        [tool, "-s", "sh", "-S", "style", *scripts], cwd=ROOT, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout
