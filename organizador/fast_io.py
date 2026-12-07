import ctypes
from ctypes import wintypes
import os
import threading
import time
from typing import Callable
import uuid

COPY_FILE_NO_BUFFERING = 0x00001000
MOVEFILE_REPLACE_EXISTING = 0x00000001
MOVEFILE_WRITE_THROUGH = 0x00000008
FILE_ATTRIBUTE_NORMAL = 0x00000080
PROGRESS_CONTINUE = 0
PROGRESS_CANCEL = 1

UNBUFFERED_THRESHOLD_BYTES = 8 * 1024 * 1024
CALLBACK_THRESHOLD_BYTES = 16 * 1024 * 1024
SMALL_FILE_BATCH_THRESHOLD_BYTES = 512 * 1024
SMALL_FILE_WORKERS = 4

PROGRESS_ROUTINE = ctypes.WINFUNCTYPE(
    wintypes.DWORD,
    ctypes.c_longlong,
    ctypes.c_longlong,
    ctypes.c_longlong,
    ctypes.c_longlong,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
    wintypes.HANDLE,
    wintypes.LPVOID,
)
NULL_PROGRESS_ROUTINE = PROGRESS_ROUTINE()

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CopyFileExW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    PROGRESS_ROUTINE,
    wintypes.LPVOID,
    ctypes.POINTER(wintypes.BOOL),
    wintypes.DWORD,
]
_kernel32.CopyFileExW.restype = wintypes.BOOL

_kernel32.MoveFileExW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
]
_kernel32.MoveFileExW.restype = wintypes.BOOL

_kernel32.SetFileAttributesW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
]
_kernel32.SetFileAttributesW.restype = wintypes.BOOL


class NativeCopyCancelledError(Exception):
    pass


class TransferSpeedTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._start_time = time.perf_counter()
        self._total_bytes = 0

    def add_bytes(self, count: int) -> None:
        if count <= 0:
            return
        with self._lock:
            self._total_bytes += count

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    def current_mb_per_sec(self) -> float:
        with self._lock:
            elapsed = time.perf_counter() - self._start_time
            if elapsed <= 0.05 or self._total_bytes <= 0:
                return 0.0
            return (self._total_bytes / (1024.0 * 1024.0)) / elapsed


def force_normal_attributes(long_path: str) -> None:
    _kernel32.SetFileAttributesW(long_path, FILE_ATTRIBUTE_NORMAL)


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


def native_atomic_replace(lp_temp: str, lp_dst: str) -> None:
    flags = MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
    if _kernel32.MoveFileExW(lp_temp, lp_dst, flags):
        return
    force_normal_attributes(lp_dst)
    if _kernel32.MoveFileExW(lp_temp, lp_dst, flags):
        return
    err_code = ctypes.get_last_error()
    raise OSError(err_code, f"MoveFileExW falhou ao substituir destino (erro {err_code})")


def native_move_same_volume(lp_src: str, lp_dst: str, overwrite: bool = False) -> bool:
    flags = MOVEFILE_REPLACE_EXISTING if overwrite else 0
    if _kernel32.MoveFileExW(lp_src, lp_dst, flags):
        return True
    if overwrite:
        force_normal_attributes(lp_dst)
        if _kernel32.MoveFileExW(lp_src, lp_dst, flags):
            return True
    return False


def native_copy_verified(
    lp_src: str,
    lp_dst: str,
    expected_size: int,
    cancel_event: threading.Event | None = None,
    speed_tracker: TransferSpeedTracker | None = None,
    progress_ping: threading.Event | Callable | None = None,
) -> None:
    if cancel_event and cancel_event.is_set():
        raise NativeCopyCancelledError("Operação cancelada pelo usuário.")

    dst_parent = os.path.dirname(lp_dst)
    temp_name = f"{os.path.basename(lp_dst)}.{uuid.uuid4().hex[:8]}.part_orgtmp"
    lp_temp = os.path.join(dst_parent, temp_name)

    cancel_flag = wintypes.BOOL(0)
    copy_flags = (
        COPY_FILE_NO_BUFFERING
        if expected_size >= UNBUFFERED_THRESHOLD_BYTES
        else 0
    )

    last_reported = [0]
    use_callback = expected_size >= CALLBACK_THRESHOLD_BYTES and (
        cancel_event is not None or speed_tracker is not None or progress_ping is not None
    )

    def _on_chunk(
        total_size: int,
        total_transferred: int,
        _stream_size: int,
        _stream_transferred: int,
        _stream_num: int,
        _reason: int,
        _hsrc: int,
        _hdst: int,
        _data: int,
    ) -> int:
        if cancel_event and cancel_event.is_set():
            return PROGRESS_CANCEL
        delta = int(total_transferred) - last_reported[0]
        if delta > 0:
            last_reported[0] = int(total_transferred)
            if speed_tracker is not None:
                speed_tracker.add_bytes(delta)
            if callable(progress_ping):
                progress_ping()
        return PROGRESS_CONTINUE

    cb_ref = PROGRESS_ROUTINE(_on_chunk) if use_callback else NULL_PROGRESS_ROUTINE

    try:
        ok = bool(
            _kernel32.CopyFileExW(
                lp_src,
                lp_temp,
                cb_ref,
                None,
                ctypes.byref(cancel_flag),
                copy_flags,
            )
        )
        if not ok:
            err_code = ctypes.get_last_error()
            if cancel_event and cancel_event.is_set():
                raise NativeCopyCancelledError("Operação cancelada pelo usuário.")
            if copy_flags != 0:
                last_reported[0] = 0
                ok = bool(
                    _kernel32.CopyFileExW(
                        lp_src,
                        lp_temp,
                        cb_ref,
                        None,
                        ctypes.byref(cancel_flag),
                        0,
                    )
                )
                if not ok:
                    err_code = ctypes.get_last_error()
                    if cancel_event and cancel_event.is_set():
                        raise NativeCopyCancelledError("Operação cancelada pelo usuário.")
                    raise OSError(err_code, f"CopyFileExW falhou (código {err_code})")
            else:
                raise OSError(err_code, f"CopyFileExW falhou (código {err_code})")

        if not use_callback and speed_tracker is not None and expected_size > 0:
            speed_tracker.add_bytes(expected_size)

        temp_size = os.stat(lp_temp).st_size
        if temp_size != expected_size:
            raise IOError(
                f"Tamanho divergente após cópia ({temp_size} != {expected_size})"
            )

        native_atomic_replace(lp_temp, lp_dst)
    except Exception:
        if os.path.exists(lp_temp):
            try:
                unlink_fast(lp_temp)
            except OSError:
                pass
        raise
