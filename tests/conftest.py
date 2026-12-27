"""Shared test fixtures."""

import csv
import io
import shutil
import zipfile
from pathlib import Path

import pytest

from ratecenter.cache import ResponseCache

BULK_FIXTURES = Path(__file__).parent / "fixtures" / "bulk"

# Truncated from the real published files, so the parsers are exercised against
# the genuine quirks: CRLF endings, a CO-code header with one more field than
# its data rows, quote-wrapped company names inside tab fields, mixed-case
# contamination flags, multi-line RMD addresses, and dirty other_frns text.
BLOCKS_FIXTURE = BULK_FIXTURES / "nanpa_blocks_sample.txt"
COCODES_FIXTURE = BULK_FIXTURES / "nanpa_cocodes_sample.txt"
CNAC_FIXTURE = BULK_FIXTURES / "cnac_cocodes_sample.csv"
NPAS_FIXTURE = BULK_FIXTURES / "nanpa_npas_sample.csv"
CODES_5XX_FIXTURE = BULK_FIXTURES / "nanpa_5xx_sample.txt"
RMD_FIXTURE = BULK_FIXTURES / "fcc_rmd_sample.csv"
FORM499_FIXTURE = BULK_FIXTURES / "fcc_499_sample.csv"
COMPLAINTS_FIXTURE = BULK_FIXTURES / "fcc_complaints_sample.csv"

FORM499_SHEET = "Registration Data - Jul 2026"


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Keep every test off this machine's config, keys, and warehouse.

    `enrich_batch` opens the default warehouse whenever one exists, so on a
    machine where the operator has actually run `sync`, tests that mock a
    network response were being answered from real bulk data instead --
    silently, and with different values. `281-454` is `HSTNSUBURB` in the LERG
    and `HOUSTON` in the fixture, which is how it surfaced.

    Configured API keys are the same class of problem in the other direction: a
    test asserting that a paid source is unavailable passes on a machine with
    no key and fails on the operator's.

    So every test starts from stock configuration pointed at a warehouse that
    does not exist. A test wanting one asks for the `warehouse` fixture.
    """
    from ratecenter.config import Config, set_config

    cfg = Config()
    cfg.warehouse.db_path = tmp_path / "no-such-warehouse.duckdb"
    # Nothing here reaches a real host, so waiting between mocked requests
    # protects nobody and was most of the suite's five minutes. A test about
    # the limiter itself sets the interval it wants.
    cfg.rate_limits.default_interval = 0.0
    cfg.rate_limits.robokiller_interval = 0.0
    monkeypatch.delenv("RATECENTER_DB_PATH", raising=False)
    monkeypatch.delenv("PHONENUM_OSINT_DB_PATH", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    set_config(cfg)
    # The area-code fixture is cut down from the real 800 rows, and the
    # loader refuses a file that short as a truncated download.
    from ratecenter import http_client
    from ratecenter.bulk import disposable_numbers, nanpa_npas

    # Remembered for the life of the process, so one test's robots.txt would
    # answer for the next.
    monkeypatch.setattr(http_client, "_robots_cache", {})
    monkeypatch.setattr(http_client, "_robots_checked", set())

    monkeypatch.setattr(nanpa_npas, "MIN_ROWS", 10)
    monkeypatch.setattr(disposable_numbers, "MIN_ROWS", 3)
    yield cfg
    set_config(Config())


@pytest.fixture
def tmp_cache(tmp_path):
    cache = ResponseCache(tmp_path / "test_cache")
    yield cache
    cache.close()


def zip_bytes(name: str, payload: bytes) -> bytes:
    """Wrap fixture bytes in a ZIP, the way NANPA publishes them."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, payload)
    return buf.getvalue()


