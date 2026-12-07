"""Small SQLite store for immutable decision versions and reusable judgements."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Iterator

from matching.catalog import price_fingerprint
from matching.config import EMBED_MODEL
from matching.evaluation.judge import Judge, Verdict, judge_input
from matching.evaluation.policy import canonical_json, digest

EVIDENCE_VERSION = "positional-v1"
RETENTION_DAYS = 90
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


class JudgeCache:
    def __init__(self, path: Path, limit: int) -> None:
        self.path = path
        self.remaining = limit
        self.judge = Judge()

    def key(self, line: dict, fingerprint: str, rules: str) -> str:
        return self.judge.key(judge_input(line), fingerprint, rules)

    def get(self, line: dict, fingerprint: str, rules: str, *, call: bool) -> Verdict | None:
        payload = judge_input(line)
        key = self.judge.key(payload, fingerprint, rules)
        with connect(self.path, readonly=not call) as db:
            row = db.execute("SELECT payload FROM judgements WHERE key = ?", (key,)).fetchone()
        if row:
            return Verdict.model_validate_json(row[0])
        if not call or self.remaining <= 0:
            return None
        self.remaining -= 1
        verdict, usage = self.judge.evaluate(payload)
        with connect(self.path) as db:
            db.execute(
                "INSERT OR IGNORE INTO judgements VALUES (?, ?, ?, ?, ?, ?)",
                (key, datetime.now(timezone.utc).isoformat(timespec="microseconds"), self.judge.model,
                 self.judge.version, verdict.model_dump_json(), canonical_json(usage)),
            )
        return verdict
