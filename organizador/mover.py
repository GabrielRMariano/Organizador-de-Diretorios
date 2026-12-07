from dataclasses import dataclass, field
import hashlib
import os
import shutil
import stat
import threading
import uuid
from typing import Callable
from organizador.classifier import classify_entry
from organizador.config import (
    BACKUP_SLOTS,
    STAGING_DIR_NAME,
    format_bytes,
    is_ignored_entry,
)

COPY_BUFFER_SIZE = 4 * 1024 * 1024
MAX_SAFETY_RESERVE_BYTES = 512 * 1024 * 1024
MIN_SAFETY_RESERVE_BYTES = 16 * 1024 * 1024
MTIME_TOLERANCE_SECONDS = 0.01

DiskUsageProvider = Callable[[str], tuple[int, int, int]]


@dataclass
class MoveTask:
    name: str
    is_dir: bool
    machine_number: int | None
    source_slot: str
    target_slot: str
    source_path: str
    target_path: str
    will_merge: bool
    total_source_bytes: int = 0
    net_target_bytes: int = 0
    peak_target_bytes: int = 0
    from_staging: bool = False


@dataclass
class DiskSpaceForecast:
    slot: str
    path: str
    total_bytes: int
    free_bytes_now: int
    safety_reserve_bytes: int
    outgoing_bytes: int = 0
    incoming_net_bytes: int = 0

    @property
    def projected_free_bytes(self) -> int:
        return self.free_bytes_now + self.outgoing_bytes - self.incoming_net_bytes

    @property
    def used_percent_now(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        used = max(0, self.total_bytes - self.free_bytes_now)
        return (used / self.total_bytes) * 100.0

    @property
    def has_final_deficit(self) -> bool:
        return self.projected_free_bytes < self.safety_reserve_bytes


@dataclass
class ScanSummary:
    tasks: list[MoveTask] = field(default_factory=list)
    already_organized_count: int = 0
    disk_forecasts: dict[str, DiskSpaceForecast] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


@dataclass
class TaskExecutionResult:
    task: MoveTask
    action_taken: str
    moved_files: int = 0
    overwritten_newer_files: int = 0
    kept_newer_dest_files: int = 0
    skipped_full_disk: bool = False
    status_note: str = ""
    errors: list[str] = field(default_factory=list)


@dataclass
class ExecutionSummary:
    results: list[TaskExecutionResult] = field(default_factory=list)
    cancelled: bool = False
    staging_maneuvers: int = 0

    @property
    def total_succeeded(self) -> int:
        return sum(
            1
            for r in self.results
            if not r.errors and not r.skipped_full_disk
        )

    @property
    def total_skipped_full_disk(self) -> int:
        return sum(1 for r in self.results if r.skipped_full_disk)

    @property
    def total_with_errors(self) -> int:
        return sum(1 for r in self.results if r.errors)

    @property
    def total_moved_files(self) -> int:
        return sum(r.moved_files for r in self.results)

    @property
    def total_overwritten_files(self) -> int:
        return sum(r.overwritten_newer_files for r in self.results)

    @property
    def total_kept_dest_files(self) -> int:
        return sum(r.kept_newer_dest_files for r in self.results)


class OperationCancelledError(Exception):
    pass


class DiskFullTransferError(IOError):
    pass


def to_long_path(path: str) -> str:
    abs_path = os.path.abspath(path)
    if abs_path.startswith("\\\\?\\"):
        return abs_path
    if abs_path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_path[2:]
    return "\\\\?\\" + abs_path


def from_long_path(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def is_reparse_point(long_path: str) -> bool:
    try:
        if os.path.islink(long_path):
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(long_path):
            return True
    except OSError:
        return False
    return False


def clear_readonly(long_path: str) -> None:
    try:
        current_mode = os.stat(long_path).st_mode
        os.chmod(long_path, current_mode | stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def remove_file_safely(long_path: str) -> None:
    clear_readonly(long_path)
    os.unlink(long_path)


def same_filesystem(
    long_path_a: str,
    long_path_b: str,
    usage_provider: DiskUsageProvider | None = None,
) -> bool:
    if usage_provider is not None:
        return os.path.normcase(from_long_path(long_path_a)) == os.path.normcase(
            from_long_path(long_path_b)
        )
    try:
        dev_a = os.stat(long_path_a).st_dev
        dev_b = os.stat(long_path_b).st_dev
        return dev_a != 0 and dev_a == dev_b
    except OSError:
        return False


def get_disk_safety_reserve(total_bytes: int) -> int:
    if total_bytes <= 0:
        return MIN_SAFETY_RESERVE_BYTES
    one_percent = int(total_bytes * 0.01)
    return min(MAX_SAFETY_RESERVE_BYTES, max(MIN_SAFETY_RESERVE_BYTES, one_percent))


def query_disk_usage(
    path: str,
    usage_provider: DiskUsageProvider | None = None,
) -> tuple[int, int, int]:
    clean_path = from_long_path(path)
    if usage_provider is not None:
        return usage_provider(clean_path)
    probe = clean_path
    while probe and not os.path.exists(to_long_path(probe)):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    usage = shutil.disk_usage(probe)
    return int(usage.total), int(usage.used), int(usage.free)


def ensure_sufficient_disk_space(
    lp_dst_dir: str,
    required_bytes: int,
    usage_provider: DiskUsageProvider | None = None,
) -> None:
    try:
        total_b, _, free_b = query_disk_usage(lp_dst_dir, usage_provider)
    except OSError:
        return
    reserve = get_disk_safety_reserve(total_b)
    if free_b < required_bytes + reserve:
        raise DiskFullTransferError(
            f"HD destino sem espaço seguro "
            f"(necessário: {format_bytes(required_bytes)} + reserva {format_bytes(reserve)}, "
            f"livre: {format_bytes(free_b)})"
        )


def should_source_replace_destination(
    src_stat: os.stat_result,
    dst_stat: os.stat_result,
) -> bool:
    if dst_stat.st_size == 0 and src_stat.st_size > 0:
        return True
    if src_stat.st_size == 0 and dst_stat.st_size > 0:
        return False
    if abs(src_stat.st_mtime - dst_stat.st_mtime) <= MTIME_TOLERANCE_SECONDS:
        return src_stat.st_size > dst_stat.st_size
    return src_stat.st_mtime > dst_stat.st_mtime + MTIME_TOLERANCE_SECONDS


def calculate_task_space_requirements(
    lp_src: str,
    lp_dst: str,
    is_dir: bool,
    cancel_event: threading.Event | None = None,
) -> tuple[int, int, int]:
    if not is_dir:
        try:
            src_stat = os.stat(lp_src)
        except OSError:
            return 0, 0, 0
        total_src = int(src_stat.st_size)
        if not os.path.exists(lp_dst) or os.path.isdir(lp_dst):
            return total_src, total_src, total_src
        try:
            dst_stat = os.stat(lp_dst)
        except OSError:
            return total_src, total_src, total_src
        if should_source_replace_destination(src_stat, dst_stat):
            net_add = max(0, total_src - int(dst_stat.st_size))
            return total_src, net_add, total_src
        return total_src, 0, 0

    total_src = 0
    net_target = 0
    max_overwrite_coexist = 0
    dst_exists_as_dir = os.path.isdir(lp_dst)

    for current_src_root, dir_names, file_names in os.walk(lp_src, topdown=True):
        if cancel_event and cancel_event.is_set():
            raise OperationCancelledError("Operação cancelada pelo usuário.")
        dir_names[:] = [
            d
            for d in dir_names
            if not is_reparse_point(os.path.join(current_src_root, d))
        ]
        rel_path = os.path.relpath(current_src_root, lp_src)
        current_dst_root = (
            lp_dst if rel_path == "." else os.path.join(lp_dst, rel_path)
        )

        for file_name in file_names:
            if cancel_event and cancel_event.is_set():
                raise OperationCancelledError("Operação cancelada pelo usuário.")
            lp_src_file = os.path.join(current_src_root, file_name)
            if is_reparse_point(lp_src_file):
                continue
            try:
                src_stat = os.stat(lp_src_file)
            except OSError:
                continue
            src_size = int(src_stat.st_size)
            total_src += src_size

            if not dst_exists_as_dir:
                net_target += src_size
                continue

            lp_dst_file = os.path.join(current_dst_root, file_name)
            if not os.path.exists(lp_dst_file) or os.path.isdir(lp_dst_file):
                net_target += src_size
                continue

            try:
                dst_stat = os.stat(lp_dst_file)
            except OSError:
                net_target += src_size
                continue

            if should_source_replace_destination(src_stat, dst_stat):
                dst_size = int(dst_stat.st_size)
                net_target += max(0, src_size - dst_size)
                coexist = min(src_size, dst_size)
                if coexist > max_overwrite_coexist:
                    max_overwrite_coexist = coexist

    peak_target = net_target + max_overwrite_coexist
    return total_src, net_target, peak_target


def compute_file_sha256(
    long_path: str,
    cancel_event: threading.Event | None = None,
) -> str:
    digest = hashlib.sha256()
    with open(long_path, "rb") as reader:
        while True:
            if cancel_event and cancel_event.is_set():
                raise OperationCancelledError("Operação cancelada pelo usuário.")
            chunk = reader.read(COPY_BUFFER_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def validate_slot_paths(slot_paths: dict[str, str]) -> list[str]:
    problems: list[str] = []
    seen_paths: dict[str, str] = {}
    for slot in BACKUP_SLOTS:
        raw_path = slot_paths.get(slot, "").strip()
        if not raw_path:
            problems.append(f"O caminho para {slot} não foi definido.")
            continue
        long_path = to_long_path(raw_path)
        if not os.path.isdir(long_path):
            problems.append(f"O caminho de {slot} não existe ou não está acessível: {raw_path}")
            continue
        normalized = os.path.normcase(os.path.abspath(raw_path))
        if normalized in seen_paths:
            other_slot = seen_paths[normalized]
            problems.append(f"{slot} e {other_slot} apontam para o mesmo local ({raw_path}).")
        else:
            seen_paths[normalized] = slot
    return problems


def scan_organization_plan(
    slot_paths: dict[str, str],
    progress_callback: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    usage_provider: DiskUsageProvider | None = None,
) -> ScanSummary:
    summary = ScanSummary()
    validation_errors = validate_slot_paths(slot_paths)
    if validation_errors:
        summary.errors.extend(validation_errors)
        return summary

    for slot in BACKUP_SLOTS:
        root_path = os.path.abspath(slot_paths[slot])
        try:
            total_b, _, free_b = query_disk_usage(root_path, usage_provider)
        except OSError:
            total_b, free_b = 0, 0
        summary.disk_forecasts[slot] = DiskSpaceForecast(
            slot=slot,
            path=root_path,
            total_bytes=total_b,
            free_bytes_now=free_b,
            safety_reserve_bytes=get_disk_safety_reserve(total_b),
        )

    slot_root_set = {
        os.path.normcase(os.path.abspath(slot_paths[slot]))
        for slot in BACKUP_SLOTS
    }
    planned_destinations: set[str] = set()

    for source_slot in BACKUP_SLOTS:
        if cancel_event and cancel_event.is_set():
            break

        source_root = os.path.abspath(slot_paths[source_slot])
        roots_to_scan = [(source_root, False)]
        staging_candidate = os.path.join(source_root, STAGING_DIR_NAME)
        if os.path.isdir(to_long_path(staging_candidate)):
            roots_to_scan.append((staging_candidate, True))

        for current_scan_root, is_staging_root in roots_to_scan:
            long_source_root = to_long_path(current_scan_root)
            try:
                entries = sorted(
                    list(os.scandir(long_source_root)),
                    key=lambda item: item.name.lower(),
                )
            except OSError as exc:
                summary.errors.append(
                    f"Erro ao ler {source_slot} ({current_scan_root}): {exc}"
                )
                continue

            for entry in entries:
                if cancel_event and cancel_event.is_set():
                    break
                normal_entry_path = os.path.join(current_scan_root, entry.name)
                normalized_entry = os.path.normcase(os.path.abspath(normal_entry_path))
                if normalized_entry in slot_root_set:
                    continue
                if is_ignored_entry(entry.name, normal_entry_path):
                    continue
                if is_reparse_point(entry.path):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError as exc:
                    summary.errors.append(f"Erro ao inspecionar {normal_entry_path}: {exc}")
                    continue

                target_slot, machine_number = classify_entry(entry.name, is_dir)
                if target_slot == source_slot and not is_staging_root:
                    summary.already_organized_count += 1
                    continue

                if progress_callback:
                    progress_callback(f"Analisando espaço: {entry.name} ({source_slot})")

                target_root = os.path.abspath(slot_paths[target_slot])
                target_path = os.path.join(target_root, entry.name)
                normalized_target = os.path.normcase(os.path.abspath(target_path))
                dest_exists = os.path.exists(to_long_path(target_path)) or (
                    normalized_target in planned_destinations
                )
                planned_destinations.add(normalized_target)

                try:
                    total_src_b, net_dst_b, peak_dst_b = calculate_task_space_requirements(
                        to_long_path(normal_entry_path),
                        to_long_path(target_path),
                        is_dir,
                        cancel_event,
                    )
                except OperationCancelledError:
                    return summary

                same_disk = same_filesystem(
                    to_long_path(current_scan_root),
                    to_long_path(target_root),
                    usage_provider,
                )
                if not same_disk:
                    summary.disk_forecasts[source_slot].outgoing_bytes += total_src_b
                    summary.disk_forecasts[target_slot].incoming_net_bytes += net_dst_b

                summary.tasks.append(
                    MoveTask(
                        name=entry.name,
                        is_dir=is_dir,
                        machine_number=machine_number,
                        source_slot=source_slot,
                        target_slot=target_slot,
                        source_path=normal_entry_path,
                        target_path=target_path,
                        will_merge=dest_exists,
                        total_source_bytes=total_src_b,
                        net_target_bytes=net_dst_b,
                        peak_target_bytes=peak_dst_b,
                        from_staging=is_staging_root,
                    )
                )

    return summary


def copy_file_verified(
    lp_src: str,
    lp_dst: str,
    cancel_event: threading.Event | None = None,
    usage_provider: DiskUsageProvider | None = None,
) -> None:
    dst_parent = os.path.dirname(lp_dst)
    os.makedirs(dst_parent, exist_ok=True)
    src_stat = os.stat(lp_src)
    ensure_sufficient_disk_space(dst_parent, src_stat.st_size, usage_provider)

    temp_name = f"{os.path.basename(lp_dst)}.{uuid.uuid4().hex[:8]}.part_orgtmp"
    lp_temp = os.path.join(dst_parent, temp_name)
    src_digest = hashlib.sha256()
    try:
        with open(lp_src, "rb") as reader, open(lp_temp, "wb") as writer:
            while True:
                if cancel_event and cancel_event.is_set():
                    raise OperationCancelledError("Operação cancelada pelo usuário.")
                chunk = reader.read(COPY_BUFFER_SIZE)
                if not chunk:
                    break
                src_digest.update(chunk)
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())

        shutil.copystat(lp_src, lp_temp)
        temp_size = os.stat(lp_temp).st_size
        if temp_size != src_stat.st_size:
            raise IOError(
                f"Tamanho divergente após cópia ({temp_size} != {src_stat.st_size})"
            )

        dst_hash = compute_file_sha256(lp_temp, cancel_event)
        if dst_hash != src_digest.hexdigest():
            raise IOError("Verificação de integridade SHA-256 falhou após a cópia.")

        if os.path.exists(lp_dst):
            clear_readonly(lp_dst)
        os.replace(lp_temp, lp_dst)
    except Exception:
        if os.path.exists(lp_temp):
            try:
                remove_file_safely(lp_temp)
            except OSError:
                pass
        raise


def move_or_merge_single_file(
    lp_src: str,
    lp_dst: str,
    result: TaskExecutionResult,
    cancel_event: threading.Event | None = None,
    usage_provider: DiskUsageProvider | None = None,
) -> None:
    if os.path.normcase(from_long_path(lp_src)) == os.path.normcase(from_long_path(lp_dst)):
        return

    dst_parent = os.path.dirname(lp_dst)
    os.makedirs(dst_parent, exist_ok=True)

    if os.path.exists(lp_dst):
        if os.path.isdir(lp_dst):
            stem, ext = os.path.splitext(lp_dst)
            lp_dst = f"{stem}_arquivo{ext}"
            if os.path.exists(lp_dst) and os.path.isdir(lp_dst):
                raise IsADirectoryError(
                    f"Conflito entre arquivo e pasta em {from_long_path(lp_dst)}"
                )

    if not os.path.exists(lp_dst):
        src_parent = os.path.dirname(lp_src)
        if same_filesystem(src_parent, dst_parent, usage_provider):
            try:
                os.replace(lp_src, lp_dst)
                result.moved_files += 1
                return
            except OSError:
                pass
        copy_file_verified(lp_src, lp_dst, cancel_event, usage_provider)
        remove_file_safely(lp_src)
        result.moved_files += 1
        return

    src_stat = os.stat(lp_src)
    dst_stat = os.stat(lp_dst)

    if should_source_replace_destination(src_stat, dst_stat):
        src_parent = os.path.dirname(lp_src)
        if same_filesystem(src_parent, dst_parent, usage_provider):
            try:
                clear_readonly(lp_dst)
                os.replace(lp_src, lp_dst)
                result.overwritten_newer_files += 1
                return
            except OSError:
                pass
        copy_file_verified(lp_src, lp_dst, cancel_event, usage_provider)
        remove_file_safely(lp_src)
        result.overwritten_newer_files += 1
    else:
        remove_file_safely(lp_src)
        result.kept_newer_dest_files += 1


def cleanup_empty_directories(lp_root_dir: str) -> None:
    for current_root, dir_names, _ in os.walk(lp_root_dir, topdown=False):
        for dir_name in dir_names:
            lp_subdir = os.path.join(current_root, dir_name)
            if is_reparse_point(lp_subdir):
                continue
            try:
                if not os.listdir(lp_subdir):
                    clear_readonly(lp_subdir)
                    os.rmdir(lp_subdir)
            except OSError:
                pass
    try:
        if (
            os.path.isdir(lp_root_dir)
            and not is_reparse_point(lp_root_dir)
            and not os.listdir(lp_root_dir)
        ):
            clear_readonly(lp_root_dir)
            os.rmdir(lp_root_dir)
    except OSError:
        pass


def move_or_merge_directory(
    lp_src_dir: str,
    lp_dst_dir: str,
    result: TaskExecutionResult,
    cancel_event: threading.Event | None,
    detail_callback: Callable[[str], None] | None,
    usage_provider: DiskUsageProvider | None = None,
) -> None:
    dst_exists = os.path.exists(lp_dst_dir)
    if dst_exists and not os.path.isdir(lp_dst_dir):
        raise NotADirectoryError(
            f"O destino já existe como arquivo: {from_long_path(lp_dst_dir)}"
        )

    dst_parent = os.path.dirname(lp_dst_dir)
    os.makedirs(dst_parent, exist_ok=True)

    if not dst_exists and same_filesystem(os.path.dirname(lp_src_dir), dst_parent, usage_provider):
        try:
            os.rename(lp_src_dir, lp_dst_dir)
            result.moved_files += 1
            return
        except OSError:
            pass

    os.makedirs(lp_dst_dir, exist_ok=True)

    for current_src_root, dir_names, file_names in os.walk(lp_src_dir, topdown=True):
        if cancel_event and cancel_event.is_set():
            return

        dir_names[:] = [
            d
            for d in dir_names
            if not is_reparse_point(os.path.join(current_src_root, d))
        ]

        rel_path = os.path.relpath(current_src_root, lp_src_dir)
        current_dst_root = (
            lp_dst_dir if rel_path == "." else os.path.join(lp_dst_dir, rel_path)
        )
        try:
            os.makedirs(current_dst_root, exist_ok=True)
        except OSError as exc:
            result.errors.append(
                f"Erro criando pasta {from_long_path(current_dst_root)}: {exc}"
            )
            dir_names[:] = []
            continue

        for file_name in file_names:
            if cancel_event and cancel_event.is_set():
                return
            lp_src_file = os.path.join(current_src_root, file_name)
            if is_reparse_point(lp_src_file):
                continue
            lp_dst_file = os.path.join(current_dst_root, file_name)
            if detail_callback:
                detail_callback(file_name)
            try:
                move_or_merge_single_file(
                    lp_src_file,
                    lp_dst_file,
                    result,
                    cancel_event,
                    usage_provider,
                )
            except OperationCancelledError:
                return
            except DiskFullTransferError as exc:
                result.errors.append(str(exc))
                return
            except Exception as exc:
                result.errors.append(
                    f"Falha em {from_long_path(lp_src_file)}: {exc}"
                )

    if not (cancel_event and cancel_event.is_set()):
        cleanup_empty_directories(lp_src_dir)


def infer_slot_paths_from_tasks(
    tasks: list[MoveTask],
    explicit_slot_paths: dict[str, str] | None,
) -> dict[str, str]:
    resolved: dict[str, str] = {}
    if explicit_slot_paths:
        for slot, raw in explicit_slot_paths.items():
            if raw:
                resolved[slot] = os.path.abspath(raw)
    for task in tasks:
        if task.target_slot not in resolved:
            resolved[task.target_slot] = os.path.dirname(os.path.abspath(task.target_path))
        if task.source_slot not in resolved and not task.from_staging:
            resolved[task.source_slot] = os.path.dirname(os.path.abspath(task.source_path))
    return resolved


def can_task_fit_on_destination(
    task: MoveTask,
    usage_provider: DiskUsageProvider | None = None,
) -> tuple[bool, int, int]:
    lp_src = to_long_path(task.source_path)
    lp_dst = to_long_path(task.target_path)
    src_parent = os.path.dirname(lp_src)
    dst_parent = os.path.dirname(lp_dst)

    if same_filesystem(src_parent, dst_parent, usage_provider) and not os.path.exists(lp_dst):
        return True, 0, 0

    total_src, net_dst, peak_dst = calculate_task_space_requirements(
        lp_src,
        lp_dst,
        task.is_dir,
    )
    task.total_source_bytes = total_src
    task.net_target_bytes = net_dst
    task.peak_target_bytes = peak_dst

    if same_filesystem(src_parent, dst_parent, usage_provider):
        coexist_only = max(0, peak_dst - net_dst)
        try:
            total_b, _, free_b = query_disk_usage(dst_parent, usage_provider)
        except OSError:
            return True, coexist_only, 0
        reserve = get_disk_safety_reserve(total_b)
        needed = coexist_only + reserve
        return free_b >= needed, needed, free_b

    try:
        total_b, _, free_b = query_disk_usage(dst_parent, usage_provider)
    except OSError:
        return True, peak_dst, 0

    reserve = get_disk_safety_reserve(total_b)
    needed = peak_dst + reserve
    return free_b >= needed, needed, free_b


def find_deadlock_staging_candidate(
    pending: list[MoveTask],
    slot_paths: dict[str, str],
    usage_provider: DiskUsageProvider | None = None,
) -> tuple[MoveTask, str, str] | None:
    slot_free: dict[str, int] = {}
    slot_reserve: dict[str, int] = {}
    for slot, path in slot_paths.items():
        try:
            tot_b, _, free_b = query_disk_usage(path, usage_provider)
        except OSError:
            continue
        slot_free[slot] = free_b
        slot_reserve[slot] = get_disk_safety_reserve(tot_b)

    incoming_by_slot: dict[str, list[MoveTask]] = {}
    for item in pending:
        incoming_by_slot.setdefault(item.target_slot, []).append(item)

    candidates = sorted(
        [t for t in pending if not t.from_staging and t.total_source_bytes > 0],
        key=lambda t: t.total_source_bytes,
        reverse=True,
    )

    for candidate in candidates:
        origin_slot = candidate.source_slot
        waiting_for_origin = incoming_by_slot.get(origin_slot, [])
        if not waiting_for_origin:
            continue

        origin_free_after = (
            slot_free.get(origin_slot, 0) + candidate.total_source_bytes
        )
        origin_reserve = slot_reserve.get(origin_slot, MIN_SAFETY_RESERVE_BYTES)
        unlocks_at_least_one = any(
            origin_free_after >= inc.peak_target_bytes + origin_reserve
            and inc.source_slot == candidate.target_slot
            for inc in waiting_for_origin
        )
        if not unlocks_at_least_one:
            unlocks_at_least_one = any(
                origin_free_after >= inc.peak_target_bytes + origin_reserve
                for inc in waiting_for_origin
            ) and (candidate.target_slot in {w.source_slot for w in pending})

        if not unlocks_at_least_one:
            continue

        helper_slots = sorted(
            [
                s
                for s in slot_paths
                if s not in (candidate.source_slot, candidate.target_slot)
                and s in slot_free
            ],
            key=lambda s: slot_free[s],
            reverse=True,
        )
        for helper_slot in helper_slots:
            helper_root = slot_paths[helper_slot]
            if same_filesystem(
                to_long_path(slot_paths.get(origin_slot, candidate.source_path)),
                to_long_path(helper_root),
                usage_provider,
            ):
                continue
            required_on_helper = (
                candidate.total_source_bytes + 2 * slot_reserve[helper_slot]
            )
            if slot_free[helper_slot] < required_on_helper:
                continue
            staging_folder = os.path.join(helper_root, STAGING_DIR_NAME)
            staged_target = os.path.join(staging_folder, candidate.name)
            if not os.path.exists(to_long_path(staged_target)):
                return candidate, helper_slot, staged_target

    return None


def cleanup_all_staging_folders(slot_paths: dict[str, str]) -> None:
    for path in slot_paths.values():
        staging_dir = os.path.join(path, STAGING_DIR_NAME)
        lp_staging = to_long_path(staging_dir)
        if os.path.isdir(lp_staging):
            cleanup_empty_directories(lp_staging)


def execute_single_transfer(
    task: MoveTask,
    completed_count: int,
    total_tasks: int,
    progress_callback: Callable[[int, int, str], None] | None,
    cancel_event: threading.Event | None,
    usage_provider: DiskUsageProvider | None,
) -> TaskExecutionResult:
    lp_src = to_long_path(task.source_path)
    lp_dst = to_long_path(task.target_path)

    dest_exists_now = os.path.exists(lp_dst)
    action_label = "Mesclado" if dest_exists_now else "Movido"
    result = TaskExecutionResult(task=task, action_taken=action_label)

    def on_detail(
        current_file: str,
        done_now: int = completed_count,
        item_name: str = task.name,
    ) -> None:
        if progress_callback:
            progress_callback(done_now, total_tasks, f"{item_name} -> {current_file}")

    if progress_callback:
        progress_callback(
            completed_count,
            total_tasks,
            f"{task.name} ({task.source_slot} -> {task.target_slot})",
        )

    if task.is_dir:
        move_or_merge_directory(
            lp_src,
            lp_dst,
            result,
            cancel_event,
            on_detail,
            usage_provider,
        )
    else:
        move_or_merge_single_file(
            lp_src,
            lp_dst,
            result,
            cancel_event,
            usage_provider,
        )

    return result


def execute_organization_plan(
    tasks: list[MoveTask],
    progress_callback: Callable[[int, int, str], None] | None = None,
    log_callback: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    slot_paths: dict[str, str] | None = None,
    usage_provider: DiskUsageProvider | None = None,
) -> ExecutionSummary:
    summary = ExecutionSummary()
    total_tasks = len(tasks)
    if total_tasks == 0:
        return summary

    resolved_slots = infer_slot_paths_from_tasks(tasks, slot_paths)
    pending = [MoveTask(**vars(t)) for t in tasks]
    completed_count = 0
    pass_number = 0
    max_passes = max(total_tasks * 3 + 5, 10)

    try:
        while pending and pass_number < max_passes:
            pass_number += 1
            if cancel_event and cancel_event.is_set():
                summary.cancelled = True
                if log_callback:
                    log_callback("Operação cancelada pelo usuário.")
                break

            slot_free_now: dict[str, int] = {}
            for slot, path in resolved_slots.items():
                try:
                    _, _, free_b = query_disk_usage(path, usage_provider)
                    slot_free_now[slot] = free_b
                except OSError:
                    slot_free_now[slot] = 0

            blocked_target_slots: set[str] = set()
            for item in pending:
                fits, _, _ = can_task_fit_on_destination(item, usage_provider)
                if not fits:
                    blocked_target_slots.add(item.target_slot)

            pending.sort(
                key=lambda item: (
                    0 if item.from_staging else 1,
                    0 if item.source_slot in blocked_target_slots else 1,
                    slot_free_now.get(item.source_slot, 0),
                    -item.total_source_bytes,
                )
            )

            next_pending: list[MoveTask] = []
            made_progress = False

            for task in pending:
                if cancel_event and cancel_event.is_set():
                    summary.cancelled = True
                    break

                lp_src = to_long_path(task.source_path)
                if not os.path.exists(lp_src):
                    missing_result = TaskExecutionResult(
                        task=task,
                        action_taken="Ignorado",
                        errors=[f"Origem não encontrada: {task.source_path}"],
                    )
                    summary.results.append(missing_result)
                    completed_count += 1
                    if log_callback:
                        log_callback(f"[ERRO] Origem não encontrada: {task.source_path}")
                    continue

                try:
                    fits_now, needed_b, free_b = can_task_fit_on_destination(
                        task,
                        usage_provider,
                    )
                except OperationCancelledError:
                    summary.cancelled = True
                    break

                if not fits_now:
                    next_pending.append(task)
                    continue

                try:
                    result = execute_single_transfer(
                        task,
                        completed_count,
                        total_tasks,
                        progress_callback,
                        cancel_event,
                        usage_provider,
                    )
                except OperationCancelledError:
                    summary.cancelled = True
                    if log_callback:
                        log_callback(f"[CANCELADO] Interrompido durante {task.name}.")
                    break
                except Exception as exc:
                    result = TaskExecutionResult(
                        task=task,
                        action_taken="Erro",
                        errors=[str(exc)],
                    )

                if cancel_event and cancel_event.is_set():
                    summary.cancelled = True
                    summary.results.append(result)
                    if log_callback:
                        log_callback(f"[CANCELADO] Interrompido durante {task.name}.")
                    break

                completed_count += 1
                made_progress = True
                summary.results.append(result)

                if log_callback:
                    if result.errors:
                        log_callback(
                            f"[ERRO] {task.name}: {task.source_slot} -> {task.target_slot} "
                            f"({len(result.errors)} erro(s))"
                        )
                        for err in result.errors[:5]:
                            log_callback(f"   - {err}")
                    else:
                        details = (
                            f"novos={result.moved_files}, "
                            f"atualizados={result.overwritten_newer_files}, "
                            f"mantidos_destino={result.kept_newer_dest_files}"
                        )
                        log_callback(
                            f"[{result.action_taken.upper()}] {task.name}: "
                            f"{task.source_slot} -> {task.target_slot} ({details})"
                        )

                if progress_callback:
                    progress_callback(completed_count, total_tasks, f"Concluído: {task.name}")

            if summary.cancelled:
                break

            pending = next_pending
            if not pending:
                break

            if made_progress:
                if log_callback:
                    log_callback(
                        f"[ESPAÇO EM DISCO] Rodada {pass_number} liberou espaço. "
                        f"Reavaliando {len(pending)} backup(s) que aguardavam liberação de HD..."
                    )
                continue

            swap_choice = find_deadlock_staging_candidate(
                pending,
                resolved_slots,
                usage_provider,
            )
            if swap_choice is not None:
                candidate_task, helper_slot, staged_path = swap_choice
                old_source_slot = candidate_task.source_slot
                if log_callback:
                    log_callback(
                        f"[MANOBRA HD CHEIO] Estacionando '{candidate_task.name}' "
                        f"temporariamente em {helper_slot} para liberar "
                        f"{format_bytes(candidate_task.total_source_bytes)} em {old_source_slot}..."
                    )
                staging_task = MoveTask(
                    name=candidate_task.name,
                    is_dir=candidate_task.is_dir,
                    machine_number=candidate_task.machine_number,
                    source_slot=candidate_task.source_slot,
                    target_slot=helper_slot,
                    source_path=candidate_task.source_path,
                    target_path=staged_path,
                    will_merge=False,
                    total_source_bytes=candidate_task.total_source_bytes,
                    net_target_bytes=candidate_task.total_source_bytes,
                    peak_target_bytes=candidate_task.total_source_bytes,
                )
                try:
                    stage_res = execute_single_transfer(
                        staging_task,
                        completed_count,
                        total_tasks,
                        progress_callback,
                        cancel_event,
                        usage_provider,
                    )
                except OperationCancelledError:
                    summary.cancelled = True
                    break
                except Exception as exc:
                    stage_res = TaskExecutionResult(
                        task=staging_task,
                        action_taken="Erro",
                        errors=[str(exc)],
                    )

                if not stage_res.errors and os.path.exists(to_long_path(staged_path)):
                    candidate_task.source_path = staged_path
                    candidate_task.source_slot = helper_slot
                    candidate_task.from_staging = True
                    summary.staging_maneuvers += 1
                    continue

            for blocked_task in pending:
                _, needed_b, free_b = can_task_fit_on_destination(
                    blocked_task,
                    usage_provider,
                )
                note = (
                    f"Mantido intacto em {blocked_task.source_slot}: "
                    f"{blocked_task.target_slot} precisa de {format_bytes(needed_b)} livres "
                    f"(incluindo reserva de segurança), mas só possui {format_bytes(free_b)}."
                )
                skip_res = TaskExecutionResult(
                    task=blocked_task,
                    action_taken="Protegido (HD Destino Cheio)",
                    skipped_full_disk=True,
                    status_note=note,
                )
                summary.results.append(skip_res)
                completed_count += 1
                if log_callback:
                    log_callback(f"[HD CHEIO] {blocked_task.name}: {note}")
                if progress_callback:
                    progress_callback(
                        completed_count,
                        total_tasks,
                        f"HD destino cheio: {blocked_task.name}",
                    )
            break
    finally:
        cleanup_all_staging_folders(resolved_slots)

    return summary
