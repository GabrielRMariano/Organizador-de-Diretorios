from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import os
import shutil
import threading
import time
from typing import Callable
from organizador.balancer import (
    DiscoveredBackupItem,
    compute_proportional_plan,
    resolve_target_slot_for_item,
)
from organizador.classifier import extract_machine_number
from organizador.config import (
    BACKUP_SLOTS,
    STAGING_DIR_NAME,
    format_bytes,
    format_duration,
    is_ignored_entry,
)
from organizador.fast_io import (
    NativeCopyCancelledError,
    SMALL_FILE_BATCH_THRESHOLD_BYTES,
    SMALL_FILE_WORKERS,
    TransferSpeedTracker,
    force_normal_attributes,
    is_entry_reparse_point,
    native_copy_verified,
    native_move_same_volume,
    unlink_fast,
)

MAX_SAFETY_RESERVE_BYTES = 512 * 1024 * 1024
MIN_SAFETY_RESERVE_BYTES = 16 * 1024 * 1024
SPACE_RECHECK_INTERVAL_BYTES = 64 * 1024 * 1024
LARGE_FILE_SPACE_CHECK_BYTES = 16 * 1024 * 1024
MTIME_TOLERANCE_SECONDS = 0.01
UI_PROGRESS_THROTTLE_SECONDS = 0.10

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
    bytes_to_copy: int = 0
    file_count: int = 0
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
    slot_ranges: dict[str, str] = field(default_factory=dict)
    slot_assigned_bytes: dict[str, int] = field(default_factory=dict)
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
    average_speed_mb_s: float = 0.0
    total_transferred_bytes: int = 0
    elapsed_seconds: float = 0.0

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


def get_slot_hardware_key(
    slot: str,
    slot_paths: dict[str, str],
    usage_provider: DiskUsageProvider | None = None,
) -> str:
    if usage_provider is not None:
        return slot
    raw_path = slot_paths.get(slot, "")
    if not raw_path:
        return slot
    try:
        dev = os.stat(to_long_path(raw_path)).st_dev
        if dev != 0:
            return f"dev_{dev}"
    except OSError:
        pass
    drive, _ = os.path.splitdrive(os.path.abspath(raw_path))
    return drive.lower() if drive else slot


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


def index_destination_directory(lp_dst_dir: str) -> dict[str, os.DirEntry]:
    mapping: dict[str, os.DirEntry] = {}
    try:
        with os.scandir(lp_dst_dir) as iterator:
            for entry in iterator:
                mapping[entry.name.lower()] = entry
    except OSError:
        pass
    return mapping


def calculate_task_space_requirements(
    lp_src: str,
    lp_dst: str,
    is_dir: bool,
    cancel_event: threading.Event | None = None,
) -> tuple[int, int, int, int, int]:
    if not is_dir:
        try:
            src_stat = os.stat(lp_src)
        except OSError:
            return 0, 0, 0, 0, 0
        total_src = int(src_stat.st_size)
        if not os.path.exists(lp_dst) or os.path.isdir(lp_dst):
            return total_src, total_src, total_src, total_src, 1
        try:
            dst_stat = os.stat(lp_dst)
        except OSError:
            return total_src, total_src, total_src, total_src, 1
        if should_source_replace_destination(src_stat, dst_stat):
            net_add = max(0, total_src - int(dst_stat.st_size))
            return total_src, net_add, total_src, total_src, 1
        return total_src, 0, 0, 0, 1

    total_src = 0
    net_target = 0
    max_overwrite_coexist = 0
    bytes_to_copy = 0
    file_count = 0
    dst_root_exists = os.path.isdir(lp_dst)

    stack: list[tuple[str, str, bool]] = [(lp_src, lp_dst, dst_root_exists)]
    while stack:
        if cancel_event and cancel_event.is_set():
            raise OperationCancelledError("Operação cancelada pelo usuário.")

        cur_src, cur_dst, cur_dst_exists = stack.pop()
        dst_index = index_destination_directory(cur_dst) if cur_dst_exists else {}

        try:
            with os.scandir(cur_src) as iterator:
                for entry in iterator:
                    if is_entry_reparse_point(entry):
                        continue
                    try:
                        entry_is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue

                    lower_name = entry.name.lower()
                    dst_match = dst_index.get(lower_name)

                    if entry_is_dir:
                        sub_dst_exists = False
                        if dst_match is not None:
                            try:
                                sub_dst_exists = dst_match.is_dir(follow_symlinks=False)
                            except OSError:
                                sub_dst_exists = False
                        stack.append(
                            (
                                entry.path,
                                os.path.join(cur_dst, entry.name),
                                sub_dst_exists,
                            )
                        )
                        continue

                    try:
                        src_stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    src_size = int(src_stat.st_size)
                    total_src += src_size
                    file_count += 1

                    if dst_match is None:
                        net_target += src_size
                        bytes_to_copy += src_size
                        continue
                    try:
                        if dst_match.is_dir(follow_symlinks=False):
                            net_target += src_size
                            bytes_to_copy += src_size
                            continue
                        dst_stat = dst_match.stat(follow_symlinks=False)
                    except OSError:
                        net_target += src_size
                        bytes_to_copy += src_size
                        continue

                    if should_source_replace_destination(src_stat, dst_stat):
                        dst_size = int(dst_stat.st_size)
                        net_target += max(0, src_size - dst_size)
                        bytes_to_copy += src_size
                        coexist = min(src_size, dst_size)
                        if coexist > max_overwrite_coexist:
                            max_overwrite_coexist = coexist
        except OSError:
            continue

    peak_target = net_target + max_overwrite_coexist
    return total_src, net_target, peak_target, bytes_to_copy, file_count


