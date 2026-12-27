"""The FTC complaint corpus, and the per-number count that reads it."""

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from ratecenter import prebuilt
from ratecenter.bulk import DEFAULT_DATASETS, Payload, ftc_complaints
from ratecenter.enricher import DEFAULT_SOURCES, DISCLOSING_SOURCES, enrich_batch
from ratecenter.exceptions import BulkFetchError, BulkSchemaError
from ratecenter.models import PhoneEnrichment
from ratecenter.scoring import score_fraud, score_synthetic_identity
from ratecenter.sources import ftc_dnc
from ratecenter.sync import sync_datasets
from ratecenter.warehouse import SCHEMA_VERSION, Warehouse

FIXTURES = Path(__file__).parent / "fixtures" / "bulk"
PAGE1 = json.loads((FIXTURES / "ftc_dnc_page1.json").read_text())
PAGE2 = json.loads((FIXTURES / "ftc_dnc_page2.json").read_text())
RECORDS = PAGE1["data"] + PAGE2["data"]

# 835-252-8421 is complained about once, and the API gives that complaint twice
# under two ids, as it does nearly every other in the real pages these are cut
# from. 844589720284498 is what one complainant typed instead of a number.
REPEAT = "8352528421"
WITH_NUMBER = next(r for r in RECORDS if r["attributes"]["company-phone-number"] == REPEAT)


def payload(records=RECORDS) -> Payload:
    return Payload(url="test://ftc", content=json.dumps({"data": records}).encode())


@pytest.fixture
def corpus(warehouse):
    ftc_complaints.load(warehouse, payload())
    return warehouse


class FakeApi:
    """The API as it behaves: a day's complaints newest first, 50 to a page."""

    def __init__(self, days: dict[date, int]):
        self.days = days
        self.asked: list[tuple[str, int]] = []

    def __call__(self, request) -> httpx.Response:
        day, offset = request.url.params["created_date"], int(request.url.params["offset"])
        self.asked.append((day, offset))
        ids = range(self.days.get(date.fromisoformat(day), 0))[::-1][offset : offset + 50]
        return httpx.Response(200, json={"data": [
            WITH_NUMBER | {"id": f"{day}-{n}", "attributes": WITH_NUMBER["attributes"] | {
                "created-date": f"{day} 10:{n // 60:02}:{n % 60:02}"}}
            for n in ids
        ]})


