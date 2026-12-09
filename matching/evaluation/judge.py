"""Versioned structured position judgements via ProxyAPI."""

from __future__ import annotations

import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal, Self

from openai import ContentFilterFinishReasonError, LengthFinishReasonError
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from matching.config import OPENAI_API_KEY, OPENAI_BASE_URL
from matching.evaluation.policy import canonical_json, digest

PROMPT_VERSION = "v1"
SCHEMA_VERSION = "1"
DEFAULT_MODEL = "openai/gpt-5-mini"
MAX_OUTPUT_TOKENS = 4096


class JudgeResponseError(ValueError):
    def __init__(self, status: str, message: str, usage: dict) -> None:
        super().__init__(message)
        self.status = status
        self.usage = usage


def response_usage(tokens: dict, headers: dict) -> dict:
    """Keep provider totals without copying the response body or headers into the ledger."""
    usage = {}
    for source, target in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"),
                           ("total_tokens", "total_tokens")):
        if type(value := tokens.get(source)) is int and value >= 0:
            usage[target] = value
    for group, source, target in (("prompt_tokens_details", "cached_tokens", "cache_read_tokens"),
                                  ("completion_tokens_details", "reasoning_tokens", "reasoning_tokens")):
        if type(value := (tokens.get(group) or {}).get(source)) is int and value >= 0:
            usage[target] = value
    for value in (tokens.get("cost_rub"), headers.get("x-cost-rub")):
        try:
            cost = Decimal(str(value))
        except InvalidOperation:
            continue
        if cost.is_finite() and cost >= 0:
            usage["cost_rub"] = str(cost)
            break
    if request_id := headers.get("x-request-id"):
        usage["request_id"] = request_id
    return usage


def error_usage(error: Exception) -> dict:
    response = getattr(error, "response", None)
    headers = response.headers if response is not None else {}
    if isinstance(error, LengthFinishReasonError) and error.completion.usage is not None:
        return response_usage(error.completion.usage.model_dump(), headers)
    if response is not None:
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("usage"), dict):
            return response_usage(body["usage"], headers)
    return response_usage({}, headers)


class CandidateInput(BaseModel):
    id: str
    name: str
    ean: str | None


class JudgeInput(BaseModel):
    name: str
    unit: str | None
    candidates: list[CandidateInput]


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: Literal["fit", "out", "unknown"]
    sku_fit: Literal["match", "conflict", "unknown"]
    candidate_id: str | None
    reason: str

    @model_validator(mode="after")
    def validate_verdict(self) -> Self:
        if (self.sku_fit == "unknown") != (self.candidate_id is None):
            raise ValueError("candidate ID is required for a match or conflict only")
        if self.sku_fit == "match" and self.profile != "fit":
            raise ValueError("a match requires a compatible product profile")
        if not self.reason.strip():
            raise ValueError("a verdict requires a reason")
        return self


def judge_input(line: dict) -> JudgeInput:
    return JudgeInput.model_validate({
        "name": line["tender_name"],
        "unit": str(line["unit"]) if line.get("unit") else None,
        "candidates": line.get("candidates", []),
    })


class Judge:
    def __init__(self) -> None:
        self.model = os.environ.get("MATCH_JUDGE_MODEL") or DEFAULT_MODEL
        self.prompt_dir = Path(__file__).parent / "prompts" / PROMPT_VERSION
        self.system = (self.prompt_dir / "system.txt").read_text(encoding="utf-8")
        self.examples = json.loads((self.prompt_dir / "examples.json").read_text(encoding="utf-8"))
        self.version = digest([PROMPT_VERSION, SCHEMA_VERSION, self.system, self.examples, self.model, OPENAI_BASE_URL])
        self.chain = None

    def key(self, payload: JudgeInput, fingerprint: str, rules: str) -> str:
        return digest([self.version, fingerprint, rules, payload.model_dump()])

    def evaluate(self, payload: JudgeInput) -> tuple[Verdict, dict]:
        if self.chain is None:
            from langchain_openai import ChatOpenAI

            if not OPENAI_API_KEY:
                raise RuntimeError("OPENAI_API_KEY is required for evaluation")
            self.chain = ChatOpenAI(
                model=self.model, base_url=OPENAI_BASE_URL, api_key=OPENAI_API_KEY,
                timeout=60, max_retries=0, max_tokens=MAX_OUTPUT_TOKENS, use_responses_api=False,
                include_response_headers=True,
            ).bind(response_format={"type": "json_schema", "json_schema": {
                "name": "Verdict", "strict": True, "schema": Verdict.model_json_schema(),
            }})
        messages = [("system", self.system)]
        for example in self.examples:
            messages.extend([("human", canonical_json(example["input"])), ("ai", canonical_json(example["output"]))])
        messages.append(("human", payload.model_dump_json()))
        try:
            response = self.chain.invoke(messages)
        except LengthFinishReasonError as exc:
            raise JudgeResponseError("length", "the model reached its output limit", error_usage(exc)) from None
        except ContentFilterFinishReasonError as exc:
            raise JudgeResponseError("filtered", "the model response was filtered", error_usage(exc)) from None
        metadata = response.response_metadata
        usage = response_usage(metadata.get("token_usage") or {}, metadata.get("headers") or {})
        try:
            verdict = Verdict.model_validate_json(response.content)
        except ValidationError:
            raise JudgeResponseError("invalid", "the provider returned no valid structured verdict", usage) from None
        if verdict.candidate_id is not None and verdict.candidate_id not in {item.id for item in payload.candidates}:
            raise JudgeResponseError("invalid", "the verdict names an unknown SKU", usage)
        return verdict, usage


def confirms_match(line: dict, verdict: Verdict) -> bool:
    return verdict.sku_fit == "match" and any(
        candidate["id"] == verdict.candidate_id and not candidate["differences"]
        for candidate in line["candidates"]
    )
