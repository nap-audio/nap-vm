# SPDX-License-Identifier: MIT
"""Ownership-safe writes: nap-vm never replaces or removes what it did not write."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from nap_vm import fx, owned


def test_create_update_unchanged_remove(tmp_path: Path) -> None:
    f = tmp_path / "a" / "x.desktop"
    assert owned.write_text(f, "one") == owned.CREATED
    assert owned.write_text(f, "one") == owned.UNCHANGED
    assert owned.write_text(f, "two") == owned.UPDATED and f.read_text() == "two"
    assert owned.remove(f) == owned.REMOVED and not f.exists()
    assert str(f) not in owned.load()


def test_a_foreign_file_is_never_replaced_or_removed(tmp_path: Path) -> None:
    f = tmp_path / "x.desktop"
    f.write_text("the user's own")
    assert owned.write_text(f, "ours") == owned.SKIP_FOREIGN
    assert owned.remove(f) == owned.SKIP_FOREIGN
    assert f.read_text() == "the user's own"


def test_an_edited_file_is_kept(tmp_path: Path) -> None:
    f = tmp_path / "x.desktop"
    owned.write_text(f, "generated")
    f.write_text("generated\nComment=hand edit\n")
    assert owned.write_text(f, "regenerated") == owned.SKIP_EDITED
    assert owned.remove(f) == owned.SKIP_EDITED
    assert "hand edit" in f.read_text()


def test_symlinks_we_did_not_make_are_left_alone(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("precious")
    link = tmp_path / "x.desktop"
    link.symlink_to(target)
    assert owned.write_text(link, "ours") == owned.SKIP_SYMLINK
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nothing")
    assert owned.write_text(dangling, "ours") == owned.SKIP_SYMLINK
    assert not (tmp_path / "nothing").exists() and target.read_text() == "precious"


def test_our_symlink_is_updated_and_removed(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    link = tmp_path / "plugins" / "id"
    assert owned.symlink(link, a) == owned.CREATED
    assert owned.symlink(link, a) == owned.UNCHANGED
    assert owned.symlink(link, b) == owned.UPDATED and os.readlink(link) == str(b)
    assert owned.remove(link) == owned.REMOVED and not link.is_symlink()
    assert b.is_dir()  # the target survives


def test_trees_are_only_adopted_when_we_made_them(tmp_path: Path) -> None:
    mine = tmp_path / "nap-vm-src"
    assert owned.own_tree(mine) == owned.CREATED
    (mine / "f").write_text("x")
    assert owned.remove(mine) == owned.REMOVED and not mine.exists()
    theirs = tmp_path / "existing"
    theirs.mkdir()
    assert owned.own_tree(theirs) == owned.SKIP_FOREIGN
    assert owned.remove(theirs) == owned.SKIP_FOREIGN and theirs.is_dir()


def test_relative_paths_are_refused() -> None:
    with pytest.raises(ValueError):
        owned.write_text(Path("relative.txt"), "x")


def test_dry_run_changes_nothing_but_reports_conflicts(tmp_path: Path, capsys, monkeypatch) -> None:
    foreign = tmp_path / "foreign"
    foreign.write_text("theirs")
    monkeypatch.setattr(fx, "DRY_RUN", True)
    assert owned.write_text(tmp_path / "new", "x") == owned.CREATED
    assert owned.write_text(foreign, "x") == owned.SKIP_FOREIGN
    out = capsys.readouterr().out
    assert "would write" in out and "not created by nap-vm" in out
    assert not (tmp_path / "new").exists() and not owned.manifest_path().exists()


def test_empty_namespaced_parents_are_pruned_shared_ones_kept(tmp_path: Path) -> None:
    f = tmp_path / "shared" / "nap-vm-thing" / "file"
    owned.write_text(f, "x")
    owned.remove(f)
    assert not (tmp_path / "shared" / "nap-vm-thing").exists()
    assert (tmp_path / "shared").is_dir()


def test_corrupt_manifest_stops_instead_of_guessing(tmp_path: Path) -> None:
    owned.manifest_path().parent.mkdir(parents=True, exist_ok=True)
    owned.manifest_path().write_text("{not json")
    with pytest.raises(RuntimeError, match="unreadable"):
        owned.write_text(tmp_path / "x", "y")
