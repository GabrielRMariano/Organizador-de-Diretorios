from collections import deque
import os
import shutil
import stat
import subprocess
import threading
import time
from typing import Callable
import uuid

COPY_CHUNK_BYTES = 4 * 1024 * 1024
CREATE_NO_WINDOW = 0x08000000


class NativeCopyCancelledError(Exception):
    pass


class TransferSpeedTracker:
    def __init__(self, total_expected_bytes: int = 0) -> None:
        self._lock = threading.Lock()
        self._start_time = time.perf_counter()
        self._total_bytes = 0
        self._total_expected_bytes = max(0, int(total_expected_bytes))
        self._window_seconds = 10.0
        self._samples: deque[tuple[float, int]] = deque()

    def set_expected_bytes(self, total_expected_bytes: int) -> None:
        with self._lock:
            self._total_expected_bytes = max(0, int(total_expected_bytes))

    def add_bytes(self, count: int) -> None:
        if count <= 0:
            return
        now = time.perf_counter()
        with self._lock:
            self._total_bytes += count
            self._samples.append((now, count))
            cutoff = now - self._window_seconds
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.popleft()

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    @property
    def total_expected_bytes(self) -> int:
        with self._lock:
            return self._total_expected_bytes

    def elapsed_seconds(self) -> float:
        return max(0.0, time.perf_counter() - self._start_time)

    def _smoothed_bytes_per_sec_unlocked(self, now: float) -> float:
        elapsed = now - self._start_time
        if elapsed <= 0.05 or self._total_bytes <= 0:
            return 0.0
        overall_bps = self._total_bytes / elapsed

        cutoff = now - self._window_seconds
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

        if len(self._samples) >= 2:
            window_span = now - self._samples[0][0]
            if window_span >= 0.6:
                window_bytes = sum(b for _, b in self._samples)
                rolling_bps = window_bytes / window_span
                return 0.7 * rolling_bps + 0.3 * overall_bps
        return overall_bps

    def current_mb_per_sec(self) -> float:
        now = time.perf_counter()
        with self._lock:
            bps = self._smoothed_bytes_per_sec_unlocked(now)
            return bps / (1024.0 * 1024.0)

    def average_mb_per_sec(self) -> float:
        with self._lock:
            elapsed = time.perf_counter() - self._start_time
            if elapsed <= 0.05 or self._total_bytes <= 0:
                return 0.0
            return (self._total_bytes / (1024.0 * 1024.0)) / elapsed

    def estimate_remaining_seconds(self) -> float | None:
        now = time.perf_counter()
        with self._lock:
            if self._total_expected_bytes <= 0:
                return None
            remaining = max(0, self._total_expected_bytes - self._total_bytes)
            if remaining == 0:
                return 0.0
            if (now - self._start_time) < 0.8:
                return None
            bps = self._smoothed_bytes_per_sec_unlocked(now)
            if bps <= 1024.0:
                return None
            return remaining / bps


