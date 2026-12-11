"""Record the delivery policy loaded by each matcher process."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import subprocess
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from matching.config import REPO_ROOT
from matching.evaluation.judge import configured_models
from matching.evaluation.policy import DELIVERY_POLICY_PATH, DeliveryPolicy, canonical_json, load_delivery_policy, storage_path
from matching.evaluation.store import connect
from misc.load_env import env_source

logger = logging.getLogger(__name__)
ENV_KEYS = ("MATCH_GRAY_THRESHOLD", "MATCH_BLACK_THRESHOLD", "MATCH_CASCADE_MODE", "MATCH_JUDGE_CALLS_PER_POLL")


def _code_version() -> dict:
    fingerprint = hashlib.sha256()
    for relative in ("jobs/intersection_feed.py", "matching/config.py", "misc/load_env.py",
                     "matching/match.py", "matching/product_match.py", "matching/products.py",
                     "matching/search.py", "matching/lexical.py",
                     "matching/evaluation/runtime.py", "matching/evaluation/policy.py",
                     "matching/evaluation/live.py", "matching/evaluation/judge.py", "matching/evaluation/store.py"):
        fingerprint.update(hashlib.sha256((REPO_ROOT / relative).read_bytes()).digest())
    revision = None
    if (REPO_ROOT / ".git").exists():
        try:
            revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True,
                                      text=True, check=True, timeout=1).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return {"revision": revision, "matcher_sha256": fingerprint.hexdigest()}


def record_matcher_start() -> tuple[dict, DeliveryPolicy | None]:
    path = storage_path()
    event = {
        "type": "matcher_start", "run_id": uuid4().hex,
        "at_utc": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "hostname": socket.gethostname(), "pid": os.getpid(), "code": _code_version(),
        "ignored_environment": {
            key: {"source": env_source(key), "state": "missing" if key not in os.environ else
                  "set" if os.environ[key].strip() else "empty"} for key in ENV_KEYS
        },
        "policy_file": str(DELIVERY_POLICY_PATH), "policy_version": None,
        "thresholds": None, "judge_calls_per_poll": None, "judge_models": None, "previous": None,
    }
    policy = None
    try:
        policy = load_delivery_policy(DELIVERY_POLICY_PATH)
        primary, fallback = configured_models()
        event.update(
            state="cascade" if policy.thresholds is not None else "legacy", reason="policy_loaded",
            policy_version=policy.version,
            thresholds=asdict(policy.thresholds) if policy.thresholds is not None else None,
            judge_calls_per_poll=policy.calls_per_poll,
            judge_models={"primary": primary, "fallback": fallback} if policy.thresholds is not None else None,
        )
    except ValueError as exc:
        event.update(state="paused", reason="invalid_policy", configuration_error=str(exc))

    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT payload FROM matcher_starts WHERE state IN ('cascade', 'legacy') ORDER BY id DESC LIMIT 1"
        ).fetchone()
        previous = json.loads(row[0]) if row else None
        if previous is not None:
            event["previous"] = {key: previous.get(key) for key in (
                "run_id", "at_utc", "state", "thresholds", "policy_version",
            )}
            event["previous"]["revision"] = (previous.get("code") or {}).get("revision")
        payload = canonical_json(event)
        db.execute("INSERT INTO matcher_starts (state, payload) VALUES (?, ?)", (event["state"], payload))

    logger.log(logging.ERROR if event["state"] == "paused" else logging.INFO, "%s", payload)
    return event, policy


def matcher_start_history(path: Path, limit: int) -> list[dict]:
    if not path.exists():
        return []
    with connect(path, readonly=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'matcher_starts'").fetchone():
            return []
        rows = db.execute("SELECT payload FROM matcher_starts ORDER BY id DESC LIMIT ?", (limit,))
        return [json.loads(payload) for (payload,) in rows]
