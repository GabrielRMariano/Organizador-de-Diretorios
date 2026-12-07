import os
import sys

APP_TITLE = "Organizador de Backups"

BACKUP_SLOTS = (
    "Backup 01",
    "Backup 02",
    "Backup 03",
    "Backup 04",
    "Backup 05",
)

SLOT_DESCRIPTIONS = {
    "Backup 01": "Máquinas 1 a 250",
    "Backup 02": "Máquinas 251 a 500",
    "Backup 03": "Máquinas 501 a 750",
    "Backup 04": "Máquinas 751 a 1000",
    "Backup 05": "Não numerados / Outros",
}

BACKUP_RANGES = (
    ("Backup 01", 1, 250),
    ("Backup 02", 251, 500),
    ("Backup 03", 501, 750),
    ("Backup 04", 751, 1000),
)

FALLBACK_SLOT = "Backup 05"

STAGING_DIR_NAME = ".organiza_staging_temp"

IGNORED_SYSTEM_NAMES = {
    "$recycle.bin",
    "$winreagent",
    "system volume information",
    "recovery",
    "config.msi",
    "msdownld.tmp",
    "perflogs",
    "boot",
    "efi",
    "pagefile.sys",
    "hiberfil.sys",
    "swapfile.sys",
    "dumpstack.log",
    "dumpstack.log.tmp",
    "autorun.inf",
    "desktop.ini",
    "thumbs.db",
    "indexervolumeguid",
    STAGING_DIR_NAME,
}

COMPOUND_EXTENSIONS = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tar.zst",
)


def format_bytes(num_bytes: int) -> str:
    sign = "-" if num_bytes < 0 else ""
    value = float(abs(num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{sign}{int(value)} {unit}"
            return f"{sign}{value:.2f} {unit}"
        value /= 1024.0
    return f"{sign}{value:.2f} TB"


def get_runtime_executable_path() -> str:
    if getattr(sys, "frozen", False):
        return os.path.normcase(os.path.abspath(sys.executable))
    return os.path.normcase(os.path.abspath(sys.argv[0]))


def is_ignored_entry(name: str, full_path: str) -> bool:
    lowered = name.strip().lower()
    if not lowered:
        return True
    if lowered in IGNORED_SYSTEM_NAMES:
        return True
    if lowered.startswith("$") or lowered.startswith("found."):
        return True
    if lowered.endswith(".part_orgtmp"):
        return True
    if lowered.startswith("relatorio_organizacao_") and lowered.endswith(".txt"):
        return True
    if lowered == "organiza_backups_erro.log":
        return True
    normalized_full = os.path.normcase(os.path.abspath(full_path))
    if normalized_full == get_runtime_executable_path():
        return True
    return False
