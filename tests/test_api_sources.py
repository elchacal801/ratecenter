"""Tests for API-based sources (FTC, IPQS, NumVerify) with mocked HTTP."""


import pytest
import respx
import httpx

from phonenum_osint.cache import ResponseCache
from phonenum_osint.config import set_config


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


# --- FTC DNC Tests ---

class TestFtcDnc:
    @pytest.fixture(autouse=True)
    def setup_ftc_config(self, monkeypatch):
        monkeypatch.setenv("FTC_DATA_GOV_API_KEY", "test_ftc_key")
        set_config(None)  # Force reload

    @respx.mock
    @pytest.mark.asyncio
    async def test_ftc_with_complaints(self, tmp_cache):
        from phonenum_osint.sources.ftc_dnc import lookup

        respx.get("https://api.ftc.gov/v0/dnc-complaints").respond(200, json={
            "data": [
                {"attributes": {"created_date": "2024-01-15T00:00:00", "subject": "Robocalls"}},
                {"attributes": {"created_date": "2024-03-20T00:00:00", "subject": "Telemarketing"}},
                {"attributes": {"created_date": "2024-06-01T00:00:00", "subject": "Robocalls"}},
            ]
        })

        async with httpx.AsyncClient() as client:
            result = await lookup(client, tmp_cache, "+12185525559")

        assert result["ftc_complaint_count"] == 3
        assert result["ftc_first_complaint"] == "2024-01-15"
        assert result["ftc_last_complaint"] == "2024-06-01"
        assert "Robocalls" in result["ftc_subjects"]
        assert "Telemarketing" in result["ftc_subjects"]

    @respx.mock
    @pytest.mark.asyncio
    async def test_ftc_no_complaints(self, tmp_cache):
        from phonenum_osint.sources.ftc_dnc import lookup

        respx.get("https://api.ftc.gov/v0/dnc-complaints").respond(200, json={"data": []})

        async with httpx.AsyncClient() as client:
            result = await lookup(client, tmp_cache, "+12185525559")

        assert result["ftc_complaint_count"] == 0

    @pytest.mark.asyncio
    async def test_ftc_skipped_without_key(self, tmp_cache, monkeypatch):
        from phonenum_osint.sources.ftc_dnc import lookup

        monkeypatch.delenv("FTC_DATA_GOV_API_KEY", raising=False)
        set_config(None)

        async with httpx.AsyncClient() as client:
            result = await lookup(client, tmp_cache, "+12185525559")

        assert result["_skipped"] is True


# --- IPQS Tests ---

class TestIpqs:
    @pytest.fixture(autouse=True)
    def setup_ipqs_config(self, monkeypatch):
        monkeypatch.setenv("IPQS_API_KEY", "test_ipqs_key")
        set_config(None)

    @respx.mock
    @pytest.mark.asyncio
    async def test_ipqs_high_risk(self, tmp_cache):
        from phonenum_osint.sources.ipqs import lookup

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
        from phonenum_osint.sources.ipqs import lookup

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
        from phonenum_osint.sources.ipqs import lookup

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
        from phonenum_osint.sources.numverify import lookup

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
        from phonenum_osint.sources.numverify import lookup

        respx.get("http://apilayer.net/api/validate").respond(200, json={
            "error": {"type": "invalid_access_key", "info": "bad key"},
        })

        async with httpx.AsyncClient() as client:
            result = await lookup(client, tmp_cache, "+12185525559")

        assert result.get("_failed") is True
