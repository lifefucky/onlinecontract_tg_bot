from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest
from langchain_openai import ChatOpenAI

from matching.evaluation import judge
from matching.evaluation.__main__ import main
from matching.evaluation.judge import Judge, Verdict, judge_input
from matching.evaluation.live import apply_cascade
from matching.evaluation.policy import Thresholds
from matching.evaluation.report import Label, replay, upper_error_bound
from matching.evaluation.store import JudgeCache, connect, save_snapshots, snapshot_rows, snapshot_rules


def position(score, *, conflict=False, name="Мыло жидкое"):
    return {"tender_name": name, "primary_score": score, "candidates": [
        {"id": "sku", "name": "Мыло 500 мл", "category": "мыло", "ean": None,
         "status": "conflict" if conflict else "match", "differences": ["объём"] if conflict else [], "missing": []},
    ]}


def snapshot(id, lines, *, bucket="drop"):
    return {"procedure_id": id, "bucket": bucket, "lines": lines}


def accept():
    return Verdict(profile="fit", sku_fit="match", candidate_id="sku", reason="Совпадает")


def test_routes_on_boundaries_conflicts_and_unscored_positions():
    policy = Thresholds(0.6, 0.9)
    assert policy.route(position(0.59)) == "drop"
    assert policy.route(position(0.6)) == "judge"
    assert policy.route(position(0.9)) == "auto"
    assert policy.route(position(0.95, conflict=True)) == "judge"
    assert policy.route(position(None)) == "judge"
    assert policy.route({"primary_score": 1}) == "drop"
    assert Thresholds(0.6).route(position(1)) == "judge"
    with pytest.raises(ValueError):
        Thresholds(0.6, 0.6)


def test_snapshot_replay_preserves_price_and_version_order(tmp_path):
    database = tmp_path / "eval.db"
    first = snapshot(1, [position(0.9)])
    changed = snapshot(1, [position(0.6)])
    for day, record, errors in ((1, first, set()), (2, changed, set()), (3, first, set()),
                                (4, first, set()), (5, first, {1})):
        save_snapshots(database, [record], errors=errors, fingerprint="price", rules="rules",
                       now=datetime(2026, 12, day, 12, tzinfo=timezone.utc))
    with connect(database, readonly=True) as db:
        assert db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 4
        assert list(snapshot_rows(db, "2026-12-01", "2026-12-03"))[0]["lines"][0]["primary_score"] == 0.6
        assert list(snapshot_rows(db, "2026-12-01", "2026-12-05"))[0]["lines"][0]["primary_score"] == 0.9
        assert list(snapshot_rows(db, "2026-12-01", "2026-12-06"))[0]["status"] == "fetch_error"
        assert list(snapshot_rows(db, "2026-12-02", "2026-12-06")) == []


def test_live_judge_result_is_cached_and_budget_misses_retry(tmp_path, monkeypatch):
    db = tmp_path / "eval.db"
    monkeypatch.setattr(Judge, "evaluate", lambda self, payload: (accept(), {"input_tokens": 30}))
    records = [snapshot(1, [position(0.7)]), snapshot(2, [position(0.7, name="Мыло")]),
               snapshot(3, [position(0.9)]), snapshot(4, [position(0.3)])]
    kwargs = {"fingerprint": "price", "rules": snapshot_rules("rules")}
    results, retry = apply_cascade(records, Thresholds(0.6, 0.9), JudgeCache(db, 1), **kwargs)
    assert [(row["procedure_id"], row["bucket"]) for row in results] == [(1, "fit"), (3, "fit")]
    assert retry == {2}
    results, retry = apply_cascade(records[:1], Thresholds(0.6, 0.9), JudgeCache(db, 0), **kwargs)
    assert len(results) == 1 and not retry
    results, retry = apply_cascade([snapshot(5, [position(0.95, conflict=True)])],
                                   Thresholds(0.6, 0.9), JudgeCache(db, 0), **kwargs)
    assert results[0]["bucket"] == "borderline" and not retry


def test_structured_proxy_request_uses_pydantic_and_rejects_unknown_sku(monkeypatch):
    payloads = []
    response_id = "sku"

    def handler(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        payloads.append(body)
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": accept().model_copy(update={"candidate_id": response_id}).model_dump_json(),
            }}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(judge, "OPENAI_API_KEY", "test-key")
        import langchain_openai

        monkeypatch.setattr(langchain_openai, "ChatOpenAI", lambda **kwargs: ChatOpenAI(http_client=client, **kwargs))
        checker = Judge()
        verdict, usage = checker.evaluate(judge_input(position(0.7)))
        assert verdict == accept()
        assert usage["total_tokens"] == 5
        assert payloads[0]["response_format"]["type"] == "json_schema"
        assert "primary_score" not in payloads[0]["messages"][-1]["content"]
        response_id = "outside-input"
        with pytest.raises(ValueError, match="unknown SKU"):
            checker.evaluate(judge_input(position(0.7)))


def test_replay_measures_missed_positions_and_validates_black_risk():
    row = {**snapshot(1, [position(0.9), position(0.4)]), "id": "s", "status": "ok"}
    labels = {("s", n): Label(snapshot_id="s", line=n, fit=True, sku_ids=["sku"]) for n in (1, 2)}
    metrics = replay([row], labels, {}, Thresholds(0.6, 0.9))
    assert metrics["gray_loss"] == 0.5
    assert metrics["line_recall"] == 0.5
    assert metrics["procedure_recall"] == 1
    assert metrics["auto_groups"] == 1
    assert upper_error_bound(0, 299) < 0.01 < upper_error_bound(0, 298)
    assert upper_error_bound(1, 100) == pytest.approx(0.0465598)


def test_cli_replays_then_confirms_on_a_new_window(tmp_path, monkeypatch):
    db = tmp_path / "eval.db"
    output = tmp_path / "report.json"
    labels = tmp_path / "labels.jsonl"
    monkeypatch.setattr(Judge, "evaluate", lambda self, payload: (accept(), {}))
    for day in (1, 2):
        save_snapshots(db, [snapshot(day, [position(0.8)])], errors=set(), fingerprint="p", rules="r",
                       now=datetime(2026, 12, day, 12, tzinfo=timezone.utc))
    for day in (1, 2):
        options = ["--database", str(db), "--from", f"2026-12-0{day}", "--to", f"2026-12-0{day+1}"]
        with connect(db, readonly=True) as reader:
            exported = list(snapshot_rows(reader, options[3], options[5]))
        labels.write_text(Label(snapshot_id=exported[0]["id"], line=1, fit=True, sku_ids=["sku"]).model_dump_json())
        assert main([*options, "judge"]) == 0
        if day == 1:
            assert main([*options, "report", "--labels", str(labels), "--output", str(output)]) == 0
            assert json.loads(output.read_text())["recommendation"]["black"] == 0.8
        else:
            confirmation = tmp_path / "confirmation.json"
            assert main([*options, "report", "--labels", str(labels), "--confirm", str(output),
                         "--output", str(confirmation)]) == 0
            assert json.loads(confirmation.read_text())["confirmed"] is False