def xlsx_bytes(csv_path: Path = FORM499_FIXTURE, sheet_name: str = FORM499_SHEET) -> bytes:
    """Build the Form 499 workbook in memory from the committed CSV.

    Keeps the fixture reviewable as text while exercising the real xlsx path.
    """
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    with csv_path.open(newline="", encoding="utf-8") as f:
        for row in csv.reader(f):
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def warehouse(tmp_path):
    """Empty warehouse backed by a temp DuckDB file."""
    from ratecenter.warehouse import Warehouse

    wh = Warehouse(tmp_path / "telecom.duckdb")
    wh.con  # force connect + schema
    yield wh
    wh.close()


@pytest.fixture(scope="session")
def loaded_file(tmp_path_factory):
    """All four bulk datasets, loaded from fixtures once and copied after that.

    Loading them took longer than most of the tests that need them.
    """
    from ratecenter.bulk import (
        Payload,
        fcc_499,
        fcc_complaints,
        fcc_rmd,
        nanpa_blocks,
        nanpa_cocodes,
    )
    from ratecenter.warehouse import Warehouse

    path = tmp_path_factory.mktemp("loaded") / "telecom.duckdb"
    with Warehouse(path) as wh:
        for module, content in (
            (nanpa_blocks, BLOCKS_FIXTURE.read_bytes()),
            (nanpa_cocodes, COCODES_FIXTURE.read_bytes()),
            (fcc_rmd, RMD_FIXTURE.read_bytes()),
            (fcc_499, xlsx_bytes()),
            (fcc_complaints, COMPLAINTS_FIXTURE.read_bytes()),
        ):
            module.load(wh, Payload(url=f"test://{module.TABLE}", content=content))
        wh.con.execute("CHECKPOINT")
    return path


@pytest.fixture
def loaded_warehouse(loaded_file, tmp_path):
    """A warehouse of this test's own, with the bulk datasets in it."""
    from ratecenter.warehouse import Warehouse

    path = tmp_path / "loaded.duckdb"
    shutil.copyfile(loaded_file, path)
    wh = Warehouse(path)
    yield wh
    wh.close()


LCG_XML_225_224 = """<?xml version="1.0"?>
<root>
  <prefixdata>
    <npa>225</npa>
    <nxx>224</nxx>
    <rc>BATONROUGE</rc>
    <region>LA</region>
    <lata>478</lata>
    <rc-lat>30.4515</rc-lat>
    <rc-lon>-91.1871</rc-lon>
    <ocn>9546</ocn>
    <company-name>BANDWIDTH.COM CLEC LLC</company-name>
    <switch>BTRGLAADDS0</switch>
    <ilec-ocn>9208</ilec-ocn>
    <effdate>01/15/2015</effdate>
  </prefixdata>
  <block>
    <block-id>0</block-id>
    <npa-nxx-x-ocn>9546</npa-nxx-x-ocn>
    <npa-nxx-x-company-name>BANDWIDTH.COM CLEC LLC</npa-nxx-x-company-name>
    <npa-nxx-x-effdate>01/15/2015</npa-nxx-x-effdate>
  </block>
</root>"""

LCG_XML_281_454 = """<?xml version="1.0"?>
<root>
  <prefixdata>
    <npa>281</npa>
    <nxx>454</nxx>
    <rc>HOUSTON</rc>
    <region>TX</region>
    <lata>560</lata>
    <rc-lat>29.7604</rc-lat>
    <rc-lon>-95.3698</rc-lon>
    <ocn>6006</ocn>
    <company-name>SOUTHWESTERN BELL</company-name>
    <switch>HSTNTXMOCG0</switch>
    <ilec-ocn>6006</ilec-ocn>
    <effdate>07/01/1997</effdate>
  </prefixdata>
  <block>
    <block-id>3</block-id>
    <npa-nxx-x-ocn>6006</npa-nxx-x-ocn>
    <npa-nxx-x-company-name>SOUTHWESTERN BELL</npa-nxx-x-company-name>
    <npa-nxx-x-effdate>07/01/1997</npa-nxx-x-effdate>
  </block>
</root>"""

