from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import numpy as np
import pytest
from langchain_openai import ChatOpenAI
from openai import APIError

from matching.attributes import cleanup_embed
from matching.catalog import Sku
from matching.categories import NEGATIVE_SAMPLES
from matching.evaluation import judge, runtime
from matching.evaluation.__main__ import main
from matching.evaluation.judge import Judge, JudgeResponseError, Verdict, judge_input
from matching.evaluation.live import apply_cascade
from matching.evaluation.policy import Thresholds
from matching.evaluation.report import Label, replay, upper_error_bound
from matching.evaluation.store import JudgeCache, connect, save_snapshots, snapshot_rows, snapshot_rules
from matching.match import build_index, classify_procedure


def position(score, *, conflict=False, name="Мыло жидкое", candidate_name="Мыло жидкое"):
    return {"tender_name": name, "primary_score": score, "candidates": [
        {"id": "sku", "name": candidate_name, "category": "мыло", "ean": None,
         "status": "conflict" if conflict else "match", "differences": ["объём"] if conflict else [], "missing": []},
    ]}


def snapshot(id, lines, *, bucket="drop"):
    return {"procedure_id": id, "bucket": bucket, "lines": lines}


def accept():
    return Verdict(decision="подходит", candidate_id="sku", reason="Совпадает")


def test_routes_on_boundaries_and_description_only_evidence():
    policy = Thresholds(0.6, 0.9)
    assert policy.route(position(0.59)) == "drop"
    assert policy.route(position(0.6)) == "judge"
    assert policy.route(position(0.9)) == "auto"
    assert policy.route(position(0.95, conflict=True)) == "auto"
    assert policy.route(position(0.95, name="Мыло хозяйственное")) == "judge"
    assert policy.route(position(0.95, name="Дозатор для жидкого мыла")) == "drop"
    assert policy.route(position(0.1, name="Мыло жидкое 1 л", candidate_name="Мыло жидкое 0,5 л")) == "judge"
    assert policy.route(position(None)) == "judge"
    assert policy.route({"primary_score": 1}) == "drop"
    assert Thresholds(0.6).route(position(1)) == "judge"
    with pytest.raises(ValueError):
        Thresholds(0.6, 0.6)


def test_matcher_startup_uses_versioned_policy_without_threshold_env(tmp_path, monkeypatch, capsys, caplog):
    db = tmp_path / "eval.db"
    policy_file = tmp_path / "matching.toml"
    monkeypatch.setattr(runtime, "storage_path", lambda: db)
    monkeypatch.setattr(runtime, "DELIVERY_POLICY_PATH", policy_file)
    for key in runtime.ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("MATCH_JUDGE_MODEL", raising=False)

    missing, policy = runtime.record_matcher_start()
    assert missing["state"] == "paused" and policy is None

    raw = 'schema_version = 1\nmode = "cascade"\ngray = 0.430\nblack = 0.794\ncalls_per_poll = 3\n'
    policy_file.write_text(raw)
    first, policy = runtime.record_matcher_start()
    assert first["state"] == "cascade" and policy.thresholds == Thresholds(0.43, 0.794)
    assert first["judge_calls_per_poll"] == 3 and first["policy_version"] == policy.version
    assert first["judge_models"] == {"primary": judge.DEFAULT_MODEL, "fallback": judge.FALLBACK_MODEL}
    assert first["ignored_environment"]["MATCH_GRAY_THRESHOLD"] == {"source": "missing", "state": "missing"}

    monkeypatch.setenv("MATCH_GRAY_THRESHOLD", "0.95")
    monkeypatch.setenv("MATCH_CASCADE_MODE", "legacy")
    before, again = runtime.record_matcher_start()
    assert again == policy
    assert before["ignored_environment"]["MATCH_GRAY_THRESHOLD"] == {"source": "process", "state": "set"}

    policy_file.write_text('invalid-private-text [')
    invalid, policy = runtime.record_matcher_start()
    assert policy is None and invalid["reason"] == "invalid_policy"
    assert invalid["previous"]["policy_version"] == first["policy_version"]
    assert "invalid-private-text" not in caplog.text

    assert main(["--database", str(db), "runtime", "--limit", "2"]) == 0
    assert json.loads(capsys.readouterr().out) == [invalid, before]

    policy_file.write_text('schema_version = 1\nmode = "legacy"\n')
    legacy, policy = runtime.record_matcher_start()
    assert legacy["state"] == "legacy" and policy.thresholds is None


