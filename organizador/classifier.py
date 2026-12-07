import os
import re
from organizador.config import (
    COMPOUND_EXTENSIONS,
    FALLBACK_SLOT,
    MAX_MACHINE_NUMBER,
    MIN_MACHINE_NUMBER,
)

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


def is_in_numbered_range(machine_number: int | None) -> bool:
    if machine_number is None:
        return False
    return MIN_MACHINE_NUMBER <= machine_number <= MAX_MACHINE_NUMBER


def classify_fallback_only(entry_name: str, is_dir: bool) -> tuple[str, int | None]:
    machine_number = extract_machine_number(entry_name, is_dir)
    return FALLBACK_SLOT, machine_number
