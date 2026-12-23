"""Auch das Dashboard liest aus ~/.hermes/.env nur Nexus-Schlüssel (0.22.111).

Die Allow-List ist dieselbe wie in ``nexus_memory.mcp_server``: alle
``NEXUS_*``-Schlüssel und die Provider-Schlüssel, die Nexus selbst liest.
Fremde Hermes-Geheimnisse (Telegram, Gateway, ...) gelangen nicht in den
Dashboard-Prozess; Werte werden nie geloggt.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi", reason="dashboard-Server braucht fastapi")
pytest.importorskip("uvicorn", reason="dashboard-Server braucht uvicorn")

REPO = Path(__file__).resolve().parents[1]
_SRC = REPO / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
DASH = REPO / "dashboard"
if str(DASH) not in sys.path:
    sys.path.insert(0, str(DASH))

import server  # noqa: E402
import nexus_memory.mcp_server as mcp  # noqa: E402


def test_dashboard_allow_list_matches_the_service_allow_list():
    assert server._USER_ENV_PROVIDER_KEYS == mcp._ENV_FILE_PROVIDER_KEYS
    for key in (
        "NEXUS_COLLECTION",
        "NEXUS_PAPERLESS_TOKEN",
        "NEXUS_EMBEDDING_PROVIDER",
        "OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "JINA_API_KEY",
        "OPENROUTER_API_KEY",
        "NOUS_API_KEY",
        "OLLAMA_API_KEY",
    ):
        assert server._env_file_key_allowed(key), key
    for key in (
        "TELEGRAM_BOT_TOKEN",
        "HERMES_GATEWAY_KEY",
        "ANTHROPIC_API_KEY",
        "UNRELATED_SECRET",
        "",
    ):
        assert not server._env_file_key_allowed(key), key


def test_env_file_copies_only_allowed_keys(tmp_path):
    envfile = tmp_path / ".env"
    envfile.write_text(
        "# comment\n"
        "NEXUS_COLLECTION=from-file\n"
        "NEXUS_PAPERLESS_TOKEN='file-token'\n"
        "OPENAI_API_KEY=file-openai\n"
        "OPENROUTER_API_KEY=file-openrouter\n"
        "OLLAMA_API_KEY=file-ollama\n"
        "TELEGRAM_BOT_TOKEN=foreign-telegram\n"
        "HERMES_GATEWAY_KEY=foreign-gateway\n"
        "UNRELATED_SECRET=must-not-enter\n",
        encoding="utf-8",
    )
    target = {}

    server._load_env_file(envfile, target)

    assert target == {
        "NEXUS_COLLECTION": "from-file",
        "NEXUS_PAPERLESS_TOKEN": "file-token",
        "OPENAI_API_KEY": "file-openai",
        "OPENROUTER_API_KEY": "file-openrouter",
        "OLLAMA_API_KEY": "file-ollama",
    }
    for foreign in ("TELEGRAM_BOT_TOKEN", "HERMES_GATEWAY_KEY", "UNRELATED_SECRET"):
        assert foreign not in target


def test_process_environment_wins_over_the_file(tmp_path):
    envfile = tmp_path / ".env"
    envfile.write_text(
        "NEXUS_COLLECTION=from-file\n"
        "NEXUS_PAPERLESS_TOKEN=from-file\n"
        "OPENAI_API_KEY=from-file\n"
        "FOREIGN=from-file\n",
        encoding="utf-8",
    )
    target = {
        "NEXUS_COLLECTION": "from-process",
        "NEXUS_PAPERLESS_TOKEN": "",
        "OPENAI_API_KEY": "from-process",
    }

    server._load_env_file(envfile, target)

    assert target["NEXUS_COLLECTION"] == "from-process"
    assert target["NEXUS_PAPERLESS_TOKEN"] == ""
    assert target["OPENAI_API_KEY"] == "from-process"
    assert "FOREIGN" not in target


def test_load_user_env_reads_home_and_repo_env_but_only_allowed(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    (home / ".hermes" / ".env").write_text(
        "NEXUS_COLLECTION=home-collection\n"
        "TELEGRAM_BOT_TOKEN=home-foreign\n",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    (repo / "dashboard").mkdir(parents=True)
    (repo / ".env").write_text(
        "NEXUS_QDRANT_HOST=repo-host\n"
        "OPENAI_API_KEY=repo-openai\n"
        "HERMES_GATEWAY_KEY=repo-foreign\n",
        encoding="utf-8",
    )
    fake_server = repo / "dashboard" / "server.py"
    fake_server.write_text("", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(server, "__file__", str(fake_server))
    target = {}

    server._load_user_env(target)

    assert target == {
        "NEXUS_COLLECTION": "home-collection",
        "NEXUS_QDRANT_HOST": "repo-host",
        "OPENAI_API_KEY": "repo-openai",
    }
    for foreign in ("TELEGRAM_BOT_TOKEN", "HERMES_GATEWAY_KEY"):
        assert foreign not in target


def test_missing_file_is_a_noop(tmp_path):
    target = {}
    server._load_env_file(tmp_path / "gibt-es-nicht.env", target)
    assert target == {}


def test_unreadable_file_logs_only_name_and_type(tmp_path, caplog):
    envfile = tmp_path / ".env"
    envfile.write_text("NEXUS_COLLECTION=secret-value\n", encoding="utf-8")

    import builtins
    import logging

    real_open = builtins.open

    def fake_open(path, *args, **kwargs):
        if Path(path) == envfile:
            raise OSError("permission denied: NEXUS_COLLECTION=secret-value")
        return real_open(path, *args, **kwargs)

    with caplog.at_level(logging.WARNING, logger="root"):
        builtins.open = fake_open
        try:
            target = {}
            server._load_env_file(envfile, target)
        finally:
            builtins.open = real_open
    assert target == {}
    assert "secret-value" not in caplog.text
    assert ".env" in caplog.text
