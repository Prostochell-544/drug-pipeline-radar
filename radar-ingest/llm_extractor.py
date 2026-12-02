from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping

import httpx


class LLMExtractionError(RuntimeError):
    """Raised when an LLM request or its structured response is invalid."""


@dataclass
class LLMConfig:
    """Runtime configuration for an OpenAI-compatible chat-completions API."""

    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    api_key: str | None = None
    timeout: float = 60.0
    enabled: bool = True

    @classmethod
    def from_env(cls) -> "LLMConfig":
        """Build configuration from environment variables."""
        try:
            timeout = float(os.getenv("LLM_TIMEOUT", "60"))
        except ValueError as exc:
            raise LLMExtractionError("LLM_TIMEOUT must be a number") from exc

        if timeout <= 0:
            raise LLMExtractionError("LLM_TIMEOUT must be greater than zero")

        return cls(
            base_url=os.getenv(
                "LLM_BASE_URL", "https://api.openai.com/v1"
            ).rstrip("/"),
            model=os.getenv("LLM_MODEL", "gpt-4o-mini"),
            api_key=os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY"),
            timeout=timeout,
            enabled=os.getenv("RADAR_LLM_ENABLED", "1").strip().lower()
            not in {"0", "false", "no", "off"},
        )


# The schema is also sent to the model as an instruction. The deterministic
# validator below remains authoritative because some compatible APIs do not
# implement JSON Schema constrained output in the same way.
EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "cohort_nodes",
        "endpoints",
        "adverse_events",
        "guideline_differences",
        "competitors",
        "source_notes",
    ],
    "properties": {
        "cohort_nodes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "status", "quote"],
                "properties": {
                    "name": {"type": "string"},
                    "status": {"type": "string", "enum": ["confirmed", "hypothesis"]},
                    "quote": {"type": "string"},
                },
            },
        },
        "endpoints": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "endpoint_code", "status", "value", "unit",
                    "ci_low", "ci_high", "median_experimental",
                    "median_control", "denominator", "quote",
                ],
                "properties": {
                    "endpoint_code": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": [
                            "AVAILABLE",
                            "AVAILABLE_WITH_NOT_REACHED",
                            "NOT_EXTRACTED",
                            "NOT_APPLICABLE",
                        ],
                    },
                    "value": {"type": ["number", "null"]},
                    "unit": {"type": ["string", "null"]},
                    "ci_low": {"type": ["number", "null"]},
                    "ci_high": {"type": ["number", "null"]},
                    "median_experimental": {"type": ["number", "null"]},
                    "median_control": {"type": ["number", "null"]},
                    "denominator": {"type": ["integer", "null"]},
                    "quote": {"type": "string"},
                },
            },
        },
        "adverse_events": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["event", "grade", "quote"],
                "properties": {
                    "event": {"type": "string"},
                    "grade": {"type": ["integer", "null"]},
                    "quote": {"type": "string"},
                },
            },
        },
        "guideline_differences": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["topic", "finding", "quote"],
                "properties": {
                    "topic": {"type": "string"},
                    "finding": {"type": "string"},
                    "quote": {"type": "string"},
                },
            },
        },
        "competitors": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "time_horizon_years", "quote"],
                "properties": {
                    "name": {"type": "string"},
                    "time_horizon_years": {"type": ["number", "null"]},
                    "quote": {"type": "string"},
                },
            },
        },
        for field in numeric_endpoint_fields:
            _require_number_or_none(item[field], f"{loc}.{field}")
        denominator = item["denominator"]
        if denominator is not None and (
            isinstance(denominator, bool) or not isinstance(denominator, int)
        ):
            raise LLMExtractionError(f"{loc}.denominator must be an integer or null")
        if item["unit"] is not None and not isinstance(item["unit"], str):
            raise LLMExtractionError(f"{loc}.unit must be a string or null")
        if item["status"] in {"NOT_EXTRACTED", "NOT_APPLICABLE"}:
            numeric_values = [item[field] for field in numeric_endpoint_fields]
            if any(value is not None for value in numeric_values) or denominator is not None:
                raise LLMExtractionError(
                    f"{loc}: {item['status']} cannot contain numeric values"
                )
        _check_quote(item["quote"], loc, source_text)

    for index, item in enumerate(result["adverse_events"]):
        loc = f"adverse_events[{index}]"
        if not isinstance(item, Mapping):
            raise LLMExtractionError(f"{loc} must be an object")
        fields = {"event", "grade", "quote"}
        _require_keys(item, fields, fields, loc)
        _require_string(item["event"], f"{loc}.event")
        grade = item["grade"]
        if grade is not None and (
            isinstance(grade, bool) or not isinstance(grade, int)
        ):
            raise LLMExtractionError(f"{loc}.grade must be an integer or null")
        if grade is not None and grade < 3:
            raise LLMExtractionError(
                f"{loc}: only adverse events with Grade >= 3 may be included"
            )
        _check_quote(item["quote"], loc, source_text)

    for index, item in enumerate(result["guideline_differences"]):
        loc = f"guideline_differences[{index}]"
        if not isinstance(item, Mapping):
            raise LLMExtractionError(f"{loc} must be an object")
        fields = {"topic", "finding", "quote"}
        _require_keys(item, fields, fields, loc)
        _require_string(item["topic"], f"{loc}.topic")
        _require_string(item["finding"], f"{loc}.finding")
        _check_quote(item["quote"], loc, source_text)

    for index, item in enumerate(result["competitors"]):
        loc = f"competitors[{index}]"
        if not isinstance(item, Mapping):
            raise LLMExtractionError(f"{loc} must be an object")
        fields = {"name", "time_horizon_years", "quote"}
        _require_keys(item, fields, fields, loc)
        _require_string(item["name"], f"{loc}.name")
        _require_number_or_none(item["time_horizon_years"], f"{loc}.time_horizon_years")
        horizon = item["time_horizon_years"]
        if horizon is not None and not 0 <= horizon <= 5:
            raise LLMExtractionError(
                f"{loc}.time_horizon_years must be between 0 and 5"
            )
        _check_quote(item["quote"], loc, source_text)

    for index, note in enumerate(result["source_notes"]):
        _require_string(note, f"source_notes[{index}]", non_empty=False)

    return result


