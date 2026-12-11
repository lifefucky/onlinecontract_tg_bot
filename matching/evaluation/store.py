"""Small SQLite store for immutable decision versions and reusable judgements."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Iterator

from openai import APIError, APIResponseValidationError, APITimeoutError

from matching.catalog import price_fingerprint
from matching.config import EMBED_MODEL
from matching.evaluation.judge import Judge, JudgeInput, JudgeResponseError, Verdict, configured_models, error_usage, judge_input
from matching.evaluation.policy import canonical_json, digest

EVIDENCE_VERSION = "positional-v2"
RETENTION_DAYS = 90
FALLBACK_STATUSES = frozenset({"timeout", "length", "invalid"})
logger = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id TEXT PRIMARY KEY,
    signature TEXT NOT NULL,
    procedure_id INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    price_hash TEXT NOT NULL,
    rules TEXT NOT NULL,
    status TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS snapshots_procedure_date ON snapshots (procedure_id, observed_at DESC);
CREATE TABLE IF NOT EXISTS cohorts (procedure_id INTEGER PRIMARY KEY, first_seen_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS cohorts_date ON cohorts (first_seen_at);
CREATE TABLE IF NOT EXISTS judgements (
    key TEXT PRIMARY KEY,
    judged_at TEXT NOT NULL,
    model TEXT NOT NULL,
    version TEXT NOT NULL,
    payload TEXT NOT NULL,
    usage TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS judge_attempts (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    cache_key TEXT NOT NULL,
    model TEXT NOT NULL,
    version TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    usage TEXT NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS judge_attempts_started_at ON judge_attempts (started_at);
CREATE INDEX IF NOT EXISTS judge_attempts_cache_source ON judge_attempts (cache_key, source, id DESC);
CREATE TABLE IF NOT EXISTS matcher_starts (
    id INTEGER PRIMARY KEY,
    state TEXT NOT NULL,
    payload TEXT NOT NULL
);
"""


@contextmanager
def connect(path: Path, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
    if not readonly:
        path.parent.mkdir(parents=True, exist_ok=True)
    target = path.resolve().as_uri() + "?mode=ro" if readonly else str(path)
    with closing(sqlite3.connect(target, uri=readonly, timeout=3)) as db, db:
        if not readonly:
            db.executescript(SCHEMA)
        yield db


def archive_catalog(db_path: Path, price_path: Path, fingerprint: str) -> None:
    archive = db_path.parent / "catalogs" / f"{fingerprint}.xls"
    if archive.is_file():
        return
    archive.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=archive.parent, delete=False) as target:
        temp = Path(target.name)
        try:
            with price_path.open("rb") as source:
                shutil.copyfileobj(source, target)
            target.flush()
            if price_fingerprint(temp) != fingerprint:
                raise ValueError("price changed during snapshot")
            temp.replace(archive)
        finally:
            temp.unlink(missing_ok=True)