def copy_file_verified(
    lp_src: str,
    lp_dst: str,
    cancel_event: threading.Event | None = None,
    usage_provider: DiskUsageProvider | None = None,
    expected_size: int | None = None,
    check_space: bool = True,
    speed_tracker: TransferSpeedTracker | None = None,
    progress_ping: Callable[[], None] | None = None,
) -> None:
    dst_parent = os.path.dirname(lp_dst)
    os.makedirs(dst_parent, exist_ok=True)
    file_size = int(os.stat(lp_src).st_size) if expected_size is None else expected_size
    if check_space:
        ensure_sufficient_disk_space(dst_parent, file_size, usage_provider)
    try:
        native_copy_verified(
            lp_src=lp_src,
            lp_dst=lp_dst,
            expected_size=file_size,
            cancel_event=cancel_event,
            speed_tracker=speed_tracker,
            progress_ping=progress_ping,
        )
    except NativeCopyCancelledError as exc:
        raise OperationCancelledError(str(exc)) from exc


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


def measure_source_item(
    lp_src: str,
    is_dir: bool,
    cancel_event: threading.Event | None = None,
) -> tuple[int, int]:
    if not is_dir:
        try:
            return int(os.stat(lp_src).st_size), 1
        except OSError:
            return 0, 0

    total_bytes = 0
    total_files = 0
    stack = [lp_src]
    while stack:
        if cancel_event and cancel_event.is_set():
            raise OperationCancelledError("Operação cancelada pelo usuário.")
        cur = stack.pop()
        try:
            with os.scandir(cur) as iterator:
                for entry in iterator:
                    if is_entry_reparse_point(entry):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            st = entry.stat(follow_symlinks=False)
                            total_bytes += int(st.st_size)
                            total_files += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total_bytes, total_files


