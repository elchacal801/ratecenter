"""The FTC complaint corpus, and the per-number count that reads it."""

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from ratecenter.bulk import DEFAULT_DATASETS, Payload, ftc_complaints
from ratecenter.enricher import DEFAULT_SOURCES, DISCLOSING_SOURCES, enrich_batch
from ratecenter.exceptions import BulkFetchError, BulkSchemaError
from ratecenter.models import PhoneEnrichment
from ratecenter.scoring import score_fraud, score_synthetic_identity
from ratecenter.sources import ftc_dnc
from ratecenter.sync import sync_datasets

FIXTURES = Path(__file__).parent / "fixtures" / "bulk"
PAGE1 = json.loads((FIXTURES / "ftc_dnc_page1.json").read_text())
PAGE2 = json.loads((FIXTURES / "ftc_dnc_page2.json").read_text())
RECORDS = PAGE1["data"] + PAGE2["data"]

# 835-252-8421 is complained about twice in the real pages the fixture is cut
# from; 844589720284498 is what one complainant typed instead of a number.
REPEAT = "8352528421"
WITH_NUMBER = next(r for r in RECORDS if r["attributes"]["company-phone-number"] == REPEAT)


def payload(records=RECORDS) -> Payload:
    return Payload(url="test://ftc", content=json.dumps({"data": records}).encode())


@pytest.fixture
def corpus(warehouse):
    ftc_complaints.load(warehouse, payload())
    return warehouse


class TestLoad:
    def test_it_is_not_part_of_a_bare_sync(self):
        assert "ftc_complaints" not in DEFAULT_DATASETS

    def test_only_complaints_naming_a_number_are_stored(self, warehouse):
        result = ftc_complaints.load(warehouse, payload())
        with_number = [r for r in RECORDS if len(r["attributes"]["company-phone-number"]) == 10]
        assert result.row_count == len(with_number) == warehouse.table_count("ftc_complaints")
        assert result.row_count < len(RECORDS)

    def test_a_string_that_is_not_a_number_is_rejected_and_said_so(self, warehouse, caplog):
        with caplog.at_level("WARNING"):
            ftc_complaints.load(warehouse, payload())
        assert "844589720284498" in caplog.text
        assert warehouse.query(
            "SELECT count(*) AS n FROM ftc_complaints WHERE length(company_number) <> 10"
        )[0]["n"] == 0

    def test_fields_are_read_from_the_hyphenated_names_the_api_uses(self, corpus):
        row = corpus.query(
            "SELECT * FROM ftc_complaints WHERE company_number = ? ORDER BY created_at", [REPEAT]
        )[0]
        assert row["npa"] == "835" and row["nxx"] == "252" and row["block"] == "8"
        assert row["created_at"].date() == date(2026, 11, 17)
        assert row["consumer_state"]
        assert row["robocall"] in (True, False)

    def test_reloading_a_day_adds_nothing(self, corpus):
        before = corpus.table_count("ftc_complaints")
        ftc_complaints.load(corpus, payload())
        assert corpus.table_count("ftc_complaints") == before

    def test_a_new_day_adds_to_what_is_held(self, corpus):
        before = corpus.table_count("ftc_complaints")
        later = {
            "id": "new-1",
            "attributes": WITH_NUMBER["attributes"] | {"created-date": "2026-11-18 09:00:00"},
        }
        ftc_complaints.load(corpus, payload([later]))
        assert corpus.table_count("ftc_complaints") == before + 1
        assert corpus.ftc_window()["last_day"] == date(2026, 11, 18)

    def test_a_response_of_another_shape_is_a_hard_failure(self, warehouse):
        # The API has returned rows like this: a different dataset's columns
        # under these keys. Missing keys mean the contract changed.
        with pytest.raises(BulkSchemaError, match="API has changed"):
            ftc_complaints.load(warehouse, payload([{"id": "x", "attributes": {"subject": "y"}}]))

    def test_dry_run_writes_nothing(self, warehouse):
        assert ftc_complaints.load(warehouse, payload(), dry_run=True).row_count == 0
        assert warehouse.table_count("ftc_complaints") == 0


