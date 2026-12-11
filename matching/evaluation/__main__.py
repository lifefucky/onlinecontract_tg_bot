"""Export snapshots, populate the ProxyAPI cache, and replay a two-threshold policy."""

from __future__ import annotations

import argparse
import json
import logging
import random
import sqlite3
from contextlib import nullcontext
from datetime import datetime, time, timedelta, timezone
from itertools import product
from pathlib import Path
from sys import stdout

from openai import APIError

from matching.evaluation.policy import Thresholds, canonical_json, digest, storage_path
from matching.evaluation.report import Label, replay
from matching.evaluation.runtime import matcher_start_history
from matching.evaluation.store import JudgeCache, connect, snapshot_rows, usage_report
from matching.product_match import product_line

logger = logging.getLogger(__name__)


def load_cohort(args: argparse.Namespace) -> list[dict]:
    if args.start >= args.end or args.sample < 0:
        raise ValueError("a non-empty date window and non-negative sample size are required")
    start, end = [datetime.combine(value.date(), time.min, timezone.utc).isoformat(timespec="microseconds")
                  for value in (args.start, args.end)]
    with connect(args.database, readonly=True) as db:
        rows = list(snapshot_rows(db, start, end))
    if args.sample and len(rows) > args.sample:
        rows = random.Random(args.seed).sample(rows, args.sample)
    return rows


def load_labels(path: Path, cohort: list[dict]) -> dict[tuple[str, int], Label]:
    labels = {}
    lengths = {item["id"]: len(item["lines"]) for item in cohort}
    with path.open(encoding="utf-8") as source:
        for raw in source:
            if not raw.strip():
                continue
            label = Label.model_validate_json(raw)
            key = label.snapshot_id, label.line
            if label.line > lengths.get(label.snapshot_id, 0) or key in labels:
                raise ValueError("labels contain a duplicate or invalid line reference for this cohort")
            labels[key] = label
    return labels


def cached_judgements(cohort: list[dict], cache: JudgeCache, *, call: bool, floor: float) -> tuple[dict, dict]:
    by_line = {}
    seen = {}
    errors = 0
    thresholds = Thresholds(floor)
    for snapshot in cohort:
        for line_num, line in enumerate(snapshot["lines"], 1):
            if thresholds.route(line) != "judge":
                continue
            metadata = snapshot["fingerprint"], snapshot["rules"]
            key = cache.key(line, *metadata)
            if key not in seen:
                try:
                    seen[key] = cache.get(line, *metadata, call=call)
                except APIError as exc:
                    logger.warning("judge provider error (%s)", type(exc).__name__)
                    seen[key] = None
                    cache.remaining = 0
                    errors += 1
                except ValueError:
                    logger.warning("judge response failed validation")
                    seen[key] = None
                    errors += 1
            by_line[snapshot["id"], line_num] = (key, seen[key])
    return by_line, {"unique_inputs": len(seen), "judged": sum(value is not None for value in seen.values()),
                     "errors": errors}


def passes(metrics: dict, args: argparse.Namespace, *, confirmation: bool) -> bool:
    counts = metrics["counts"]
    precision = metrics["procedure_precision"]
    gray_loss = metrics["gray_loss"]
    risk = metrics["auto_group_error_upper_95"] if confirmation else metrics["auto_error"]
    legacy_recall = counts.get("legacy_relevant_procedures", 0) / max(1, counts.get("relevant_procedures", 0))
    return bool(
        precision is not None and precision >= args.min_precision
        and gray_loss is not None and gray_loss <= args.max_gray_loss
        and metrics["procedure_recall"] >= legacy_recall
        and metrics["llm_unique_requests"] <= args.max_unique
        and not any(counts.get(field, 0) for field in ("fetch_error", "unlabelled", "pending", "incomplete_procedures"))
        and (metrics["black"] is None or (risk is not None and risk <= args.max_auto_error))
    )


