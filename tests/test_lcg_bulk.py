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


# What the live endpoint actually returns for an area-code query: a prefix-level
# row carrying <x>A</x>, followed by a row per thousands-block. Blocks of one
# prefix are frequently held by different carriers -- in NPA 201, 432 of 779
# prefixes are split this way -- so a block row is not a substitute for the
# prefix row, and storing both makes a prefix lookup ambiguous.
XML_WITH_BLOCKS = """<?xml version="1.0"?>
<root>
  <prefixdata>
    <npa>201</npa><nxx>200</nxx><x>A</x><rc>Jersey City</rc><region>NJ</region>
    <lata>224</lata><rc-lat>40.714809</rc-lat><rc-lon>-74.038292</rc-lon>
    <ocn>9206</ocn><company-name>VERIZON NEW JERSEY, INC.</company-name>
    <switch>JRCYNJBRDS5</switch><ilec-ocn>9206</ilec-ocn>
  </prefixdata>
  <prefixdata>
    <npa>201</npa><nxx>200</nxx><x>0</x><rc>Jersey City</rc><region>NJ</region>
    <lata>224</lata><rc-lat>40.714809</rc-lat><rc-lon>-74.038292</rc-lon>
    <ocn>490J</ocn><company-name>ONVOY, LLC - NJ</company-name>
    <switch>JRCYNJ65EMD</switch><ilec-ocn>9206</ilec-ocn>
  </prefixdata>
  <prefixdata>
    <npa>201</npa><nxx>200</nxx><x>3</x><rc>Jersey City</rc><region>NJ</region>
    <lata>224</lata><rc-lat>40.714809</rc-lat><rc-lon>-74.038292</rc-lon>
    <ocn>7421</ocn><company-name>PEERLESS NETWORK OF NJ</company-name>
    <switch>NWRKNJ02DS0</switch><ilec-ocn>9206</ilec-ocn>
  </prefixdata>
</root>"""

# A prefix LCG publishes only as blocks, with no prefix-level row. Dropping it
# would lose the prefix entirely, so one block is kept and the fact is logged.
XML_BLOCKS_ONLY = """<?xml version="1.0"?>
<root>
  <prefixdata>
    <npa>551</npa><nxx>444</nxx><x>2</x><rc>Hackensack</rc><region>NJ</region>
    <lata>224</lata><rc-lat>40.8859</rc-lat><rc-lon>-74.0435</rc-lon>
    <ocn>6529</ocn><company-name>TELEPORT COMMUNICATIONS</company-name>
    <switch>HCKNNJ01DS0</switch><ilec-ocn>9206</ilec-ocn>
  </prefixdata>
</root>"""


ROBOTS_ALLOW = "User-agent: *" + chr(10) + "Allow: /"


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


class TestIndexSections:
    """Every hundred block of area codes has to be read.

    The index is paginated by leading digit, and a section past the end wraps
    back to the first page rather than erroring, so reading too few sections
    loses whole ranges without any sign that it happened. Reading 1 through 8
    stopped at 8xx and left 65 area codes -- 903, 909, 917, 919, 972 among
    them, 28,686 assigned prefixes -- out of the warehouse entirely.
    """

    def test_every_leading_digit_is_covered(self):
        # One page per leading digit 2-9, plus section 1 which repeats the
        # first of them.
        assert max(lcg_prefixes.NPA_LIST_SECTIONS) >= 9
        assert len(lcg_prefixes.NPA_LIST_SECTIONS) >= 8

    @respx.mock
    async def test_an_area_code_only_the_last_section_lists_is_crawled(self):
        respx.get("https://localcallingguide.com/robots.txt").mock(
            return_value=httpx.Response(200, text=ROBOTS_ALLOW)
        )
        last = max(lcg_prefixes.NPA_LIST_SECTIONS)
        for section in lcg_prefixes.NPA_LIST_SECTIONS:
            npa = "919" if section == last else "201"
            respx.get(f"{lcg_prefixes.NPA_LIST_URL}?section={section}").mock(
                return_value=httpx.Response(
                    200,
                    text=f"<html><body><table><tr><td>{npa}</td></tr></table></body></html>",
                )
            )
        async with httpx.AsyncClient() as client:
            npas = await lcg_prefixes.discover_npas(client)
        assert "919" in npas


