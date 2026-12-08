from datetime import datetime
import json
import os
import sys
import threading
from organizador.balancer import ProportionalPlan
from organizador.config import BACKUP_SLOTS, CHECKPOINT_FILENAME

_checkpoint_lock = threading.Lock()


def get_checkpoint_storage_dirs() -> list[str]:
    dirs: list[str] = []
    if getattr(sys, "frozen", False):
        dirs.append(os.path.dirname(os.path.abspath(sys.executable)))
    else:
        dirs.append(os.getcwd())

    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        dirs.append(os.path.join(local_app, "OrganizaBackupsCache"))

    temp_dir = os.environ.get("TEMP")
    if temp_dir:
        dirs.append(temp_dir)
    return dirs


def _normalize_slots_map(slot_paths: dict[str, str]) -> dict[str, str]:
    return {
        slot: os.path.normcase(os.path.abspath(slot_paths[slot]))
        for slot in BACKUP_SLOTS
        if slot_paths.get(slot, "").strip()
    }


def find_existing_checkpoint_path() -> str | None:
    for folder in get_checkpoint_storage_dirs():
        candidate = os.path.join(folder, CHECKPOINT_FILENAME)
        if os.path.isfile(candidate):
            return candidate
    return None


def _select_writable_checkpoint_path() -> str:
    existing = find_existing_checkpoint_path()
    if existing:
        return existing
    for folder in get_checkpoint_storage_dirs():
        try:
            os.makedirs(folder, exist_ok=True)
            probe = os.path.join(folder, ".chk_probe.json.tmp")
            with open(probe, "w", encoding="utf-8") as handle:
                handle.write("ok")
            os.unlink(probe)
            return os.path.join(folder, CHECKPOINT_FILENAME)
        except OSError:
            continue
    return CHECKPOINT_FILENAME


def _write_json_atomic(target_path: str, payload: dict) -> None:
    temp_path = f"{target_path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp_path, target_path)


def save_active_checkpoint(
    slot_paths: dict[str, str],
    prop_plan: ProportionalPlan,
    completed_items: list[str] | None = None,
) -> str | None:
    with _checkpoint_lock:
        try:
            path = _select_writable_checkpoint_path()
            payload = {
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "normalized_slots": _normalize_slots_map(slot_paths),
                "machine_to_slot": {
                    str(k): v for k, v in prop_plan.machine_to_slot.items()
                },
                "slot_ranges": dict(prop_plan.slot_ranges),
                "slot_target_bytes": dict(prop_plan.slot_target_bytes),
                "slot_assigned_bytes": dict(prop_plan.slot_assigned_bytes),
                "completed_items": list(completed_items or []),
            }
            _write_json_atomic(path, payload)
            return path
        except OSError:
            return None


def record_checkpoint_item_done(item_key: str) -> None:
    with _checkpoint_lock:
        path = find_existing_checkpoint_path()
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            completed = list(payload.get("completed_items", []))
            if item_key not in completed:
                completed.append(item_key)
            payload["completed_items"] = completed
            payload["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _write_json_atomic(path, payload)
        except (OSError, ValueError, TypeError):
            return


def load_matching_checkpoint(slot_paths: dict[str, str]) -> ProportionalPlan | None:
    with _checkpoint_lock:
        path = find_existing_checkpoint_path()
        if not path:
            return None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            return None

        saved_slots = payload.get("normalized_slots")
        if not isinstance(saved_slots, dict):
            return None
        current_slots = _normalize_slots_map(slot_paths)
        if saved_slots != current_slots:
            return None

        raw_m2s = payload.get("machine_to_slot", {})
        raw_ranges = payload.get("slot_ranges", {})
        raw_targets = payload.get("slot_target_bytes", {})
        raw_assigned = payload.get("slot_assigned_bytes", {})

        try:
            plan = ProportionalPlan(
                machine_to_slot={int(k): str(v) for k, v in raw_m2s.items()},
                slot_ranges={str(k): str(v) for k, v in raw_ranges.items()},
                slot_target_bytes={str(k): int(v) for k, v in raw_targets.items()},
                slot_assigned_bytes={str(k): int(v) for k, v in raw_assigned.items()},
            )
            if not plan.slot_ranges:
                return None
            return plan
        except (ValueError, TypeError):
            return None


def clear_active_checkpoint() -> None:
    with _checkpoint_lock:
        for folder in get_checkpoint_storage_dirs():
            candidate = os.path.join(folder, CHECKPOINT_FILENAME)
            if os.path.isfile(candidate):
                try:
                    os.unlink(candidate)
                except OSError:
                    pass
