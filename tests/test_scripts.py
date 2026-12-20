import shutil
import subprocess

import pytest

from clouddesk import config, scripts


def test_recipe_ignores_comments_and_blank_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "VM_DIR", tmp_path)
    (tmp_path / "provision.sh").write_text("# install\napt-get install a\n", encoding="utf-8")
    base = scripts.recipe_hash()
    (tmp_path / "provision.sh").write_text("# reworded\r\n\r\napt-get install a   \r\n", encoding="utf-8")
    assert scripts.recipe_hash() == base
    (tmp_path / "provision.sh").write_text("apt-get install a b\n", encoding="utf-8")
    assert scripts.recipe_hash() != base


def test_metadata_files_are_written_with_lf(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "VM_DIR", tmp_path)
    for f in ("startup.sh", "provision.sh"):
        (tmp_path / f).write_bytes(b"echo hi\r\n")
    value = scripts.metadata_files()
    assert value.startswith("startup-script=") and ",cdesk-provision=" in value
    assert (config.STATE_DIR / "startup.lf.sh").read_bytes() == b"echo hi\n"


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
@pytest.mark.parametrize("name", ["startup.sh", "provision.sh", "exp_runner.sh"])
def test_vm_scripts_parse(name):
    script = (config.PKG_DIR / "vm" / name).read_bytes().replace(b"\r\n", b"\n")
    assert subprocess.run(["bash", "-n"], input=script).returncode == 0
