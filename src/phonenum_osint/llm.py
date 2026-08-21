"""Reading published documents that are prose rather than data.

The enforcement appendices are tables, and `bulk/fcc_enforcement` extracts them
deterministically against an exact key -- 137 of 137 on DA 25-694, 1,190 of
1,190 on DA 25-737. Nothing here replaces that. What this is for is the part no
table extractor can do: deciding what a freshly discovered document *is*, and
pulling a recipient out of a cease-and-desist letter that names it in a
sentence.

Deliberately raw HTTP rather than the SDK, so the package gains no dependency
for a path most installs never take. httpx and tenacity are already here.

The rules this operates under, which are the same rules the rest of the ingest
follows:

* **Opt-in.** Nothing calls this unless an operator asks for it by flag. It
  costs money and it talks to a third party.
* **Nothing about a subject is ever sent.** The input is a published government
  document. A subject's number, name, or case reference must never reach this
  module -- the disclosure log exists for identifiers, and no identifier
  belongs in a prompt.
* **A model's answer is evidence, not a verdict.** Every extracted row keeps
  the document it came from and the sentence that supports it, and is marked
  as model-derived so an analyst can see the basis in a case file.
* **Fail loudly.** A malformed response, a refusal, or a missing key raises
  with the document ID rather than returning an empty result that reads as
  "this document named nobody".
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from phonenum_osint.exceptions import SourceAuthError, SourceParseError

logger = logging.getLogger(__name__)

NAME = "anthropic"
API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"


class LLMError(Exception):
    """The model could not be asked, or its answer could not be used."""


class LLMRetryable(LLMError):
    """A rate limit or server error worth retrying."""


@dataclass
class Usage:
    """Tokens spent, so a run can report what it cost rather than guess."""

    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0

    def add(self, payload: dict[str, Any]) -> None:
        usage = payload.get("usage") or {}
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)
        self.calls += 1

    def cost(self, input_per_mtok: float, output_per_mtok: float) -> float:
        return round(
            self.input_tokens / 1_000_000 * input_per_mtok
            + self.output_tokens / 1_000_000 * output_per_mtok,
            4,
        )


@dataclass
class LLMClient:
    """One narrow call: a document in, a JSON object out, against a schema.

    `output_config.format` constrains the response to the schema, so the first
    content block is valid JSON and there is no prose to strip.
    """

    api_key: str | None = None
    model: str = "claude-opus-5"
    effort: str = "low"
    max_tokens: int = 4096
    timeout: float = 120.0
    usage: Usage = field(default_factory=Usage)

    def __post_init__(self) -> None:
        # An explicit key wins; otherwise the standard environment variable.
        # The key is never logged, never stored in the warehouse, and never
        # written into a record -- same rule as every other credential here.
        self.api_key = self.api_key or os.environ.get("ANTHROPIC_API_KEY")

    def is_available(self) -> bool:
        return bool(self.api_key)

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise SourceAuthError(
                NAME,
                "no API key: set ANTHROPIC_API_KEY or [sources.anthropic] api_key "
                "in config.toml. Classification falls back to keywords without it.",
            )
        return {
            "x-api-key": self.api_key,
            "anthropic-version": API_VERSION,
            "content-type": "application/json",
        }

    @retry(
        retry=retry_if_exception_type(LLMRetryable),
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=2, min=2, max=30),
        reraise=True,
    )
    async def complete_json(
        self,
        client: httpx.AsyncClient,
        *,
        system: str,
        user: str,
        schema: dict[str, Any],
        context: str = "",
    ) -> dict[str, Any]:
        """Ask for one JSON object shaped like `schema`.

        `context` names what is being read, so a failure says which document
        rather than only which HTTP status.
        """
        body = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": {
                "effort": self.effort,
                "format": {"type": "json_schema", "schema": schema},
            },
        }
        try:
            resp = await client.post(
                API_URL, headers=self._headers(), json=body, timeout=self.timeout
            )
        except httpx.HTTPError as exc:
            raise LLMRetryable(f"{context}: transport failure ({exc})") from exc

        if resp.status_code == 429 or resp.status_code >= 500:
            raise LLMRetryable(
                f"{context}: HTTP {resp.status_code} from the model API"
            )
        if resp.status_code == 401 or resp.status_code == 403:
            raise SourceAuthError(NAME, f"{context}: HTTP {resp.status_code}, check the API key")
        if resp.status_code >= 400:
            # A 400 is a bad request, not bad luck: surface it rather than retry.
            raise LLMError(f"{context}: HTTP {resp.status_code}: {resp.text[:300]}")

        payload = resp.json()
        self.usage.add(payload)

        # A safety decline is a real outcome and must not read as "found nothing".
        if payload.get("stop_reason") == "refusal":
            details = payload.get("stop_details") or {}
            raise LLMError(
                f"{context}: the model declined to answer "
                f"({details.get('category', 'no category given')})"
            )

        text = next(
            (b.get("text") for b in payload.get("content", []) if b.get("type") == "text"),
            None,
        )
        if not text:
            raise LLMError(f"{context}: the response carried no text block")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SourceParseError(NAME, f"{context}: response was not JSON ({exc})") from exc
        if not isinstance(data, dict):
            raise SourceParseError(NAME, f"{context}: response was not a JSON object")
        return data


def client_from_config(cfg) -> LLMClient:
    """Build a client from `[sources.anthropic]`, without reading the key aloud."""
    source = getattr(getattr(cfg, "sources", None), "anthropic", None)
    if source is None:
        return LLMClient()
    return LLMClient(
        api_key=source.api_key,
        model=source.model,
        effort=source.effort,
        max_tokens=source.max_tokens,
    )
