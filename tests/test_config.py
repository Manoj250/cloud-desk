import os

from clouddesk import config


def test_load_env_reads_values_without_overriding(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n\nCDESK_T_A=plain\nexport CDESK_T_B = 'quoted value'\nCDESK_T_C=\"x=y\"\nCDESK_T_KEEP=from-file\n"
        "not a setting\n",
        encoding="utf-8",
    )
    for k in ("CDESK_T_A", "CDESK_T_B", "CDESK_T_C"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CDESK_T_KEEP", "from-env")
    config.load_env(env)
    assert os.environ["CDESK_T_A"] == "plain"
    assert os.environ["CDESK_T_B"] == "quoted value"
    assert os.environ["CDESK_T_C"] == "x=y"
    assert os.environ["CDESK_T_KEEP"] == "from-env"


def test_load_env_missing_file_is_fine(tmp_path):
    config.load_env(tmp_path / "nope.env")


def test_env_treats_empty_as_unset(monkeypatch):
    monkeypatch.setenv("CDESK_T_EMPTY", "")
    assert config.env("CDESK_T_EMPTY", "fallback") == "fallback"