class TestBlockRows:
    """The area-code query returns thousands-block rows as well as prefix rows.

    Measured against the live endpoint rather than assumed: NPA 201 returns
    5,505 records for 779 prefixes, roughly seven rows each, and `blocks=1`
    makes no difference to what comes back. Only the prefix-level row is
    stored -- block-level carrier assignment is already in the NANPA blocks
    file, from the authority that makes it.
    """

    def test_block_rows_do_not_multiply_a_prefix(self):
        rows = lcg_prefixes.parse(payload_of(XML_WITH_BLOCKS).content)
        assert len(rows) == 1
        assert [(r[0], r[1]) for r in rows] == [("201", "200")]

    def test_the_code_holder_is_kept_not_an_arbitrary_block_holder(self):
        row = dict(zip(lcg_prefixes.COLUMNS, lcg_prefixes.parse(
            payload_of(XML_WITH_BLOCKS).content)[0]))
        assert row["ocn"] == "9206"
        assert row["switch_clli"] == "JRCYNJBRDS5"
        assert row["company"] == "VERIZON NEW JERSEY, INC."

    def test_the_coordinates_survive_the_filter(self):
        row = dict(zip(lcg_prefixes.COLUMNS, lcg_prefixes.parse(
            payload_of(XML_WITH_BLOCKS).content)[0]))
        assert (row["latitude"], row["longitude"]) == (40.714809, -74.038292)
        assert row["lata"] == "224"

    def test_skipped_block_rows_are_counted_in_the_log(self, caplog):
        with caplog.at_level("INFO"):
            lcg_prefixes.parse(payload_of(XML_WITH_BLOCKS).content)
        assert "block row" in caplog.text

    def test_a_prefix_published_only_as_blocks_is_kept_and_logged(self, caplog):
        with caplog.at_level("INFO"):
            rows = lcg_prefixes.parse(payload_of(XML_BLOCKS_ONLY).content)
        assert [(r[0], r[1]) for r in rows] == [("551", "444")]
        assert "no prefix-level row" in caplog.text

    def test_a_document_without_x_at_all_is_unaffected(self):
        # The per-prefix query has never returned <x>; those rows are prefix rows.
        rows = lcg_prefixes.parse(payload_of(XML_225).content)
        assert len(rows) == 2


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

    async def test_the_switch_and_ilec_reach_the_record(
        self, loaded_warehouse, tmp_cache
    ):
        """Stored, returned, and then dropped is the same as never collected.

        `lata`, `switch_clli` and `ilec_ocn` are what this crawl exists to
        supply. The first had a field on the record and the other two did not,
        so the source returned them and pydantic discarded them on the way
        into the model.
        """
        from phonenum_osint.enricher import enrich_batch

        lcg_prefixes.load(loaded_warehouse, payload_of(XML_225))
        results = await enrich_batch(
            ["+12252240001"],
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            enabled_sources={"phonenumbers", "localcallingguide"},
            warehouse=loaded_warehouse,
        )
        record = results[0]
        assert record.lata == "478"
        assert record.switch_clli == "BTRGLAADDS0"
        assert record.ilec_ocn == "9208"

    async def test_they_survive_serialisation(self, loaded_warehouse, tmp_cache):
        # The case file is the JSONL, not the object.
        from phonenum_osint.enricher import enrich_batch

        lcg_prefixes.load(loaded_warehouse, payload_of(XML_225))
        results = await enrich_batch(
            ["+12252240001"],
            tmp_cache,
            enable_twilio=False,
            enable_scrape=False,
            enabled_sources={"phonenumbers", "localcallingguide"},
            warehouse=loaded_warehouse,
        )
        dumped = results[0].model_dump()
        assert dumped["switch_clli"] == "BTRGLAADDS0"
        assert dumped["ilec_ocn"] == "9208"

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
