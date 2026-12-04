from dataclasses import dataclass, field
import hashlib
import os
import shutil
import stat
import threading
import uuid
from typing import Callable
from organizador.classifier import classify_entry
from organizador.config import BACKUP_SLOTS, is_ignored_entry

COPY_BUFFER_SIZE = 4 * 1024 * 1024
MIN_FREE_SPACE_MARGIN = 16 * 1024 * 1024
MTIME_TOLERANCE_SECONDS = 0.01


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


@dataclass
class ScanSummary:
    tasks: list[MoveTask] = field(default_factory=list)
    already_organized_count: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class TaskExecutionResult:
    task: MoveTask
    action_taken: str
    moved_files: int = 0
    overwritten_newer_files: int = 0
    kept_newer_dest_files: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class ExecutionSummary:
    results: list[TaskExecutionResult] = field(default_factory=list)
    cancelled: bool = False

    @property
    def total_succeeded(self) -> int:
        return sum(1 for r in self.results if not r.errors)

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


def same_filesystem(long_path_a: str, long_path_b: str) -> bool:
    try:
        dev_a = os.stat(long_path_a).st_dev
        dev_b = os.stat(long_path_b).st_dev
        return dev_a != 0 and dev_a == dev_b
    except OSError:
        return False


def ensure_sufficient_disk_space(lp_dst_dir: str, required_bytes: int) -> None:
    try:
        usage = shutil.disk_usage(from_long_path(lp_dst_dir))
    except OSError:
        return
    if usage.free < required_bytes + MIN_FREE_SPACE_MARGIN:
        free_mb = usage.free / (1024 * 1024)
        need_mb = required_bytes / (1024 * 1024)
        raise IOError(
            f"Espaço livre insuficiente no destino "
            f"(necessário: {need_mb:.1f} MB, disponível: {free_mb:.1f} MB)"
        )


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


def scan_organization_plan(slot_paths: dict[str, str]) -> ScanSummary:
    summary = ScanSummary()
    validation_errors = validate_slot_paths(slot_paths)
    if validation_errors:
        summary.errors.extend(validation_errors)
        return summary

    slot_root_set = {
        os.path.normcase(os.path.abspath(slot_paths[slot]))
        for slot in BACKUP_SLOTS
    }

    planned_destinations: set[str] = set()

    for source_slot in BACKUP_SLOTS:
        source_root = os.path.abspath(slot_paths[source_slot])
        long_source_root = to_long_path(source_root)
        try:
            entries = sorted(
                list(os.scandir(long_source_root)),
                key=lambda item: item.name.lower(),
            )
        except OSError as exc:
            summary.errors.append(f"Erro ao ler {source_slot} ({source_root}): {exc}")
            continue

        for entry in entries:
            normal_entry_path = os.path.join(source_root, entry.name)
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
            if target_slot == source_slot:
                summary.already_organized_count += 1
                continue

            target_root = os.path.abspath(slot_paths[target_slot])
            target_path = os.path.join(target_root, entry.name)
            normalized_target = os.path.normcase(os.path.abspath(target_path))
            dest_exists = os.path.exists(to_long_path(target_path)) or (
                normalized_target in planned_destinations
            )
            planned_destinations.add(normalized_target)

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
                )
            )

    return summary


def copy_file_verified(
    lp_src: str,
    lp_dst: str,
    cancel_event: threading.Event | None = None,
) -> None:
    dst_parent = os.path.dirname(lp_dst)
    os.makedirs(dst_parent, exist_ok=True)
    src_stat = os.stat(lp_src)
    ensure_sufficient_disk_space(dst_parent, src_stat.st_size)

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


def should_source_replace_destination(src_stat: os.stat_result, dst_stat: os.stat_result) -> bool:
    if dst_stat.st_size == 0 and src_stat.st_size > 0:
        return True
    if src_stat.st_size == 0 and dst_stat.st_size > 0:
        return False
    if abs(src_stat.st_mtime - dst_stat.st_mtime) <= MTIME_TOLERANCE_SECONDS:
        return src_stat.st_size > dst_stat.st_size
    return src_stat.st_mtime > dst_stat.st_mtime + MTIME_TOLERANCE_SECONDS