def save_snapshots(
    path: Path, decisions: list[dict], *, errors: set[int], fingerprint: str, rules: str,
    now: datetime | None = None,
) -> None:
    now = now or datetime.now(timezone.utc)
    timestamp = now.isoformat(timespec="microseconds")
    cutoff = (now - timedelta(days=RETENTION_DAYS)).isoformat(timespec="microseconds")
    evidence_rules = snapshot_rules(rules)
    with connect(path) as db:
        for record in decisions:
            procedure_id = record["procedure_id"]
            status = "fetch_error" if procedure_id in errors else "ok"
            payload = {"bucket": record["bucket"], "lines": record["lines"] if status == "ok" else []}
            signature = digest([procedure_id, fingerprint, evidence_rules, status, payload])
            db.execute("INSERT OR IGNORE INTO cohorts VALUES (?, ?)", (procedure_id, timestamp))
            # Preserve a reappearance (A -> B -> A) so as-of replay sees the correct version.
            current = db.execute(
                "SELECT id, signature FROM snapshots WHERE procedure_id = ? ORDER BY observed_at DESC, rowid DESC LIMIT 1",
                (procedure_id,),
            ).fetchone()
            if current is not None and current[1] == signature:
                db.execute("UPDATE snapshots SET last_seen_at = ? WHERE id = ?", (timestamp, current[0]))
                continue
            db.execute(
                "INSERT INTO snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET last_seen_at = excluded.last_seen_at",
                (digest([signature, timestamp]), signature, procedure_id, timestamp, timestamp, fingerprint,
                 evidence_rules, status, canonical_json(payload)),
            )
        db.execute("DELETE FROM snapshots WHERE last_seen_at < ?", (cutoff,))
        db.execute("DELETE FROM judgements WHERE judged_at < ?", (cutoff,))
        db.execute("DELETE FROM cohorts WHERE NOT EXISTS (SELECT 1 FROM snapshots s WHERE s.procedure_id = cohorts.procedure_id)")
        referenced = {row[0] for row in db.execute("SELECT DISTINCT price_hash FROM snapshots")}
    for archived in (path.parent / "catalogs").glob("*.xls"):
        if archived.stem not in referenced and archived.stat().st_mtime < now.timestamp() - RETENTION_DAYS * 86400:
            archived.unlink(missing_ok=True)


def snapshot_rules(rules: str) -> str:
    return digest([rules, EMBED_MODEL, EVIDENCE_VERSION])


def snapshot_rows(db: sqlite3.Connection, start: str, end: str) -> Iterator[dict]:
    rows = db.execute(
        """WITH cohort AS (
             SELECT procedure_id FROM cohorts WHERE first_seen_at >= ? AND first_seen_at < ?
           ), versions AS (
             SELECT s.*, ROW_NUMBER() OVER (PARTITION BY s.procedure_id ORDER BY s.observed_at DESC, s.rowid DESC) AS rank
             FROM snapshots s JOIN cohort c ON s.procedure_id = c.procedure_id WHERE s.observed_at < ?
           )
           SELECT id, procedure_id, price_hash, rules, status, payload FROM versions WHERE rank = 1 ORDER BY procedure_id""",
        (start, end, end),
    )
    for key, procedure_id, fingerprint, rules, status, payload in rows:
        yield dict(id=key, procedure_id=procedure_id, fingerprint=fingerprint, rules=rules, status=status,
                   **json.loads(payload))


