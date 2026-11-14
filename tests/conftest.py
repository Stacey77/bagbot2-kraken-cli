import pytest


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    """Run every test in a temp dir so paper-order files never land in the repo."""
    monkeypatch.chdir(tmp_path)
