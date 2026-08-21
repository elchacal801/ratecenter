"""The model client, and what it does when the answer is unusable.

Never hits the network. What is pinned here is the failure behaviour, because
that is what decides whether a bad answer becomes an enforcement record: a
refusal, a malformed body, or a missing key must raise with the document named,
never return an empty result that reads as "this document named nobody".
"""

import json

import httpx
import pytest
import respx

from phonenum_osint.exceptions import SourceAuthError, SourceParseError
from phonenum_osint.llm import LLMClient, LLMError, LLMRetryable, Usage

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


def api(router, *, status: int = 200, body: dict | None = None, text: str | None = None):
    kwargs = {}
    if text is not None:
        kwargs["text"] = text
    else:
        kwargs["json"] = body
    return router.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(status, **kwargs)
    )


def ok_body(payload: dict, **extra) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload)}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 900, "output_tokens": 40},
        **extra,
    }


class TestAvailability:
    def test_a_missing_key_is_not_a_silent_no_op(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        assert LLMClient().is_available() is False

    def test_the_environment_variable_is_read(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
        assert LLMClient().is_available() is True

    def test_an_explicit_key_wins(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
        assert LLMClient(api_key="explicit").api_key == "explicit"

    @respx.mock
    async def test_calling_without_a_key_raises_rather_than_returning_nothing(
        self, monkeypatch
    ):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        async with httpx.AsyncClient() as client:
            with pytest.raises(SourceAuthError, match="no API key"):
                await LLMClient().complete_json(
                    client, system="s", user="u", schema=SCHEMA, context="DA-26-1"
                )


class TestRequestShape:
    @respx.mock
    async def test_the_request_carries_the_documented_headers_and_schema(self):
        route = api(respx.mock, body=ok_body({"answer": "yes"}))
        async with httpx.AsyncClient() as client:
            await LLMClient(api_key="k", model="claude-opus-5").complete_json(
                client, system="sys", user="doc", schema=SCHEMA, context="DA-26-1"
            )
        request = route.calls[0].request
        assert request.headers["x-api-key"] == "k"
        assert request.headers["anthropic-version"] == "2023-06-01"
        sent = json.loads(request.content)
        assert sent["model"] == "claude-opus-5"
        assert sent["output_config"]["format"] == {"type": "json_schema", "schema": SCHEMA}
        assert sent["system"] == "sys"

    @respx.mock
    async def test_the_key_never_appears_in_the_body(self):
        route = api(respx.mock, body=ok_body({"answer": "yes"}))
        async with httpx.AsyncClient() as client:
            await LLMClient(api_key="secret-key").complete_json(
                client, system="s", user="u", schema=SCHEMA
            )
        assert b"secret-key" not in route.calls[0].request.content


class TestFailureModes:
    @respx.mock
    async def test_a_refusal_is_an_error_not_an_empty_answer(self):
        api(respx.mock, body={
            "content": [{"type": "text", "text": "{}"}],
            "stop_reason": "refusal",
            "stop_details": {"type": "refusal", "category": "cyber"},
            "usage": {"input_tokens": 10, "output_tokens": 1},
        })
        async with httpx.AsyncClient() as client:
            with pytest.raises(LLMError, match="declined"):
                await LLMClient(api_key="k").complete_json(
                    client, system="s", user="u", schema=SCHEMA, context="DA-26-9"
                )

    @respx.mock
    async def test_a_non_json_body_is_a_parse_error_naming_the_document(self):
        api(respx.mock, body={
            "content": [{"type": "text", "text": "I could not do that."}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        })
        async with httpx.AsyncClient() as client:
            with pytest.raises(SourceParseError, match="DA-26-9"):
                await LLMClient(api_key="k").complete_json(
                    client, system="s", user="u", schema=SCHEMA, context="DA-26-9"
                )

    @respx.mock
    async def test_a_response_with_no_text_block_raises(self):
        api(respx.mock, body={"content": [], "stop_reason": "end_turn", "usage": {}})
        async with httpx.AsyncClient() as client:
            with pytest.raises(LLMError, match="no text block"):
                await LLMClient(api_key="k").complete_json(
                    client, system="s", user="u", schema=SCHEMA
                )

    @respx.mock
    async def test_a_bad_request_is_not_retried(self):
        # A 400 is a bad request, not bad luck. Retrying it burns quota and
        # delays the real error.
        route = api(respx.mock, status=400, text="max_tokens too large")
        async with httpx.AsyncClient() as client:
            with pytest.raises(LLMError, match="HTTP 400"):
                await LLMClient(api_key="k").complete_json(
                    client, system="s", user="u", schema=SCHEMA
                )
        assert route.call_count == 1

    @respx.mock
    async def test_a_rate_limit_is_retried_then_surfaces(self):
        route = api(respx.mock, status=429, text="slow down")
        async with httpx.AsyncClient() as client:
            with pytest.raises(LLMRetryable, match="429"):
                await LLMClient(api_key="k").complete_json(
                    client, system="s", user="u", schema=SCHEMA
                )
        assert route.call_count > 1

    @respx.mock
    async def test_an_auth_failure_says_to_check_the_key(self):
        api(respx.mock, status=401, text="unauthorized")
        async with httpx.AsyncClient() as client:
            with pytest.raises(SourceAuthError, match="check the API key"):
                await LLMClient(api_key="k").complete_json(
                    client, system="s", user="u", schema=SCHEMA
                )


class TestUsage:
    @respx.mock
    async def test_tokens_are_accumulated_so_a_run_can_report_its_cost(self):
        api(respx.mock, body=ok_body({"answer": "a"}))
        llm = LLMClient(api_key="k")
        async with httpx.AsyncClient() as client:
            await llm.complete_json(client, system="s", user="u", schema=SCHEMA)
            await llm.complete_json(client, system="s", user="u", schema=SCHEMA)
        assert llm.usage.calls == 2
        assert llm.usage.input_tokens == 1800
        assert llm.usage.output_tokens == 80

    def test_cost_is_computed_from_the_configured_rates(self):
        usage = Usage(input_tokens=1_000_000, output_tokens=200_000, calls=3)
        assert usage.cost(5.00, 25.00) == 10.0
