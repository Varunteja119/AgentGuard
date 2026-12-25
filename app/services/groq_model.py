"""Groq's OpenAI-compatible native tool-call transport, without a new dependency."""

import json
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection

DEFAULT_MODEL = "openai/gpt-oss-20b"
MAX_COMPLETION_BYTES = 131072


class ModelCallError(RuntimeError):
    """No usable model response; no action should be submitted."""

    def __init__(self, message, *, http_status=None):
        super().__init__(message)
        self.http_status = http_status


@dataclass(frozen=True)
class GroqToolModel:
    api_key: str = field(repr=False)
    model: str = DEFAULT_MODEL

    def __post_init__(self):
        if (
            not isinstance(self.api_key, str)
            or not self.api_key.strip()
            or not self.api_key.isascii()
            or not self.api_key.isprintable()
        ):
            raise ValueError("a valid Groq API key is required")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("a model name is required")

    def __call__(self, messages: list, tools: list) -> dict:
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "max_completion_tokens": 1024,
        }
        connection = HTTPSConnection("api.groq.com", timeout=30)
        try:
            connection.request(
                "POST",
                "/openai/v1/chat/completions",
                body=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            if response.status != 200:
                raise ModelCallError(
                    f"Groq returned HTTP {response.status}", http_status=response.status
                )
            body = response.read(MAX_COMPLETION_BYTES + 1)
        except (OSError, HTTPException) as exc:
            raise ModelCallError("Groq connection failed") from exc
        finally:
            connection.close()
        if len(body) > MAX_COMPLETION_BYTES:
            raise ModelCallError("Groq response too large")
        try:
            decoded = json.loads(body)
        except (ValueError, UnicodeError) as exc:
            raise ModelCallError("Invalid Groq response") from exc
        if not isinstance(decoded, dict):
            raise ModelCallError("Invalid Groq response")
        return decoded
