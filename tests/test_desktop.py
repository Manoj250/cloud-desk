import pytest

from clouddesk import compute, config, desktop, state, util

NET = f"https://www.googleapis.com/compute/v1/projects/p/global/networks/{config.NETWORK}"


def vm(name, kind=None, id_="1"):
    labels = {"managed-by": "cloud-desk", **({"cdesk-kind": kind} if kind else {})}
    return {"name": name, "id": id_, "zone": "zones/asia-south1-a", "status": "RUNNING", "labels": labels}


def fake_project(fake, vms):
    fake.on("compute", "instances", "list", result=vms)
    fake.on(
        "compute",
        "firewall-rules",
        "list",
        result=[
            {"name": "cdesk-allow-iap", "network": NET},
            {"name": "default-allow-ssh", "network": "https://x/networks/default"},
        ],
    )
    fake.on(
        "compute",
        "networks",
        "subnets",
        "list",
        result=[{"name": "cdesk-subnet-asia-south1", "region": "regions/asia-south1"}],
    )
    fake.on("compute", "networks", "describe", result={"description": config.NET_DESC})
    fake.on("compute", "disks", "list", result=[])


def test_plan_down_takes_only_cloud_desk_resources(fake_gcloud):
    fake_project(fake_gcloud, [vm("cdesk-vm"), vm("other-vm")])
    plan = desktop.plan_down("p")
    assert [v["name"] for v in plan["vms"]] == ["cdesk-vm"]
    assert [f["name"] for f in plan["fws"]] == ["cdesk-allow-iap"]
    assert plan["net"] and plan["final_sync"] is None


def test_plan_down_keeps_network_while_experiments_or_builds_run(fake_gcloud):
    fake_project(fake_gcloud, [vm("cdesk-vm"), vm("cdesk-exp-1", "exp"), vm("cdesk-imgbuild", "imgbuild")])
    plan = desktop.plan_down("p")
    assert [v["name"] for v in plan["vms"]] == ["cdesk-vm"]
    assert plan["kept_exps"] == ["cdesk-exp-1", "cdesk-imgbuild"]
    assert not plan["fws"] and not plan["subs"] and not plan["net"]


def test_plan_down_never_touches_a_foreign_network(fake_gcloud):
    fake_project(fake_gcloud, [])
    fake_gcloud.on("compute", "networks", "describe", result={"description": "someone else's"})
    assert not desktop.plan_down("p")["net"]


def test_plan_down_flags_final_sync_for_profile_session(fake_gcloud):
    fake_project(fake_gcloud, [vm("cdesk-vm", id_="42")])
    state.save({"instance_id": "42", "profile": {"name": "main"}})
    assert desktop.plan_down("p")["final_sync"] == "main"


def answers(*seq):
    it = iter(seq)
    return lambda st: next(it)


def test_final_sync_succeeds(fake_gcloud, monkeypatch):
    monkeypatch.setattr(desktop.secrets, "token_hex", lambda n: "n1")
    monkeypatch.setattr(
        compute, "guest_attrs", answers({"sync": "final: uploading"}, {"sync": "ok", "final": "done n1"})
    )
    desktop.final_sync({"zone": "z", "project": "p"}, poll=0)
    (call,) = fake_gcloud.called("compute", "instances", "add-metadata")
    assert "--metadata=cdesk-final-sync=n1" in call


def test_final_sync_failure_keeps_the_vm(fake_gcloud, monkeypatch):
    monkeypatch.setattr(desktop.secrets, "token_hex", lambda n: "n1")
    monkeypatch.setattr(compute, "guest_attrs", lambda st: {"sync": "failed: x", "final": "failed n1"})
    with pytest.raises(desktop.SyncFailed):
        desktop.final_sync({"zone": "z", "project": "p"}, poll=0)


def test_final_sync_ignores_answers_to_older_requests(fake_gcloud, monkeypatch):
    monkeypatch.setattr(desktop.secrets, "token_hex", lambda n: "new")
    monkeypatch.setattr(compute, "guest_attrs", lambda st: {"final": "done old"})
    with pytest.raises(desktop.SyncFailed, match="did not finish"):
        desktop.final_sync({"zone": "z", "project": "p"}, timeout=0.05, poll=0.01)


def test_metadata_arg_rejects_commas():
    assert compute.metadata_arg({"a": 1, "b": "x"}) == "--metadata=a=1,b=x"
    with pytest.raises(util.CdeskError):
        compute.metadata_arg({"a": "x,y"})


def test_create_in_zones_moves_on_when_a_zone_is_full(fake_gcloud):
    full = compute.gcp.GcloudError("ZONE_RESOURCE_POOL_EXHAUSTED")
    fake_gcloud.on("compute", "instances", "create", "vm", "--zone=a", result=full)
    fake_gcloud.on("compute", "instances", "create", "vm", "--zone=b", result=[{"id": "1", "zone": "zones/b"}])
    got = compute.create_in_zones("p", "vm", ["a", "b"], lambda z: ["--machine-type=x"], "test")
    assert got["zone"] == "zones/b"


def test_create_in_zones_reports_no_capacity(fake_gcloud):
    fake_gcloud.on("compute", "instances", "create", result=compute.gcp.GcloudError("does not have enough resources"))
    with pytest.raises(compute.NoCapacity):
        compute.create_in_zones("p", "vm", ["a"], lambda z: [], "test")


def test_gpu_args():
    assert compute.gpu_args("none") == []
    assert compute.gpu_args("t4", 2) == ["--maintenance-policy=TERMINATE", "--accelerator=type=nvidia-tesla-t4,count=2"]
    assert compute.gpu_args("l4") == ["--maintenance-policy=TERMINATE"]
