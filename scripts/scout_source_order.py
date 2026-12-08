"""Deterministic source coverage order, not semantic deduplication or ranking."""

import hashlib
import re
from bisect import bisect_left
from collections import Counter

SOURCE_ORDER_POLICY = "changed_blobs_family_round_robin_v2"
CHANGE_WINDOW_POLICY = "cached_changed_envelope_v2"


def audit_start_line(spec, path, window, *, plan=None):
    """Explicit per-file locations or the unchanged bounded prefix policy."""
    starts = spec.get("source_start_lines", {}).get(path)
    if starts is not None:
        return starts[window]
    return plan["starts"][window] if plan is not None else 1 + window * 120


def changed_envelope_windows(before, after, windows):
    """Prioritize cached-text boundaries within existing slots, not a full diff.

    Linear common-prefix/suffix comparison avoids quadratic diff work. Interior
    changes, deleted text, character-truncated windows and semantic reachability
    are not recovered. In-prefix boundaries reorder exact original windows;
    late boundaries still replace slots. The caller binds immutable identities.
    """
    if type(windows) is not int or not 1 <= windows <= 32:
        raise ValueError("source windows must be 1..32")
    plan = {"policy": CHANGE_WINDOW_POLICY, "starts": [1 + i * 120 for i in range(windows)]}
    if not isinstance(before, str) or not isinstance(after, str):
        return {**plan, "selection": "CACHED_PAIR_UNAVAILABLE"}
    if (len(before) > 512 * 1024 or len(after) > 512 * 1024
            or "\x00" in before or "\x00" in after):
        return {**plan, "selection": "CACHED_PAIR_UNSUPPORTED"}
    try:
        old_bytes, new_bytes = before.encode("utf-8"), after.encode("utf-8")
    except UnicodeEncodeError:
        return {**plan, "selection": "CACHED_PAIR_UNSUPPORTED"}
    if max(len(old_bytes), len(new_bytes)) > 512 * 1024:
        return {**plan, "selection": "CACHED_PAIR_UNSUPPORTED"}
    old, new = before.splitlines(), after.splitlines()
    if old == new:
        return {**plan, "selection": "SAME_LOGICAL_LINES"}
    prefix = 0
    while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < min(len(old), len(new)) - prefix and old[-1 - suffix] == new[-1 - suffix]:
        suffix += 1
    first, last = prefix + 1, len(new) - suffix
    plan.update(
        before_sha256=hashlib.sha256(old_bytes).hexdigest(),
        after_sha256=hashlib.sha256(new_bytes).hexdigest(),
        changed_new_start=first, changed_new_end=last,
        deletion_boundary=last < first,
    )
    if windows == 1 or not new:
        return {**plan, "selection": "PREFIX_ONLY_NO_SLOT" if new else "EMPTY_CURRENT"}
    targets = [first, last] if first <= last else [min(len(new), first)]
    starts = [1]
    for line in targets:
        if any(start <= line < start + 120 for start in starts):
            continue
        if len(starts) == windows:
            break
        start = 1 + ((line - 1) // 120) * 120 if line <= windows * 120 else max(1, line - 30)
        starts.append(start)
    selected = len(starts) > 1
    starts.extend(start for start in plan["starts"][1:] if start not in starts)
    plan.update(starts=starts[:windows], selection="CHANGED_ENVELOPE" if selected else "PREFIX_COVERS_BOUNDARIES")
    return plan


def changed_anchor_windows(before, after, windows):
    """Opt-in shadow planner: unique-line anchors, not semantic/diff completeness.

    Retain the existing envelope planner unchanged. No network or repository
    access. A patience-style increasing anchor chain separates candidate spans;
    repetitive/reordered gaps can include unchanged lines. Greedy line-mass
    coverage is a coverage heuristic, not a defect score or globally optimal
    budget allocation. The prefix remains; at most 256 candidate windows are
    scored. Oversized/ambiguous inputs preserve the disclosed envelope fallback.
    """
    base = changed_envelope_windows(before, after, windows)
    plan = {**base, "policy": "cached_unique_line_anchors_v1"}
    if base["selection"] not in ("CHANGED_ENVELOPE", "PREFIX_COVERS_BOUNDARIES"):
        return plan
    old, new = before.splitlines(), after.splitlines()
    old_counts, new_counts = Counter(old), Counter(new)
    positions = {line: i for i, line in enumerate(new) if new_counts[line] == 1}
    pairs = [(i, positions[line]) for i, line in enumerate(old)
             if old_counts[line] == 1 and line in positions]
    if not pairs:
        return {**plan, "selection": "NO_UNIQUE_ANCHORS_ENVELOPE"}
    tails, tail_ids, parents = [], [], []
    for index, (_, pos) in enumerate(pairs):
        level = bisect_left(tails, pos)
        parents.append(tail_ids[level - 1] if level else -1)
        if level == len(tails):
            tails.append(pos)
            tail_ids.append(index)
        else:
            tails[level], tail_ids[level] = pos, index
    chain, index = [], tail_ids[-1]
    while index != -1:
        chain.append(pairs[index])
        index = parents[index]
    chain.reverse()
    spans, previous = [], (-1, -1)
    for current in [*chain, (len(old), len(new))]:
        left, right = previous[1] + 1, current[1]
        if old[previous[0] + 1:current[0]] != new[left:right]:
            # Deletions only supply a surviving boundary, never the deleted text.
            spans.append((left, right) if left < right else
                         (min(left, len(new) - 1), min(left, len(new) - 1) + 1))
        previous = current
    plan.update(anchor_count=len(chain), candidate_spans=len(spans),
                scope="Candidate new-line spans/boundaries, not complete edit hunks or bug coverage")
    candidates = set(base["starts"])
    line_mask = 0
    for left, right in spans:
        line_mask |= ((1 << (right - left)) - 1) << left
        for origin in (max(0, left - 30), left):
            for pos in range(origin, right, 120):
                candidates.add(pos + 1)
                if len(candidates) > 256:
                    return {**plan, "selection": "CANDIDATE_LIMIT_ENVELOPE"}
    masks = {start: ((1 << min(120, max(0, len(new) - start + 1))) - 1) << (start - 1)
             for start in candidates}
    starts, remaining = [1], line_mask & ~masks[1]
    prefix_starts = {1 + i * 120 for i in range(windows)}
    while len(starts) < windows and remaining:
        options = candidates - set(starts)
        if not options:
            break
        best = min(options, key=lambda start: (
            -(remaining & masks[start]).bit_count(), start not in prefix_starts, start))
        if not remaining & masks[best]:
            break
        starts.append(best)
        remaining &= ~masks[best]
    starts.extend(start for start in base["starts"] if start not in starts)
    return {**plan, "starts": starts[:windows], "selection": "CHANGED_ANCHOR_SPANS",
            "candidate_line_units": line_mask.bit_count(), "uncovered_candidate_line_units": remaining.bit_count()}


def family_round_robin(paths):
    """Keep every variant; interleave naming families within a bounded prefix."""
    families = {}
    for path in paths:
        family = re.sub(r"_[0-9a-f]{20}(?=_(?:kernel|binding)\.cu$)", "_<hash20>", path)
        families.setdefault(family, []).append(path)
    result = []
    depth = 0
    while families:
        active = {}
        for family, members in families.items():
            result.append(members[depth])
            if len(members) > depth + 1:
                active[family] = members
        families = active
        depth += 1
    return result


def changed_first_paths(paths, current_blobs, previous_blobs, limit=512):
    """Prefer changed blobs, without filling the prefix with one naming family."""
    changed = family_round_robin(
        [path for path in paths if current_blobs[path] != previous_blobs.get(path)]
    )[:limit]
    changed_set = set(changed)
    return changed + [path for path in paths if path not in changed_set], changed


def reset_legacy_cursor(paths, cursor, priority):
    """An integer cursor must never resume at another path after reordering.

    Seen keys are authoritative, so a rewind does not repeat admitted packets.
    Keep an alphabetical legacy cursor when the actual order is unchanged.
    Versioned priorities handle their own commit/scope/policy migration.
    """
    return bool(cursor and not priority and family_round_robin(paths) != paths)