def test_pending_positions_are_kept_for_retry_without_appearing_in_card(tmp_path, monkeypatch):
    monkeypatch.setattr(Judge, "evaluate", lambda self, payload: (accept(), {}))
    records = [snapshot(1, [position(0.7), position(0.7, name="Мыло жидкое для рук")])]
    outcomes, retry = apply_cascade(
        records, Thresholds(0.6, 0.9), JudgeCache(tmp_path / "eval.db", 1),
        fingerprint="price", rules="rules",
    )
    assert retry == {1}
    [card] = outcomes
    assert card["in_scope"] == 1
    assert [line["tender_name"] for line in card["lines"] if line["relation"] == "in_scope"] == ["Мыло жидкое"]
    assert card["lines"][1]["relation"] == "out_of_scope"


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
    pending = [snapshot(5, [position(0.95, name="Мыло для рук")])]
    results, retry = apply_cascade(pending, Thresholds(0.6, 0.9), JudgeCache(db, 0), **kwargs)
    assert results == [] and retry == {5}

    def reject(self, payload):
        return Verdict(decision="не подходит", candidate_id=None, reason="Разное назначение"), {}

    monkeypatch.setattr(Judge, "evaluate", reject)
    assert apply_cascade(pending, Thresholds(0.6, 0.9), JudgeCache(db, 1), **kwargs) == ([], set())
    assert apply_cascade(pending, Thresholds(0.6, 0.9), JudgeCache(db, 0), **kwargs) == ([], set())


def test_classifier_filters_code_and_false_purpose_before_judging(tmp_path, monkeypatch):
    requested = ["FKS90006", "184186-R", "154615", "Размер XL, цвет фиолетовый, 250 мл",
                 "Пластина концевая SUS316L; для M10MFD Alfa Laval",
                 "Мыло жидкое 500 мл, арт. 154615"]
    names = ["Санитарное средство 1 л, арт. 154615", "Н.К.м/т 90г Вазелиновое, арт. FKS90006",
             "Пластины попереч. КОМАРОФФ СЕМЬЯ, 10 шт.", "Мыло жидкое 1 л, арт. 991123"]
    skus = [Sku(name, name.casefold(), "Прайс", None, None, "Мыло") for name in names]
    vectors = {cleanup_embed(text): np.array([1.0, 0.0]) for text in (*requested, *names, *NEGATIVE_SAMPLES)}
    record = classify_procedure({"id": 81, "name": "Хозяйственные товары"},
                                [{"name": name} for name in requested], build_index(skus, vectors), vectors,
                                capture_evaluation=True)
    assert [line["candidates"] for line in record["lines"][:-1]] == [[], [], [], [], []]
    [soap] = record["lines"][-1]["candidates"]
    assert soap["name"] == names[-1]
    assert record["lines"][-1]["primary_score"] is None
    seen = []

    def evaluate(self, payload):
        seen.append(payload.model_dump())
        return Verdict(decision="подходит", candidate_id=soap["id"], reason="Жидкое мыло"), {}

    monkeypatch.setattr(Judge, "evaluate", evaluate)
    records, retry = apply_cascade([record], Thresholds(0.430, 0.794), JudgeCache(tmp_path / "eval.db", 1),
                                   fingerprint="price", rules="rules")
    assert not retry
    assert seen == [{"name": "мыло жидкое", "procedure_name": "хозяйственные товары",
                     "candidates": [{"id": soap["id"], "name": "мыло жидкое"}]}]
    assert [line["tender_name"] for line in records[0]["lines"] if line["relation"] == "in_scope"] == requested[-1:]


