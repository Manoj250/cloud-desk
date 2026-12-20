import pytest

from clouddesk import pricing
from clouddesk.pricing import Spec


def test_on_demand_rates_add_up(skus):
    r = pricing.rates(skus, "asia-south1", Spec("e2-standard-4", 4, 16), "India", disk_gb=30)
    assert r["compute_hr"] == pytest.approx(4 * 0.02 + 16 * 0.003)
    assert r["ip_hr"] == 0.005
    assert r["disk_hr"] == pytest.approx(30 * 0.11 / 730)
    assert r["fixed_hr"] == pytest.approx(r["compute_hr"] + r["ip_hr"] + r["disk_hr"])
    assert r["egress_gib"] == 0.12


def test_spot_uses_spot_skus(skus):
    r = pricing.rates(skus, "asia-south1", Spec("e2-standard-4", 4, 16, spot=True), "India")
    assert r["compute_hr"] == pytest.approx(4 * 0.01 + 16 * 0.001)
    assert r["ip_hr"] == 0.0025


def test_gpu_is_priced_per_card(skus):
    r = pricing.rates(skus, "asia-south1", Spec("n1-standard-4", 4, 15, gpu="t4", gpu_count=2), "India")
    assert r["gpu_hr"] == pytest.approx(0.70)


def test_not_sold_in_region_is_none(skus):
    assert pricing.rates(skus, "us-central1", Spec(), "India") is None
    assert pricing.rates(skus, "asia-south1", Spec("zz-standard-4"), "India") is None


def test_unknown_destination_takes_highest_normal_rate(skus):
    assert pricing.egress_price(skus, "asia-south1", None) == 0.15  # China is excluded
    assert pricing.egress_price(skus, "asia-south1", "Americas") == 0.15


def test_egress_per_hour():
    assert pricing.egress_gib_per_hr(8) == pytest.approx(3.515625)


def test_sku_price_skips_free_tiers():
    s = [{"desc": "Thing in X", "regions": ["r"], "tiers": [[0, 0.0], [100, 0.5]]}]
    assert pricing.sku_price(s, "r", "Thing") == 0.5