class TestFetch:
    @pytest.fixture
    def keyed(self, isolated_config):
        isolated_config.sources.ftc.api_key = "SECRETKEY"
        isolated_config.sources.ftc.backfill_days = 1
        return isolated_config

    async def test_no_key_is_refused_before_any_request(self, warehouse):
        with respx.mock:
            outcome = (await sync_datasets(warehouse, ["ftc_complaints"]))[0]
        assert outcome.status == "failed"
        assert "api.data.gov" in outcome.error

    @respx.mock
    async def test_a_day_is_paged_until_a_short_page(self, warehouse, keyed):
        route = respx.get(ftc_complaints.URL).mock(
            side_effect=[httpx.Response(200, json=PAGE1), httpx.Response(200, json=PAGE2)]
        )
        outcome = (await sync_datasets(warehouse, ["ftc_complaints"]))[0]

        assert outcome.status == "ok"
        assert route.call_count == 2
        offsets = [c.request.url.params["offset"] for c in route.calls]
        assert offsets == ["0", "50"]
        assert outcome.row_count == warehouse.table_count("ftc_complaints") > 50

    @respx.mock
    async def test_the_key_travels_in_a_header_and_never_in_the_url(self, warehouse, keyed):
        route = respx.get(ftc_complaints.URL).mock(return_value=httpx.Response(200, json=PAGE2))
        await sync_datasets(warehouse, ["ftc_complaints"])
        request = route.calls[0].request
        assert request.headers["X-Api-Key"] == "SECRETKEY"
        assert "SECRETKEY" not in str(request.url)
        assert "SECRETKEY" not in str(warehouse.query("SELECT * FROM sync_log"))

    @respx.mock
    async def test_no_request_names_a_phone_number(self, warehouse, keyed):
        route = respx.get(ftc_complaints.URL).mock(return_value=httpx.Response(200, json=PAGE2))
        await sync_datasets(warehouse, ["ftc_complaints"])
        assert set(route.calls[0].request.url.params) == {"created_date", "items_per_page", "offset"}

    @respx.mock
    async def test_the_budget_stops_the_run_and_keeps_what_it_has(self, warehouse, keyed):
        keyed.sources.ftc.max_requests = 1
        route = respx.get(ftc_complaints.URL).mock(return_value=httpx.Response(200, json=PAGE1))
        outcome = (await sync_datasets(warehouse, ["ftc_complaints"]))[0]
        assert route.call_count == 1
        assert outcome.status == "ok"
        assert warehouse.table_count("ftc_complaints") > 0

    @respx.mock
    async def test_the_next_sync_resumes_from_the_last_day_held(self, corpus, keyed):
        keyed.sources.ftc.backfill_days = 3650
        route = respx.get(ftc_complaints.URL).mock(return_value=httpx.Response(200, json=PAGE2))
        keyed.sources.ftc.max_requests = 1
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert route.calls[0].request.url.params["created_date"] == "2026-11-17"

    def _asked(self, route) -> list[str]:
        return [c.request.url.params["created_date"] for c in route.calls]

    @respx.mock
    async def test_a_day_published_late_is_not_stepped_over(self, corpus, keyed):
        # The FTC posts days late. Looking back a week from today would leave
        # every day between the last one held and then unread, for good.
        last = datetime.now(UTC).date() - timedelta(days=12)
        corpus.con.execute(
            "UPDATE ftc_complaints SET created_at = ?", [datetime.combine(last, time(9))]
        )
        keyed.sources.ftc.backfill_days = 7
        route = respx.get(ftc_complaints.URL).mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert self._asked(route) == [
            (last + timedelta(days=n)).isoformat() for n in range(13)
        ]

    @respx.mock
    async def test_it_then_goes_back_until_it_is_deep_enough(self, corpus, keyed):
        today = datetime.now(UTC).date()
        corpus.con.execute(
            "UPDATE ftc_complaints SET created_at = ?", [datetime.combine(today, time(9))]
        )
        keyed.sources.ftc.backfill_days = 4
        route = respx.get(ftc_complaints.URL).mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert self._asked(route) == [
            (today - timedelta(days=n)).isoformat() for n in range(4)
        ]

    @respx.mock
    async def test_part_of_an_older_day_is_left_for_next_time(self, corpus, keyed):
        # The next run starts before the first day held, so half of one kept
        # now would stay half.
        today = datetime.now(UTC).date()
        corpus.con.execute(
            "UPDATE ftc_complaints SET created_at = ?", [datetime.combine(today, time(9))]
        )
        before = corpus.table_count("ftc_complaints")
        keyed.sources.ftc.backfill_days = 4
        keyed.sources.ftc.max_requests = 2
        older = [
            {**r, "id": f"older-{n}", "attributes": r["attributes"] | {
                "created-date": f"{today - timedelta(days=1)} 09:00:00"}}
            for n, r in enumerate(PAGE1["data"])
        ]
        respx.get(ftc_complaints.URL).mock(side_effect=[
            httpx.Response(200, json=PAGE2),  # today, finished
            httpx.Response(200, json={"data": older}),  # yesterday, a full page
        ])
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert corpus.query(
            "SELECT count(*) AS n FROM ftc_complaints WHERE complaint_id LIKE 'older-%'"
        )[0]["n"] == 0
        assert corpus.table_count("ftc_complaints") >= before

    @respx.mock
    async def test_a_key_that_runs_out_keeps_the_days_already_read(self, warehouse, keyed):
        keyed.sources.ftc.backfill_days = 5
        respx.get(ftc_complaints.URL).mock(
            side_effect=[httpx.Response(200, json=PAGE2), httpx.Response(429)]
        )
        outcome = (await sync_datasets(warehouse, ["ftc_complaints"]))[0]
        assert outcome.status == "ok"
        assert warehouse.table_count("ftc_complaints") > 0

    @respx.mock
    async def test_a_spent_key_says_what_to_change(self, warehouse, keyed):
        respx.get(ftc_complaints.URL).mock(return_value=httpx.Response(429))
        outcome = (await sync_datasets(warehouse, ["ftc_complaints"]))[0]
        assert outcome.status == "failed"
        assert "max_requests" in outcome.error

    async def test_fetching_directly_without_a_key_raises(self):
        async with httpx.AsyncClient() as client:
            with pytest.raises(BulkFetchError):
                await ftc_complaints.fetch_payload(client, ftc_complaints.URL)


