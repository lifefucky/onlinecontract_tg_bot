"""Compare a dictionary matcher against cards actually sent in a date window."""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from matching.catalog import load_catalog, price_fingerprint
from matching.config import disabled_categories
from matching.lexical import LexicalMatcher, sheet_topic


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def replay(posts_path: Path, snapshots_path: Path, procedures_path: Path, price_path: Path,
           day: date, tz: str) -> dict:
    zone = ZoneInfo(tz)
    start, end = [datetime.combine(value, time.min, zone).astimezone(timezone.utc)
                  for value in (day, day + timedelta(days=1))]
    fingerprint = price_fingerprint(price_path)
    procedures = {int(row["id"]): row for row in json.loads(procedures_path.read_text(encoding="utf-8"))}
    with closing(_read_only(posts_path)) as db:
        posts = list(db.execute(
            "SELECT DISTINCT procedure_id, bucket, posted_at FROM shown_procedures "
            "WHERE posted_at >= ? AND posted_at < ? ORDER BY posted_at, procedure_id",
            (start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")),
        ))
    matcher = LexicalMatcher(load_catalog(str(price_path)), disabled=disabled_categories())
    results = []
    unavailable = []
    seen = set()
    with closing(_read_only(snapshots_path)) as db:
        for procedure_id, bucket, posted_at in posts:
            if procedure_id in seen:
                continue
            seen.add(procedure_id)
            stamp = datetime.fromisoformat(posted_at).replace(tzinfo=timezone.utc) + timedelta(seconds=1)
            snapshot = db.execute(
                "SELECT price_hash, status, payload FROM snapshots WHERE procedure_id = ? AND observed_at < ? "
                "ORDER BY observed_at DESC, rowid DESC LIMIT 1",
                (procedure_id, stamp.isoformat(timespec="microseconds")),
            ).fetchone()
            procedure = procedures.get(procedure_id)
            if not snapshot or snapshot[:2] != (fingerprint, "ok") or not procedure or not procedure.get("name"):
                unavailable.append(procedure_id)
                continue
            title = procedure["name"]
            topic = sheet_topic(title)
            accepted = []
            rejected = []
            for line in json.loads(snapshot[2])["lines"]:
                result = matcher.match(line["tender_name"], topic)
                row = {"name": line["tender_name"], "head": result.head, "reason": result.reason,
                       "previous_category": line.get("category"), "previous_candidates": line.get("similar", [])}
                if result.sku:
                    accepted.append(dict(row, candidate=result.sku.name, category=result.sku.category,
                                         differences=result.differences, missing=result.missing))
                elif line.get("relation") == "in_scope":
                    rejected.append(row)
            state = "match" if any(topic.supports(row["category"]) and not row["differences"] and not row["missing"]
                                   for row in accepted) else (
                "review" if accepted else "drop"
            )
            results.append({"procedure_id": procedure_id, "title": title, "previous_bucket": bucket,
                            "state": state, "accepted": accepted, "rejected": rejected})
    return {"day": day.isoformat(), "price_hash": fingerprint, "counts": dict(Counter(row["state"] for row in results)),
            "unavailable": unavailable, "procedures": results}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("posts", "snapshots", "procedures", "price", "output"):
        parser.add_argument(f"--{argument}", type=Path, required=True)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--timezone", default="Europe/Moscow")
    args = parser.parse_args()
    report = replay(args.posts, args.snapshots, args.procedures, args.price, args.day, args.timezone)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"counts": report["counts"], "unavailable": len(report["unavailable"])}))


if __name__ == "__main__":
    main()
