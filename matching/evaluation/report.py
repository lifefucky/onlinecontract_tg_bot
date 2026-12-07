"""Replay two thresholds against independent human labels."""

from __future__ import annotations

import math
from collections import Counter
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from matching.evaluation.judge import Verdict, confirms_match
from matching.evaluation.policy import Thresholds


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    snapshot_id: str
    line: int
    fit: bool
    sku_ids: list[str]
    group: str | None = None

    @model_validator(mode="after")
    def validate_label(self) -> Self:
        if self.line < 1 or (not self.fit and self.sku_ids):
            raise ValueError("a 1-based line and consistent SKU labels are required")
        return self


def upper_error_bound(errors: int, total: int, alpha: float = 0.05) -> float | None:
    if not total:
        return None
    if errors == 0:
        return -math.expm1(math.log(alpha) / total)
    if errors == total:
        return 1.0
    terms = [math.lgamma(total + 1) - math.lgamma(k + 1) - math.lgamma(total - k + 1)
             for k in range(errors + 1)]
    lower, upper = errors / total, 1.0
    for _ in range(45):
        mid = (lower + upper) / 2
        logs = [value + k * math.log(mid) + (total - k) * math.log1p(-mid) for k, value in enumerate(terms)]
        peak = max(logs)
        cdf = math.exp(peak) * math.fsum(math.exp(value - peak) for value in logs)
        if cdf > alpha:
            lower = mid
        else:
            upper = mid
    return upper


def ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def replay(
    snapshots: list[dict], labels: dict[tuple[str, int], Label],
    judgements: dict[tuple[str, int], tuple[str, Verdict | None]], thresholds: Thresholds,
) -> dict:
    counts: Counter = Counter()
    requests = set()
    auto_groups: dict[str, list[bool]] = {}
    for snapshot in snapshots:
        if snapshot["status"] != "ok":
            counts["fetch_error"] += 1
            continue
        procedure_fit = procedure_accepted = procedure_hit = False
        complete = bool(snapshot["lines"])
        for line_num, line in enumerate(snapshot["lines"], 1):
            key = snapshot["id"], line_num
            label = labels.get(key)
            route = thresholds.route(line)
            selected = None
            counts[route] += 1
            if route == "auto":
                selected = line["candidates"][0]["id"]
                if label is not None:
                    # Several rows from one related group constitute one test unit.
                    group = label.group or f"procedure:{snapshot['procedure_id']}"
                    auto_groups.setdefault(group, []).append(selected in label.sku_ids)
            elif route == "judge":
                cache_key, verdict = judgements[key]
                requests.add(cache_key)
                if verdict is None:
                    counts["pending"] += 1
                elif confirms_match(line, verdict):
                    selected = verdict.candidate_id
                elif verdict.sku_fit != "conflict":
                    counts["review"] += 1
            procedure_accepted |= selected is not None
            if label is None:
                complete = False
                counts["unlabelled"] += 1
                continue
            counts["labelled"] += 1
            if label.fit:
                procedure_fit = True
                counts["relevant"] += 1
                if route == "drop":
                    counts["gray_loss" if line.get("candidates") else "retrieval_loss"] += 1
                if not any(item["id"] in label.sku_ids for item in line.get("candidates", [])):
                    counts["missing_compatible_sku"] += 1
            if selected is not None:
                counts["accepted"] += 1
                if selected in label.sku_ids:
                    counts["correct"] += 1
                    procedure_hit = True
            if route == "auto":
                counts["labelled_auto"] += 1
                counts["wrong_auto"] += selected not in label.sku_ids
        if not complete:
            counts["incomplete_procedures"] += 1
            continue
        counts["relevant_procedures"] += procedure_fit
        counts["accepted_procedures"] += procedure_accepted
        counts["correct_procedures"] += procedure_hit
        counts["legacy_procedures"] += snapshot["bucket"] == "fit"
        counts["legacy_relevant_procedures"] += procedure_fit and snapshot["bucket"] == "fit"
    auto_group_errors = sum(not all(results) for results in auto_groups.values())
    return {
        "gray": thresholds.gray, "black": thresholds.black, "counts": dict(counts), "llm_unique_requests": len(requests),
        "line_precision": ratio(counts["correct"], counts["accepted"]),
        "line_recall": ratio(counts["correct"], counts["relevant"]),
        "procedure_precision": ratio(counts["correct_procedures"], counts["accepted_procedures"]),
        "procedure_recall": ratio(counts["correct_procedures"], counts["relevant_procedures"]),
        "baseline_procedure_precision": ratio(counts["legacy_relevant_procedures"], counts["legacy_procedures"]),
        "baseline_procedure_recall": ratio(counts["legacy_relevant_procedures"], counts["relevant_procedures"]),
        "gray_loss": ratio(counts["gray_loss"], counts["relevant"]),
        "auto_error": ratio(counts["wrong_auto"], counts["labelled_auto"]),
        "auto_groups": len(auto_groups), "auto_group_errors": auto_group_errors,
        "auto_group_error_upper_95": upper_error_bound(auto_group_errors, len(auto_groups)),
    }
