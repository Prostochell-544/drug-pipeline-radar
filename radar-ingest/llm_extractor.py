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
        try:
            timeout = float(os.getenv("LLM_TIMEOUT", "60"))
        except ValueError as exc:
            raise LLMExtractionError("LLM_TIMEOUT must be a number") from exc
        if timeout <= 0:
            raise LLMExtractionError("LLM_TIMEOUT must be greater than zero")
        return cls(
            base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
            model=os.getenv("LLM_MODEL", "gpt-4o-mini"),
            api_key=os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY"),
            timeout=timeout,
            enabled=os.getenv("RADAR_LLM_ENABLED", "1").strip().lower()
            not in {"0", "false", "no", "off"},
        )


# Числовые поля эндпоинта (denominator проверяется отдельно как int).
numeric_endpoint_fields = [
    "value", "ci_low", "ci_high", "median_experimental", "median_control",
]

EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "cohort_nodes", "endpoints", "adverse_events",
        "guideline_differences", "competitors", "source_notes",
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
                            "AVAILABLE", "AVAILABLE_WITH_NOT_REACHED",
                            "NOT_EXTRACTED", "NOT_APPLICABLE",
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
        "source_notes": {"type": "array", "items": {"type": "string"}},
    },
}


# --- helpers -----------------------------------------------------------------------------


def _extract_json(content: str) -> dict[str, Any]:
    if not isinstance(content, str) or not content.strip():
        raise LLMExtractionError("LLM response content is empty")
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise LLMExtractionError("Invalid JSON from LLM: no JSON object found")
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise LLMExtractionError(f"Invalid JSON from LLM: {exc}") from exc
    if not isinstance(data, dict):
        raise LLMExtractionError("LLM output must be a JSON object")
    return data


def _require_keys(item: Mapping[str, Any], required: set[str], allowed: set[str], loc: str) -> None:
    if not isinstance(item, Mapping):
        raise LLMExtractionError(f"{loc} must be an object")
    missing = required - set(item.keys())
    extra = set(item.keys()) - allowed
    if missing:
        raise LLMExtractionError(f"{loc}: missing keys {sorted(missing)}")
    if extra:
        raise LLMExtractionError(f"{loc}: unexpected keys {sorted(extra)}")


def _require_string(value: Any, loc: str, *, non_empty: bool = True) -> None:
    if not isinstance(value, str):
        raise LLMExtractionError(f"{loc} must be a string")
    if non_empty and not value.strip():
        raise LLMExtractionError(f"{loc} must be a non-empty string")


