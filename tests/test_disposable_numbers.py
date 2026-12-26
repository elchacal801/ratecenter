"""Numbers that show their texts to anyone: loading the list, and what it counts for."""

import base64
import hashlib
import io
import json
import tarfile
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
import respx

from ratecenter.bulk import Payload
from ratecenter.bulk import disposable_numbers as dn
from ratecenter.exceptions import BulkFetchError, BulkSchemaError
from ratecenter.models import PhoneEnrichment
from ratecenter.scoring import score_fraud, score_synthetic_identity

TODAY = date.today()
RECENT = (TODAY - timedelta(days=20)).isoformat()
TARBALL = "https://registry.npmjs.org/@ip1sms/disposable-phone-numbers/-/list-1.0.0.tgz"
NUMBERS = {
    "12252240001": RECENT,
    "12252240777": "2019-03-01",
    "46700000001": RECENT,  # Sweden
    "14165550100": RECENT,  # Toronto
    "11234567890": RECENT,  # no area code starts with 1
}


def archive(numbers: dict | None = None, member: str = "package/number-list.json") -> bytes:
    content = json.dumps(NUMBERS if numbers is None else numbers).encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def mock_registry(router, *, body: bytes | None = None, integrity: str | None = None,
                  tarball: str = TARBALL) -> None:
    body = archive() if body is None else body
    integrity = integrity or "sha512-" + base64.b64encode(hashlib.sha512(body).digest()).decode()
    router.get(dn.URL).mock(return_value=httpx.Response(
        200, json={"version": "1.0.0", "dist": {"tarball": tarball, "integrity": integrity}}
    ))
    router.get(tarball).mock(return_value=httpx.Response(200, content=body))


async def fetch() -> Payload:
    async with httpx.AsyncClient() as client:
        return await dn.fetch_payload(client, dn.URL)


def payload(numbers: dict) -> Payload:
    return Payload(url="test://list", content=json.dumps(numbers).encode())


class TestFetching:
    @respx.mock
    async def test_the_list_is_taken_out_of_the_release(self):
        mock_registry(respx.mock)
        got = await fetch()
        assert json.loads(got.content) == NUMBERS
        assert got.url == TARBALL

    @respx.mock
    async def test_a_file_that_does_not_match_its_checksum_is_refused(self):
        mock_registry(respx.mock, integrity="sha512-" + base64.b64encode(b"x" * 64).decode())
        with pytest.raises(BulkFetchError, match="does not match the checksum"):
            await fetch()

    @respx.mock
    async def test_a_release_with_no_strong_checksum_is_refused(self):
        mock_registry(respx.mock, integrity="sha1-abcdef")
        with pytest.raises(BulkFetchError, match="no sha512"):
            await fetch()

    @respx.mock
    async def test_a_download_from_somewhere_else_is_not_followed(self):
        mock_registry(respx.mock, tarball="https://example.com/list.tgz")
        with pytest.raises(BulkFetchError, match="outside itself"):
            await fetch()

    @respx.mock
    async def test_a_release_without_the_list_says_so(self):
        mock_registry(respx.mock, body=archive(member="package/other.json"))
        with pytest.raises(BulkSchemaError, match="number-list.json"):
            await fetch()


class TestLoading:
    def test_only_us_and_canadian_numbers_are_kept(self, warehouse):
        result = dn.load(warehouse, payload(NUMBERS))
        assert result.row_count == 3
        assert {r["number"] for r in warehouse.query("SELECT number FROM disposable_numbers")} == {
            "2252240001", "2252240777", "4165550100"
        }
        assert result.source_as_of == date.fromisoformat(RECENT)

    @pytest.mark.parametrize(("numbers", "why"), [
        ({"12252240001": RECENT}, "expected at least"),
        ({f"4670000000{i}": RECENT for i in range(5)}, "no US or Canadian"),
        ({f"1225224000{i}": "?" for i in range(5)}, "no readable date"),
    ])
    def test_a_list_that_has_changed_shape_replaces_nothing(self, warehouse, numbers, why):
        dn.load(warehouse, payload(NUMBERS))
        with pytest.raises(BulkSchemaError, match=why):
            dn.load(warehouse, payload(numbers))
        assert warehouse.table_count("disposable_numbers") == 3

    def test_a_dry_run_writes_nothing(self, warehouse):
        dn.load(warehouse, payload(NUMBERS), dry_run=True)
        assert warehouse.table_count("disposable_numbers") == 0

    def test_nobody_looked_is_not_the_same_as_not_listed(self, warehouse):
        assert warehouse.disposable_listings(["+12252240001"]) is None
        dn.load(warehouse, payload(NUMBERS))
        assert warehouse.disposable_listings(["+12252240002"]) == {}
        assert warehouse.disposable_listings(["+12252240001", "+12252240002"]) == {
            "+12252240001": date.fromisoformat(RECENT)
        }


def record(**kwargs) -> PhoneEnrichment:
    return PhoneEnrichment(**{
        "e164": "+12252240001", "npa": "225", "nxx": "224", "block": "0",
        "block_ocn": "9999", "fetched_at": datetime.now(UTC), **kwargs,
    })


def why_missing(result) -> str | None:
    return next((m for m in result.missing_inputs if m.startswith("disposable_number:")), None)


class TestScoring:
    def test_a_recent_listing_raises_the_identity_score(self):
        listed = score_synthetic_identity(
            record(disposable_listed=True, disposable_last_seen=RECENT))
        assert "disposable_number" in {c.signal for c in listed.contributions}
        assert listed.score > (score_synthetic_identity(record()).score or 0)

    def test_an_old_listing_is_explained_and_not_scored(self):
        result = score_synthetic_identity(
            record(disposable_listed=True, disposable_last_seen="2019-03-01"))
        assert "disposable_number" not in {c.signal for c in result.contributions}
        assert "last seen 2019-03-01" in why_missing(result)

    def test_being_absent_does_not_lower_any_score(self):
        kwargs = {"line_type": "nonFixedVoip"}
        absent = score_synthetic_identity(record(disposable_listed=False, **kwargs))
        never_synced = score_synthetic_identity(record(**kwargs))
        assert absent.score == never_synced.score
        assert "says nothing" in why_missing(absent)
        assert "not synced" in why_missing(never_synced)

    def test_it_is_not_evidence_of_abuse(self):
        listed = score_fraud(record(disposable_listed=True, disposable_last_seen=RECENT))
        assert listed.score == score_fraud(record()).score
