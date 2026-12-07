from dataclasses import dataclass, field
from organizador.classifier import is_in_numbered_range
from organizador.config import (
    BACKUP_SLOTS,
    FALLBACK_SLOT,
    MAX_MACHINE_NUMBER,
    MIN_MACHINE_NUMBER,
)


@dataclass
class DiscoveredBackupItem:
    name: str
    is_dir: bool
    machine_number: int | None
    source_slot: str
    source_path: str
    size_bytes: int
    file_count: int
    from_staging: bool = False


@dataclass
class ProportionalPlan:
    machine_to_slot: dict[int, str] = field(default_factory=dict)
    slot_ranges: dict[str, str] = field(default_factory=dict)
    slot_target_bytes: dict[str, int] = field(default_factory=dict)
    slot_assigned_bytes: dict[str, int] = field(default_factory=dict)


def _compute_numbered_targets(
    slot_budgets: dict[str, int],
    total_numbered_bytes: int,
    unnumbered_bytes_on_fallback: int,
) -> dict[str, float]:
    safe_budgets = {
        slot: float(max(slot_budgets.get(slot, 0), 1))
        for slot in BACKUP_SLOTS
    }
    total_budget = sum(safe_budgets.values())
    total_payload = float(total_numbered_bytes + unnumbered_bytes_on_fallback)

    if total_numbered_bytes <= 0:
        return {slot: 0.0 for slot in BACKUP_SLOTS}

    raw_total_targets = {
        slot: total_payload * (safe_budgets[slot] / total_budget)
        for slot in BACKUP_SLOTS
    }

    fallback_numbered = max(
        0.0,
        raw_total_targets[FALLBACK_SLOT] - float(unnumbered_bytes_on_fallback),
    )
    fallback_max_numbered = max(
        0.0,
        safe_budgets[FALLBACK_SLOT] - float(unnumbered_bytes_on_fallback),
    )
    fallback_numbered = min(fallback_numbered, fallback_max_numbered)

    remaining_numbered = max(0.0, float(total_numbered_bytes) - fallback_numbered)
    other_slots = [s for s in BACKUP_SLOTS if s != FALLBACK_SLOT]
    other_budget_sum = sum(safe_budgets[s] for s in other_slots)

    targets: dict[str, float] = {}
    for slot in other_slots:
        targets[slot] = remaining_numbered * (safe_budgets[slot] / other_budget_sum)
    targets[FALLBACK_SLOT] = fallback_numbered
    return targets


def _format_contiguous_slot_ranges(
    ordered_machines: list[int],
    cuts: list[int],
) -> dict[str, str]:
    num_slots = len(BACKUP_SLOTS)
    if not ordered_machines:
        step = MAX_MACHINE_NUMBER // num_slots
        ranges: dict[str, str] = {}
        for idx, slot in enumerate(BACKUP_SLOTS):
            low = idx * step + 1
            high = MAX_MACHINE_NUMBER if idx == num_slots - 1 else (idx + 1) * step
            suffix = " + Não numerados" if slot == FALLBACK_SLOT else ""
            ranges[slot] = f"Máquinas {low} a {high}{suffix}"
        return ranges

    slot_slices: list[list[int]] = []
    for idx in range(num_slots):
        start_i = cuts[idx]
        end_i = cuts[idx + 1]
        slot_slices.append(ordered_machines[start_i:end_i])

    boundaries: list[tuple[int | None, int | None]] = []
    current_floor = MIN_MACHINE_NUMBER

    for idx in range(num_slots):
        group = slot_slices[idx]
        is_last = idx == num_slots - 1
        if not group:
            if is_last and current_floor <= MAX_MACHINE_NUMBER:
                boundaries.append((current_floor, MAX_MACHINE_NUMBER))
            else:
                boundaries.append((None, None))
            continue

        low = current_floor if current_floor <= group[0] else group[0]
        if is_last:
            high = max(MAX_MACHINE_NUMBER, group[-1])
        else:
            high = group[-1]
            for next_idx in range(idx + 1, num_slots):
                if slot_slices[next_idx]:
                    high = slot_slices[next_idx][0] - 1
                    break
        boundaries.append((low, high))
        current_floor = high + 1

    last_non_empty = -1
    for idx in range(num_slots - 1, -1, -1):
        if boundaries[idx][0] is not None:
            last_non_empty = idx
            break
    if last_non_empty != -1 and last_non_empty < num_slots - 1:
        low_prev, high_prev = boundaries[last_non_empty]
        assert low_prev is not None and high_prev is not None
        if high_prev < MAX_MACHINE_NUMBER:
            boundaries[last_non_empty] = (low_prev, MAX_MACHINE_NUMBER)

    ranges = {}
    for idx, slot in enumerate(BACKUP_SLOTS):
        low, high = boundaries[idx]
        is_fallback = slot == FALLBACK_SLOT
        if low is None or high is None:
            ranges[slot] = "Somente Não numerados" if is_fallback else "Sem máquinas atribuídas"
        else:
            extra = " + Não numerados" if is_fallback else ""
            ranges[slot] = f"Máquinas {low} a {high}{extra}"
    return ranges


