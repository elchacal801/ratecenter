"""Tests for the enrichment pipeline with mocked HTTP responses."""

import pytest
import respx

from ratecenter.enricher import ALL_SOURCES, enrich_batch, extension_of, parse_phone
from tests.conftest import (
    LCG_XML_225_224,
    LCG_XML_281_454,
    LCG_XML_504_224,
    LCG_XML_504_294,
    LCG_XML_985_200,
    ROBOKILLER_HTML_225,
    WEBSEARCH_HTML_504_224,
)

# --- Phone parsing tests ---

class TestParsePhone:
    def test_e164(self):
        result = parse_phone("+12252240001")
        assert result is not None
        e164, npa, nxx, xxxx = result
        assert e164 == "+12252240001"
        assert npa == "225"
        assert nxx == "224"
        assert xxxx == "0001"

    def test_dashes(self):
        result = parse_phone("225-224-0001")
        assert result is not None
        assert result[0] == "+12252240001"

    def test_parens(self):
        result = parse_phone("(225) 224-0001")
        assert result is not None
        assert result[0] == "+12252240001"

    def test_bare_digits(self):
        result = parse_phone("2252240001")
        assert result is not None
        assert result[0] == "+12252240001"

    @pytest.mark.parametrize("written", [
        "225-224-0001 x12", "(225) 224-0001 ext. 12", "+1 225 224 0001;ext=12", "2252240001 #12",
    ])
    def test_an_extension_is_set_aside(self, written):
        assert parse_phone(written) == ("+12252240001", "225", "224", "0001")
        assert extension_of(written) == "12"
        assert extension_of("225-224-0001") is None

    def test_invalid(self):
        assert parse_phone("123") is None
        assert parse_phone("") is None
        assert parse_phone("not-a-number") is None

    @pytest.mark.parametrize("number", [
        "+52 55 1234 5678",  # Mexico City; its digits also spell New Jersey's 551-234
        "+33 6 12 34 56 78",
        "+61 412 345 678",
        "+84 912 345 678",
    ])
    def test_ten_digits_from_another_country_are_not_ours(self, number):
        assert parse_phone(number) is None
        assert parse_phone(number, strict=False) is None

    def test_the_caribbean_shares_our_country_code(self):
        assert parse_phone("+1 876 922 0123") is not None

    def test_all_five_numbers(self):
        numbers = [
            "+12252240001",
            "+12814543001",
            "+15042246001",
            "+15042944001",
            "+19852005001",
        ]
        for n in numbers:
            result = parse_phone(n)
            assert result is not None, f"Failed to parse {n}"


# --- Mocked enrichment tests ---

@pytest.fixture
def mock_routes():
    """Set up respx mocks for all sources."""
    with respx.mock(assert_all_called=False) as rsp:
        # LCG
        rsp.get("https://localcallingguide.com/xmlprefix.php", params__contains={"npa": "225", "nxx": "224"}).respond(
            200, text=LCG_XML_225_224
        )
        rsp.get("https://localcallingguide.com/xmlprefix.php", params__contains={"npa": "281", "nxx": "454"}).respond(
            200, text=LCG_XML_281_454
        )
        rsp.get("https://localcallingguide.com/xmlprefix.php", params__contains={"npa": "504", "nxx": "224"}).respond(
            200, text=LCG_XML_504_224
        )
        rsp.get("https://localcallingguide.com/xmlprefix.php", params__contains={"npa": "504", "nxx": "294"}).respond(
            200, text=LCG_XML_504_294
        )
        rsp.get("https://localcallingguide.com/xmlprefix.php", params__contains={"npa": "985", "nxx": "200"}).respond(
            200, text=LCG_XML_985_200
        )

        # RoboKiller (with robots.txt)
        rsp.get("https://lookup.robokiller.com/robots.txt").respond(200, text="User-agent: *\nAllow: /")
        rsp.get("https://lookup.robokiller.com/p/225-224-0001").respond(200, text=ROBOKILLER_HTML_225)
        rsp.get(url__startswith="https://lookup.robokiller.com/p/").respond(200, text="<html><body>No data</body></html>")

        # Telcodata (with robots.txt — simulate blocked)
        rsp.get("https://www.telcodata.us/robots.txt").respond(
            200, text="User-agent: *\nDisallow: /search"
        )
        rsp.get(url__startswith="https://www.telcodata.us/").respond(200, text="<html></html>")

        # DuckDuckGo — only return useful results for the 504-224 number
        rsp.get("https://html.duckduckgo.com/html/", params__contains={"q": '"504-224-6001"'}).respond(
            200, text=WEBSEARCH_HTML_504_224
        )
        rsp.get(url__startswith="https://html.duckduckgo.com/html/").respond(
            200, text="<html><body>No results</body></html>"
        )

        yield rsp


async def enrich_online(numbers, cache, **kwargs):
    """Every source and no database, which has to be asked for in full."""
    return await enrich_batch(
        numbers, cache, enabled_sources=set(ALL_SOURCES), prefix_network=True,
        use_warehouse=False, **kwargs,
    )


