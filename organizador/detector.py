import ctypes
from ctypes import wintypes
import os
import re
import winreg
from organizador.config import BACKUP_SLOTS

SLOT_LABEL_PATTERN = re.compile(
    r"^(?:backup|bkp)[\s\-_]*0?([1-5])$",
    re.IGNORECASE,
)


def match_backup_slot(text: str) -> str | None:
    if not text:
        return None
    match = SLOT_LABEL_PATTERN.match(text.strip())
    if not match:
        return None
    index = int(match.group(1))
    return f"Backup 0{index}"


def get_volume_label(drive_root: str) -> str:
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetVolumeInformationW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        kernel32.GetVolumeInformationW.restype = wintypes.BOOL
        volume_name_buffer = ctypes.create_unicode_buffer(261)
        fs_name_buffer = ctypes.create_unicode_buffer(261)
        serial_number = wintypes.DWORD(0)
        max_component_len = wintypes.DWORD(0)
        file_system_flags = wintypes.DWORD(0)
        success = bool(
            kernel32.GetVolumeInformationW(
                drive_root,
                volume_name_buffer,
                len(volume_name_buffer),
                ctypes.byref(serial_number),
                ctypes.byref(max_component_len),
                ctypes.byref(file_system_flags),
                fs_name_buffer,
                len(fs_name_buffer),
            )
        )
        if success:
            return volume_name_buffer.value.strip()
    except Exception:
        return ""
    return ""


def list_mounted_drives() -> list[tuple[str, str]]:
    drives: list[tuple[str, str]] = []
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetLogicalDrives.argtypes = []
        kernel32.GetLogicalDrives.restype = wintypes.DWORD
        bitmask = int(kernel32.GetLogicalDrives())
    except Exception:
        return drives
    for letter_offset in range(26):
        if bitmask & (1 << letter_offset):
            drive_letter = chr(ord("A") + letter_offset)
            if drive_letter in ("A", "B"):
                continue
            drive_root = f"{drive_letter}:\\"
            try:
                if os.path.isdir(drive_root):
                    label = get_volume_label(drive_root)
                    drives.append((drive_root, label))
            except OSError:
                continue
    return drives


def detect_from_local_shares() -> dict[str, str]:
    found: dict[str, str] = {}
    registry_path = r"SYSTEM\CurrentControlSet\Services\LanmanServer\Shares"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, registry_path) as key:
            index = 0
            while True:
                try:
                    share_name, share_values, _ = winreg.EnumValue(key, index)
                except OSError:
                    break
                index += 1
                slot = match_backup_slot(share_name)
                if not slot or slot in found:
                    continue
                if isinstance(share_values, list):
                    for entry in share_values:
                        if isinstance(entry, str) and entry.lower().startswith("path="):
                            candidate_path = entry.split("=", 1)[1].strip()
                            try:
                                if candidate_path and os.path.isdir(candidate_path):
                                    found[slot] = os.path.abspath(candidate_path)
                            except OSError:
                                pass
                            break
    except OSError:
        return found
    return found


def detect_from_volume_labels(drives: list[tuple[str, str]]) -> dict[str, str]:
    found: dict[str, str] = {}
    for drive_root, label in drives:
        slot = match_backup_slot(label)
        if slot and slot not in found:
            found[slot] = drive_root
    return found


def detect_from_drive_subfolders(drives: list[tuple[str, str]]) -> dict[str, str]:
    found: dict[str, str] = {}
    for drive_root, _ in drives:
        try:
            for entry in os.scandir(drive_root):
                if not entry.is_dir(follow_symlinks=False):
                    continue
                slot = match_backup_slot(entry.name)
                if slot and slot not in found:
                    found[slot] = os.path.abspath(entry.path)
        except OSError:
            continue
    return found


def detect_backup_disks() -> dict[str, str]:
    result = {slot: "" for slot in BACKUP_SLOTS}
    drives = list_mounted_drives()
    sources = (
        detect_from_local_shares(),
        detect_from_volume_labels(drives),
        detect_from_drive_subfolders(drives),
    )
    used_paths: set[str] = set()
    for source_map in sources:
        for slot in BACKUP_SLOTS:
            if result[slot]:
                continue
            candidate = source_map.get(slot, "")
            if not candidate:
                continue
            normalized = os.path.normcase(os.path.abspath(candidate))
            if normalized not in used_paths:
                result[slot] = os.path.abspath(candidate)
                used_paths.add(normalized)
    return result