def force_normal_attributes(long_path: str) -> None:
    try:
        current_mode = os.stat(long_path).st_mode
        os.chmod(long_path, current_mode | stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def unlink_fast(long_path: str) -> None:
    try:
        os.unlink(long_path)
    except PermissionError:
        force_normal_attributes(long_path)
        os.unlink(long_path)


def is_entry_reparse_point(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        if hasattr(entry, "is_junction") and entry.is_junction():
            return True
    except OSError:
        return False
    return False


def native_move_same_volume(lp_src: str, lp_dst: str, overwrite: bool = False) -> bool:
    try:
        if overwrite:
            if os.path.exists(lp_dst):
                force_normal_attributes(lp_dst)
            os.replace(lp_src, lp_dst)
        else:
            if os.path.exists(lp_dst):
                return False
            os.rename(lp_src, lp_dst)
        return True
    except OSError:
        return False


def native_copy_verified(
    lp_src: str,
    lp_dst: str,
    expected_size: int,
    cancel_event: threading.Event | None = None,
    speed_tracker: TransferSpeedTracker | None = None,
    progress_ping: Callable[[], None] | None = None,
) -> None:
    if cancel_event and cancel_event.is_set():
        raise NativeCopyCancelledError("Operação cancelada pelo usuário.")

    dst_parent = os.path.dirname(lp_dst)
    os.makedirs(dst_parent, exist_ok=True)
    temp_name = f"{os.path.basename(lp_dst)}.{uuid.uuid4().hex[:8]}.part_orgtmp"
    lp_temp = os.path.join(dst_parent, temp_name)

    try:
        with open(lp_src, "rb") as reader, open(lp_temp, "wb") as writer:
            while True:
                if cancel_event and cancel_event.is_set():
                    raise NativeCopyCancelledError("Operação cancelada pelo usuário.")
                chunk = reader.read(COPY_CHUNK_BYTES)
                if not chunk:
                    break
                writer.write(chunk)
                if speed_tracker is not None:
                    speed_tracker.add_bytes(len(chunk))
                if progress_ping is not None:
                    progress_ping()
            writer.flush()
            os.fsync(writer.fileno())

        try:
            shutil.copystat(lp_src, lp_temp)
        except OSError:
            pass

        temp_size = os.stat(lp_temp).st_size
        if temp_size != expected_size:
            raise IOError(
                f"Tamanho divergente após cópia ({temp_size} != {expected_size})"
            )

        if os.path.exists(lp_dst):
            force_normal_attributes(lp_dst)
        os.replace(lp_temp, lp_dst)
    except Exception:
        if os.path.exists(lp_temp):
            try:
                unlink_fast(lp_temp)
            except OSError:
                pass
        raise


def get_robocopy_executable() -> str:
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = os.path.join(sys_root, "System32", "robocopy.exe")
    if os.path.isfile(candidate):
        return candidate
    return "robocopy"


def normalize_robocopy_dir_arg(path: str) -> str:
    clean = path
    if clean.startswith("\\\\?\\UNC\\"):
        clean = "\\\\" + clean[8:]
    elif clean.startswith("\\\\?\\"):
        clean = clean[4:]
    clean = os.path.abspath(clean)
    if len(clean) > 3 and clean.endswith("\\"):
        clean = clean.rstrip("\\")
    return clean


def _invoke_robocopy_process(
    cmd: list[str],
    cancel_event: threading.Event | None,
    progress_ping: Callable[[], None] | None,
) -> tuple[int, str]:
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="oem",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                output = ""
                if proc.stdout:
                    try:
                        output = proc.stdout.read()
                    except Exception:
                        output = ""
                return int(rc), output.strip()

            if cancel_event and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise NativeCopyCancelledError("Operação cancelada pelo usuário.")

            if progress_ping is not None:
                progress_ping()
            time.sleep(0.20)
    finally:
        if proc.stdout:
            try:
                proc.stdout.close()
            except Exception:
                pass


def run_robocopy_directory_move(
    src_dir: str,
    dst_dir: str,
    cancel_event: threading.Event | None = None,
    progress_ping: Callable[[], None] | None = None,
) -> tuple[int, str]:
    robocopy_bin = get_robocopy_executable()
    clean_src = normalize_robocopy_dir_arg(src_dir)
    clean_dst = normalize_robocopy_dir_arg(dst_dir)

    primary_cmd = [
        robocopy_bin,
        clean_src,
        clean_dst,
        "/E",
        "/MOVE",
        "/J",
        "/COPY:DAT",
        "/DCOPY:DA",
        "/XO",
        "/XJ",
        "/MT:8",
        "/R:2",
        "/W:1",
        "/NP",
        "/NFL",
        "/NDL",
        "/NJH",
        "/NJS",
    ]
    rc, out = _invoke_robocopy_process(primary_cmd, cancel_event, progress_ping)
    if rc == 16 and os.path.isdir(clean_src):
        fallback_cmd = [flag for flag in primary_cmd if flag != "/J"]
        rc, out = _invoke_robocopy_process(fallback_cmd, cancel_event, progress_ping)
    return rc, out
