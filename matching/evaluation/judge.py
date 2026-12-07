"""Versioned structured position judgements via ProxyAPI."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from matching.config import OPENAI_API_KEY, OPENAI_BASE_URL
from matching.evaluation.policy import canonical_json, digest

PROMPT_VERSION = "v1"
SCHEMA_VERSION = "1"
DEFAULT_MODEL = "openai/gpt-5-mini"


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
                timeout=20, max_retries=0, max_tokens=1024, use_responses_api=False,
            ).with_structured_output(Verdict, method="json_schema", strict=True, include_raw=True)
        messages = [("system", self.system)]
        for example in self.examples:
            messages.extend([("human", canonical_json(example["input"])), ("ai", canonical_json(example["output"]))])
        messages.append(("human", payload.model_dump_json()))
        result = self.chain.invoke(messages)
        verdict = result["parsed"]
        if verdict is None:
            raise ValueError("the provider returned no valid structured verdict")
        if verdict.candidate_id is not None and verdict.candidate_id not in {item.id for item in payload.candidates}:
            raise ValueError("the verdict names an unknown SKU")
        return verdict, result["raw"].usage_metadata or {}


def confirms_match(line: dict, verdict: Verdict) -> bool:
    return verdict.sku_fit == "match" and any(
        candidate["id"] == verdict.candidate_id and not candidate["differences"]
        for candidate in line["candidates"]
    )
