import datetime as dt

import pytest

from clouddesk import compute, costs, state

RATES = {"fixed_hr": 0.2, "egress_gib": 0.12}
T0 = dt.datetime(2026, 1, 1, 10, 0, tzinfo=dt.UTC)


def session(**kw) -> dict:
    st = {
        "instance_id": "123",
        "project": "p",
        "region": "asia-south1",
        "zone": "asia-south1-a",
        "created": T0.isoformat(),
        "deadline": (T0 + dt.timedelta(hours=4)).isoformat(),
        "spec": {"machine": "e2-standard-4", "vcpu": 4, "ram_gb": 16, "gpu": "none", "spot": True},
        "rates": RATES,
    }
    st.update(kw)
    return st


def test_estimate():
    c = costs.estimate(RATES, 1.5, 2.0, 0.5, T0 + dt.timedelta(hours=4), T0 + dt.timedelta(hours=1.5))
    assert c["fixed"] == pytest.approx(0.3)
    assert c["egress"] == pytest.approx(0.24)
    assert c["total"] == pytest.approx(0.54)
    assert c["left_min"] == pytest.approx(150)


def test_format_line_without_traffic_yet():
    line = costs.format_line(costs.estimate(RATES, 0.5, None, None, None, T0), T0)
    assert "up 0h30m" in line and "n/a yet" in line and "auto-delete" not in line


def test_history_row_is_closed_once():
    st = session()
    costs.record_launch(st)
    first = costs.estimate(RATES, 1, 0, 0, None, T0)
    costs.record_cost(st, first, T0 + dt.timedelta(hours=1), "teardown")
    costs.record_cost(st, costs.estimate(RATES, 9, 0, 0, None, T0), T0 + dt.timedelta(hours=9), "later")
    (row,) = costs.history()
    assert row["end_reason"] == "teardown"
    assert row["total_cost"] == pytest.approx(0.2)
    assert costs.session_closed(st)


def test_history_rows_format():
    st = session(spec={"machine": "n1-standard-4", "vcpu": 4, "ram_gb": 15, "gpu": "t4", "gpu_count": 1, "spot": False})
    costs.record_launch(st)
    (r,) = costs.history_rows()
    assert r["gpu"] == "1x T4" and r["type"] == "on-demand" and r["status"] == "running"


def test_bucket_traffic_is_not_egress(monkeypatch):
    st = session(profile={"name": "main"})
    state.save(st)
    monkeypatch.setattr(compute, "guest_attrs", lambda s: {"gapi-bytes": str(3 * 2**30)})
    assert costs.free_gcs_gib(st, costs.util.now()) == pytest.approx(3.0)
    assert state.load()["gapi_bytes"] == 3 * 2**30  # kept for after the VM is gone


def test_no_profile_means_nothing_to_subtract(monkeypatch):
    monkeypatch.setattr(compute, "guest_attrs", lambda s: pytest.fail("should not ask the VM"))
    assert costs.free_gcs_gib(session(), costs.util.now()) == 0.0