def move_or_merge_single_file(
    lp_src: str,
    lp_dst: str,
    result: TaskExecutionResult,
    cancel_event: threading.Event | None = None,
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
        if same_filesystem(src_parent, dst_parent):
            try:
                os.replace(lp_src, lp_dst)
                result.moved_files += 1
                return
            except OSError:
                pass
        copy_file_verified(lp_src, lp_dst, cancel_event)
        remove_file_safely(lp_src)
        result.moved_files += 1
        return

    src_stat = os.stat(lp_src)
    dst_stat = os.stat(lp_dst)

    if should_source_replace_destination(src_stat, dst_stat):
        src_parent = os.path.dirname(lp_src)
        if same_filesystem(src_parent, dst_parent):
            try:
                clear_readonly(lp_dst)
                os.replace(lp_src, lp_dst)
                result.overwritten_newer_files += 1
                return
            except OSError:
                pass
        copy_file_verified(lp_src, lp_dst, cancel_event)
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
) -> None:
    dst_exists = os.path.exists(lp_dst_dir)
    if dst_exists and not os.path.isdir(lp_dst_dir):
        raise NotADirectoryError(
            f"O destino já existe como arquivo: {from_long_path(lp_dst_dir)}"
        )

    dst_parent = os.path.dirname(lp_dst_dir)
    os.makedirs(dst_parent, exist_ok=True)

    if not dst_exists and same_filesystem(os.path.dirname(lp_src_dir), dst_parent):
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
                )
            except OperationCancelledError:
                return
            except Exception as exc:
                result.errors.append(
                    f"Falha em {from_long_path(lp_src_file)}: {exc}"
                )

    if not (cancel_event and cancel_event.is_set()):
        cleanup_empty_directories(lp_src_dir)


def execute_organization_plan(
    tasks: list[MoveTask],
    progress_callback: Callable[[int, int, str], None] | None = None,
    log_callback: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> ExecutionSummary:
    summary = ExecutionSummary()
    total_tasks = len(tasks)

    for index, task in enumerate(tasks, start=1):
        if cancel_event and cancel_event.is_set():
            summary.cancelled = True
            if log_callback:
                log_callback("Operação cancelada pelo usuário.")
            break

        lp_src = to_long_path(task.source_path)
        lp_dst = to_long_path(task.target_path)

        if not os.path.exists(lp_src):
            missing_result = TaskExecutionResult(
                task=task,
                action_taken="Ignorado",
                errors=[f"Origem não encontrada: {task.source_path}"],
            )
            summary.results.append(missing_result)
            if log_callback:
                log_callback(f"[ERRO] Origem não encontrada: {task.source_path}")
            continue

        dest_exists_now = os.path.exists(lp_dst)
        action_label = "Mesclado" if dest_exists_now else "Movido"
        result = TaskExecutionResult(task=task, action_taken=action_label)

        def on_detail(current_file: str, idx: int = index, item_name: str = task.name) -> None:
            if progress_callback:
                progress_callback(idx - 1, total_tasks, f"{item_name} -> {current_file}")

        if progress_callback:
            progress_callback(
                index - 1,
                total_tasks,
                f"{task.name} ({task.source_slot} -> {task.target_slot})",
            )

        try:
            if task.is_dir:
                move_or_merge_directory(
                    lp_src,
                    lp_dst,
                    result,
                    cancel_event,
                    on_detail,
                )
            else:
                move_or_merge_single_file(lp_src, lp_dst, result, cancel_event)
        except OperationCancelledError:
            summary.cancelled = True
            summary.results.append(result)
            if log_callback:
                log_callback(f"[CANCELADO] Interrompido durante {task.name}.")
            break
        except Exception as exc:
            result.errors.append(str(exc))

        if cancel_event and cancel_event.is_set():
            summary.cancelled = True
            summary.results.append(result)
            if log_callback:
                log_callback(f"[CANCELADO] Interrompido durante {task.name}.")
            break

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
            progress_callback(index, total_tasks, f"Concluído: {task.name}")

    return summary