class TestLoad:
    def test_it_is_not_part_of_a_bare_sync(self):
        assert "ftc_complaints" not in DEFAULT_DATASETS

    def test_only_complaints_naming_a_number_are_stored(self, warehouse):
        result = ftc_complaints.load(warehouse, payload())
        with_number = {
            json.dumps(r["attributes"] | {"seq": None}, sort_keys=True)
            for r in RECORDS if len(r["attributes"]["company-phone-number"]) == 10
        }
        assert result.row_count == len(with_number) == warehouse.table_count("ftc_complaints")

    def test_a_complaint_the_api_gives_twice_is_kept_once(self, warehouse):
        given = [
            r for r in RECORDS if r["attributes"]["company-phone-number"] == REPEAT
        ]
        assert len({r["id"] for r in given}) == 2
        ftc_complaints.load(warehouse, payload(given))
        assert warehouse.table_count("ftc_complaints") == 1

    def test_the_second_copy_may_arrive_on_a_later_page(self, warehouse):
        first, second = (
            r for r in RECORDS if r["attributes"]["company-phone-number"] == REPEAT
        )
        ftc_complaints.load(warehouse, payload([first]))
        ftc_complaints.load(warehouse, payload([second]))
        assert warehouse.table_count("ftc_complaints") == 1

    def test_two_people_reporting_one_number_are_two_complaints(self, warehouse):
        other = WITH_NUMBER | {"id": "x", "attributes": WITH_NUMBER["attributes"] | {
            "consumer-city": "Elsewhere"}}
        ftc_complaints.load(warehouse, payload([WITH_NUMBER, other]))
        assert warehouse.table_count("ftc_complaints") == 2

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
        # 59 records, all but one of which the API gives twice.
        assert outcome.row_count == warehouse.table_count("ftc_complaints") > 25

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
    async def test_a_day_too_long_for_one_run_is_finished_by_the_next_ones(self, corpus, keyed):
        # 18 December 2026 held over 12,000 complaints and the key was cut off
        # after some 350 requests. Five runs each read part of it, kept none of
        # it, and began it again.
        today = self._hold_only_today(corpus)
        yesterday = today - timedelta(days=1)
        keyed.sources.ftc.backfill_days = 2
        keyed.sources.ftc.max_requests = 3
        api = FakeApi({today: 10, yesterday: 330})
        respx.get(ftc_complaints.URL).mock(side_effect=api)

        # The first run reads today again and two pages of yesterday. The next
        # two skip today, read minutes ago, and spend everything on yesterday.
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert corpus.ftc_unfinished_day() == (yesterday, 100)
        assert corpus.ftc_window()["first_day"] == today
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert corpus.ftc_unfinished_day() == (yesterday, 250)
        await sync_datasets(corpus, ["ftc_complaints"], force=True)

        assert corpus.ftc_unfinished_day() is None
        assert corpus.ftc_window()["first_day"] == yesterday
        assert self._held(corpus, yesterday) == 330
        assert api.asked.count((yesterday.isoformat(), 0)) == 1

    @respx.mock
    async def test_going_further_back_does_not_make_the_corpus_look_older(self, corpus, keyed):
        today = self._hold_only_today(corpus)
        keyed.sources.ftc.backfill_days = 3
        api = FakeApi({today - timedelta(days=1): 5, today - timedelta(days=2): 5})
        respx.get(ftc_complaints.URL).mock(side_effect=api)
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert corpus.last_sync("ftc_complaints").source_as_of == today

    @respx.mock
    async def test_half_a_day_is_not_counted_until_it_is_whole(self, corpus, keyed):
        today = self._hold_only_today(corpus)
        yesterday = today - timedelta(days=1)
        npa, nxx, line = REPEAT[:3], REPEAT[3:6], REPEAT[6:]
        before = corpus.ftc_profile(npa, nxx, line)
        keyed.sources.ftc.backfill_days = 2
        keyed.sources.ftc.max_requests = 2
        respx.get(ftc_complaints.URL).mock(side_effect=FakeApi({today: 1, yesterday: 60}))

        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert self._held(corpus, yesterday) == 50
        half = corpus.ftc_profile(npa, nxx, line)
        assert half["window_start"] == today
        # One more today; none of yesterday's fifty.
        assert half["complaints"] == before["complaints"] + 1

        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        whole = corpus.ftc_profile(npa, nxx, line)
        assert whole["window_start"] == yesterday
        assert whole["complaints"] == half["complaints"] + 60

    @respx.mock
    async def test_a_long_new_day_is_resumed_too(self, corpus, keyed):
        last = datetime.now(UTC).date() - timedelta(days=2)
        self._hold_only(corpus, last)
        new = last + timedelta(days=1)
        keyed.sources.ftc.backfill_days = 1
        keyed.sources.ftc.max_requests = 3
        api = FakeApi({last: 5, new: 180})
        respx.get(ftc_complaints.URL).mock(side_effect=api)

        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert corpus.ftc_unfinished_day() == (new, 100)
        assert corpus.ftc_window()["last_day"] == last
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert corpus.ftc_unfinished_day() is None
        assert corpus.ftc_window()["last_day"] == new
        assert self._held(corpus, new) == 180

    @respx.mock
    async def test_a_day_that_grew_between_runs_loses_nothing(self, corpus, keyed):
        # Newest first, so what was added since pushes the rest further down.
        today = self._hold_only_today(corpus)
        yesterday = today - timedelta(days=1)
        keyed.sources.ftc.backfill_days = 2
        keyed.sources.ftc.max_requests = 2
        api = FakeApi({today: 1, yesterday: 90})
        respx.get(ftc_complaints.URL).mock(side_effect=api)
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        api.days[yesterday] = 97
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        held = {r["complaint_id"] for r in corpus.query("SELECT complaint_id FROM ftc_complaints")}
        assert {f"{yesterday}-{n}" for n in range(90)} <= held

    @respx.mock
    async def test_the_last_day_is_read_again_only_when_it_could_have_changed(self, corpus, keyed):
        today = datetime.now(UTC).date()
        last = today - timedelta(days=2)
        self._hold_only(corpus, last)
        keyed.sources.ftc.backfill_days = 3
        api = FakeApi({last: 5})
        respx.get(ftc_complaints.URL).mock(side_effect=api)
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert (last.isoformat(), 0) in api.asked

        # An hour later, with nothing newer published: not worth asking.
        api.asked.clear()
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert (last.isoformat(), 0) not in api.asked

        # A newer day has appeared, after which the old one is never last again.
        api.asked.clear()
        api.days[today - timedelta(days=1)] = 5
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        assert (last.isoformat(), 0) in api.asked
        assert corpus.ftc_window()["last_day"] == today - timedelta(days=1)

    @respx.mock
    async def test_a_refused_run_keeps_its_place(self, corpus, keyed):
        today = self._hold_only_today(corpus)
        yesterday = today - timedelta(days=1)
        keyed.sources.ftc.backfill_days = 2
        keyed.sources.ftc.max_requests = 2
        respx.get(ftc_complaints.URL).mock(side_effect=FakeApi({today: 1, yesterday: 90}))
        await sync_datasets(corpus, ["ftc_complaints"], force=True)
        respx.get(ftc_complaints.URL).mock(return_value=httpx.Response(429))
        outcome = (await sync_datasets(corpus, ["ftc_complaints"], force=True))[0]
        assert outcome.status == "failed"
        assert corpus.ftc_unfinished_day() == (yesterday, 50)

    @respx.mock
    async def test_what_the_server_says_its_limit_is_gets_reported(self, warehouse, keyed):
        respx.get(ftc_complaints.URL).mock(return_value=httpx.Response(
            429, headers={"X-RateLimit-Limit": "1000", "Retry-After": "1800"}
        ))
        outcome = (await sync_datasets(warehouse, ["ftc_complaints"]))[0]
        assert "X-RateLimit-Limit 1000, Retry-After 1800" in outcome.error

    def _hold_only(self, corpus, day: date) -> None:
        corpus.con.execute(
            "UPDATE ftc_complaints SET created_at = ?", [datetime.combine(day, time(9))]
        )

    def _hold_only_today(self, corpus) -> date:
        today = datetime.now(UTC).date()
        self._hold_only(corpus, today)
        return today

    def _held(self, corpus, day: date) -> int:
        return corpus.query(
            "SELECT count(*) AS n FROM ftc_complaints WHERE complaint_id LIKE ?", [f"{day}-%"]
        )[0]["n"]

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
        assert result["ftc_complaint_count"] == 1
        assert result["ftc_complaint_recent"] == 1
        assert result["ftc_first_complaint"] == "2026-11-17"
        assert len(result["ftc_subjects"]) == 1

    @pytest.mark.parametrize("days_back, recent", [(0, 1), (29, 1), (30, 0), (300, 0)])
    def test_recent_means_the_last_30_days_held(self, corpus, days_back, recent):
        corpus.con.execute(
            "UPDATE ftc_complaints SET created_at = ? WHERE company_number = ?",
            [datetime(2026, 11, 17, 9) - timedelta(days=days_back), REPEAT],
        )
        profile = corpus.ftc_profile(REPEAT[:3], REPEAT[3:6], REPEAT[6:])
        assert (profile["complaints"], profile["recent_complaints"]) == (1, recent)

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
        assert record.ftc_complaint_count == 1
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


