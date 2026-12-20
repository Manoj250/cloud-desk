"""Optional profile passwords: hashing, enforcement in storage, and the CLI/GUI paths around them."""

import json

import pytest

from clouddesk import costs, locks, pricing, storage, util
from clouddesk.cli import main, term
from clouddesk.gui.backend import Backend

BUCKETS = [
    {
        "name": f"cdesk-main-{part}-a",
        "location": "ASIA-SOUTH1",
        "labels": {"managed-by": "cloud-desk", "cdesk-kind": "profile", "cdesk-profile": "main", "cdesk-part": part},
    }
    for part in ("home", "cloud")
]


@pytest.fixture
def locked(fake_gcloud, monkeypatch):
    fake_gcloud.on("storage", "buckets", "list", result=BUCKETS)
    monkeypatch.setenv("CDESK_PROJECT", "proj")
    monkeypatch.delenv(term.PASSWORD_ENV, raising=False)
    locks.set_password("proj", "main", "s3cret")
    return fake_gcloud


def test_only_a_salted_hash_is_stored(locked):
    with costs.db() as con:
        stored = con.execute("SELECT hash FROM profile_locks").fetchone()["hash"]
    assert stored.startswith("scrypt$") and "s3cret" not in stored
    assert locks.hash_password("s3cret") != locks.hash_password("s3cret")
    assert locks.matches("s3cret", stored) and not locks.matches("S3cret", stored)


def test_unlocked_profiles_need_nothing():
    locks.require("proj", "main", None)
    assert not locks.is_locked("proj", "main")


def test_changing_or_removing_needs_the_current_password(locked):
    with pytest.raises(locks.Locked):
        locks.set_password("proj", "main", "other", "wrong")
    with pytest.raises(locks.Locked):
        locks.remove("proj", "main", None)
    locks.set_password("proj", "main", "other", "s3cret")
    locks.require("proj", "main", "other")
    locks.remove("proj", "main", "other")
    assert not locks.is_locked("proj", "main")


def test_short_passwords_are_refused():
    with pytest.raises(util.CdeskError, match="at least 4"):
        locks.set_password("proj", "main", "abc")


def test_locks_belong_to_one_project(locked):
    assert locks.locked_names("proj") == {"main"} and locks.locked_names("elsewhere") == set()


@pytest.mark.parametrize("password", [None, "", "wrong"])
def test_launch_download_and_delete_are_refused(locked, tmp_path, password):
    with pytest.raises(locks.Locked):
        storage.for_launch("proj", "main", "asia-south1", password)
    with pytest.raises(locks.Locked):
        storage.pull("proj", "main", to=str(tmp_path), password=password)
    with pytest.raises(locks.Locked):
        storage.delete("proj", "main", password)
    assert not locked.called("storage", "rm") and not locked.called("storage", "rsync")


def test_the_right_password_opens_it(locked, tmp_path):
    assert storage.for_launch("proj", "main", "asia-south1", "s3cret")["home"] == "cdesk-main-home-a"
    storage.pull("proj", "main", "home", str(tmp_path), "s3cret")
    assert locked.called("storage", "rsync")


def test_deleting_the_profile_drops_its_lock(locked):
    storage.delete("proj", "main", "s3cret")
    assert not locks.is_locked("proj", "main")


def test_automation_gets_exit_code_4_instead_of_a_prompt(locked, capsys, monkeypatch):
    monkeypatch.setattr("getpass.getpass", lambda *_: pytest.fail("must not prompt"))
    monkeypatch.setenv("CDESK_EGRESS_DEST", "India")
    monkeypatch.setattr(pricing, "catalog", lambda refresh=False: [])
    with pytest.raises(SystemExit) as e:
        main(["up", "--profile", "main", "-y"])
    assert e.value.code == 4 and term.PASSWORD_ENV in capsys.readouterr().err


def test_password_from_the_environment(locked, monkeypatch):
    monkeypatch.setenv(term.PASSWORD_ENV, "s3cret")
    assert term.profile_password("proj", "main", interactive=False) == "s3cret"


def test_gui_lock_change_and_remove(locked):
    b = Backend(load=False)
    b.project = "proj"
    with pytest.raises(locks.Locked):
        b.lock_profile("main", "newpass", "wrong")
    b.lock_profile("main", "newpass", "s3cret")
    locks.require("proj", "main", "newpass")
    b.lock_profile("main", "", "newpass")
    assert not locks.is_locked("proj", "main")
    assert "newpass" not in json.dumps(b.logs)


def test_gui_launch_stops_before_creating_anything(locked):
    b = Backend(load=False)
    b.project = "proj"
    with pytest.raises(locks.Locked):
        b.launch({"profile": "main", "region": "asia-south1", "password": "wrong"})
    assert not locked.called("compute", "instances", "create")
