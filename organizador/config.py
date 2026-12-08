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
    "Backup 01": "Faixa proporcional 1/5 (crescente)",
    "Backup 02": "Faixa proporcional 2/5 (crescente)",
    "Backup 03": "Faixa proporcional 3/5 (crescente)",
    "Backup 04": "Faixa proporcional 4/5 (crescente)",
    "Backup 05": "Faixa final (até 1000) + Não numerados",
}

MIN_MACHINE_NUMBER = 1
MAX_MACHINE_NUMBER = 1000

FALLBACK_SLOT = "Backup 05"

STAGING_DIR_NAME = ".organiza_staging_temp"
CHECKPOINT_FILENAME = "plano_execucao_ativo.json"
NATIVE_FAULT_LOG = "organiza_backups_crash_nativo.log"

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
    CHECKPOINT_FILENAME,
    NATIVE_FAULT_LOG,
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


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "Calculando..."
    if seconds < 1.0:
        return "< 1s"
    total_sec = int(round(seconds))
    hours, rem = divmod(total_sec, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}h {minutes:02d}m {secs:02d}s"
    if minutes > 0:
        return f"{minutes:02d}m {secs:02d}s"
    return f"{secs}s"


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
    if lowered.endswith(".part_orgtmp") or lowered.startswith(".organiza_speedtest_"):
        return True
    if lowered.startswith("relatorio_organizacao_") and lowered.endswith(".txt"):
        return True
    if lowered in ("organiza_backups_erro.log", NATIVE_FAULT_LOG, CHECKPOINT_FILENAME):
        return True
    if lowered.endswith(".json.tmp"):
        return True
    normalized_full = os.path.normcase(os.path.abspath(full_path))
    if normalized_full == get_runtime_executable_path():
        return True
    return False
