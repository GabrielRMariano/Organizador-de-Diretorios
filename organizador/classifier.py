import os
import re
from organizador.config import BACKUP_RANGES, COMPOUND_EXTENSIONS, FALLBACK_SLOT

MACHINE_NUMBER_PATTERN = re.compile(
    r"^(?:backup[\s\-_:]*)?(\d+)(?=$|[\s\-_().])",
    re.IGNORECASE,
)


def strip_file_extension(filename: str) -> str:
    lowered = filename.lower()
    for ext in COMPOUND_EXTENSIONS:
        if lowered.endswith(ext) and len(filename) > len(ext):
            return filename[: -len(ext)]
    stem, _ = os.path.splitext(filename)
    return stem if stem else filename


def extract_machine_number(entry_name: str, is_dir: bool) -> int | None:
    candidate = entry_name.strip() if is_dir else strip_file_extension(entry_name.strip())
    match = MACHINE_NUMBER_PATTERN.match(candidate)
    if not match:
        return None
    return int(match.group(1))


def classify_entry(entry_name: str, is_dir: bool) -> tuple[str, int | None]:
    machine_number = extract_machine_number(entry_name, is_dir)
    if machine_number is None:
        return FALLBACK_SLOT, None
    for slot_name, start, end in BACKUP_RANGES:
        if start <= machine_number <= end:
            return slot_name, machine_number
    return FALLBACK_SLOT, machine_number
