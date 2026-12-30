"""Read-only maintenance review and disposable save recovery rehearsals."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

from .controller import ControllerProfileStore
from .database import LibraryDatabase
from .paths import AppPaths
from .state_browser import state_metadata
from .systems import SYSTEM_BY_ID, SYSTEMS


def measure(axes: list[list[float]]) -> list[int]:
    """Peak resting offsets in percent, keeping unipolar triggers separate."""
    if not axes or not axes[0] or any(len(row) != len(axes[0]) for row in axes):
        raise ValueError("Keep the same controller connected throughout calibration.")
    return [round(100 * max(abs(v) for v in axis)) for axis in zip(*axes, strict=True)]


def suggest(peaks: list[int]) -> int:
    # Trigger axes can rest at either end of their range.
    return max(10, min(65, max((v for v in peaks if v < 60), default=0) + 5))


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def rehearse(
    paths: AppPaths, database: LibraryDatabase, target_version: str = "", *, copy: bool = False
) -> list[str]:
    with closing(database.connect()) as conn:
        rows = list(conn.execute("SELECT id,system_id,sha256 FROM games"))
        games = {str(id_): str(system) for id_, system, _ in rows}
        index = {(str(system), str(sha)[:24]): str(id_) for id_, system, sha in rows}
        locations = list(conn.execute("SELECT path FROM roms"))
    messages = [f"Missing path · {row[0]}" for row in locations if not Path(row[0]).is_file()]
    for folder in [paths.saves, paths.states, paths.cores, paths.backups]:
        if folder.is_symlink() or folder.is_junction():
            raise ValueError("Linked save and core folders are not supported.")
    cores = {
        p.name: digest(p) for p in paths.cores.glob("*.dll") if p.is_file() and not p.is_symlink()
    }
    for expected_system in SYSTEMS:
        if expected_system.core_filename not in cores:
            messages.append(
                f"{expected_system.short_name} · Missing {expected_system.core_filename}"
            )
    if not cores:
        messages.append("No core DLLs found. Verify the packaged core set.")
    receipt: dict[str, dict[str, str]] = {}
    target = None
    if copy:
        target = Path(tempfile.mkdtemp(prefix="before-upgrade-", dir=paths.backups))
    for root in [paths.saves, paths.states]:
        for p in root.rglob("*"):
            if p.is_symlink() or p.is_junction() or not p.is_file():
                continue
            rel = p.relative_to(paths.userdata)
            key = rel.as_posix()
            identity = index.get((p.parent.parent.name, p.parent.name), p.stem)
            info = {"game": identity, "system": games.get(identity, "unknown")}
            system = SYSTEM_BY_ID.get(info["system"])
            if system:
                info.update(
                    core_file=system.core_filename,
                    expected_version=system.core_version,
                    core_digest=cores.get(system.core_filename, "missing"),
                )
            if p.suffix == ".state":
                try:
                    meta = state_metadata(p)
                    info.update({k: str(v) for k, v in meta.items()})
                    identity = info["game_id"]
                    messages.append(f"{key} · {info['core']} {info['core_version']}")
                    if system and system.core_version != info["core_version"]:
                        messages.append(f"Installed core differs · {key}")
                    if target_version and target_version != info["core_version"]:
                        messages.append(
                            f"Version mismatch · {key} · do not load with {target_version}"
                        )
                except (OSError, ValueError):
                    messages.append(f"Unreadable state · {key}")
            if identity not in games:
                messages.append(f"Check game assignment · {key}")
            if target:
                dest = target / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                info["sha256"] = digest(p)
                shutil.copyfile(p, dest)
                with tempfile.TemporaryDirectory() as scratch:
                    trial = Path(scratch) / "restored"
                    shutil.copyfile(dest, trial)
                    if digest(trial) != info["sha256"] or digest(p) != info["sha256"]:
                        raise ValueError(f"Save changed during rehearsal: {key}")
            receipt[key] = info
    if target:
        (target / "receipt.json").write_text(
            json.dumps({"cores": cores, "files": receipt}, indent=2), encoding="utf-8"
        )
        messages.append(f"Verified {len(receipt)} disposable file restores. Backup · {target}")
    return [f"{len(cores)} core files · {len(receipt)} save and state files", *messages]


def profiles_for(store: ControllerProfileStore, system: str) -> dict[str, dict[str, Any]]:
    profiles = store.export_profiles()
    per_system = ControllerProfileStore.load(store.path.with_name("controller-systems.json"))
    prefix = system + ":"
    for key, entry in per_system.profiles.items():
        if key.startswith(prefix) and isinstance(entry.get("current"), dict):
            profiles[key[len(prefix) :]] = entry["current"]
    return profiles


def save_calibration(store: ControllerProfileStore, guid: str, system: str, threshold: int) -> None:
    if system not in SYSTEM_BY_ID or not guid or not 10 <= threshold <= 95:
        raise ValueError("Choose a controller and valid axis threshold.")
    target = ControllerProfileStore.load(store.path.with_name("controller-systems.json"))
    bindings = store.bindings_for(guid)
    for b in bindings.values():
        if b.get("kind") == "axis":
            b["threshold"] = threshold
    key = system + ":" + guid
    target.profiles[key] = {
        "current": {"bindings": bindings},
        "previous": target.profiles.get(key, {}).get("current"),
    }
    target.save()


def undo_calibration(store: ControllerProfileStore, guid: str, system: str) -> None:
    target = ControllerProfileStore.load(store.path.with_name("controller-systems.json"))
    key = system + ":" + guid
    if key not in target.profiles or "previous" not in target.profiles[key]:
        raise ValueError("No previous system profile.")
    previous = target.profiles.pop(key)["previous"]
    if previous:
        target.profiles[key] = {"current": previous}
    target.save()