def test_structured_proxy_request_uses_pydantic_and_rejects_unknown_sku(monkeypatch):
    payloads = []
    response_id = "sku"

    def handler(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        payloads.append(body)
        return httpx.Response(200, headers={"x-request-id": "proxy-test", "x-cost-rub": "0.99"}, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": accept().model_copy(update={"candidate_id": response_id}).model_dump_json(),
            }}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "cost_rub": 0.0012,
                      "prompt_tokens_details": {"cached_tokens": 1},
                      "completion_tokens_details": {"reasoning_tokens": 1}},
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(judge, "OPENAI_API_KEY", "test-key")
        import langchain_openai

        monkeypatch.setattr(langchain_openai, "ChatOpenAI", lambda **kwargs: ChatOpenAI(http_client=client, **kwargs))
        checker = Judge()
        verdict, usage = checker.evaluate(judge_input(position(0.7)))
        assert verdict == accept()
        assert usage == {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5,
                         "cache_read_tokens": 1, "reasoning_tokens": 1,
                         "cost_rub": "0.0012", "request_id": "proxy-test"}
        assert payloads[0]["response_format"]["type"] == "json_schema"
        decision = payloads[0]["response_format"]["json_schema"]["schema"]["properties"]["decision"]
        assert decision["enum"] == ["подходит", "не подходит"]
        assert payloads[0]["max_completion_tokens"] == 4096
        assert "primary_score" not in payloads[0]["messages"][-1]["content"]
        response_id = "outside-input"
        with pytest.raises(JudgeResponseError, match="unknown SKU") as error:
            checker.evaluate(judge_input(position(0.7)))
        assert error.value.usage == usage


def test_paid_invalid_and_length_responses_are_audited_once_per_request(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MATCH_JUDGE_MODEL", "openai/gpt-5.4-mini")
    outcomes = iter(("length", "invalid", "ok", "api_error"))

    def handler(request):
        outcome = next(outcomes)
        headers = {"x-request-id": f"request-{outcome}", "x-cost-rub": "0.13"}
        if outcome == "api_error":
            return httpx.Response(503, headers={"x-request-id": "request-api_error"}, json={"error": "unavailable"})
        body = accept().model_dump_json() if outcome == "ok" else '{"profile":"fit"}'
        return httpx.Response(200, headers=headers, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": "gpt-5-mini",
            "choices": [{"index": 0, "finish_reason": "length" if outcome == "length" else "stop",
                         "message": {"role": "assistant", "content": body}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 7, "total_tokens": 10,
                      "completion_tokens_details": {"reasoning_tokens": 5}},
        })

    path = tmp_path / "eval.db"
    line = position(0.8)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(judge, "OPENAI_API_KEY", "test-key")
        import langchain_openai

        monkeypatch.setattr(langchain_openai, "ChatOpenAI", lambda **kwargs: ChatOpenAI(http_client=client, **kwargs))
        cache = JudgeCache(path, 4, source="live")
        for expected in ("length", "invalid"):
            with pytest.raises(JudgeResponseError) as error:
                cache.get(line, "price", "rules", call=True)
            assert error.value.status == expected
        assert cache.get(line, "price", "rules", call=True) == accept()
        assert cache.get(line, "price", "rules", call=True) == accept()
        with pytest.raises(APIError):
            cache.get(line, "price", "new-rules", call=True)
        assert cache.get(line, "price", "another-version", call=True) is None
    with connect(path, readonly=True) as db:
        assert db.execute("SELECT count(*) FROM judgements").fetchone()[0] == 1
        rows = db.execute("SELECT status, usage FROM judge_attempts ORDER BY id").fetchall()
        assert [status for status, _ in rows] == ["length", "invalid", "ok", "provider_error"]
        assert json.loads(rows[0][1])["request_id"] == "request-length"
        assert json.loads(rows[-1][1]) == {"request_id": "request-api_error"}

    assert main(["--database", str(path), "usage"]) == 0
    [summary] = json.loads(capsys.readouterr().out)["groups"]
    assert summary["reported_cost_rub"] == "0.39"
    assert summary["attempts_without_cost"] == summary["attempts_without_token_counts"] == 1
    assert summary["source"] == "live"
    assert (summary["input_tokens"], summary["output_tokens"], summary["reasoning_tokens"]) == (9, 21, 15)


@pytest.mark.parametrize("failure", ["timeout", "gateway_timeout", "length", "invalid", "non_json", "empty_completion"])
def test_fallback_reuses_request_and_caches_actual_model(tmp_path, monkeypatch, failure):
    path = tmp_path / "eval.db"
    payloads = []

    def handler(request):
        payload = json.loads(request.content)
        payloads.append(payload)
        model = payload["model"]
        if model == judge.DEFAULT_MODEL:
            if failure == "timeout":
                raise httpx.ReadTimeout("provider timed out", request=request)
            if failure == "gateway_timeout":
                return httpx.Response(504, json={"error": "gateway timeout"})
            if failure == "non_json":
                return httpx.Response(200, headers={"Content-Type": "application/json"}, content=b"{")
            if failure == "empty_completion":
                return httpx.Response(200, json={"choices": []})
            finish = "length" if failure == "length" else "stop"
            content = accept().model_copy(update={"candidate_id": "unknown"}).model_dump_json()
        else:
            finish, content = "stop", accept().model_dump_json()
        return httpx.Response(200, headers={"x-cost-rub": "0.01"}, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "finish_reason": finish, "message": {"role": "assistant", "content": content}}],
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.delenv("MATCH_JUDGE_MODEL", raising=False)
        monkeypatch.setattr(judge, "OPENAI_API_KEY", "test-key")
        monkeypatch.setattr("langchain_openai.ChatOpenAI", lambda **kwargs: ChatOpenAI(http_client=client, **kwargs))
        cache = JudgeCache(path, 2, source="live")
        line = position(0.7)
        assert cache.get(line, "price", "rules", call=True) == accept()
        assert cache.remaining == 0
        assert JudgeCache(path, 0).get(line, "price", "rules", call=False) == accept()

    first, second = payloads
    assert [first.pop("model"), second.pop("model")] == [judge.DEFAULT_MODEL, judge.FALLBACK_MODEL]
    assert first == second
    expected_status = {"gateway_timeout": "timeout", "non_json": "invalid", "empty_completion": "invalid"}.get(
        failure, failure,
    )
    with connect(path, readonly=True) as db:
        assert db.execute("SELECT model, status FROM judge_attempts ORDER BY id").fetchall() == [
            (judge.DEFAULT_MODEL, expected_status), (judge.FALLBACK_MODEL, "ok"),
        ]
        [stored] = db.execute("SELECT key, model FROM judgements").fetchall()
        assert stored == (cache.key(line, "price", "rules"), judge.FALLBACK_MODEL)