class LLMExtractor:
    """Extract clinical facts from source text using an OpenAI-compatible API."""

    def __init__(self, config: LLMConfig | None = None):
        self.config = config or LLMConfig.from_env()

    def extract(
        self,
        text: str,
        *,
        source_url: str | None = None,
        context: str | None = None,
        no_llm: bool = False,
    ) -> dict[str, Any] | None:
        """Return validated extraction JSON, or None when LLM is disabled."""
        if no_llm or not self.config.enabled:
            return None

        if not isinstance(text, str) or not text.strip():
            raise LLMExtractionError("Input source text is empty")
        if not self.config.base_url or not self.config.model:
            raise LLMExtractionError("LLM_BASE_URL and LLM_MODEL must be configured")
        if self.config.timeout <= 0:
            raise LLMExtractionError("LLM timeout must be greater than zero")

        system_prompt = (
            "You are a clinical-trial evidence extraction component. Return ONLY "
            "one JSON object matching the schema supplied by the user. Do not add "
            "Markdown or explanatory prose. Never invent or infer missing facts, "
            "dates, numbers, grades, endpoints, or comparators. Every extracted "
            "fact must contain an exact verbatim quotation copied from the source "
            "text. Use null for unavailable numeric values; absence is not zero. "
            "Classify cohort nodes as confirmed only when explicitly supported; "
            "otherwise use hypothesis. Include adverse events only when Grade 3 "
            "or higher is explicitly reported. Report Russian clinical-guideline "
            "differences and competitors within five years only if the supplied "
            "text supports them. If a fact is not supported, omit that array item."
        )
        user_payload = {
            "source_url": source_url,
            "context": context,
            "source_text": text,
            "required_json_schema": EXTRACTION_SCHEMA,
        }
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"

        request_body = {
            "model": self.config.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(user_payload, ensure_ascii=False),
                },
            ],
            # JSON mode is broadly supported by OpenAI-compatible providers.
            "response_format": {"type": "json_object"},
        }
        endpoint = f"{self.config.base_url.rstrip('/')}/chat/completions"

        try:
            response = httpx.post(
                endpoint,
                headers=headers,
                json=request_body,
                timeout=self.config.timeout,
            )
            response.raise_for_status()
            response_data = response.json()
            content = response_data["choices"][0]["message"]["content"]
        except httpx.TimeoutException as exc:
            raise LLMExtractionError(
                f"LLM request timed out after {self.config.timeout} seconds"
            ) from exc
        except httpx.HTTPStatusError as exc:
            body_preview = exc.response.text[:1000]
            raise LLMExtractionError(
                f"LLM API returned HTTP {exc.response.status_code}: {body_preview}"
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMExtractionError(f"LLM network error: {exc}") from exc
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMExtractionError(
                f"Unexpected response format from LLM API: {exc}"
            ) from exc

        parsed = _extract_json(content)
        return validate_extraction(parsed, source_text=text)


def extract_clinical_facts(
    text: str,
    *,
    source_url: str | None = None,
    context: str | None = None,
    no_llm: bool = False,
    config: LLMConfig | None = None,
) -> dict[str, Any] | None:
    """Convenience function for the pipeline and CLI."""
    extractor = LLMExtractor(config)
    return extractor.extract(
        text,
        source_url=source_url,
        context=context,
        no_llm=no_llm,
    )


# Compatibility alias for callers using the older class name.
LLMExtraction = LLMExtractor