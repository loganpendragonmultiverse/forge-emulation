from pathlib import Path

import pytest

from forge_emulation.controller import ControllerProfileStore
from forge_emulation.database import LibraryDatabase
from forge_emulation.maintenance import (
    measure,
    profiles_for,
    rehearse,
    save_calibration,
    suggest,
    undo_calibration,
)
from forge_emulation.paths import app_paths
from forge_emulation.relink import undo_relink


def test_system_profile_revert(tmp_path: Path) -> None:
    assert measure([[0.02, -1.0], [-0.14, -1.0]]) == [14, 100]
    assert suggest([14, 100]) == 19
    with pytest.raises(ValueError):
        measure([[0.0], [0.1, 0.2]])
    store = ControllerProfileStore.load(tmp_path / "profiles.json")
    store.set_binding("pad", "Gamepad", "left", {"kind": "axis", "index": 0, "direction": -1})
    save_calibration(store, "pad", "nes", 19)
    original = profiles_for(store, "nes")
    assert original["pad"]["bindings"]["left"]["threshold"] == 19
    assert "threshold" not in profiles_for(store, "snes")["pad"]["bindings"]["left"]
    save_calibration(store, "pad", "nes", 55)
    undo_calibration(store, "pad", "nes")
    assert profiles_for(store, "nes") == original
    with pytest.raises(ValueError):
        undo_calibration(store, "pad", "nes")
    with pytest.raises(ValueError):
        save_calibration(store, "pad", "nes", 0)


def test_rehearsal_copies_only(tmp_path: Path) -> None:
    paths = app_paths(tmp_path)
    db = LibraryDatabase(paths.database)
    ram = paths.saves / "unknown.srm"
    ram.write_bytes(b"local-test")
    (paths.states / "suspend.state").write_bytes(b"invalid")
    report = rehearse(paths, db, copy=True)
    assert any("Unreadable state" in row for row in report)
    assert any("Check game assignment" in row for row in report)
    assert next(paths.backups.glob("*/saves/unknown.srm")).read_bytes() == ram.read_bytes()
    assert next(paths.backups.glob("*/receipt.json")).is_file()
    with pytest.raises(ValueError):
        undo_relink(db)


def test_relink_can_only_be_undone_while_unchanged(rom_directory: Path, tmp_path: Path) -> None:
    import shutil

    from forge_emulation.relink import apply_relink, preview_relink
    from forge_emulation.scanner import scan_paths

    database = LibraryDatabase(tmp_path / "repair.sqlite3")
    games, _ = scan_paths([rom_directory])
    database.import_candidates(games)
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    source = games[0].source_path
    new = replacement / source.name
    shutil.copyfile(source, new)
    count = apply_relink(database, preview_relink(database, replacement))
    assert count > 0
    assert undo_relink(database) == count
    with database.connect() as conn:
        assert not conn.execute("SELECT 1 FROM roms WHERE path=?", (str(new),)).fetchone()
    assert new.read_bytes() == source.read_bytes()
    apply_relink(database, preview_relink(database, replacement))
    with database.connect() as conn:
        conn.execute("UPDATE roms SET available=0 WHERE path=?", (str(new),))
    with pytest.raises(ValueError, match="changed"):
        undo_relink(database)


def test_review_known_core_and_mismatch(tmp_path: Path, rom_directory: Path) -> None:
    import json
    import struct

    from forge_emulation.scanner import scan_paths
    from forge_emulation.systems import SYSTEM_BY_ID

    paths = app_paths(tmp_path)
    db = LibraryDatabase(paths.database)
    candidates, _ = scan_paths([rom_directory])
    db.import_candidates(candidates)
    game = db.list_games(system_id="nes")[0]
    paths.cores.mkdir(exist_ok=True)
    system = SYSTEM_BY_ID["nes"]
    (paths.cores / system.core_filename).write_bytes(b"synthetic metadata test only")
    folder = paths.states / "nes" / game.sha256[:24]
    folder.mkdir(parents=True)
    header = json.dumps(
        {
            "game_id": game.id,
            "core": system.core_name,
            "core_version": "old",
            "created_at": "synthetic",
        }
    ).encode()
    (folder / "slot-1.state").write_bytes(
        b"FORGESTATE1\n" + struct.pack("<I", len(header)) + header + b"sample"
    )
    rows = rehearse(paths, db, "new", copy=True)
    assert any("Installed core differs" in row for row in rows)
    assert any("Version mismatch" in row for row in rows)
    assert not any("Check game assignment" in row for row in rows)
    receipt = json.loads(next(paths.backups.glob("*/receipt.json")).read_text())
    assert (
        next(iter(receipt["files"].values()))["core_digest"]
        == receipt["cores"][system.core_filename]
    )