class TestAWarehouseFromBeforeTheRepeatsWereFound:
    """Schema 11 and earlier hold every complaint twice."""

    @pytest.fixture
    def old(self, corpus):
        corpus.con.execute(
            "INSERT INTO ftc_complaints SELECT * REPLACE (complaint_id || '-again' AS "
            "complaint_id) FROM ftc_complaints"
        )
        corpus.con.execute("UPDATE warehouse_meta SET value = '11' WHERE key = 'schema_version'")
        corpus.close()
        return corpus.path

    def test_opened_to_read_it_counts_each_once(self, old):
        with Warehouse(old, read_only=True) as wh:
            rows = wh.table_count("ftc_complaints")
            assert wh.ftc_window()["complaints"] == rows / 2
            assert wh.ftc_profile("835", "252", "8421")["complaints"] == 1

    def test_opened_to_write_it_drops_the_repeats(self, old):
        with Warehouse(old, read_only=True) as wh:
            before = wh.table_count("ftc_complaints")
        with Warehouse(old) as wh:
            assert wh.table_count("ftc_complaints") == before / 2
            assert wh.ftc_profile("835", "252", "8421")["complaints"] == 1

    def test_a_download_is_migrated_before_it_is_used(self, old):
        prebuilt._bring_up_to_date(old)
        with Warehouse(old, read_only=True) as wh:
            assert wh.ftc_window()["complaints"] == wh.table_count("ftc_complaints")
            [version] = wh.query("SELECT value FROM warehouse_meta WHERE key = 'schema_version'")
        assert int(version["value"]) == SCHEMA_VERSION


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
