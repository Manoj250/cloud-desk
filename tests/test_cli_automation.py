"""The CLI features automation relies on: --json output, no prompts, dry runs and exit codes."""

import json

import pytest

from clouddesk import compute, desktop, doctor, gcp, image, pricing, state
from clouddesk.cli import main
from clouddesk.pricing import Spec


@pytest.fixture(autouse=True)
def no_prompts(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("automation must never prompt"))
    monkeypatch.setenv("CDESK_PROJECT", "proj")
    monkeypatch.setenv("CDESK_EGRESS_DEST", "India")


def run(capsys, *argv) -> tuple[int, str]:
    code = 0
    try:
        main(list(argv))
    except SystemExit as e:
        code = e.code
    return code, capsys.readouterr().out


def test_status_json_without_a_session(capsys):
    assert run(capsys, "status", "--json") == (0, json.dumps({"running": False}, indent=2) + "\n")


def test_up_dry_run_json_picks_defaults_without_prompting(capsys, monkeypatch, skus):
    monkeypatch.setattr(pricing, "catalog", lambda refresh=False: skus)
    monkeypatch.setattr(image, "resolve", lambda project, choice: "cdesk-desktop-x")
    monkeypatch.setattr(compute, "quota_warnings", lambda *a: [])
    monkeypatch.setattr(
        compute,
        "machine_specs",
        lambda project, region, gpu, spot: [
            Spec("n1-standard-4", 4, 15, "t4", 1, spot),
            Spec("n1-standard-8", 8, 30, "t4", 1, spot),
        ],
    )
    monkeypatch.setattr(desktop, "launch", lambda *a, **k: pytest.fail("a dry run must create nothing"))
    code, out = run(capsys, "up", "--gpu", "t4", "--dry-run", "--json")
    plan = json.loads(out)
    assert code == 0
    assert plan["machine"] == "n1-standard-4" and plan["region"] == "asia-south1" and not plan["spot"]
    assert plan["image"] == "cdesk-desktop-x"
    assert plan["max_fixed_usd"] == pytest.approx(plan["fixed_hr"] * 4, abs=1e-4)


def test_down_dry_run_json(capsys, fake_gcloud):
    fake_gcloud.on(
        "compute",
        "instances",
        "list",
        result=[{"name": "cdesk-vm", "id": "1", "zone": "zones/z", "labels": {"managed-by": "cloud-desk"}}],
    )
    fake_gcloud.on("compute", "networks", "describe", result=None)
    code, out = run(capsys, "down", "--dry-run", "--json")
    assert code == 0 and json.loads(out)["items"] == ["VM cdesk-vm (z)"]
    assert not fake_gcloud.called("compute", "instances", "delete")


def test_failed_final_sync_exits_3(capsys, fake_gcloud, monkeypatch):
    fake_gcloud.on(
        "compute",
        "instances",
        "list",
        result=[{"name": "cdesk-vm", "id": "1", "zone": "zones/z", "labels": {"managed-by": "cloud-desk"}}],
    )

    def fail(plan, skip_sync=False):
        raise desktop.SyncFailed("final sync failed")

    monkeypatch.setattr(desktop, "execute_down", fail)
    code, _ = run(capsys, "down", "-y")
    assert code == 3


def test_failed_setup_exits_2(capsys, monkeypatch):
    state.save({"zone": "z", "project": "p"})
    monkeypatch.setattr(compute, "guest_status", lambda st: "failed: sunshine did not come up")
    monkeypatch.setattr(compute, "describe_vm", lambda st, name=None: {"status": "RUNNING"})
    code, _ = run(capsys, "wait", "--timeout", "1")
    assert code == 2


def test_doctor_json_reports_missing_gcloud(capsys, monkeypatch):
    monkeypatch.setattr(gcp, "GCLOUD", None)
    code, out = run(capsys, "doctor", "--json")
    report = json.loads(out)
    assert code == 1 and not report["ok"]
    gcloud = next(c for c in report["checks"] if c["name"] == "gcloud")
    assert not gcloud["ok"] and "install" in gcloud["fix"]


def test_doctor_api_checks(fake_gcloud):
    fake_gcloud.on("services", "list", result=[{"config": {"name": "compute.googleapis.com"}}])
    checks = {c.name: c for c in doctor._apis()}
    assert checks["api compute.googleapis.com"].ok
    monitoring = checks["api monitoring.googleapis.com"]
    assert not monitoring.ok and not monitoring.required and "services enable" in monitoring.fix


def test_exp_status_reads_the_vm_without_ssh(capsys, monkeypatch):
    from clouddesk import costs
    from clouddesk.exp import records

    rec = {
        "id": "crunch-ab12",
        "name": "crunch",
        "state": "detached",
        "vm": "cdesk-exp-crunch-ab12",
        "zone": "z",
        "project": "p",
        "instance_id": "9",
        "spec": {"machine": "c2d-highcpu-32"},
        "deadline": "d",
        "dest": "runs/x",
    }
    monkeypatch.setattr(records, "load", lambda exp_id: rec)
    monkeypatch.setattr(records, "describe", lambda r: {"status": "RUNNING"})
    monkeypatch.setattr(records, "guest", lambda r: {"exp": "done", "exit": "0"})
    monkeypatch.setattr(costs, "cost_now", lambda r, record=False: {"total": 0.0712})
    code, out = run(capsys, "exp", "status", "crunch", "--json")
    s = json.loads(out)
    assert code == 0 and s["phase"] == "done" and s["exit"] == 0 and s["vm"] == "running" and s["cost_usd"] == 0.0712


def test_exp_run_json_needs_dry_run_or_detach(capsys):
    code, _ = run(capsys, "exp", "run", "examples/hello/experiment.toml", "--json")
    assert code == 1