def report(cohort: list[dict], cache: JudgeCache, args: argparse.Namespace) -> dict:
    cohort = [{**row, "lines": [product_line(line) for line in row["lines"]]} for row in cohort]
    labels = load_labels(args.labels, cohort)
    all_rules = sorted({row["rules"] for row in cohort})
    catalogs = sorted({row["fingerprint"] for row in cohort})
    groups = sorted({digest(label.group or f"procedure:{row['procedure_id']}") for row in cohort
                     for index in range(1, len(row["lines"]) + 1)
                     if (label := labels.get((row["id"], index))) is not None})
    version = {"judge": cache.judge.version, "rules": all_rules, "catalogs": catalogs}
    window = {"start": args.start.date().isoformat(), "end": args.end.date().isoformat()}
    constraints = {name: getattr(args, name) for name in ("max_auto_error", "max_gray_loss", "min_precision", "max_unique")}
    if args.confirm:
        previous = json.loads(args.confirm.read_text(encoding="utf-8"))
        selected = previous["recommendation"]
        if (not selected or window["start"] < previous["window"]["end"] or version != previous["version"]
                or set(groups).intersection(previous["groups"]) or constraints != previous["constraints"]):
            raise ValueError("confirmation requires a fresh disjoint window, frozen versions and identical constraints")
        pairs = [Thresholds(selected["gray"], selected["black"])]
    else:
        scores = sorted({line["primary_score"] for row in cohort for line in row["lines"]
                         if line.get("primary_score") is not None})
        points = {-1.0, 1.0}
        if scores:
            points.update(scores[i * (len(scores) - 1) // 19] for i in range(20))
        pairs = [Thresholds(gray, black) for gray, black in product(sorted(points), [None, *sorted(points)])
                 if black is None or gray < black]
    outcomes, usage = cached_judgements(cohort, cache, call=False, floor=min(pair.gray for pair in pairs))
    options = [replay(cohort, labels, outcomes, pair) for pair in pairs]
    # Rank by the product objective, then projected ProxyAPI work and stable threshold order.
    options.sort(key=lambda result: (-(result["procedure_recall"] or 0), -(result["line_recall"] or 0),
                                     result["llm_unique_requests"], -(result["procedure_precision"] or 0)))
    eligible = [item for item in options if passes(item, args, confirmation=bool(args.confirm))]
    return {"window": window, "version": version, "groups": groups, "constraints": constraints,
            "procedures": len(cohort), "cache": usage,
            "recommendation": eligible[0] if eligible and not args.confirm else None,
            "confirmed": bool(eligible) if args.confirm else None, "pairs": options}


def date_argument(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d")


def main(argv: list[str] | None = None) -> int:
    today = datetime.now(timezone.utc).date()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=storage_path())
    parser.add_argument("--from", dest="start", type=date_argument, default=str(today - timedelta(days=28)))
    parser.add_argument("--to", dest="end", type=date_argument)
    parser.add_argument("--sample", type=int, default=0, help="Seeded random sample of full procedures (0 = all)")
    parser.add_argument("--seed", type=int, default=1)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("snapshot", help="export JSONL for manual labelling")
    export.add_argument("--output", type=Path)
    judge = commands.add_parser("judge", help="fill the verdict cache within the paid request budget")
    judge.add_argument("--max-calls", type=int, default=200)
    judge.add_argument("--gray", type=float, default=-1)
    judge.add_argument("--dry-run", action="store_true")
    reporting = commands.add_parser("report", help="replay threshold pairs without paid calls")
    reporting.add_argument("--labels", type=Path, required=True)
    reporting.add_argument("--confirm", type=Path, help="validate the recommended pair from a frozen earlier report")
    reporting.add_argument("--max-auto-error", type=float, default=0.01)
    reporting.add_argument("--max-gray-loss", type=float, default=0.02)
    reporting.add_argument("--min-precision", type=float, default=0.95)
    reporting.add_argument("--max-unique", type=int, default=200)
    reporting.add_argument("--output", type=Path)
    commands.add_parser("usage", help="summarize recorded LLM tokens and actual reported cost in RUB")
    runtime = commands.add_parser("runtime", help="show recent live matcher launches and effective configuration")
    runtime.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    if args.end is None:
        args.end = date_argument(str(today + timedelta(days=int(args.command == "usage"))))
    try:
        if args.command == "runtime":
            if args.limit < 1:
                raise ValueError("--limit must be positive")
            result = matcher_start_history(args.database, args.limit)
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
            return 0
        if args.command == "usage":
            if args.start >= args.end:
                raise ValueError("a non-empty date window is required")
            start, end = [datetime.combine(value.date(), time.min, timezone.utc).isoformat(timespec="microseconds")
                          for value in (args.start, args.end)]
            result = {"from_utc": start, "to_exclusive_utc": end,
                      "groups": usage_report(args.database, start, end)}
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
            return 0
        cohort = load_cohort(args)
        if args.command == "snapshot":
            with args.output.open("w", encoding="utf-8") if args.output else nullcontext(stdout) as out:
                for item in cohort:
                    print(canonical_json(item), file=out)
        if args.command == "judge":
            if args.max_calls < 0:
                raise ValueError("--max-calls must be non-negative")
            cache = JudgeCache(args.database, args.max_calls)
            _, stats = cached_judgements(cohort, cache, call=not args.dry_run, floor=args.gray)
            print(canonical_json({**stats, "attempts": args.max_calls - cache.remaining, "procedures": len(cohort)}))
        if args.command == "report":
            if args.max_unique < 0 or any(not 0 <= value <= 1 for value in (
                args.max_auto_error, args.max_gray_loss, args.min_precision,
            )):
                raise ValueError("report constraints must be valid rates and a non-negative request limit")
            result = report(cohort, JudgeCache(args.database, 0), args)
            with args.output.open("w", encoding="utf-8") if args.output else nullcontext(stdout) as out:
                print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), file=out)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(2, f"evaluation: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
