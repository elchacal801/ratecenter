"""The LocalCallingGuide bulk crawl: parsing, politeness, and what it closes.

Never hits the network. The XML shape mirrors what the live endpoint returns
for a prefix query, which the per-prefix source has been parsing all along.
"""

import httpx
import pytest
import respx

from phonenum_osint.bulk import DATASETS, DEFAULT_DATASETS, Payload, lcg_prefixes
from phonenum_osint.exceptions import BulkFetchError, BulkSchemaError
from phonenum_osint.sources.localcallingguide import lookup_local
from phonenum_osint.sync import resolve_sources

NPA_INDEX = """<html><body><table>
<tr><th>NPA</th><th>Region</th></tr>
<tr><td>201</td><td>New Jersey</td></tr>
<tr><td>225</td><td>Louisiana</td></tr>
<tr><td>200-299</td><td>range label, not an area code</td></tr>
</table></body></html>"""

XML_225 = """<?xml version="1.0"?>
<root>
  <prefixdata>
    <npa>225</npa><nxx>224</nxx><rc>BATONROUGE</rc><region>LA</region>
    <lata>478</lata><rc-lat>30.4515</rc-lat><rc-lon>-91.1871</rc-lon>
    <ocn>9546</ocn><company-name>BANDWIDTH.COM CLEC LLC</company-name>
    <switch>BTRGLAADDS0</switch><ilec-ocn>9208</ilec-ocn>
    <effdate>2015-01-15</effdate>
  </prefixdata>
  <prefixdata>
    <npa>225</npa><nxx>225</nxx><rc>BATONROUGE</rc><region>LA</region>
    <lata>478</lata><rc-lat>30.4515</rc-lat><rc-lon>-91.1871</rc-lon>
    <ocn>9635</ocn><company-name>TELEPORT COMMUNICATIONS</company-name>
    <effdate>03/16/2012</effdate>
  </prefixdata>
</root>"""

# A prefix with no coordinates and an unparseable date: both must survive as
# a row rather than taking the record down.
XML_201 = """<?xml version="1.0"?>
<root>
  <prefixdata>
    <npa>201</npa><nxx>200</nxx><rc>JERSEYCITY</rc><region>NJ</region>
    <lata>224</lata><ocn>6006</ocn><company-name>VERIZON NEW JERSEY</company-name>
    <effdate>not a date</effdate>
  </prefixdata>
</root>"""


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    """The crawl sleeps between requests on purpose; tests should not."""
    monkeypatch.setattr(lcg_prefixes, "REQUEST_DELAY", 0)


@pytest.fixture(autouse=True)
def fresh_robots():
    """robots.txt is cached per domain; a stale verdict would leak between tests."""
    from phonenum_osint import http_client

    http_client._robots_cache.clear()
    http_client._robots_checked.clear()
    yield
    http_client._robots_cache.clear()
    http_client._robots_checked.clear()


def payload_of(*documents: str) -> Payload:
    joined = lcg_prefixes.SEPARATOR.join(d.encode() for d in documents)
    return Payload(url=lcg_prefixes.XML_URL, content=joined)


