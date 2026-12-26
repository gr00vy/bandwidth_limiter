import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.core.tc_engine import TCEngine


class TestRateParsing:
    def test_mbps(self):
        assert TCEngine.parse_rate_to_bps("10.0 Mbps") == 10_000_000

    def test_mbyte_per_s(self):
        assert TCEngine.parse_rate_to_bps("1.0 MB/s") == 8_000_000

    def test_kbps(self):
        assert TCEngine.parse_rate_to_bps("512 Kbps") == 512_000

    def test_kbyte_per_s(self):
        assert TCEngine.parse_rate_to_bps("100 KB/s") == 800_000

    def test_gbps(self):
        assert TCEngine.parse_rate_to_bps("1 Gbps") == 1_000_000_000

    def test_bare_number_is_mbps(self):
        assert TCEngine.parse_rate_to_bps("10") == 10_000_000

    @pytest.mark.parametrize("value", ["0", "unlimited", "none", "off", "", None])
    def test_unlimited_values(self, value):
        assert TCEngine.parse_rate_to_bps(value) == 0

    @pytest.mark.parametrize("bad", ["abc", "10 parsecs", "-5 Mbps", "1.2.3 Mbps", " Mbps", "10..5 Mbps"])
    def test_invalid_rates_raise(self, bad):
        with pytest.raises(ValueError):
            TCEngine.parse_rate_to_bps(bad)

    def test_format_bps(self):
        assert TCEngine.format_bps_to_tc_rate(0) == "10Gbit"
        assert TCEngine.format_bps_to_tc_rate(10_000_000) == "10.00mbit"
        assert TCEngine.format_bps_to_tc_rate(500_000) == "500.00kbit"
        assert TCEngine.format_bps_to_tc_rate(500) == "500bit"

    def test_round_trip(self):
        for rate in ("10.0 Mbps", "2.5 Mbps", "999 Kbps", "100.0 MB/s"):
            bps = TCEngine.parse_rate_to_bps(rate)
            assert bps > 0
            # formatted value must parse back to the same order of magnitude
            assert abs(TCEngine.parse_rate_to_bps(TCEngine.format_bps_to_tc_rate(bps)) - bps) < 10_000
