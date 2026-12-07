"""Replay catalogue search on position names and neighbours saved in match_offers."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from matching.catalog import load_catalog, price_fingerprint
from matching.products import product_text
from matching.search import PriceSearch


def _position_id(key: tuple[str, str]) -> str:
    data = json.dumps(key, ensure_ascii=False).encode()
    return "P-" + hashlib.sha256(data).hexdigest()[:10]


def replay(database: Path, price: Path) -> dict[str, Any]:
    catalogue = load_catalog(str(price))
    search = PriceSearch(catalogue)
    history: list[dict] = []
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        state = db.execute("SELECT value_json FROM app_kv_store WHERE key = 'match_poll_state'").fetchone()
        fingerprint = json.loads(state[0]).get("price_fingerprint") if state else None
        offers = db.execute(
            "SELECT id, procedure_id, content_hash, level, lines_json FROM match_offers ORDER BY id"
        ).fetchall()
    for offer, procedure, version, level, lines in offers:
        for i, line in enumerate(json.loads(lines), start=1):
            key = (product_text(line["tender_name"]), product_text(line.get("unit") or ""))
            item = {
                "id": _position_id(key),
                "name": line["tender_name"],
                "unit": line.get("unit"),
                "qty": line.get("qty"),
                "score": line.get("embed_cosine"),
                "original": line.get("similar") or [],
                "bot_category": line.get("category"),
                "offer": offer,
                "procedure": str(procedure),
                "version": version,
                "order": i,
                "level": level,
            }
            grouped[key].append(item)
            history.append(item)

    positions = []
    for occurrences in grouped.values():
        top = max(occurrences, key=lambda item: item["score"] if item["score"] is not None else -1)
        originals = list(dict.fromkeys(name for item in (top, *occurrences) for name in item["original"]))
        result = search.assess(top["name"], semantic=originals)
        positions.append({
            "id": top["id"],
            "name": top["name"],
            "unit": top["unit"],
            "max_score": top["score"],
            "original": originals,
            "example": top["procedure"],
            "occurrences": len(occurrences),
            "procedures": len({item["procedure"] for item in occurrences}),
            "profile": result.profile,
            "sku_match": result.sku_match,
            "product_type": result.product_type,
            "reason": result.reason,
            "candidates": [
                {
                    "name": candidate.sku.name,
                    "ean": candidate.sku.ean,
                    "category": candidate.sku.category,
                    "sheet": candidate.sku.sheet,
                    "status": candidate.status,
                    "methods": candidate.methods,
                    "differences": candidate.differences,
                    "missing": candidate.missing,
                }
                for candidate in result.candidates
            ],
        })
    return {
        "positions": positions,
        "occurrences": history,
        "sku_count": len(catalogue),
        "procedure_count": len({procedure for _, procedure, _, _, _ in offers}),
        "offer_count": len(offers),
        "price_matches_snapshot": (price_fingerprint(price) == fingerprint) if fingerprint else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--price", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = replay(args.database, args.price)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    print("Price matches snapshot:", result["price_matches_snapshot"])
    print("Position groups:", len(result["positions"]), "saved lines:", len(result["occurrences"]))
    print("Profile:", dict(Counter(item["profile"] for item in result["positions"])))
    print("Product match:", dict(Counter(item["sku_match"] for item in result["positions"])))


if __name__ == "__main__":
    main()