class TestParse:
    def test_reads_every_field_the_nanpa_files_lack(self):
        rows = lcg_prefixes.parse(payload_of(XML_225).content)
        row = dict(zip(lcg_prefixes.COLUMNS, rows[0]))
        assert row["lata"] == "478"
        assert (row["latitude"], row["longitude"]) == (30.4515, -91.1871)
        assert row["switch_clli"] == "BTRGLAADDS0"
        assert row["ilec_ocn"] == "9208"

    def test_parses_both_date_formats(self):
        rows = lcg_prefixes.parse(payload_of(XML_225).content)
        dates = [dict(zip(lcg_prefixes.COLUMNS, r))["effective_date"] for r in rows]
        assert [d.isoformat() for d in dates] == ["2015-01-15", "2012-03-16"]

    def test_documents_are_concatenated_not_overwritten(self):
        rows = lcg_prefixes.parse(payload_of(XML_225, XML_201).content)
        assert {r[0] for r in rows} == {"225", "201"}

    def test_a_missing_coordinate_is_none_not_a_failure(self):
        rows = lcg_prefixes.parse(payload_of(XML_201).content)
        row = dict(zip(lcg_prefixes.COLUMNS, rows[0]))
        assert row["latitude"] is None and row["lata"] == "224"

    def test_an_unparseable_date_is_logged_not_silently_dropped(self, caplog):
        with caplog.at_level("INFO"):
            rows = lcg_prefixes.parse(payload_of(XML_201).content)
        assert dict(zip(lcg_prefixes.COLUMNS, rows[0]))["effective_date"] is None
        assert "unparsed effective date" in caplog.text

    def test_a_truncated_document_does_not_look_like_an_empty_area_code(self, caplog):
        with caplog.at_level("WARNING"):
            rows = lcg_prefixes.parse(payload_of(XML_225, "<root><prefixda").content)
        assert len(rows) == 2
        assert "unparsable XML" in caplog.text

    def test_no_records_at_all_is_an_error(self):
        with pytest.raises(BulkSchemaError, match="no prefix records"):
            lcg_prefixes.parse(payload_of("<root></root>").content)


class TestCrawl:
    @respx.mock
    async def test_discovers_area_codes_and_ignores_range_labels(self):
        respx.get(url__startswith=lcg_prefixes.NPA_LIST_URL).mock(
            return_value=httpx.Response(200, text=NPA_INDEX)
        )
        respx.get("https://localcallingguide.com/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nAllow: /")
        )
        async with httpx.AsyncClient() as client:
            assert await lcg_prefixes.discover_npas(client) == ["201", "225"]

    @respx.mock
    async def test_one_request_per_area_code_not_per_prefix(self):
        respx.get(url__startswith=lcg_prefixes.NPA_LIST_URL).mock(
            return_value=httpx.Response(200, text=NPA_INDEX)
        )
        respx.get("https://localcallingguide.com/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nAllow: /")
        )
        xml = respx.get(url__startswith=lcg_prefixes.XML_URL).mock(
            return_value=httpx.Response(200, text=XML_225)
        )
        async with httpx.AsyncClient() as client:
            payload = await lcg_prefixes.fetch_payload(client, lcg_prefixes.XML_URL)

        # Two area codes discovered, two XML requests. This ratio is the whole
        # reason the crawl is viable: by prefix it would be ~205,000.
        assert xml.call_count == 2
        assert len(lcg_prefixes.parse(payload.content)) == 4

    @respx.mock
    async def test_one_area_code_failing_does_not_abort_the_crawl(self, caplog):
        respx.get(url__startswith=lcg_prefixes.NPA_LIST_URL).mock(
            return_value=httpx.Response(200, text=NPA_INDEX)
        )
        respx.get("https://localcallingguide.com/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nAllow: /")
        )
        respx.get(url__startswith=lcg_prefixes.XML_URL).mock(
            side_effect=[httpx.Response(500), httpx.Response(200, text=XML_225)]
        )
        with caplog.at_level("WARNING"):
            async with httpx.AsyncClient() as client:
                payload = await lcg_prefixes.fetch_payload(client, lcg_prefixes.XML_URL)
        assert len(lcg_prefixes.parse(payload.content)) == 2
        assert "area codes failed" in caplog.text

    @respx.mock
    async def test_robots_disallow_stops_the_crawl(self):
        respx.get("https://localcallingguide.com/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nDisallow: /")
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(BulkFetchError, match="robots"):
                await lcg_prefixes.discover_npas(client)

    @respx.mock
    async def test_an_index_with_no_area_codes_is_an_error(self):
        respx.get(url__startswith=lcg_prefixes.NPA_LIST_URL).mock(
            return_value=httpx.Response(200, text="<html><body>nothing</body></html>")
        )
        respx.get("https://localcallingguide.com/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nAllow: /")
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(BulkSchemaError, match="layout has changed"):
                await lcg_prefixes.discover_npas(client)