def _require_number_or_none(value: Any, loc: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LLMExtractionError(f"{loc} must be a number or null")


def _normalise_ws(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    # tolerate different quote glyphs coming back from various providers
    for src, dst in [
        ("«", '"'), ("»", '"'), ("„", '"'), ("“", '"'), ("”", '"'),
        ("‘", "'"), ("’", "'"),
    ]:
        text = text.replace(src, dst)
    return text


def _number_in_text(value: float | int, text: str) -> bool:
    """Число модели должно дословно присутствовать в цитате (0.47 ≡ 0,47; 47 ≡ 47.0)."""
    found = {float(m.replace(",", ".")) for m in re.findall(r"\d+(?:[.,]\d+)?", text or "")}
    return any(abs(float(value) - f) < 1e-9 for f in found)


def _check_quote(quote: Any, loc: str, source_text: str) -> None:
    _require_string(quote, f"{loc}.quote")
    if _normalise_ws(quote) not in _normalise_ws(source_text):
        raise LLMExtractionError(f"{loc}.quote is not a verbatim substring of the source")


def validate_extraction(data: Mapping[str, Any], *, source_text: str) -> dict[str, Any]:
    """Structural + verbatim-quote validation. Mirrors check_staged_record in radar_db."""
    if not isinstance(data, Mapping):
        raise LLMExtractionError("LLM output must be a JSON object")
    required = {"cohort_nodes", "endpoints", "adverse_events",
                "guideline_differences", "competitors", "source_notes"}
    _require_keys(data, required, required, "root")
    result = dict(data)
    for key in required:
        if not isinstance(result[key], list):
            raise LLMExtractionError(f"{key} must be an array")

    for i, item in enumerate(result["cohort_nodes"]):
        loc = f"cohort_nodes[{i}]"
        fields = {"name", "status", "quote"}
        _require_keys(item, fields, fields, loc)
        _require_string(item["name"], f"{loc}.name")
        if item["status"] not in {"confirmed", "hypothesis"}:
            raise LLMExtractionError(f"{loc}.status must be 'confirmed' or 'hypothesis'")
        _check_quote(item["quote"], loc, source_text)

    for i, item in enumerate(result["endpoints"]):
        loc = f"endpoints[{i}]"
        fields = {"endpoint_code", "status", "value", "unit", "ci_low", "ci_high",
                  "median_experimental", "median_control", "denominator", "quote"}
        _require_keys(item, fields, fields, loc)
        _require_string(item["endpoint_code"], f"{loc}.endpoint_code")
        if item["status"] not in {"AVAILABLE", "AVAILABLE_WITH_NOT_REACHED",
                                  "NOT_EXTRACTED", "NOT_APPLICABLE"}:
            raise LLMExtractionError(f"{loc}.status invalid")
        for field in numeric_endpoint_fields:
            _require_number_or_none(item[field], f"{loc}.{field}")
        denom = item["denominator"]
        if denom is not None and (isinstance(denom, bool) or not isinstance(denom, int)):
            raise LLMExtractionError(f"{loc}.denominator must be an integer or null")
        if item["unit"] is not None and not isinstance(item["unit"], str):
            raise LLMExtractionError(f"{loc}.unit must be a string or null")
        if item["status"] in {"NOT_EXTRACTED", "NOT_APPLICABLE"}:
            if any(item[f] is not None for f in numeric_endpoint_fields) or denom is not None:
                raise LLMExtractionError(f"{loc}: {item['status']} cannot contain numeric values")
        _check_quote(item["quote"], loc, source_text)
        for field in numeric_endpoint_fields:
            if item[field] is not None and not _number_in_text(item[field], item["quote"]):
                raise LLMExtractionError(f"{loc}.{field} = {item[field]} не встречается в цитате — число отклонено")
        if denom is not None and not _number_in_text(denom, item["quote"]):
            raise LLMExtractionError(f"{loc}.denominator = {denom} не встречается в цитате")

    for i, item in enumerate(result["adverse_events"]):
        loc = f"adverse_events[{i}]"
        fields = {"event", "grade", "quote"}
        _require_keys(item, fields, fields, loc)
        _require_string(item["event"], f"{loc}.event")
        grade = item["grade"]
        if grade is not None:
            if isinstance(grade, bool) or not isinstance(grade, int):
                raise LLMExtractionError(f"{loc}.grade must be an integer or null")
            if grade < 3:
                raise LLMExtractionError(f"{loc}: only Grade >= 3 adverse events may be included")
        _check_quote(item["quote"], loc, source_text)

    for i, item in enumerate(result["guideline_differences"]):
        loc = f"guideline_differences[{i}]"
        fields = {"topic", "finding", "quote"}
        _require_keys(item, fields, fields, loc)
        _require_string(item["topic"], f"{loc}.topic")
        _require_string(item["finding"], f"{loc}.finding")
        _check_quote(item["quote"], loc, source_text)

    for i, item in enumerate(result["competitors"]):
        loc = f"competitors[{i}]"
        fields = {"name", "time_horizon_years", "quote"}
        _require_keys(item, fields, fields, loc)
        _require_string(item["name"], f"{loc}.name")
        _require_number_or_none(item["time_horizon_years"], f"{loc}.time_horizon_years")
        horizon = item["time_horizon_years"]
        if horizon is not None and not 0 <= horizon <= 5:
            raise LLMExtractionError(f"{loc}.time_horizon_years must be between 0 and 5")
        _check_quote(item["quote"], loc, source_text)

    for i, note in enumerate(result["source_notes"]):
        _require_string(note, f"source_notes[{i}]", non_empty=False)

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
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
            "response_format": {"type": "json_object"},
        }
        endpoint = f"{self.config.base_url.rstrip('/')}/chat/completions"

        try:
            response = httpx.post(endpoint, headers=headers, json=request_body,
                                  timeout=self.config.timeout)
            response.raise_for_status()
            response_data = response.json()
            content = response_data["choices"][0]["message"]["content"]
        except httpx.TimeoutException as exc:
            raise LLMExtractionError(
                f"LLM request timed out after {self.config.timeout} seconds"
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise LLMExtractionError(
                f"LLM API returned HTTP {exc.response.status_code}: {exc.response.text[:1000]}"
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMExtractionError(f"LLM network error: {exc}") from exc
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMExtractionError(f"Unexpected response format from LLM API: {exc}") from exc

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
    extractor = LLMExtractor(config)
    return extractor.extract(text, source_url=source_url, context=context, no_llm=no_llm)


LLMExtraction = LLMExtractor

def run_on_snapshot(db_path: Any, snapshot_id: str, *, limit: int = 20) -> int:
    """Проходит публикации среза с аннотациями и сохраняет проверенные извлечения.

    Результат — JSON рядом с сырыми срезами (``data/snapshots/<дата>/llm/PMID.json``).
    В скоринг он не попадает автоматически: число из LLM становится баллом только
    после проверки аналитиком (``analyst_inputs``) — так сохраняется проверяемость.
    """
    import sqlite3
    from datetime import date
    from pathlib import Path

    import radar_db

    out_dir = radar_db.DATA_DIR / "snapshots" / snapshot_id / "llm"
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        "SELECT external_id, source_url, json_extract(normalized_json, '$.publication.abstract_text') "
        "FROM staged_records WHERE snapshot_id = ? AND record_kind = 'PUBLICATION' "
        "AND json_extract(normalized_json, '$.publication.abstract_text') IS NOT NULL LIMIT ?",
        (snapshot_id, limit),
    ).fetchall()
    conn.close()
    extractor = LLMExtractor()
    n = 0
    for external_id, url, abstract in rows:
        try:
            result = extractor.extract(abstract, source_url=url, context="clinical trial abstract")
        except LLMExtractionError as exc:
            result = {"rejected": str(exc)}
        if result is None:
            continue
        doc = {"external_id": external_id, "source_url": url, "model": extractor.config.model, "result": result}
        (out_dir / f"{external_id.replace(':', '_')}.json").write_text(
            json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        n += 1
    return n