def _discover_single_slot(
    source_slot: str,
    slot_paths: dict[str, str],
    slot_root_set: set[str],
    progress_callback: Callable[[str], None] | None,
    cancel_event: threading.Event | None,
) -> tuple[str, list[DiscoveredBackupItem], list[str]]:
    discovered: list[DiscoveredBackupItem] = []
    local_errors: list[str] = []

    source_root = os.path.abspath(slot_paths[source_slot])
    roots_to_scan = [(source_root, False)]
    staging_candidate = os.path.join(source_root, STAGING_DIR_NAME)
    if os.path.isdir(to_long_path(staging_candidate)):
        roots_to_scan.append((staging_candidate, True))

    for current_scan_root, is_staging_root in roots_to_scan:
        if cancel_event and cancel_event.is_set():
            break
        long_source_root = to_long_path(current_scan_root)
        try:
            entries = sorted(
                list(os.scandir(long_source_root)),
                key=lambda item: item.name.lower(),
            )
        except OSError as exc:
            local_errors.append(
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
            if is_entry_reparse_point(entry):
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError as exc:
                local_errors.append(f"Erro ao inspecionar {normal_entry_path}: {exc}")
                continue

            if progress_callback:
                progress_callback(f"Medindo tamanho: {entry.name} ({source_slot})")

            machine_number = extract_machine_number(entry.name, is_dir)
            try:
                size_b, f_count = measure_source_item(
                    to_long_path(normal_entry_path),
                    is_dir,
                    cancel_event,
                )
            except OperationCancelledError:
                return source_slot, discovered, local_errors

            discovered.append(
                DiscoveredBackupItem(
                    name=entry.name,
                    is_dir=is_dir,
                    machine_number=machine_number,
                    source_slot=source_slot,
                    source_path=normal_entry_path,
                    size_bytes=size_b,
                    file_count=f_count,
                    from_staging=is_staging_root,
                )
            )

    return source_slot, discovered, local_errors


def _compute_slot_available_budgets(
    slot_paths: dict[str, str],
    forecasts: dict[str, DiskSpaceForecast],
    items_by_slot: dict[str, list[DiscoveredBackupItem]],
    usage_provider: DiskUsageProvider | None,
) -> dict[str, int]:
    hw_groups: dict[str, list[str]] = {}
    for slot in BACKUP_SLOTS:
        hw_key = get_slot_hardware_key(slot, slot_paths, usage_provider)
        hw_groups.setdefault(hw_key, []).append(slot)

    budgets: dict[str, int] = {}
    for group_slots in hw_groups.values():
        rep_fc = forecasts[group_slots[0]]
        managed_on_volume = sum(
            it.size_bytes
            for s in group_slots
            for it in items_by_slot.get(s, [])
        )
        usable_volume_bytes = max(
            len(group_slots),
            rep_fc.free_bytes_now + managed_on_volume - rep_fc.safety_reserve_bytes,
        )
        per_slot = max(1, usable_volume_bytes // len(group_slots))
        for s in group_slots:
            budgets[s] = per_slot
    return budgets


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

    last_emit = [0.0]
    emit_lock = threading.Lock()

    def throttled_scan_progress(msg: str) -> None:
        if not progress_callback:
            return
        now = time.monotonic()
        with emit_lock:
            if now - last_emit[0] >= UI_PROGRESS_THROTTLE_SECONDS:
                last_emit[0] = now
                progress_callback(msg)

    items_by_slot: dict[str, list[DiscoveredBackupItem]] = {}
    with ThreadPoolExecutor(max_workers=len(BACKUP_SLOTS)) as pool:
        futures = [
            pool.submit(
                _discover_single_slot,
                slot,
                slot_paths,
                slot_root_set,
                throttled_scan_progress,
                cancel_event,
            )
            for slot in BACKUP_SLOTS
        ]
        for fut in as_completed(futures):
            slot_name, disc_list, errs = fut.result()
            items_by_slot[slot_name] = disc_list
            summary.errors.extend(errs)

    if cancel_event and cancel_event.is_set():
        return summary

    all_discovered: list[DiscoveredBackupItem] = []
    for slot in BACKUP_SLOTS:
        all_discovered.extend(items_by_slot.get(slot, []))

    slot_budgets = _compute_slot_available_budgets(
        slot_paths,
        summary.disk_forecasts,
        items_by_slot,
        usage_provider,
    )
    prop_plan = compute_proportional_plan(all_discovered, slot_budgets)
    summary.slot_ranges = dict(prop_plan.slot_ranges)
    summary.slot_assigned_bytes = dict(prop_plan.slot_assigned_bytes)

    planned_destinations: set[str] = set()
    for slot in BACKUP_SLOTS:
        for item in items_by_slot.get(slot, []):
            if cancel_event and cancel_event.is_set():
                return summary

            target_slot = resolve_target_slot_for_item(item.machine_number, prop_plan)
            if target_slot == item.source_slot and not item.from_staging:
                summary.already_organized_count += 1
                continue

            target_root = os.path.abspath(slot_paths[target_slot])
            target_path = os.path.join(target_root, item.name)
            normalized_target = os.path.normcase(os.path.abspath(target_path))
            dest_exists_on_disk = os.path.exists(to_long_path(target_path))

            if dest_exists_on_disk:
                try:
                    (
                        total_src_b,
                        net_dst_b,
                        peak_dst_b,
                        copy_b,
                        f_count,
                    ) = calculate_task_space_requirements(
                        to_long_path(item.source_path),
                        to_long_path(target_path),
                        item.is_dir,
                        cancel_event,
                    )
                except OperationCancelledError:
                    return summary
            else:
                total_src_b = item.size_bytes
                net_dst_b = item.size_bytes
                peak_dst_b = item.size_bytes
                copy_b = item.size_bytes
                f_count = item.file_count

            will_merge = dest_exists_on_disk or (normalized_target in planned_destinations)
            planned_destinations.add(normalized_target)

            src_scan_root = os.path.dirname(os.path.abspath(item.source_path))
            same_disk = same_filesystem(
                to_long_path(src_scan_root),
                to_long_path(target_root),
                usage_provider,
            )
            if not same_disk:
                summary.disk_forecasts[item.source_slot].outgoing_bytes += total_src_b
                summary.disk_forecasts[target_slot].incoming_net_bytes += net_dst_b
            elif not will_merge:
                copy_b = 0

            summary.tasks.append(
                MoveTask(
                    name=item.name,
                    is_dir=item.is_dir,
                    machine_number=item.machine_number,
                    source_slot=item.source_slot,
                    target_slot=target_slot,
                    source_path=item.source_path,
                    target_path=target_path,
                    will_merge=will_merge,
                    total_source_bytes=total_src_b,
                    net_target_bytes=net_dst_b,
                    peak_target_bytes=peak_dst_b,
                    bytes_to_copy=copy_b,
                    file_count=f_count,
                    from_staging=item.from_staging,
                )
            )

    return summary


def move_or_merge_single_file(
    lp_src: str,
    lp_dst: str,
    result: TaskExecutionResult,
    cancel_event: threading.Event | None = None,
    usage_provider: DiskUsageProvider | None = None,
    src_stat: os.stat_result | None = None,
    dst_entry: os.DirEntry | None = None,
    is_same_vol: bool | None = None,
    check_space: bool = True,
    speed_tracker: TransferSpeedTracker | None = None,
    progress_ping: Callable[[], None] | None = None,
    result_lock: threading.Lock | None = None,
) -> int:
    if os.path.normcase(from_long_path(lp_src)) == os.path.normcase(from_long_path(lp_dst)):
        return 0

    if src_stat is None:
        src_stat = os.stat(lp_src)
    src_size = int(src_stat.st_size)

    dst_parent = os.path.dirname(lp_dst)
    if is_same_vol is None:
        os.makedirs(dst_parent, exist_ok=True)
        is_same_vol = same_filesystem(os.path.dirname(lp_src), dst_parent, usage_provider)

    dst_exists = False
    dst_is_dir = False
    dst_stat: os.stat_result | None = None

    if dst_entry is not None:
        dst_exists = True
        try:
            dst_is_dir = dst_entry.is_dir(follow_symlinks=False)
            if not dst_is_dir:
                dst_stat = dst_entry.stat(follow_symlinks=False)
        except OSError:
            dst_exists = False
    elif os.path.exists(lp_dst):
        dst_exists = True
        dst_is_dir = os.path.isdir(lp_dst)
        if not dst_is_dir:
            dst_stat = os.stat(lp_dst)

    if dst_exists and dst_is_dir:
        stem, ext = os.path.splitext(lp_dst)
        lp_dst = f"{stem}_arquivo{ext}"
        if os.path.exists(lp_dst):
            if os.path.isdir(lp_dst):
                raise IsADirectoryError(
                    f"Conflito entre arquivo e pasta em {from_long_path(lp_dst)}"
                )
            dst_stat = os.stat(lp_dst)
            dst_is_dir = False
        else:
            dst_exists = False
            dst_stat = None

    if not dst_exists:
        if is_same_vol and native_move_same_volume(lp_src, lp_dst, overwrite=False):
            if result_lock:
                with result_lock:
                    result.moved_files += 1
            else:
                result.moved_files += 1
            return 0

        copy_file_verified(
            lp_src=lp_src,
            lp_dst=lp_dst,
            cancel_event=cancel_event,
            usage_provider=usage_provider,
            expected_size=src_size,
            check_space=check_space,
            speed_tracker=speed_tracker,
            progress_ping=progress_ping,
        )
        unlink_fast(lp_src)
        if result_lock:
            with result_lock:
                result.moved_files += 1
        else:
            result.moved_files += 1
        return src_size

    assert dst_stat is not None
    if should_source_replace_destination(src_stat, dst_stat):
        if is_same_vol and native_move_same_volume(lp_src, lp_dst, overwrite=True):
            if result_lock:
                with result_lock:
                    result.overwritten_newer_files += 1
            else:
                result.overwritten_newer_files += 1
            return 0

        copy_file_verified(
            lp_src=lp_src,
            lp_dst=lp_dst,
            cancel_event=cancel_event,
            usage_provider=usage_provider,
            expected_size=src_size,
            check_space=check_space,
            speed_tracker=speed_tracker,
            progress_ping=progress_ping,
        )
        unlink_fast(lp_src)
        if result_lock:
            with result_lock:
                result.overwritten_newer_files += 1
        else:
            result.overwritten_newer_files += 1
        return src_size

    unlink_fast(lp_src)
    if result_lock:
        with result_lock:
            result.kept_newer_dest_files += 1
    else:
        result.kept_newer_dest_files += 1
    return 0


def cleanup_empty_directories(lp_root_dir: str) -> None:
    dirs_bottom_up: list[str] = []
    stack = [lp_root_dir]
    while stack:
        cur = stack.pop()
        dirs_bottom_up.append(cur)
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if is_entry_reparse_point(entry):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue

    for folder in reversed(dirs_bottom_up):
        try:
            os.rmdir(folder)
        except PermissionError:
            try:
                force_normal_attributes(folder)
                os.rmdir(folder)
            except OSError:
                pass
        except OSError:
            pass


def move_or_merge_directory(
    lp_src_dir: str,
    lp_dst_dir: str,
    result: TaskExecutionResult,
    cancel_event: threading.Event | None,
    detail_callback: Callable[[str], None] | None,
    usage_provider: DiskUsageProvider | None = None,
    speed_tracker: TransferSpeedTracker | None = None,
) -> None:
    dst_exists = os.path.exists(lp_dst_dir)
    if dst_exists and not os.path.isdir(lp_dst_dir):
        raise NotADirectoryError(
            f"O destino já existe como arquivo: {from_long_path(lp_dst_dir)}"
        )

    dst_parent = os.path.dirname(lp_dst_dir)
    os.makedirs(dst_parent, exist_ok=True)
    is_same_vol = same_filesystem(os.path.dirname(lp_src_dir), dst_parent, usage_provider)

    if not dst_exists and is_same_vol:
        if native_move_same_volume(lp_src_dir, lp_dst_dir, overwrite=False):
            result.moved_files += 1
            return

    os.makedirs(lp_dst_dir, exist_ok=True)
    result_lock = threading.Lock()
    bytes_since_space_check = 0
    aborted_for_space = False

    small_queue: list[tuple[str, str, os.stat_result, os.DirEntry | None, str]] = []

    def flush_small_batch(pool: ThreadPoolExecutor) -> None:
        nonlocal bytes_since_space_check, aborted_for_space
        if not small_queue:
            return
        batch = list(small_queue)
        small_queue.clear()

        batch_bytes = sum(int(st.st_size) for _, _, st, _, _ in batch)
        if not is_same_vol and (
            bytes_since_space_check + batch_bytes >= SPACE_RECHECK_INTERVAL_BYTES
        ):
            ensure_sufficient_disk_space(lp_dst_dir, batch_bytes, usage_provider)
            bytes_since_space_check = 0

        def _worker(item: tuple[str, str, os.stat_result, os.DirEntry | None, str]) -> int:
            s_file, d_file, s_stat, d_ent, _fname = item
            if cancel_event and cancel_event.is_set():
                return 0
            return move_or_merge_single_file(
                lp_src=s_file,
                lp_dst=d_file,
                result=result,
                cancel_event=cancel_event,
                usage_provider=usage_provider,
                src_stat=s_stat,
                dst_entry=d_ent,
                is_same_vol=is_same_vol,
                check_space=False,
                speed_tracker=speed_tracker,
                result_lock=result_lock,
            )

        futures = [pool.submit(_worker, it) for it in batch]
        for idx, fut in enumerate(futures):
            s_path = batch[idx][0]
            fname = batch[idx][4]
            try:
                written = fut.result()
                bytes_since_space_check += written
            except OperationCancelledError:
                return
            except DiskFullTransferError as exc:
                with result_lock:
                    result.errors.append(str(exc))
                aborted_for_space = True
                return
            except Exception as exc:
                with result_lock:
                    result.errors.append(
                        f"Falha em {from_long_path(s_path)}: {exc}"
                    )
            if detail_callback:
                detail_callback(fname)

    dir_stack: list[tuple[str, str, bool]] = [(lp_src_dir, lp_dst_dir, dst_exists)]

    with ThreadPoolExecutor(max_workers=SMALL_FILE_WORKERS) as small_pool:
        while dir_stack and not aborted_for_space:
            if cancel_event and cancel_event.is_set():
                return

            cur_src, cur_dst, cur_dst_existed = dir_stack.pop()
            try:
                os.makedirs(cur_dst, exist_ok=True)
            except OSError as exc:
                result.errors.append(
                    f"Erro criando pasta {from_long_path(cur_dst)}: {exc}"
                )
                continue

            dst_index = index_destination_directory(cur_dst) if cur_dst_existed else {}

            try:
                entries = list(os.scandir(cur_src))
            except OSError as exc:
                result.errors.append(
                    f"Erro lendo pasta {from_long_path(cur_src)}: {exc}"
                )
                continue

            for entry in entries:
                if cancel_event and cancel_event.is_set():
                    return
                if is_entry_reparse_point(entry):
                    continue
                try:
                    entry_is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue

                dst_match = dst_index.get(entry.name.lower())
                lp_dst_child = os.path.join(cur_dst, entry.name)

                if entry_is_dir:
                    sub_existed = False
                    if dst_match is not None:
                        try:
                            sub_existed = dst_match.is_dir(follow_symlinks=False)
                        except OSError:
                            sub_existed = False
                    dir_stack.append((entry.path, lp_dst_child, sub_existed))
                    continue

                try:
                    src_stat = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    result.errors.append(
                        f"Falha ao ler {from_long_path(entry.path)}: {exc}"
                    )
                    continue

                fsize = int(src_stat.st_size)
                if not is_same_vol and fsize < SMALL_FILE_BATCH_THRESHOLD_BYTES:
                    small_queue.append(
                        (entry.path, lp_dst_child, src_stat, dst_match, entry.name)
                    )
                    if len(small_queue) >= 64:
                        try:
                            flush_small_batch(small_pool)
                        except DiskFullTransferError as exc:
                            result.errors.append(str(exc))
                            aborted_for_space = True
                            break
                    continue

                if small_queue:
                    try:
                        flush_small_batch(small_pool)
                    except DiskFullTransferError as exc:
                        result.errors.append(str(exc))
                        aborted_for_space = True
                        break
                    if aborted_for_space:
                        break

                need_space_probe = not is_same_vol and (
                    fsize >= LARGE_FILE_SPACE_CHECK_BYTES
                    or bytes_since_space_check + fsize >= SPACE_RECHECK_INTERVAL_BYTES
                )
                if detail_callback:
                    detail_callback(entry.name)

                def _ping(fn: str = entry.name) -> None:
                    if detail_callback:
                        detail_callback(fn)

                try:
                    written = move_or_merge_single_file(
                        lp_src=entry.path,
                        lp_dst=lp_dst_child,
                        result=result,
                        cancel_event=cancel_event,
                        usage_provider=usage_provider,
                        src_stat=src_stat,
                        dst_entry=dst_match,
                        is_same_vol=is_same_vol,
                        check_space=need_space_probe,
                        speed_tracker=speed_tracker,
                        progress_ping=_ping,
                    )
                    if need_space_probe:
                        bytes_since_space_check = 0
                    else:
                        bytes_since_space_check += written
                except OperationCancelledError:
                    return
                except DiskFullTransferError as exc:
                    result.errors.append(str(exc))
                    aborted_for_space = True
                    break
                except Exception as exc:
                    result.errors.append(
                        f"Falha em {from_long_path(entry.path)}: {exc}"
                    )

        if small_queue and not aborted_for_space and not (cancel_event and cancel_event.is_set()):
            try:
                flush_small_batch(small_pool)
            except DiskFullTransferError as exc:
                result.errors.append(str(exc))
                aborted_for_space = True

    if not aborted_for_space and not (cancel_event and cancel_event.is_set()):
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
    recalculate_sizes: bool = False,
) -> tuple[bool, int, int]:
    lp_src = to_long_path(task.source_path)
    lp_dst = to_long_path(task.target_path)
    src_parent = os.path.dirname(lp_src)
    dst_parent = os.path.dirname(lp_dst)

    if same_filesystem(src_parent, dst_parent, usage_provider) and not os.path.exists(lp_dst):
        return True, 0, 0

    if recalculate_sizes or (task.total_source_bytes == 0 and task.peak_target_bytes == 0):
        (
            total_src,
            net_dst,
            peak_dst,
            copy_b,
            f_count,
        ) = calculate_task_space_requirements(
            lp_src,
            lp_dst,
            task.is_dir,
        )
        task.total_source_bytes = total_src
        task.net_target_bytes = net_dst
        task.peak_target_bytes = peak_dst
        task.bytes_to_copy = copy_b
        task.file_count = f_count
    else:
        net_dst = task.net_target_bytes
        peak_dst = task.peak_target_bytes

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
    progress_emit: Callable[[str], None] | None,
    cancel_event: threading.Event | None,
    usage_provider: DiskUsageProvider | None,
    speed_tracker: TransferSpeedTracker | None,
) -> TaskExecutionResult:
    lp_src = to_long_path(task.source_path)
    lp_dst = to_long_path(task.target_path)

    dest_exists_now = os.path.exists(lp_dst)
    action_label = "Mesclado" if dest_exists_now else "Movido"
    result = TaskExecutionResult(task=task, action_taken=action_label)

    def on_detail(current_file: str, item_name: str = task.name) -> None:
        if progress_emit:
            progress_emit(f"{item_name} -> {current_file}")

    if progress_emit:
        progress_emit(f"{task.name} ({task.source_slot} -> {task.target_slot})")

    if task.is_dir:
        move_or_merge_directory(
            lp_src_dir=lp_src,
            lp_dst_dir=lp_dst,
            result=result,
            cancel_event=cancel_event,
            detail_callback=on_detail,
            usage_provider=usage_provider,
            speed_tracker=speed_tracker,
        )
    else:
        def _ping(fn: str = task.name) -> None:
            if progress_emit:
                progress_emit(fn)

        move_or_merge_single_file(
            lp_src=lp_src,
            lp_dst=lp_dst,
            result=result,
            cancel_event=cancel_event,
            usage_provider=usage_provider,
            speed_tracker=speed_tracker,
            progress_ping=_ping,
        )

    return result


