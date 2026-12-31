"""Client for a local LLM served by LM Studio (OpenAI-compatible API)."""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

from .config import settings


class LLMUnavailable(RuntimeError):
    """LM Studio is not running, has no model loaded, or timed out."""


class LLMBadOutput(RuntimeError):
    """The model answered, but not with usable JSON."""


_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def extract_json(text: str) -> dict[str, Any]:
    """Pull a JSON object out of a model reply (handles <think> blocks and ``` fences)."""
    text = _THINK_RE.sub("", text or "").strip()
    fence = _FENCE_RE.search(text)
    if fence:
        text = fence.group(1).strip()
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            value = json.loads(text[start:end + 1])
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError as exc:
            raise LLMBadOutput(f"Model output was not valid JSON: {exc}") from exc
    raise LLMBadOutput("Model output did not contain a JSON object.")


class LMStudioClient:
    def __init__(self, base_url: str | None = None, model: str | None = None,
                 timeout: float | None = None):
        self.base_url = (base_url or settings.lmstudio_base_url).rstrip("/")
        self.model = model if model is not None else settings.lmstudio_model
        self.timeout = timeout or settings.lmstudio_timeout_seconds

    def list_models(self) -> list[str]:
        try:
            r = httpx.get(f"{self.base_url}/models", timeout=5)
            r.raise_for_status()
        except httpx.HTTPError as exc:
            raise LLMUnavailable(
                f"LM Studio is not reachable at {self.base_url} ({exc.__class__.__name__}). "
                "Open LM Studio, load a model, and start the local server.") from exc
        return [m["id"] for m in r.json().get("data", [])]

    def resolve_model(self) -> str:
        if self.model:
            return self.model
        models = [m for m in self.list_models() if "embed" not in m.lower()]
        if not models:
            raise LLMUnavailable("LM Studio is running but no chat model is loaded.")
        return models[0]

    def status(self) -> dict[str, Any]:
        try:
            models = self.list_models()
            return {"available": True, "base_url": self.base_url, "models": models,
                    "model": self.model or next((m for m in models if "embed" not in m.lower()), None)}
        except LLMUnavailable as exc:
            return {"available": False, "base_url": self.base_url, "error": str(exc)}

    def chat_json(self, system: str, user: str, schema: dict[str, Any] | None = None,
                  temperature: float = 0.2, max_tokens: int = 2000) -> tuple[dict[str, Any], str]:
        """Return (parsed JSON object, model id)."""
        model = self.resolve_model()
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "result", "strict": True, "schema": schema},
            }
        try:
            r = httpx.post(f"{self.base_url}/chat/completions", json=payload, timeout=self.timeout)
            if r.status_code == 400 and schema is not None:
                # Older LM Studio builds / some models reject structured output: retry plain.
                payload.pop("response_format")
                r = httpx.post(f"{self.base_url}/chat/completions", json=payload,
                               timeout=self.timeout)
            r.raise_for_status()
        except httpx.TimeoutException as exc:
            raise LLMUnavailable(
                f"LM Studio did not answer within {self.timeout:.0f}s. Try a smaller model.") from exc
        except httpx.HTTPStatusError as exc:
            raise LLMUnavailable(f"LM Studio returned {exc.response.status_code}: "
                                 f"{exc.response.text[:300]}") from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailable(f"LM Studio is not reachable at {self.base_url}: {exc}") from exc

        try:
            content = r.json()["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise TypeError
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMBadOutput("Malformed response from LM Studio.") from exc
        return extract_json(content), model
