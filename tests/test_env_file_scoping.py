"""Der Dienst liest aus ~/.hermes/.env nur, was Nexus wirklich braucht.

Review-Folgepunkt aus 0.22.110: Beim Dienststart wurde die ganze
~/.hermes/.env in die Prozessumgebung kopiert — inklusive fremder
Hermes-Geheimnisse (Telegram, Gateway, ...). Seit 0.22.111 gilt eine
Allow-List: alle NEXUS_*-Schlüssel und die Provider-Schlüssel, die Nexus
selbst liest. Werte werden nie geloggt.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_SRC = REPO / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import nexus_memory.mcp_server as mcp  # noqa: E402


def test_allow_list_has_nexus_and_provider_keys_only():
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
        assert mcp._env_file_key_allowed(key), key
    for key in (
        "TELEGRAM_BOT_TOKEN",
        "HERMES_GATEWAY_KEY",
        "ANTHROPIC_API_KEY",
        "SOME_OTHER_HOST_VAR",
        "",
    ):
        assert not mcp._env_file_key_allowed(key), key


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

    mcp._load_env_file(envfile, target)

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

    mcp._load_env_file(envfile, target)

    assert target["NEXUS_COLLECTION"] == "from-process"
    # Ein explizit leerer Wert aus dem Profil bleibt leer und wird nicht
    # von einer fremden Datei ueberschrieben.
    assert target["NEXUS_PAPERLESS_TOKEN"] == ""
    assert target["OPENAI_API_KEY"] == "from-process"
    assert "FOREIGN" not in target


def test_missing_file_is_a_noop(tmp_path):
    target = {}
    mcp._load_env_file(tmp_path / "gibt-es-nicht.env", target)
    assert target == {}


def test_unreadable_file_logs_only_name_and_type(tmp_path, caplog):
    envfile = tmp_path / ".env"
    envfile.write_text("NEXUS_COLLECTION=secret-value\n", encoding="utf-8")

    def _boom(_path):
        raise OSError("permission denied: NEXUS_COLLECTION=secret-value")

    # open() ist im Modul global; ein kaputter Lesepfad darf keinen Wert loggen.
    import builtins

    real_open = builtins.open

    def fake_open(path, *args, **kwargs):
        if Path(path) == envfile:
            raise _boom(envfile)
        return real_open(path, *args, **kwargs)

    import logging

    with caplog.at_level(logging.WARNING, logger="root"):
        builtins.open = fake_open
        try:
            target = {}
            mcp._load_env_file(envfile, target)
        finally:
            builtins.open = real_open
    assert target == {}
    assert "secret-value" not in caplog.text
    assert ".env" in caplog.text


def test_importing_module_with_foreign_env_file_exports_no_foreign_key(tmp_path):
    """Sharp proof in a fresh interpreter: import reads only the allow-list."""
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    (home / ".hermes" / ".env").write_text(
        "NEXUS_COLLECTION=envfile-collection\n"
        "NEXUS_PAPERLESS_TOKEN=envfile-paperless\n"
        "OPENAI_API_KEY=envfile-openai\n"
        "TELEGRAM_BOT_TOKEN=foreign-telegram-value\n"
        "HERMES_GATEWAY_KEY=foreign-gateway-value\n",
        encoding="utf-8",
    )
    probe = (
        "import json, os\n"
        "import nexus_memory.mcp_server\n"
        "print('PROBE=' + json.dumps({\n"
        "  'collection': os.environ.get('NEXUS_COLLECTION'),\n"
        "  'paperless': os.environ.get('NEXUS_PAPERLESS_TOKEN'),\n"
        "  'openai': os.environ.get('OPENAI_API_KEY'),\n"
        "  'telegram': os.environ.get('TELEGRAM_BOT_TOKEN'),\n"
        "  'gateway': os.environ.get('HERMES_GATEWAY_KEY'),\n"
        "}))\n"
    )
    drop = {
        "NEXUS_ENV_FILE", "NEXUS_COLLECTION", "NEXUS_PAPERLESS_TOKEN",
        "OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN", "HERMES_GATEWAY_KEY",
    }
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("NEXUS_") and k not in drop
    }
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["PYTHONPATH"] = str(_SRC) + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60, env=env, cwd=str(tmp_path),
    )
    assert result.returncode == 0, result.stderr[-1200:]
    line = next(
        (ln for ln in result.stdout.splitlines() if ln.startswith("PROBE=")), ""
    )
    assert line, result.stdout[-500:]
    seen = json.loads(line[len("PROBE="):])
    assert seen == {
        "collection": "envfile-collection",
        "paperless": "envfile-paperless",
        "openai": "envfile-openai",
        "telegram": None,
        "gateway": None,
    }
