"""Apply the cascade to a match batch after releasing the catalogue lock."""

from __future__ import annotations

import logging
from collections import Counter

from openai import APIError

from matching.evaluation.judge import confirms_match
from matching.evaluation.policy import Thresholds
from matching.evaluation.store import JudgeCache

logger = logging.getLogger(__name__)


def apply_cascade(
    decisions: list[dict], thresholds: Thresholds, cache: JudgeCache, *, fingerprint: str, rules: str,
) -> tuple[list[dict], set[int]]:
    records = []
    retry = set()
    for source in decisions:
        record = dict(source)
        lines = []
        states: set[str] = set()
        for original in source["lines"]:
            line = dict(original)
            route = thresholds.route(line)
            state = route
            selected = None
            if route == "auto":
                selected = line["candidates"][0]["id"]
                state = "fit"
            elif route == "judge":
                verdict = None
                try:
                    verdict = cache.get(line, fingerprint, rules, call=True)
                except APIError as exc:
                    logger.warning("cascade provider error (%s)", type(exc).__name__)
                    cache.remaining = 0
                except ValueError:
                    logger.warning("cascade provider returned an invalid judgement")
                    state = "review"
                if verdict is not None:
                    if confirms_match(line, verdict):
                        selected = verdict.candidate_id
                        state = "fit"
                    else:
                        state = "drop" if verdict.sku_fit == "conflict" else "review"
                elif state != "review":
                    state = "pending"
            states.add(state)
            candidate = next((item for item in line.get("candidates", []) if item["id"] == selected), None)
            if candidate:
                line.update(relation="in_scope", category=candidate["category"], similar=[candidate["name"]],
                            profile="fit", sku_match="match", sku_differences=[], sku_missing=[])
            elif state in {"review", "pending"}:
                candidate = line["candidates"][0]
                line.update(relation="in_scope", category=candidate["category"], similar=[candidate["name"]],
                            profile="review", sku_match="review", sku_differences=candidate["differences"],
                            sku_missing=candidate["missing"])
            else:
                line["relation"] = "out_of_scope"
            lines.append(line)
        if "pending" in states:
            retry.add(record["procedure_id"])
        if "fit" in states or "review" in states:
            categories = Counter(line["category"] for line in lines if line["relation"] == "in_scope")
            record.update(lines=lines, in_scope=sum(categories.values()),
                          categories=[name for name, _ in categories.most_common()],
                          bucket="fit" if "fit" in states else "borderline",
                          method="positional_cascade_v1",
                          note="Решение по строкам учитывает открытые описания. Требования ТЗ оцениваются отдельно.")
            records.append(record)
    return records, retry
