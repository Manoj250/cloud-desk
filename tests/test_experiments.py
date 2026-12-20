from pathlib import Path

import pytest

from clouddesk import config, util
from clouddesk.exp import bundle, jobspec, stream

EXAMPLES = config.ROOT / "examples"


def write_spec(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "experiment.toml"
    p.write_text(body, encoding="utf-8")
    return p


def test_example_spec_parses():
    j = jobspec.load_spec(EXAMPLES / "hello" / "experiment.toml")
    assert j["machine"] == "e2-standard-2" and j["spot"] and j["retries"] == 1
    assert j["run"] == "python train.py" and j["env"]["STEPS"] == "12"
    assert j["ws_serve"] == 8765


def test_generated_template_parses(tmp_path):
    j = jobspec.load_spec(write_spec(tmp_path, jobspec.EXAMPLE))
    assert j["name"] == "hello-exp" and j["pip"] == ["numpy"]


@pytest.mark.parametrize(
    "body, message",
    [
        ('[vm]\nmachine = "e2-standard-2"\n', "cmd is required"),
        ('typo = 1\n[run]\ncmd = "x"\n[vm]\nmachine = "e2-standard-2"\n', "unknown section"),
        ('[run]\ncmd = "x"\n[vm]\nmachine = "e2-standard-2"\ngpu = "a100"\n', "vm.gpu"),
        ('[run]\ncmd = "x"\n[vm]\nmachine = "e2-standard-2"\nmax_hours = 0.1\n', "max_hours"),
        ('[run]\ncmd = "x"\n[vm]\nmachine = "e2-standard-2"\n[deps]\napt = ["a b"]\n', "one package"),
        ('[run]\ncmd = "x"\n[vm]\nmachine = "e2-standard-2"\n[output]\nfiles = ["../secret"]\n', "output glob"),
        ('[run]\ncmd = "x"\n[vm]\n', "needs machine"),
    ],
)
def test_invalid_specs_fail_before_anything_is_created(tmp_path, body, message):
    with pytest.raises(util.CdeskError, match=message):
        jobspec.load_spec(write_spec(tmp_path, body))


def test_bundle_honours_excludes(tmp_path):
    for rel in ("train.py", "data/a.csv", "runs/old/out.txt", "__pycache__/x.pyc", ".cdesk/job.env"):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x", encoding="utf-8")
    j = {"base": str(tmp_path), "upload": ["."], "exclude": ["runs", "__pycache__"]}
    assert [rel for _, rel in bundle.bundle_files(j)] == ["data/a.csv", "train.py"]


def test_bundle_rejects_missing_upload(tmp_path):
    with pytest.raises(util.CdeskError, match="does not exist"):
        bundle.bundle_files({"base": str(tmp_path), "upload": ["nope"], "exclude": []})


def test_websocket_frames_round_trip():
    class Sock:
        def __init__(self, data):
            self.data = data

        def recv(self, n):
            out, self.data = self.data[:n], self.data[n:]
            return out

    for payload, mask in ((b"hello", False), (b"x" * 300, True), (b"y" * 70000, True)):
        op, data = stream.ws_read_frame(stream.Reader(Sock(stream.ws_frame(payload, mask))))
        assert (op, data) == (1, payload)


class FakeConn:
    def __init__(self, log: bytes):
        self.log = log

    def run(self, cmd, **kw):
        import subprocess

        offset = int(cmd.split("tail -c +")[1].split()[0]) - 1
        return subprocess.CompletedProcess(cmd, 0, self.log[offset:], b"")


def test_fetch_output_brings_back_a_never_attached_run(tmp_path):
    from clouddesk.exp import runner

    rec = {"dest": str(tmp_path)}
    runner.fetch_output(rec, FakeConn(b"step 1\nstep 2\n"))
    assert (tmp_path / "stdout.log").read_bytes() == b"step 1\nstep 2\n"


def test_fetch_output_only_adds_what_is_missing(tmp_path):
    from clouddesk.exp import runner

    (tmp_path / "stdout.log").write_bytes(b"step 1\n")
    runner.fetch_output({"dest": str(tmp_path)}, FakeConn(b"step 1\nstep 2\n"))
    assert (tmp_path / "stdout.log").read_bytes() == b"step 1\nstep 2\n"
