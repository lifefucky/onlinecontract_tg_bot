"""Apply the cascade to a match batch after releasing the catalogue lock."""

from __future__ import annotations

import logging
from collections import Counter
from statistics import fmean

from openai import APIError

from matching.evaluation.policy import Thresholds
from matching.evaluation.store import JudgeCache
from matching.product_match import describe_product, product_line

logger = logging.getLogger(__name__)


def apply_cascade(
    decisions: list[dict], thresholds: Thresholds, cache: JudgeCache, *, fingerprint: str, rules: str,
) -> tuple[list[dict], set[int]]:
    records = []
    retry = set()
    for source in decisions:
        record = dict(source)
        lines = []
        for original in source["lines"]:
            line = dict(product_line(original))
            route = thresholds.route(line)
            selected = None
            reason = "Совпадает очищенное описание товара"
            if route == "auto":
                selected = line["candidates"][0]["id"]
            elif route == "judge":
                verdict = None
                try:
                    verdict = cache.get(line, fingerprint, rules, call=True)
                except APIError as exc:
                    logger.warning("cascade provider error (%s)", type(exc).__name__)
                    cache.remaining = 0
                except ValueError:
                    logger.warning("cascade provider returned an invalid judgement")
                if verdict is None:
                    retry.add(record["procedure_id"])
                elif verdict.decision == "подходит":
                    selected = verdict.candidate_id
                    reason = verdict.reason
            candidate = next((item for item in line.get("candidates", []) if item["id"] == selected), None)
            if candidate:
                score = line["primary_score"] if candidate == line["candidates"][0] else None
                line.update(relation="in_scope", category=candidate["category"], similar=[candidate["name"]],
                            profile="fit", sku_match="match", sku_differences=[], sku_missing=[],
                            product_type=describe_product(line["tender_name"]).kind, match_reason=reason,
                            match_methods=["llm" if route == "judge" else "product_description"],
                            embed_cosine=round(score, 4) if score is not None else None)
            else:
                line["relation"] = "out_of_scope"
            lines.append(line)
        categories = Counter(line["category"] for line in lines if line["relation"] == "in_scope")
        if categories:
            scores = [line["embed_cosine"] for line in lines
                      if line["relation"] == "in_scope" and line["embed_cosine"] is not None]
            record.update(lines=lines, in_scope=sum(categories.values()),
                          categories=[name for name, _ in categories.most_common()],
                          closeness=round(fmean(scores), 6) if scores else None,
                          bucket="fit", method="positional_cascade_v2",
                          note="Решение по строкам учитывает открытые описания. Требования ТЗ оцениваются отдельно.")
            records.append(record)
    return records, retry