def compute_proportional_plan(
    items: list[DiscoveredBackupItem],
    slot_available_budgets: dict[str, int],
) -> ProportionalPlan:
    plan = ProportionalPlan()
    num_slots = len(BACKUP_SLOTS)

    machine_groups: dict[int, dict[str, int]] = {}
    machine_stay_bytes: dict[int, dict[str, int]] = {}
    unnumbered_groups: dict[str, int] = {}

    for item in items:
        key_name = item.name.strip().lower()
        if is_in_numbered_range(item.machine_number):
            assert item.machine_number is not None
            m_num = item.machine_number
            by_name = machine_groups.setdefault(m_num, {})
            if item.size_bytes > by_name.get(key_name, 0):
                by_name[key_name] = item.size_bytes

            if not item.from_staging:
                stay_map = machine_stay_bytes.setdefault(m_num, {})
                stay_map[item.source_slot] = stay_map.get(item.source_slot, 0) + item.size_bytes
        else:
            if item.size_bytes > unnumbered_groups.get(key_name, 0):
                unnumbered_groups[key_name] = item.size_bytes

    ordered_machines = sorted(machine_groups.keys())
    weights = [sum(machine_groups[m].values()) for m in ordered_machines]
    total_numbered_bytes = sum(weights)
    unnumbered_total_bytes = sum(unnumbered_groups.values())

    numbered_targets = _compute_numbered_targets(
        slot_available_budgets,
        total_numbered_bytes,
        unnumbered_total_bytes,
    )

    for slot in BACKUP_SLOTS:
        extra = unnumbered_total_bytes if slot == FALLBACK_SLOT else 0
        plan.slot_target_bytes[slot] = int(round(numbered_targets[slot])) + extra

    count_m = len(ordered_machines)
    if count_m == 0:
        plan.slot_ranges = _format_contiguous_slot_ranges([], [0] * (num_slots + 1))
        for slot in BACKUP_SLOTS:
            plan.slot_assigned_bytes[slot] = unnumbered_total_bytes if slot == FALLBACK_SLOT else 0
        return plan

    prefix_weights = [0] * (count_m + 1)
    for idx, w in enumerate(weights):
        prefix_weights[idx + 1] = prefix_weights[idx] + w

    prefix_stay: dict[str, list[int]] = {
        slot: [0] * (count_m + 1) for slot in BACKUP_SLOTS
    }
    for idx, m_num in enumerate(ordered_machines):
        stay_for_m = machine_stay_bytes.get(m_num, {})
        for slot in BACKUP_SLOTS:
            prefix_stay[slot][idx + 1] = prefix_stay[slot][idx] + stay_for_m.get(slot, 0)

    effective_numbered_caps: dict[str, float] = {}
    for slot in BACKUP_SLOTS:
        raw_cap = float(max(slot_available_budgets.get(slot, 0), 1))
        if slot == FALLBACK_SLOT:
            raw_cap = max(0.0, raw_cap - float(unnumbered_total_bytes))
        effective_numbered_caps[slot] = raw_cap

    total_scale = float(max(total_numbered_bytes, 1))

    def segment_cost(slot_idx: int, start_i: int, end_i: int) -> float:
        slot = BACKUP_SLOTS[slot_idx]
        seg_w = float(prefix_weights[end_i] - prefix_weights[start_i])
        target_w = numbered_targets[slot]
        cap_w = effective_numbered_caps[slot]
        denom = max(cap_w, target_w, 1.0)

        diff_ratio = (seg_w - target_w) / denom
        cost = diff_ratio * diff_ratio

        if seg_w > cap_w:
            overflow_ratio = (seg_w - cap_w) / max(cap_w, 1.0)
            cost += 1e8 + 1e10 * (overflow_ratio * overflow_ratio)

        already_here = float(prefix_stay[slot][end_i] - prefix_stay[slot][start_i])
        bytes_to_move = max(0.0, seg_w - already_here)
        cost += 1e-4 * (bytes_to_move / total_scale)
        return cost

    inf = float("inf")
    dp = [[inf] * (count_m + 1) for _ in range(num_slots + 1)]
    parent = [[0] * (count_m + 1) for _ in range(num_slots + 1)]
    dp[0][0] = 0.0

    for k in range(1, num_slots + 1):
        prev_row = dp[k - 1]
        cur_row = dp[k]
        cur_parent = parent[k]
        slot_idx = k - 1
        for j in range(count_m + 1):
            best_val = inf
            best_i = 0
            for i in range(j + 1):
                prev_cost = prev_row[i]
                if prev_cost >= best_val:
                    continue
                total_c = prev_cost + segment_cost(slot_idx, i, j)
                if total_c < best_val:
                    best_val = total_c
                    best_i = i
            cur_row[j] = best_val
            cur_parent[j] = best_i

    cuts = [0] * (num_slots + 1)
    cuts[num_slots] = count_m
    cursor = count_m
    for k in range(num_slots, 0, -1):
        cursor = parent[k][cursor]
        cuts[k - 1] = cursor

    for slot_idx, slot in enumerate(BACKUP_SLOTS):
        s_i = cuts[slot_idx]
        e_i = cuts[slot_idx + 1]
        assigned_w = prefix_weights[e_i] - prefix_weights[s_i]
        if slot == FALLBACK_SLOT:
            assigned_w += unnumbered_total_bytes
        plan.slot_assigned_bytes[slot] = assigned_w
        for m_num in ordered_machines[s_i:e_i]:
            plan.machine_to_slot[m_num] = slot

    plan.slot_ranges = _format_contiguous_slot_ranges(ordered_machines, cuts)
    return plan


def resolve_target_slot_for_item(
    machine_number: int | None,
    plan: ProportionalPlan,
) -> str:
    if is_in_numbered_range(machine_number):
        assert machine_number is not None
        return plan.machine_to_slot.get(machine_number, FALLBACK_SLOT)
    return FALLBACK_SLOT