class TestPerNumber:
    def test_it_no_longer_discloses_anything(self):
        assert "ftc_dnc" not in DISCLOSING_SOURCES
        assert "ftc_dnc" in DEFAULT_SOURCES

    def test_without_the_corpus_the_count_is_absent_not_zero(self, warehouse):
        result = ftc_dnc.lookup_local(warehouse, "835", "252", "8421")
        assert result["_skipped"] is True
        assert "ftc_complaint_count" not in result

    def test_a_number_is_counted_from_its_own_rows_only(self, corpus):
        result = ftc_dnc.lookup_local(corpus, "835", "252", "8421")
        assert result["ftc_complaint_count"] == 2
        assert result["ftc_first_complaint"] == "2026-11-17"
        assert len(result["ftc_subjects"]) == 2

    def test_a_number_nobody_complained_about_is_zero_with_its_window(self, corpus):
        result = ftc_dnc.lookup_local(corpus, "212", "555", "0100")
        assert result["ftc_complaint_count"] == 0
        assert result["ftc_window_start"] == result["ftc_window_end"] == "2026-11-17"
        assert "ftc_first_complaint" not in result

    async def test_enrichment_reads_it_with_no_request(self, corpus, tmp_cache, loaded_warehouse):
        ftc_complaints.load(loaded_warehouse, payload())
        with respx.mock(assert_all_called=False):
            record = (
                await enrich_batch(
                    ["+18352528421"],
                    tmp_cache,
                    warehouse=loaded_warehouse,
                    enabled_sources={"phonenumbers", "ftc_dnc"},
                )
            )[0]
        assert record.ftc_complaint_count == 2
        assert record.ftc_window_start == "2026-11-17"
        assert record.data_provenance["ftc_complaint_count"] == "warehouse:ftc_complaints"
        assert record.disclosures == []

    async def test_enrichment_says_why_when_the_corpus_is_missing(self, loaded_warehouse, tmp_cache):
        with respx.mock(assert_all_called=False):
            record = (
                await enrich_batch(
                    ["+18352528421"],
                    tmp_cache,
                    warehouse=loaded_warehouse,
                    enabled_sources={"phonenumbers", "ftc_dnc"},
                )
            )[0]
        assert record.ftc_complaint_count is None
        assert "ftc_complaints" in record.sources_skipped["ftc_dnc"]


class TestAZeroNeedsAWindow:
    """No complaints in a week of data is not a clean history."""

    def record(self, **kw) -> PhoneEnrichment:
        return PhoneEnrichment(
            e164="+12125550100",
            npa="212",
            nxx="555",
            block="0",
            fetched_at=datetime.now(UTC),
            **kw,
        )

    def missing(self, result) -> set[str]:
        return {m.split(":", 1)[0] for m in result.missing_inputs}

    def test_a_short_window_leaves_absence_unmeasured(self):
        record = self.record(
            ftc_complaint_count=0, ftc_window_start="2026-11-11", ftc_window_end="2026-11-17"
        )
        assert "no_complaint_history" in self.missing(score_synthetic_identity(record))
        assert "complaint_count" in self.missing(score_fraud(record))

    def test_a_long_window_lets_absence_count(self):
        record = self.record(
            ftc_complaint_count=0, ftc_window_start="2026-06-01", ftc_window_end="2026-11-17"
        )
        assert "no_complaint_history" not in self.missing(score_synthetic_identity(record))
        assert "complaint_count" not in self.missing(score_fraud(record))

    def test_a_complaint_is_evidence_whatever_the_window(self):
        record = self.record(
            ftc_complaint_count=3,
            ftc_first_complaint="2026-11-17",
            ftc_last_complaint="2026-11-17",
            ftc_window_start="2026-11-17",
            ftc_window_end="2026-11-17",
        )
        assert "complaint_count" not in self.missing(score_fraud(record))
