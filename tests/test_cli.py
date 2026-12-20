import pytest

from clouddesk.cli import build_parser, prompt


@pytest.mark.parametrize(
    "argv",
    [
        ["up", "--gpu", "t4", "--spot", "--profile", "main", "--image", "none", "--disk", "120", "-y"],
        ["down", "--skip-sync", "--all", "-y"],
        ["storage", "create", "main", "--region", "asia-south1"],
        ["storage", "pull", "main", "--part", "cloud"],
        ["image", "build", "--region", "asia-south1"],
        ["exp", "run", "experiment.toml", "--dry-run"],
        ["gui"],
    ],
)
def test_commands_parse(argv):
    a = build_parser().parse_args(argv)
    assert callable(a.fn)


def test_help_exits_cleanly():
    with pytest.raises(SystemExit) as e:
        build_parser().parse_args(["--help"])
    assert e.value.code == 0


@pytest.mark.parametrize("n, text", [(None, "?"), (10, "10 B"), (2048, "2.0 KiB"), (3 * 2**30, "3.0 GiB")])
def test_fmt_bytes(n, text):
    assert prompt.fmt_bytes(n) == text


def test_confirm(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    assert prompt.confirm("ok?")
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert not prompt.confirm("ok?")
    assert prompt.confirm("ok?", yes=True)