def test_fallback_resumes_on_next_poll_after_primary_spends_last_attempt(tmp_path, monkeypatch):
    monkeypatch.delenv("MATCH_JUDGE_MODEL", raising=False)
    models = []

    def evaluate(self, payload):
        models.append(self.model)
        if self.model == judge.DEFAULT_MODEL:
            raise JudgeResponseError("length", "truncated", {})
        return Verdict(decision="не подходит", candidate_id=None, reason="Разное назначение"), {}

    monkeypatch.setattr(Judge, "evaluate", evaluate)
    path = tmp_path / "eval.db"
    results = [snapshot(1, [position(0.7)])]
    args = {"fingerprint": "price", "rules": "rules"}
    thresholds = Thresholds(0.6, 0.9)
    assert apply_cascade(results, thresholds, JudgeCache(path, 1, source="live"), **args) == ([], {1})
    assert models == [judge.DEFAULT_MODEL]
    assert apply_cascade(results, thresholds, JudgeCache(path, 1, source="live"), **args) == ([], set())
    assert apply_cascade(results, thresholds, JudgeCache(path, 0, source="live"), **args) == ([], set())
    assert models == [judge.DEFAULT_MODEL, judge.FALLBACK_MODEL]


def test_cascade_does_not_fallback_after_unrelated_provider_failure(tmp_path, monkeypatch):
    monkeypatch.delenv("MATCH_JUDGE_MODEL", raising=False)
    request = httpx.Request("POST", "https://example.test")
    seen = []

    def evaluate(self, payload):
        seen.append(self.model)
        raise APIError("provider unavailable", request, body=None)

    monkeypatch.setattr(Judge, "evaluate", evaluate)
    cache = JudgeCache(tmp_path / "eval.db", 3, source="live")
    assert apply_cascade([snapshot(1, [position(0.7)])], Thresholds(0.6, 0.9), cache,
                         fingerprint="price", rules="rules") == ([], {1})
    assert seen == [judge.DEFAULT_MODEL]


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
