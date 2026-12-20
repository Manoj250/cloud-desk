from __future__ import annotations

import pytest

from clouddesk import config, gcp, pricing
from clouddesk.exp import common


@pytest.fixture(autouse=True)
def tmp_state(tmp_path, monkeypatch):
    """Every test gets its own empty state dir; nothing touches the real .state."""
    d = tmp_path / "state"
    monkeypatch.setattr(config, "STATE_DIR", d)
    for name, file in (
        ("STATE_FILE", "state.json"),
        ("PREFS_FILE", "config.json"),
        ("SKU_CACHE", "skus.json"),
        ("DB_FILE", "history.db"),
        ("IDENTITY_FILE", "sunshine-identity.json"),
    ):
        monkeypatch.setattr(config, name, d / file)
    monkeypatch.setattr(pricing, "GCS_CACHE", d / "gcs-prices.json")
    monkeypatch.setattr(common, "EXP_DIR", d / "exps")
    return d


class FakeGcloud:
    """Stands in for gcp.gcloud: answers by the longest matching argument prefix and records every call."""

    def __init__(self):
        self.answers: dict[tuple, object] = {}
        self.calls: list[tuple] = []

    def on(self, *prefix, result=None):
        self.answers[prefix] = result
        return self

    def __call__(self, *args, project=None, fmt_json=True, check=True):
        self.calls.append(args)
        for n in range(len(args), 0, -1):
            if args[:n] in self.answers:
                res = self.answers[args[:n]]
                if isinstance(res, Exception):
                    if check:
                        raise res
                    return None
                return res(*args) if callable(res) else res
        return None

    def called(self, *prefix) -> list[tuple]:
        return [c for c in self.calls if c[: len(prefix)] == prefix]


@pytest.fixture
def fake_gcloud(monkeypatch):
    fake = FakeGcloud()
    monkeypatch.setattr(gcp, "gcloud", fake)
    return fake


def sku(desc: str, regions: list[str], price: float, unit: str = "h") -> dict:
    return {"id": desc, "desc": desc, "regions": regions, "unit": unit, "tiers": [[0, price]]}


@pytest.fixture
def skus():
    r = ["asia-south1"]
    return [
        sku("E2 Instance Core running in Mumbai", r, 0.02),
        sku("E2 Instance Ram running in Mumbai", r, 0.003),
        sku("Spot Preemptible E2 Instance Core running in Mumbai", r, 0.01),
        sku("Spot Preemptible E2 Instance Ram running in Mumbai", r, 0.001),
        sku("N1 Predefined Instance Core running in Mumbai", r, 0.03),
        sku("N1 Predefined Instance Ram running in Mumbai", r, 0.004),
        sku("Nvidia Tesla T4 GPU running in Mumbai", r, 0.35),
        sku("Balanced PD Capacity in Mumbai", r, 0.11, "GiBy.mo"),
        sku("External IP Charge on a Standard VM", ["global"], 0.005),
        sku("External IP Charge on a Spot Preemptible VM", ["global"], 0.0025),
        sku("Network Internet Data Transfer Out from Mumbai to India", r, 0.12, "GiBy"),
        sku("Network Internet Data Transfer Out from Mumbai to Americas", r, 0.15, "GiBy"),
        sku("Network Internet Data Transfer Out from Mumbai to China", r, 0.23, "GiBy"),
        sku("Storage Image in Mumbai", r, 0.06, "GiBy.mo"),
    ]