LCG_XML_504_224 = """<?xml version="1.0"?>
<root>
  <prefixdata>
    <npa>504</npa>
    <nxx>224</nxx>
    <rc>METAIRIE</rc>
    <region>LA</region>
    <lata>478</lata>
    <rc-lat>29.9841</rc-lat>
    <rc-lon>-90.1528</rc-lon>
    <ocn>9226</ocn>
    <company-name>BELLSOUTH TELECOMM INC</company-name>
    <switch>MTRYLAMAES0</switch>
    <ilec-ocn>9226</ilec-ocn>
    <effdate>01/01/1998</effdate>
  </prefixdata>
  <block>
    <block-id>6</block-id>
    <npa-nxx-x-ocn>9226</npa-nxx-x-ocn>
    <npa-nxx-x-company-name>BELLSOUTH TELECOMM INC</npa-nxx-x-company-name>
    <npa-nxx-x-effdate>01/01/1998</npa-nxx-x-effdate>
  </block>
</root>"""

LCG_XML_504_294 = """<?xml version="1.0"?>
<root>
  <prefixdata>
    <npa>504</npa>
    <nxx>294</nxx>
    <rc>NEWORLEANS</rc>
    <region>LA</region>
    <lata>478</lata>
    <rc-lat>29.9511</rc-lat>
    <rc-lon>-90.0715</rc-lon>
    <ocn>6529</ocn>
    <company-name>T-MOBILE USA INC</company-name>
    <switch>NWORLAMA26T</switch>
    <ilec-ocn>9226</ilec-ocn>
    <effdate>06/15/2010</effdate>
  </prefixdata>
  <block>
    <block-id>4</block-id>
    <npa-nxx-x-ocn>6529</npa-nxx-x-ocn>
    <npa-nxx-x-company-name>T-MOBILE USA INC</npa-nxx-x-company-name>
    <npa-nxx-x-effdate>06/15/2010</npa-nxx-x-effdate>
  </block>
</root>"""

LCG_XML_985_200 = """<?xml version="1.0"?>
<root>
  <prefixdata>
    <npa>985</npa>
    <nxx>200</nxx>
    <rc>SLIDELL</rc>
    <region>LA</region>
    <lata>478</lata>
    <rc-lat>30.2752</rc-lat>
    <rc-lon>-89.7811</rc-lon>
    <ocn>9546</ocn>
    <company-name>BANDWIDTH.COM CLEC LLC</company-name>
    <switch>SLIDLAXADS0</switch>
    <ilec-ocn>9226</ilec-ocn>
    <effdate>09/20/2012</effdate>
  </prefixdata>
  <block>
    <block-id>5</block-id>
    <npa-nxx-x-ocn>9546</npa-nxx-x-ocn>
    <npa-nxx-x-company-name>BANDWIDTH.COM CLEC LLC</npa-nxx-x-company-name>
    <npa-nxx-x-effdate>09/20/2012</npa-nxx-x-effdate>
  </block>
</root>"""

ROBOKILLER_HTML_225 = """
<html><body>
<div class="lookup-result">
  <h1>225-224-0001</h1>
  <div class="stats">
    <span class="total-calls">347 total calls</span>
    <span class="last-seen">Last called: Aug 15, 2024</span>
    <span class="reports">12 user reports</span>
  </div>
  <div class="reputation">
    <span class="badge spam">Spam / Scam</span>
    <p>This number has been reported as a robocall and spam caller.</p>
  </div>
</div>
</body></html>
"""

WEBSEARCH_HTML_504_224 = """
<html><body>
<div class="result">
  <a class="result__a" href="https://www.example.com">Example Window Films &amp; Detailing</a>
  <a class="result__snippet">Auto tinting and protection services. 100 Example Blvd, Metairie, LA 70002</a>
</div>
<div class="result">
  <a class="result__a" href="https://www.yelp.com/biz/example-window-films">Example Window Films - Yelp</a>
  <a class="result__snippet">Great auto tinting service in Metairie area.</a>
</div>
</body></html>
"""