def select_disjoint_transfer_wave(
    ordered_pending: list[MoveTask],
    slot_paths: dict[str, str],
    usage_provider: DiskUsageProvider | None,
) -> tuple[list[MoveTask], list[MoveTask], list[MoveTask]]:
    wave: list[MoveTask] = []
    deferred_same_pass: list[MoveTask] = []
    missing_sources: list[MoveTask] = []
    busy_hardware_keys: set[str] = set()

    for task in ordered_pending:
        if not os.path.exists(to_long_path(task.source_path)):
            missing_sources.append(task)
            continue

        src_key = get_slot_hardware_key(task.source_slot, slot_paths, usage_provider)
        dst_key = get_slot_hardware_key(task.target_slot, slot_paths, usage_provider)

        if src_key in busy_hardware_keys or dst_key in busy_hardware_keys:
            deferred_same_pass.append(task)
            continue

        fits_now, _, _ = can_task_fit_on_destination(
            task,
            usage_provider,
            recalculate_sizes=task.will_merge,
        )
        if not fits_now:
            deferred_same_pass.append(task)
            continue

        busy_hardware_keys.add(src_key)
        busy_hardware_keys.add(dst_key)
        wave.append(task)

    return wave, deferred_same_pass, missing_sources


def execute_organization_plan(
    tasks: list[MoveTask],
    progress_callback: Callable[[int, int, str], None] | None = None,
    log_callback: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    slot_paths: dict[str, str] | None = None,
    usage_provider: DiskUsageProvider | None = None,
    timing_callback: Callable[[int, int, float, float, float | None], None] | None = None,
) -> ExecutionSummary:
    summary = ExecutionSummary()
    total_tasks = len(tasks)
    if total_tasks == 0:
        return summary

    resolved_slots = infer_slot_paths_from_tasks(tasks, slot_paths)
    pending = [MoveTask(**vars(t)) for t in tasks]
    completed_count = 0
    pass_number = 0
    max_passes = max(total_tasks * 4 + 6, 12)
    initial_expected_bytes = sum(max(0, t.bytes_to_copy) for t in pending)
    speed_tracker = TransferSpeedTracker(total_expected_bytes=initial_expected_bytes)
    ui_lock = threading.Lock()
    last_ui_emit = [0.0]

    def emit_progress(detail_text: str, force: bool = False) -> None:
        if not progress_callback and not timing_callback:
            return
        now = time.monotonic()
        with ui_lock:
            if not force and (now - last_ui_emit[0] < UI_PROGRESS_THROTTLE_SECONDS):
                return
            last_ui_emit[0] = now
            done_snapshot = completed_count
        mb_s = speed_tracker.current_mb_per_sec()
        elapsed_s = speed_tracker.elapsed_seconds()
        eta_s = speed_tracker.estimate_remaining_seconds()
        if timing_callback:
            timing_callback(
                speed_tracker.total_bytes,
                speed_tracker.total_expected_bytes,
                mb_s,
                elapsed_s,
                eta_s,
            )
        if progress_callback:
            speed_suffix = f" [{mb_s:.1f} MB/s]" if mb_s >= 0.1 else ""
            eta_suffix = (
                f" | Restante: ~{format_duration(eta_s)}"
                if eta_s is not None and eta_s > 0
                else ""
            )
            progress_callback(
                done_snapshot,
                total_tasks,
                f"{detail_text}{speed_suffix}{eta_suffix}",
            )

    def emit_log(message: str) -> None:
        if log_callback:
            with ui_lock:
                log_callback(message)

    try:
        while pending and pass_number < max_passes:
            pass_number += 1
            if cancel_event and cancel_event.is_set():
                summary.cancelled = True
                emit_log("Operação cancelada pelo usuário.")
                break

            made_progress_in_pass = False

            while pending:
                if cancel_event and cancel_event.is_set():
                    summary.cancelled = True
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

                wave, remaining, missing_list = select_disjoint_transfer_wave(
                    pending,
                    resolved_slots,
                    usage_provider,
                )

                for missing_task in missing_list:
                    missing_res = TaskExecutionResult(
                        task=missing_task,
                        action_taken="Ignorado",
                        errors=[f"Origem não encontrada: {missing_task.source_path}"],
                    )
                    summary.results.append(missing_res)
                    with ui_lock:
                        completed_count += 1
                    emit_log(f"[ERRO] Origem não encontrada: {missing_task.source_path}")

                if not wave:
                    pending = remaining
                    break

                if len(wave) > 1:
                    pairs_desc = ", ".join(
                        f"{t.source_slot}->{t.target_slot}" for t in wave
                    )
                    emit_log(
                        f"[PARALELO] Transferindo simultaneamente entre HDs independentes: {pairs_desc}"
                    )

                def _run_one(t: MoveTask) -> TaskExecutionResult:
                    try:
                        return execute_single_transfer(
                            task=t,
                            progress_emit=lambda txt: emit_progress(txt, force=False),
                            cancel_event=cancel_event,
                            usage_provider=usage_provider,
                            speed_tracker=speed_tracker,
                        )
                    except OperationCancelledError:
                        return TaskExecutionResult(task=t, action_taken="Cancelado")
                    except Exception as exc:
                        return TaskExecutionResult(
                            task=t,
                            action_taken="Erro",
                            errors=[str(exc)],
                        )

                if len(wave) == 1:
                    wave_results = [_run_one(wave[0])]
                else:
                    with ThreadPoolExecutor(max_workers=len(wave)) as wave_pool:
                        wave_futures = [wave_pool.submit(_run_one, t) for t in wave]
                        wave_results = [f.result() for f in wave_futures]

                for res in wave_results:
                    if cancel_event and cancel_event.is_set():
                        summary.cancelled = True
                        summary.results.append(res)
                        emit_log(f"[CANCELADO] Interrompido durante {res.task.name}.")
                        continue

                    with ui_lock:
                        completed_count += 1
                    made_progress_in_pass = True
                    summary.results.append(res)

                    if res.errors:
                        emit_log(
                            f"[ERRO] {res.task.name}: {res.task.source_slot} -> {res.task.target_slot} "
                            f"({len(res.errors)} erro(s))"
                        )
                        for err in res.errors[:5]:
                            emit_log(f"   - {err}")
                    else:
                        mb_s = speed_tracker.current_mb_per_sec()
                        speed_txt = f", vel={mb_s:.1f} MB/s" if mb_s >= 0.1 else ""
                        details = (
                            f"novos={res.moved_files}, "
                            f"atualizados={res.overwritten_newer_files}, "
                            f"mantidos_destino={res.kept_newer_dest_files}{speed_txt}"
                        )
                        emit_log(
                            f"[{res.action_taken.upper()}] {res.task.name}: "
                            f"{res.task.source_slot} -> {res.task.target_slot} ({details})"
                        )
                    emit_progress(f"Concluído: {res.task.name}", force=True)

                pending = remaining
                if summary.cancelled:
                    break

            if summary.cancelled or not pending:
                break

            if made_progress_in_pass:
                emit_log(
                    f"[ESPAÇO EM DISCO] Espaço liberado na rodada {pass_number}. "
                    f"Reavaliando {len(pending)} backup(s) pendente(s)..."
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
                emit_log(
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
                        task=staging_task,
                        progress_emit=lambda txt: emit_progress(txt, force=False),
                        cancel_event=cancel_event,
                        usage_provider=usage_provider,
                        speed_tracker=speed_tracker,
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
                    speed_tracker.set_expected_bytes(
                        speed_tracker.total_expected_bytes + candidate_task.total_source_bytes
                    )
                    summary.staging_maneuvers += 1
                    continue

            for blocked_task in pending:
                _, needed_b, free_b = can_task_fit_on_destination(
                    blocked_task,
                    usage_provider,
                    recalculate_sizes=True,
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
                with ui_lock:
                    completed_count += 1
                emit_log(f"[HD CHEIO] {blocked_task.name}: {note}")
                emit_progress(f"HD destino cheio: {blocked_task.name}", force=True)
            break
    finally:
        cleanup_all_staging_folders(resolved_slots)
        summary.total_transferred_bytes = speed_tracker.total_bytes
        summary.average_speed_mb_s = speed_tracker.average_mb_per_sec()
        summary.elapsed_seconds = speed_tracker.elapsed_seconds()

    return summary
