"""Key loading in scripts/smoke.py (D-030): file wins over env, stripped, missing file raises."""

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "smoke", Path(__file__).resolve().parents[1] / "smoke.py"
)
smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke)


def test_file_wins_over_env_and_is_stripped(tmp_path, monkeypatch):
    key_file = tmp_path / "owner-api-key"
    key_file.write_text("from-file-0123456789\n", encoding="utf-8")
    monkeypatch.setenv("OWNER_API_KEY_FILE", str(key_file))
    monkeypatch.setenv("OWNER_API_KEY", "from-env")
    assert smoke.load_key() == "from-file-0123456789"


def test_env_used_without_file(monkeypatch):
    monkeypatch.delenv("OWNER_API_KEY_FILE", raising=False)
    monkeypatch.setenv("OWNER_API_KEY", "from-env")
    assert smoke.load_key() == "from-env"


def test_missing_file_raises_even_with_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_API_KEY_FILE", str(tmp_path / "absent"))
    monkeypatch.setenv("OWNER_API_KEY", "from-env")
    with pytest.raises(FileNotFoundError):
        smoke.load_key()


def test_no_key_at_all_raises(monkeypatch):
    monkeypatch.delenv("OWNER_API_KEY_FILE", raising=False)
    monkeypatch.delenv("OWNER_API_KEY", raising=False)
    with pytest.raises(KeyError):
        smoke.load_key()
