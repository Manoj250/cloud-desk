import pytest

from clouddesk import gcp, storage, util


@pytest.mark.parametrize("name", ["a", "main", "gaming-2", "x" * 20])
def test_valid_names(name):
    assert storage.check_name(name) == name


@pytest.mark.parametrize("name", ["", "2fast", "-a", "a-", "a--b", "UP per", "x" * 21, "a_b"])
def test_invalid_names(name):
    with pytest.raises(util.CdeskError):
        storage.check_name(name)


def test_check_name_normalises_case():
    assert storage.check_name(" Main ") == "main"


def bucket(name, profile, part, location="ASIA-SOUTH1", managed=True):
    labels = {"cdesk-kind": "profile", "cdesk-profile": profile, "cdesk-part": part}
    if managed:
        labels["managed-by"] = "cloud-desk"
    return {"name": name, "location": location, "labels": labels}


def test_group_buckets_into_profiles():
    found = storage.group_buckets(
        "proj",
        [
            bucket("cdesk-main-home-abc", "main", "home"),
            bucket("cdesk-main-cloud-abc", "main", "cloud"),
            bucket("cdesk-half-home-def", "half", "home"),
            bucket("cdesk-foreign-home-x", "foreign", "home", managed=False),
            {"name": "someone-elses-bucket", "labels": {}},
        ],
    )
    assert [p["name"] for p in found] == ["half", "main"]
    main = found[1]
    assert main["region"] == "asia-south1" and main["ok"]
    assert main["sa"] == "cdesk-p-main@proj.iam.gserviceaccount.com"
    assert not found[0]["ok"]


def test_bucket_names_share_a_suffix():
    assert storage.bucket_names("main", "abc123") == {
        "home": "cdesk-main-home-abc123",
        "cloud": "cdesk-main-cloud-abc123",
    }


def test_for_launch_requires_same_region(fake_gcloud):
    fake_gcloud.on(
        "storage",
        "buckets",
        "list",
        result=[bucket("cdesk-main-home-a", "main", "home"), bucket("cdesk-main-cloud-a", "main", "cloud")],
    )
    assert storage.for_launch("proj", "main", "asia-south1")["home"] == "cdesk-main-home-a"
    with pytest.raises(util.CdeskError, match="lives in asia-south1"):
        storage.for_launch("proj", "main", "us-central1")


def test_for_launch_refuses_incomplete_profile(fake_gcloud):
    fake_gcloud.on("storage", "buckets", "list", result=[bucket("cdesk-main-home-a", "main", "home")])
    with pytest.raises(util.CdeskError, match="incomplete"):
        storage.for_launch("proj", "main", "asia-south1")


def test_delete_refuses_profile_in_use(fake_gcloud, monkeypatch):
    fake_gcloud.on(
        "storage",
        "buckets",
        "list",
        result=[bucket("cdesk-main-home-a", "main", "home"), bucket("cdesk-main-cloud-a", "main", "cloud")],
    )
    monkeypatch.setattr(storage, "in_use", lambda name: True)
    with pytest.raises(util.CdeskError, match="in use"):
        storage.delete("proj", "main")
    assert not fake_gcloud.called("storage", "rm")


def test_bucket_bytes_adds_up_every_page(monkeypatch):
    pages = {
        None: {"items": [{"size": "10"}, {"size": "5"}], "nextPageToken": "a/b="},
        "a%2Fb%3D": {"items": [{"size": "7"}]},
    }
    monkeypatch.setattr(gcp, "api_get", lambda url: pages[url.split("pageToken=")[1] if "pageToken=" in url else None])
    assert storage.bucket_bytes("b") == 22


def test_bucket_bytes_of_an_empty_or_unreachable_bucket(monkeypatch):
    monkeypatch.setattr(gcp, "api_get", lambda url: {})
    assert storage.bucket_bytes("b") == 0
    monkeypatch.setattr(gcp, "api_get", lambda url: (_ for _ in ()).throw(OSError("offline")))
    assert storage.bucket_bytes("b") is None and storage.bucket_bytes(None) is None
