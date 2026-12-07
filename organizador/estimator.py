from dataclasses import dataclass
import os
import time
import uuid
from organizador.config import BACKUP_SLOTS
from organizador.fast_io import native_copy_verified, unlink_fast
from organizador.mover import (
    ScanSummary,
    get_slot_hardware_key,
    query_disk_usage,
    to_long_path,
)

DEFAULT_REFERENCE_SPEED_MB_S = 115.0
PER_FILE_METADATA_OVERHEAD_SEC = 0.00065
BENCHMARK_MIN_FREE_BYTES = 96 * 1024 * 1024


@dataclass
class TimeEstimate:
    total_bytes_to_copy: int
    total_files: int
    reference_speed_mb_s: float
    parallel_factor: float
    estimated_seconds: float
    used_measured_speed: bool


@dataclass
class DiskBenchmarkResult:
    measured_mb_s: float
    source_slot: str
    target_slot: str
    sample_mb: int


def compute_parallel_factor(
    scan: ScanSummary,
    slot_paths: dict[str, str],
) -> float:
    active_pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for task in scan.tasks:
        if task.bytes_to_copy <= 0:
            continue
        src_k = get_slot_hardware_key(task.source_slot, slot_paths)
        dst_k = get_slot_hardware_key(task.target_slot, slot_paths)
        if src_k == dst_k:
            continue
        pair = (src_k, dst_k)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            active_pairs.append(pair)

    for i, (s1, d1) in enumerate(active_pairs):
        set1 = {s1, d1}
        for s2, d2 in active_pairs[i + 1 :]:
            if not (set1 & {s2, d2}):
                return 1.55
    return 1.0


def estimate_plan_duration(
    scan: ScanSummary,
    slot_paths: dict[str, str],
    measured_mb_s: float | None = None,
) -> TimeEstimate:
    total_copy_bytes = sum(max(0, t.bytes_to_copy) for t in scan.tasks)
    total_files = sum(max(1, t.file_count) for t in scan.tasks)

    used_measured = measured_mb_s is not None and measured_mb_s > 1.0
    ref_speed = float(measured_mb_s) if used_measured else DEFAULT_REFERENCE_SPEED_MB_S
    parallel_factor = compute_parallel_factor(scan, slot_paths)

    bytes_per_sec = ref_speed * 1024.0 * 1024.0 * parallel_factor
    transfer_seconds = (total_copy_bytes / bytes_per_sec) if bytes_per_sec > 0 else 0.0
    metadata_seconds = total_files * PER_FILE_METADATA_OVERHEAD_SEC
    total_seconds = transfer_seconds + metadata_seconds

    return TimeEstimate(
        total_bytes_to_copy=total_copy_bytes,
        total_files=total_files,
        reference_speed_mb_s=ref_speed,
        parallel_factor=parallel_factor,
        estimated_seconds=total_seconds,
        used_measured_speed=used_measured,
    )


def select_benchmark_pair(slot_paths: dict[str, str]) -> tuple[str, str]:
    valid_slots: list[tuple[str, str, str]] = []
    for slot in BACKUP_SLOTS:
        raw = slot_paths.get(slot, "").strip()
        if not raw or not os.path.isdir(to_long_path(raw)):
            continue
        try:
            _, _, free_b = query_disk_usage(raw)
        except OSError:
            continue
        if free_b >= BENCHMARK_MIN_FREE_BYTES:
            hw_key = get_slot_hardware_key(slot, slot_paths)
            valid_slots.append((slot, os.path.abspath(raw), hw_key))

    if not valid_slots:
        raise IOError(
            "Nenhum disco válido com ao menos 96 MB livres para realizar o teste de velocidade."
        )

    first_slot, _, first_hw = valid_slots[0]
    for other_slot, _, other_hw in valid_slots[1:]:
        if other_hw != first_hw:
            return first_slot, other_slot

    if len(valid_slots) >= 2:
        return valid_slots[0][0], valid_slots[1][0]
    return first_slot, first_slot


def benchmark_configured_disks(
    slot_paths: dict[str, str],
    sample_mb: int = 16,
) -> DiskBenchmarkResult:
    src_slot, dst_slot = select_benchmark_pair(slot_paths)
    src_root = os.path.abspath(slot_paths[src_slot])
    dst_root = os.path.abspath(slot_paths[dst_slot])

    token = uuid.uuid4().hex[:8]
    lp_src = to_long_path(
        os.path.join(src_root, f".organiza_speedtest_src_{token}.part_orgtmp")
    )
    lp_dst = to_long_path(
        os.path.join(dst_root, f".organiza_speedtest_dst_{token}.part_orgtmp")
    )
    sample_bytes = max(8, sample_mb) * 1024 * 1024
    pattern = os.urandom(1024 * 1024)

    try:
        with open(lp_src, "wb") as writer:
            for _ in range(max(8, sample_mb)):
                writer.write(pattern)
            writer.flush()
            os.fsync(writer.fileno())

        t0 = time.perf_counter()
        native_copy_verified(
            lp_src=lp_src,
            lp_dst=lp_dst,
            expected_size=sample_bytes,
        )
        elapsed = max(0.005, time.perf_counter() - t0)
        measured_mb_s = (sample_bytes / (1024.0 * 1024.0)) / elapsed

        return DiskBenchmarkResult(
            measured_mb_s=measured_mb_s,
            source_slot=src_slot,
            target_slot=dst_slot,
            sample_mb=max(8, sample_mb),
        )
    finally:
        for path in (lp_src, lp_dst):
            if os.path.exists(path):
                try:
                    unlink_fast(path)
                except OSError:
                    pass
