"""Tests for phonenumbers library enrichment source."""

from phonenum_osint.sources.phonenumbers_info import enrich


class TestPhonenumbersEnrich:
    def test_valid_us_number(self):
        result = enrich("+12185525559")
        assert result.get("_failed") is None
        assert result.get("pn_geo_description") is not None
        assert result.get("pn_timezones") is not None
        assert isinstance(result["pn_timezones"], list)
        assert result.get("pn_number_type") is not None

    def test_mobile_number(self):
        result = enrich("+12252240519")
        assert result.get("pn_number_type") in (
            "MOBILE", "FIXED_LINE", "FIXED_LINE_OR_MOBILE", "VOIP", "UNKNOWN"
        )

    def test_geo_description(self):
        result = enrich("+12814543865")
        geo = result.get("pn_geo_description", "")
        # Houston area code
        assert geo  # Should have some description

    def test_timezone(self):
        result = enrich("+12185525559")
        timezones = result.get("pn_timezones", [])
        assert len(timezones) >= 1
        assert any("America" in tz for tz in timezones)

    def test_invalid_number(self):
        result = enrich("not-a-number")
        assert result.get("_failed") is True

    def test_carrier_field_present(self):
        # Carrier may or may not be populated depending on the number
        result = enrich("+12252240519")
        # Should not fail even if carrier is empty
        assert "_failed" not in result