@pytest.mark.asyncio
async def test_lcg_fields_populate_for_all_five(tmp_cache, mock_routes):
    """Core LCG fields populate for all five test numbers."""
    numbers = [
        "+12252240001",
        "+12814543001",
        "+15042246001",
        "+15042944001",
        "+19852005001",
    ]
    results = await enrich_online(
        numbers, tmp_cache, concurrency=5, enable_twilio=False, enable_scrape=True
    )

    assert len(results) == 5

    for r in results:
        assert r.rate_center is not None, f"Missing rate_center for {r.e164}"
        assert r.rate_center_state is not None, f"Missing rate_center_state for {r.e164}"
        assert r.lata is not None, f"Missing lata for {r.e164}"
        assert "localcallingguide" in r.sources_consulted, f"LCG not consulted for {r.e164}"

    # Check specific rate centers
    by_e164 = {r.e164: r for r in results}
    assert by_e164["+12252240001"].rate_center == "BATONROUGE"
    assert by_e164["+12252240001"].rate_center_state == "LA"
    assert by_e164["+12814543001"].rate_center == "HOUSTON"
    assert by_e164["+12814543001"].rate_center_state == "TX"
    assert by_e164["+15042246001"].rate_center == "METAIRIE"
    assert by_e164["+15042944001"].rate_center == "NEWORLEANS"
    assert by_e164["+19852005001"].rate_center == "SLIDELL"


@pytest.mark.asyncio
async def test_robokiller_populates_for_spam_number(tmp_cache, mock_routes):
    """RoboKiller fields populate for the known spam number."""
    results = await enrich_online(
        ["+12252240001"], tmp_cache, concurrency=1, enable_twilio=False, enable_scrape=True
    )
    assert len(results) == 1
    r = results[0]
    assert r.spam_reputation == "negative"
    assert r.spam_total_calls is not None and r.spam_total_calls > 0
    assert r.spam_last_seen is not None
    assert "robokiller" in r.sources_consulted


@pytest.mark.asyncio
async def test_business_listings_are_read(tmp_cache, mock_routes):
    """Business listings are non-empty for a number a business publishes."""
    results = await enrich_online(
        ["+15042246001"], tmp_cache, concurrency=1, enable_twilio=False, enable_scrape=True
    )
    assert len(results) == 1
    r = results[0]
    assert len(r.business_listings) > 0
    listing_names = [bl.name.lower() for bl in r.business_listings]
    assert any("example window films" in name for name in listing_names)


@pytest.mark.asyncio
async def test_twilio_none_without_env_vars(tmp_cache, mock_routes, monkeypatch):
    """Twilio fields are None when env vars are absent."""
    monkeypatch.delenv("TWILIO_ACCOUNT_SID", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)

    results = await enrich_online(
        ["+12252240001"], tmp_cache, concurrency=1, enable_twilio=True, enable_scrape=False
    )
    assert len(results) == 1
    r = results[0]
    assert r.current_carrier is None
    assert r.line_type is None
    assert r.cnam is None


@pytest.mark.asyncio
async def test_985_200_bandwidth_clec(tmp_cache, mock_routes):
    """985-200 shows Bandwidth.com CLEC."""
    results = await enrich_online(
        ["+19852005001"], tmp_cache, concurrency=1, enable_twilio=False, enable_scrape=False
    )
    assert len(results) == 1
    r = results[0]
    assert r.block_carrier is not None
    assert "BANDWIDTH" in r.block_carrier.upper()


@pytest.mark.asyncio
async def test_504_294_tmobile(tmp_cache, mock_routes):
    """504-294 shows T-Mobile origin."""
    results = await enrich_online(
        ["+15042944001"], tmp_cache, concurrency=1, enable_twilio=False, enable_scrape=False
    )
    assert len(results) == 1
    r = results[0]
    assert r.block_carrier is not None
    assert "T-MOBILE" in r.block_carrier.upper()


@pytest.mark.asyncio
async def test_no_scrape_skips_robokiller_and_websearch(tmp_cache, mock_routes):
    """--no-scrape should skip RoboKiller and web search."""
    results = await enrich_online(
        ["+12252240001"], tmp_cache, concurrency=1, enable_twilio=False, enable_scrape=False
    )
    assert len(results) == 1
    r = results[0]
    assert "robokiller" not in r.sources_consulted
    assert "web_search" not in r.sources_consulted
    assert r.spam_reputation == "unknown"


@pytest.mark.asyncio
async def test_cache_hit_on_second_call(tmp_cache, mock_routes):
    """Second call for same prefix should hit cache."""
    # First call populates cache
    await enrich_online(
        ["+12252240001"], tmp_cache, concurrency=1, enable_twilio=False, enable_scrape=False
    )
    # Second call should use cache
    results = await enrich_online(
        ["+12252240001"], tmp_cache, concurrency=1, enable_twilio=False, enable_scrape=False
    )
    assert len(results) == 1
    assert results[0].rate_center == "BATONROUGE"