class TestOptIn:
    """Hundreds of requests to a volunteer service must never be a default."""

    def test_a_bare_sync_does_not_crawl(self):
        assert "lcg_prefixes" not in resolve_sources(None)

    def test_the_bulk_government_files_are_still_the_default(self):
        assert set(resolve_sources(None)) == set(DEFAULT_DATASETS)
        assert "nanpa_blocks" in resolve_sources(None)

    def test_it_can_be_asked_for_by_name(self):
        assert resolve_sources(["lcg_prefixes"]) == ["lcg_prefixes"]

    def test_all_includes_it(self):
        assert set(resolve_sources(["all"])) == set(DATASETS)


class TestClosesTheGaps:
    """What the crawl is actually for."""

    def test_lata_and_switch_are_unavailable_before_the_crawl(self, loaded_warehouse):
        result = lookup_local(loaded_warehouse, "225", "224")
        assert result["lata"] is None
        assert {"lata", "switch_clli", "ilec_ocn"} <= set(result["_unavailable_locally"])

    def test_lata_and_switch_are_served_locally_after_it(self, loaded_warehouse):
        lcg_prefixes.load(loaded_warehouse, payload_of(XML_225))
        result = lookup_local(loaded_warehouse, "225", "224")
        assert result["lata"] == "478"
        assert result["switch_clli"] == "BTRGLAADDS0"
        assert result["ilec_ocn"] == "9208"
        assert result["_unavailable_locally"] == []
        assert "lcg_prefixes" in result["_provenance"]

    def test_real_rate_centre_coordinates_reach_the_coordinate_table(
        self, loaded_warehouse
    ):
        lcg_prefixes.load(loaded_warehouse, payload_of(XML_225))
        assert loaded_warehouse.rate_center_coords("225", "224", None, None) == (
            30.4515,
            -91.1871,
        )

    def test_lcg_coordinates_outrank_a_gazetteer_guess(self, loaded_warehouse, tmp_path):
        from phonenum_osint.bulk.rate_center_coords import load_from_file

        gaz = tmp_path / "gaz.csv"
        gaz.write_text("name,usps,latitude,longitude\nBaton Rouge city,LA,1.0,2.0\n")
        load_from_file(loaded_warehouse, gaz)
        lcg_prefixes.load(loaded_warehouse, payload_of(XML_225))

        # LCG is prefix-keyed and is the rate centre's own coordinate; the
        # gazetteer only ever offers a place whose name happens to match.
        assert loaded_warehouse.rate_center_coords("225", "224", "BATONROUGE", "LA") == (
            30.4515,
            -91.1871,
        )

    def test_the_gazetteer_still_answers_prefixes_lcg_did_not_cover(
        self, loaded_warehouse, tmp_path
    ):
        from phonenum_osint.bulk.rate_center_coords import load_from_file

        gaz = tmp_path / "gaz.csv"
        gaz.write_text("name,usps,latitude,longitude\nJersey City city,NJ,40.7,-74.0\n")
        load_from_file(loaded_warehouse, gaz)
        lcg_prefixes.load(loaded_warehouse, payload_of(XML_225))

        assert loaded_warehouse.rate_center_coords("201", "999", "JERSEYCITY", "NJ") == (
            40.7,
            -74.0,
        )

    def test_recrawling_replaces_lcg_rows_without_touching_the_gazetteer(
        self, loaded_warehouse, tmp_path
    ):
        from phonenum_osint.bulk.rate_center_coords import load_from_file

        gaz = tmp_path / "gaz.csv"
        gaz.write_text("name,usps,latitude,longitude\nJersey City city,NJ,40.7,-74.0\n")
        load_from_file(loaded_warehouse, gaz)
        lcg_prefixes.load(loaded_warehouse, payload_of(XML_225))
        lcg_prefixes.load(loaded_warehouse, payload_of(XML_225))

        rows = loaded_warehouse.query(
            "SELECT source, count(*) AS n FROM rate_center_coords GROUP BY 1"
        )
        counts = {r["source"]: r["n"] for r in rows}
        assert counts["lcg"] == 2
        # "Jersey City city" yields three keys; all survive the LCG reload.
        assert counts["gaz.csv"] == 3
