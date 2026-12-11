"""Classify a sheet using catalogue search, semantic neighbours and product evidence."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from math import isfinite
from typing import Any

import numpy as np

from matching.attributes import cleanup_embed, normalize
from matching.catalog import Sku
from matching.categories import NEGATIVE_SAMPLES
from onlinecontract.client import TENDER_LINK
from matching.config import (
    FIT_MIN_COSINE,
    METHOD,
    MIN_CLOSE_NEIGHBORS,
    NEG_MARGIN,
    NEIGHBOR_K,
    NEIGHBOR_MAJORITY,
    NEAR_MIN_COSINE,
)
from matching.errors import PipelineError
from matching.evaluation.policy import sku_id
from matching.product_match import describe_product
from matching.products import product_text, product_type, same_type
from matching.search import PROFILE_FIT, PROFILE_OUT, PriceSearch

IN_SCOPE = "in_scope"
OUT_OF_SCOPE = "out_of_scope"
BUCKET_FIT = "fit"
BUCKET_BORDERLINE = "borderline"


@dataclass
class CatalogIndex:
    names: list[str]
    categories: list[str]
    matrix: np.ndarray
    negative: np.ndarray
    search: PriceSearch


def build_index(skus: list[Sku], vectors: dict[str, np.ndarray]) -> CatalogIndex:
    rows: list[np.ndarray] = []
    names: list[str] = []
    categories: list[str] = []
    for sku in skus:
        vector = vectors.get(cleanup_embed(sku.name))
        if vector is None:
            continue
        rows.append(vector)
        names.append(sku.name)
        categories.append(sku.category)
    if not rows:
        raise PipelineError("price list has no embedded positions")
    neg_rows: list[np.ndarray] = []
    for text in NEGATIVE_SAMPLES:
        vector = vectors.get(cleanup_embed(text))
        if vector is None:
            raise PipelineError("negative sample has no embedding")
        neg_rows.append(vector)
    return CatalogIndex(
        names=names,
        categories=categories,
        matrix=np.vstack(rows),
        negative=np.vstack(neg_rows),
        search=PriceSearch(skus),
    )


def _top_indexes(scores: np.ndarray, k: int) -> list[int]:
    count = int(scores.shape[0])
    if count == 0:
        return []
    take = min(k, count)
    if take == count:
        order = np.argsort(scores)[::-1]
        return [int(i) for i in order]
    picked = np.argpartition(scores, -take)[-take:]
    order = np.argsort(scores[picked])[::-1]
    return [int(i) for i in picked[order]]


def _line_record(
    text: str,
    qty: Any,
    unit: Any,
    price: Any,
    *,
    relation: str,
    category: str | None = None,
    score: float | None = None,
    similar: list[str] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {"tender_name": text, "relation": relation}
    if category:
        record["category"] = category
    if qty is not None:
        record["qty"] = qty
    if unit:
        record["unit"] = unit
    if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0:
        record["price"] = price
    if score is not None:
        record["embed_cosine"] = round(score, 4)
    if similar:
        record["similar"] = similar[:2]
    return record


def _semantic_neighbors(
    index: CatalogIndex,
    vector: np.ndarray,
    disabled: frozenset[str],
) -> tuple[np.ndarray, list[int]]:
    best_neg = float(np.max(index.negative @ vector))
    scores = index.matrix @ vector
    close: list[tuple[int, float]] = []
    for idx in _top_indexes(scores, NEIGHBOR_K):
        score = float(scores[idx])
        if score < NEAR_MIN_COSINE or score <= best_neg + NEG_MARGIN:
            continue
        close.append((idx, score))
    if len(close) < MIN_CLOSE_NEIGHBORS:
        return scores, []

    counts = Counter(index.categories[idx] for idx, _score in close)
    category, count = counts.most_common(1)[0]
    if count / len(close) < NEIGHBOR_MAJORITY or category.casefold() in disabled:
        return scores, []

    return scores, [idx for idx, _ in close if index.categories[idx] == category]


def analyze_text(
    text: str,
    index: CatalogIndex,
    vectors: dict[str, np.ndarray],
    *,
    disabled: frozenset[str],
    qty: Any = None,
    unit: Any = None,
    price: Any = None,
    capture_evaluation: bool = False,
    procedure_name: str = "",
) -> dict[str, Any]:
    vector = vectors.get(cleanup_embed(text))
    scores, neighbors = _semantic_neighbors(index, vector, disabled) if vector is not None else (None, [])
    assessment = index.search.assess(text, semantic=(index.names[i] for i in neighbors), disabled=disabled)
    primary = assessment.candidates[0] if assessment.candidates else None
    keep = primary is not None and assessment.profile != PROFILE_OUT
    score = None
    if keep and scores is not None:
        # Preserve the accepted semantic score for the legacy sheet threshold.
        # A lexical-only hit has no accepted semantic neighbour.
        same_category = [
            i for i in neighbors
            if index.categories[i] == primary.sku.category and (
                assessment.product_type is None or same_type(
                    assessment.product_type, product_type(product_text(index.names[i]))
                )
            )
        ]
        if same_category:
            score = float(scores[same_category[0]])
    record = _line_record(
        text,
        qty,
        unit,
        price,
        relation=IN_SCOPE if keep else OUT_OF_SCOPE,
        category=primary.sku.category if keep else None,
        score=score,
        similar=[candidate.sku.name for candidate in assessment.candidates] if keep else None,
    )
    record["profile"] = assessment.profile
    record["sku_match"] = assessment.sku_match
    record["product_type"] = assessment.product_type
    record["match_reason"] = assessment.reason
    if primary:
        record["sku_differences"] = list(primary.differences)
        record["sku_missing"] = list(primary.missing)
        record["match_methods"] = list(primary.methods)
    if capture_evaluation:
        candidates = [
            {
                "id": sku_id(sku.name, sku.ean, sku.sheet, sku.category),
                "name": sku.name,
                "category": sku.category,
                "product_evidence": evidence,
            }
            for sku, evidence in index.search.product_candidates(text, disabled=disabled, limit=8)
        ]
        record["candidates"] = candidates
        record["procedure_name"] = procedure_name
        record["primary_score"] = None
        if candidates:
            query_vector = _description_vector(text, vectors)
            sku_vector = _description_vector(candidates[0]["name"], vectors)
            if query_vector is not None and sku_vector is not None:
                pair_score = float(sku_vector @ query_vector)
                if isfinite(pair_score) and np.any(query_vector) and np.any(sku_vector):
                    record["primary_score"] = max(-1.0, min(1.0, pair_score))
    return record


def _description_vector(name: str, vectors: dict[str, np.ndarray]) -> np.ndarray | None:
    description = describe_product(name)
    key = cleanup_embed(name) if description.unchanged else cleanup_embed(description.text)
    return vectors.get(key)


def _sheet_lines(
    positions: list[dict],
    index: CatalogIndex,
    vectors: dict[str, np.ndarray],
    *,
    disabled: frozenset[str],
    capture_evaluation: bool = False,
    procedure_name: str = "",
) -> list[dict]:
    lines: list[dict] = []
    for position in positions:
        lines.append(
            analyze_text(
                position["name"],
                index,
                vectors,
                disabled=disabled,
                qty=position.get("qty"),
                unit=position.get("unit"),
                price=position.get("price"),
                capture_evaluation=capture_evaluation,
                procedure_name=procedure_name,
            )
        )
    return lines


def _categories(lines: list[dict]) -> list[str]:
    counts = Counter(line.get("category") for line in lines if line.get("relation") == IN_SCOPE)
    counts.pop(None, None)
    return [name for name, _count in counts.most_common()]


def _closeness(lines: list[dict]) -> float | None:
    scores = [
        float(line["embed_cosine"])
        for line in lines
        if line.get("relation") == IN_SCOPE and isinstance(line.get("embed_cosine"), (int, float))
    ]
    if not scores:
        return None
    return float(sum(scores) / len(scores))


def _public_record(procedure: dict, lines: list[dict], bucket: str, closeness: float | None) -> dict[str, Any]:
    procedure_id = int(procedure["id"])
    owner = procedure.get("owner")
    owner_name = owner.get("name", "") if isinstance(owner, dict) else (owner or "")
    in_scope = [line for line in lines if line.get("relation") == IN_SCOPE]
    record: dict[str, Any] = {
        "method": METHOD,
        "bucket": bucket,
        "procedure_id": procedure_id,
        "link": TENDER_LINK.format(procedure_id=procedure_id),
        "owner": owner_name,
        "name": procedure.get("name") or "",
        "trade_window": {
            "start": procedure.get("reBiddingStart"),
            "end": procedure.get("reBiddingEnd"),
        },
        "start_price": procedure.get("startPrice") or 0,
        "already_shown_in_chat": None,
        "show_ledger": (
            "бот не шлёт повтор: shown_procedures хранит procedure_id по чату. "
            "bot_message_tracks эту рассылку не ведёт"
        ),
        "categories": _categories(lines),
        "in_scope": len(in_scope),
        "line_count": len(lines),
        "closeness": round(closeness, 6) if closeness is not None else None,
        "lines": lines,
        "spec_docs": None,
        "note": (
            "Оценка профиля и товара в прайсе основана на открытых названиях. "
            "Близость — средний косинус принятых семантических соседей по позициям. "
            "Требования ТЗ оцениваются отдельно."
        ),
    }
    if "useNDS" in procedure:
        record["useNDS"] = procedure.get("useNDS")
    if "nds" in procedure:
        record["nds"] = procedure.get("nds")
    for key in ("ownerSrok", "ownerSklad"):
        value = procedure.get(key)
        if isinstance(value, str) and value.strip():
            record[key] = value.strip()
    return record


def classify_procedure(
    procedure: dict,
    positions: list[dict],
    index: CatalogIndex,
    vectors: dict[str, np.ndarray],
    *,
    disabled: frozenset[str] | None = None,
    capture_evaluation: bool = False,
) -> dict[str, Any]:
    disabled = disabled if disabled is not None else frozenset()
    lines = _sheet_lines(positions, index, vectors, disabled=disabled, capture_evaluation=capture_evaluation,
                         procedure_name=procedure.get("name") or "")
    if capture_evaluation:
        # A dropped sheet may be promoted by the positional cascade and needs a complete card.
        return _classify_lines(procedure, lines, keep_drop_details=True)
    return _classify_lines(procedure, lines)


def _classify_lines(procedure: dict, lines: list[dict], *, keep_drop_details: bool = False) -> dict:
    if not any(line["relation"] == IN_SCOPE for line in lines):
        if keep_drop_details:
            return _public_record(procedure, lines, "drop", None)
        return {
            "bucket": "drop",
            "procedure_id": int(procedure["id"]),
            "name": procedure.get("name") or "",
            "lines": lines,
            "line_count": len(lines),
            "in_scope": 0,
        }
    closeness = _closeness(lines)
    has_profile_match = any(line["profile"] == PROFILE_FIT for line in lines)
    bucket = BUCKET_FIT if has_profile_match and closeness is not None and closeness >= FIT_MIN_COSINE else BUCKET_BORDERLINE
    return _public_record(procedure, lines, bucket, closeness)


def link_duplicates(records: list[dict]) -> None:
    groups: dict[tuple, list[dict]] = {}
    for record in records:
        if record.get("bucket") not in {BUCKET_FIT, BUCKET_BORDERLINE}:
            continue
        matched = tuple(
            sorted(
                normalize(line["tender_name"])
                for line in record.get("lines") or []
                if line.get("relation") == IN_SCOPE
            )
        )
        if not matched:
            continue
        window = record.get("trade_window") or {}
        key = (record.get("owner"), window.get("start"), window.get("end"), matched)
        groups.setdefault(key, []).append(record)
    for group in groups.values():
        if len(group) < 2:
            continue
        ids = sorted(item["procedure_id"] for item in group)
        for item in group:
            others = [procedure_id for procedure_id in ids if procedure_id != item["procedure_id"]]
            item["possible_duplicate_of"] = others[0]