def usage_report(path: Path, start: str, end: str) -> list[dict]:
    """Sum actual provider charges, leaving requests with unknown cost visible."""
    token_fields = ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens", "reasoning_tokens")
    groups = {}
    with connect(path, readonly=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'judge_attempts'").fetchone():
            return []
        rows = db.execute(
            "SELECT source, model, status, usage FROM judge_attempts WHERE started_at >= ? AND started_at < ?",
            (start, end),
        )
        for source, model, status, raw in rows:
            summary = groups.setdefault((source, model), {
                "source": source, "model": model, "attempts": 0, "statuses": {},
                **dict.fromkeys(token_fields, 0), "attempts_without_token_counts": 0,
                "attempts_without_cost": 0, "reported_cost_rub": Decimal(0),
            })
            usage = json.loads(raw)
            summary["attempts"] += 1
            summary["statuses"][status] = summary["statuses"].get(status, 0) + 1
            for key in token_fields:
                summary[key] += usage.get(key, 0)
            summary["attempts_without_token_counts"] += not {"input_tokens", "output_tokens"} <= usage.keys()
            if "cost_rub" in usage:
                summary["reported_cost_rub"] += Decimal(usage["cost_rub"])
            else:
                summary["attempts_without_cost"] += 1
    output = []
    for _, summary in sorted(groups.items()):
        cost = summary["reported_cost_rub"]
        summary["reported_cost_rub"] = str(cost) if summary["attempts_without_cost"] < summary["attempts"] else None
        output.append(summary)
    return output


class JudgeCache:
    def __init__(self, path: Path, limit: int, *, source: str = "evaluation") -> None:
        self.path = path
        self.remaining = limit
        primary, fallback = configured_models()
        self.judge = Judge(primary)
        self.fallback = Judge(fallback) if fallback is not None else None
        self.version = (digest([self.judge.version, self.fallback.version, sorted(FALLBACK_STATUSES)])
                        if self.fallback is not None else self.judge.version)
        self.source = source

    def key(self, line: dict, fingerprint: str, rules: str) -> str:
        return self.judge.key(judge_input(line), fingerprint, rules, version=self.version)

    def get(self, line: dict, fingerprint: str, rules: str, *, call: bool) -> Verdict | None:
        payload = judge_input(line)
        key = self.judge.key(payload, fingerprint, rules, version=self.version)
        with connect(self.path, readonly=not call) as db:
            row = db.execute("SELECT payload FROM judgements WHERE key = ?", (key,)).fetchone()
            if row:
                return Verdict.model_validate_json(row[0])
            if not call or self.remaining <= 0:
                return None
            previous = None
            if self.fallback is not None:
                previous = db.execute(
                    "SELECT model, status FROM judge_attempts WHERE cache_key = ? AND source = ? ORDER BY id DESC LIMIT 1",
                    (key, self.source),
                ).fetchone()
        if (self.fallback is not None and previous and previous[0] == self.judge.model
                and previous[1] in FALLBACK_STATUSES):
            return self._invoke(self.fallback, key, payload)

        try:
            return self._invoke(self.judge, key, payload)
        except (JudgeResponseError, APIError) as exc:
            if self.fallback is None or self._status(exc) not in FALLBACK_STATUSES:
                raise
        if self.remaining <= 0:
            return None
        return self._invoke(self.fallback, key, payload)

    @staticmethod
    def _status(exc: JudgeResponseError | APIError) -> str:
        if isinstance(exc, JudgeResponseError):
            return exc.status
        if isinstance(exc, APITimeoutError) or getattr(exc, "status_code", None) in (408, 504):
            return "timeout"
        if isinstance(exc, APIResponseValidationError):
            return "invalid"
        return "provider_error"

    def _invoke(self, judge: Judge, key: str, payload: JudgeInput) -> Verdict:
        with connect(self.path) as db:
            attempt_id = db.execute(
                "INSERT INTO judge_attempts (started_at, cache_key, model, version, source, status, usage) "
                "VALUES (?, ?, ?, ?, ?, 'started', '{}')",
                (datetime.now(timezone.utc).isoformat(timespec="microseconds"), key, judge.model,
                 judge.version, self.source),
            ).lastrowid
        self.remaining -= 1
        try:
            verdict, usage = judge.evaluate(payload)
        except (JudgeResponseError, APIError) as exc:
            usage = exc.usage if isinstance(exc, JudgeResponseError) else error_usage(exc)
            self._finish(judge, attempt_id, key, self._status(exc), usage, error=type(exc).__name__)
            raise
        except Exception as exc:
            self._finish(judge, attempt_id, key, "error", {}, error=type(exc).__name__)
            raise
        self._finish(judge, attempt_id, key, "ok", usage, verdict=verdict)
        return verdict

    def _finish(self, judge: Judge, attempt_id: int, key: str, status: str, usage: dict, *,
                error: str | None = None, verdict: Verdict | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        raw = canonical_json(usage)
        with connect(self.path) as db:
            db.execute(
                "UPDATE judge_attempts SET finished_at = ?, status = ?, usage = ?, error = ? WHERE id = ?",
                (now, status, raw, error, attempt_id),
            )
            if verdict is not None:
                db.execute(
                    "INSERT OR IGNORE INTO judgements VALUES (?, ?, ?, ?, ?, ?)",
                    (key, now, judge.model, judge.version, verdict.model_dump_json(), raw),
                )
        logger.info("judge attempt source=%s model=%s status=%s input_tokens=%s output_tokens=%s "
                    "reasoning_tokens=%s cost_rub=%s", self.source, judge.model, status,
                    usage.get("input_tokens"), usage.get("output_tokens"), usage.get("reasoning_tokens"),
                    usage.get("cost_rub"))
