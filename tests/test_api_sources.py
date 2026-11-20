"""Tests for API-based sources (FTC, IPQS, NumVerify) with mocked HTTP."""


import httpx
import pytest
import respx

from ratecenter.cache import ResponseCache
from ratecenter.config import set_config


@pytest.fixture(autouse=True)
def reset_config():
    """Reset config singleton after each test."""
    yield
    set_config(None)


@pytest.fixture
def tmp_cache(tmp_path):
    cache = ResponseCache(tmp_path / "test_cache")
    yield cache
    cache.close()


# --- IPQS Tests ---

class TestIpqs:
    @pytest.fixture(autouse=True)
    def setup_ipqs_config(self, monkeypatch):
        monkeypatch.setenv("IPQS_API_KEY", "test_ipqs_key")
        set_config(None)

    @respx.mock
    @pytest.mark.asyncio
    async def test_ipqs_high_risk(self, tmp_cache):
        from ratecenter.sources.ipqs import lookup

        respx.get(url__startswith="https://ipqualityscore.com/api/json/phone/").respond(200, json={
            "success": True,
            "fraud_score": 90,
            "active": True,
            "VOIP": True,
            "prepaid": False,
            "recent_abuse": True,
            "leaked": False,
        })

        async with httpx.AsyncClient() as client:
            result = await lookup(client, tmp_cache, "+12185525559")

        assert result["ipqs_fraud_score"] == 90
        assert result["ipqs_risk_level"] == "high"
        assert result["ipqs_active"] is True
        assert result["ipqs_voip"] is True
        assert result["ipqs_recent_abuse"] is True

    @respx.mock
    @pytest.mark.asyncio
    async def test_ipqs_low_risk(self, tmp_cache):
        from ratecenter.sources.ipqs import lookup

        respx.get(url__startswith="https://ipqualityscore.com/api/json/phone/").respond(200, json={
            "success": True,
            "fraud_score": 10,
            "active": True,
            "VOIP": False,
            "prepaid": False,
            "recent_abuse": False,
            "leaked": False,
        })

        async with httpx.AsyncClient() as client:
            result = await lookup(client, tmp_cache, "+12185525559")

        assert result["ipqs_risk_level"] == "low"

    @respx.mock
    @pytest.mark.asyncio
    async def test_ipqs_api_error(self, tmp_cache):
        from ratecenter.sources.ipqs import lookup

        respx.get(url__startswith="https://ipqualityscore.com/api/json/phone/").respond(200, json={
            "success": False,
            "message": "Invalid API key",
        })

        async with httpx.AsyncClient() as client:
            result = await lookup(client, tmp_cache, "+12185525559")

        assert result.get("_failed") is True


# --- NumVerify Tests ---

class TestNumverify:
    @pytest.fixture(autouse=True)
    def setup_numverify_config(self, monkeypatch):
        monkeypatch.setenv("NUMVERIFY_API_KEY", "test_nv_key")
        set_config(None)

    @respx.mock
    @pytest.mark.asyncio
    async def test_numverify_valid(self, tmp_cache):
        from ratecenter.sources.numverify import lookup

        respx.get("http://apilayer.net/api/validate").respond(200, json={
            "valid": True,
            "carrier": "T-Mobile",
            "line_type": "mobile",
            "location": "Minnesota",
        })

        async with httpx.AsyncClient() as client:
            result = await lookup(client, tmp_cache, "+12185525559")

        assert result["numverify_valid"] is True
        assert result["numverify_carrier"] == "T-Mobile"
        assert result["numverify_line_type"] == "mobile"
        assert result["numverify_location"] == "Minnesota"

    @respx.mock
    @pytest.mark.asyncio
    async def test_numverify_error_response(self, tmp_cache):
        from ratecenter.sources.numverify import lookup

        respx.get("http://apilayer.net/api/validate").respond(200, json={
            "error": {"type": "invalid_access_key", "info": "bad key"},
        })

        async with httpx.AsyncClient() as client:
            result = await lookup(client, tmp_cache, "+12185525559")

        assert result.get("_failed") is True