def test_reversal_preserves_preexisting_paths(tmp_path: Path, rom_directory: Path) -> None:
    from forge_emulation.relink import apply_relink, preview_relink
    from forge_emulation.scanner import scan_paths

    database = LibraryDatabase(tmp_path / "existing.sqlite3")
    database.import_candidates(scan_paths([rom_directory])[0])
    with database.connect() as conn:
        conn.execute("UPDATE roms SET last_seen='before'")
    total = apply_relink(database, preview_relink(database, rom_directory))
    assert undo_relink(database) == total
    with database.connect() as conn:
        assert (
            conn.execute("SELECT count(*) FROM roms WHERE last_seen='before'").fetchone()[0]
            == total
        )
    with pytest.raises(ValueError):
        undo_relink(database)


def test_profile_first_snapshot_reverts_to_default(tmp_path: Path) -> None:
    store = ControllerProfileStore.load(tmp_path / "profiles.json")
    save_calibration(store, "first", "snes", 40)
    undo_calibration(store, "first", "snes")
    assert "first" not in profiles_for(store, "snes")


def test_controller_threshold_respects_idle_zone() -> None:
    from forge_emulation.controller import binding_pressed

    class Stick:
        def get_numaxes(self):
            return 1

        def get_axis(self, index):
            return 0.28

    binding = {"kind": "axis", "index": 0, "direction": 1, "threshold": 25}
    assert binding_pressed(Stick(), binding)
    assert not binding_pressed(Stick(), {**binding, "threshold": 30})


def test_incomplete_relink_rejected(tmp_path: Path) -> None:
    from forge_emulation.relink import preview_relink

    with pytest.raises(ValueError):
        preview_relink(LibraryDatabase(tmp_path / "missing.sqlite3"), tmp_path / "absent")


def test_recovery_detects_changes_and_linked_roots(tmp_path: Path, monkeypatch) -> None:
    import shutil

    paths = app_paths(tmp_path)
    db = LibraryDatabase(paths.database)
    ram = paths.saves / "synthetic.srm"
    ram.write_bytes(b"original")
    original = shutil.copyfile

    def changing(src, dest):
        original(src, dest)
        Path(dest).write_bytes(b"corrupt")

    with monkeypatch.context() as local:
        local.setattr(shutil, "copyfile", changing)
        with pytest.raises(ValueError, match="Save changed"):
            rehearse(paths, db, copy=True)
    assert ram.read_bytes() == b"original"
    with monkeypatch.context() as local:
        local.setattr(Path, "is_junction", lambda p: p == paths.saves)
        with pytest.raises(ValueError, match="Linked"):
            rehearse(paths, db, copy=True)


def test_state_export_rejects_midway_changes_and_oversize(tmp_path: Path, monkeypatch) -> None:
    from forge_emulation.media_manager import export_media

    source = tmp_path / "slot.state"
    source.write_bytes(b"original")
    output = tmp_path / "packet.state"
    read = Path.read_bytes
    reads = 0

    def changed(p: Path) -> bytes:
        nonlocal reads
        if p == source:
            reads += 1
            if reads == 2:
                return b"changed"
        return read(p)

    with monkeypatch.context() as local:
        local.setattr(Path, "read_bytes", changed)
        with pytest.raises(ValueError, match="changed"):
            export_media(source, tmp_path, output)
    assert not output.exists()
    with source.open("wb") as stream:
        stream.truncate(66 * 1024 * 1024)
    with pytest.raises(ValueError, match="size limit"):
        export_media(source, tmp_path, output)


def test_state_and_thumbnail_move_reports_rollback_failure(tmp_path: Path, monkeypatch) -> None:
    import shutil

    from forge_emulation.media_manager import checked_media, recoverable_remove

    paths = app_paths(tmp_path)
    state = paths.states / "slot.state"
    state.write_bytes(b"save")
    state.with_suffix(".png").write_bytes(b"thumbnail")
    move = shutil.move
    first = True

    def fail_after_first(src, dst):
        nonlocal first
        if not first:
            raise OSError("synthetic move interruption")
        first = False
        return move(src, dst)

    monkeypatch.setattr(shutil, "move", fail_after_first)
    with pytest.raises(OSError, match="recover remaining files"):
        recoverable_remove(paths, state, paths.states, checked_media(state, paths.states))
    assert next(paths.backups.rglob("slot.state")).read_bytes() == b"save"
