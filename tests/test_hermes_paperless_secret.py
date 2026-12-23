"""Hermes profile-scoped Paperless token (0.22.110).

The Hermes catalog review asked that NEXUS_PAPERLESS_TOKEN be declared as an
optional secret in plugin.yaml, read through agent.secret_scope.get_secret
(never os.environ), and passed from the plugin to the local Nexus service.
These tests cover the manifest declaration, profile/scope isolation, the
subprocess start environment, and a provider initialize() that binds the value.
All values are synthetic.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
import types
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
PLUGIN_PATH = REPO / "plugins" / "memory" / "nexus" / "__init__.py"
PLUGIN_YAML = PLUGIN_PATH.with_name("plugin.yaml")

_spec = importlib.util.spec_from_file_location(
    "nexus_hermes_plugin_paperless_test", str(PLUGIN_PATH)
)
assert _spec is not None
nx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nx)

PROFILE_A = "paperless-token-profile-a"
PROFILE_B = "paperless-token-profile-b"
ENV_LEAK = "paperless-token-from-process-env"


def _install_secret_scope(monkeypatch, resolver):
    """Install a fake agent.secret_scope like Hermes' profile scope."""
    calls = []

    def get_secret(name, default=None):
        calls.append(name)
        value = resolver(name)
        return default if value is None else value

    scope = types.ModuleType("agent.secret_scope")
    scope.get_secret = get_secret
    agent = types.ModuleType("agent")
    agent.__path__ = []
    agent.secret_scope = scope
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", scope)
    return calls


# ── Manifest ──────────────────────────────────────────────────────────


def test_plugin_yaml_declares_paperless_token_as_optional_secret():
    manifest = yaml.safe_load(PLUGIN_YAML.read_text(encoding="utf-8"))
    optional = manifest.get("optional_env") or []
    entries = [
        entry for entry in optional
        if isinstance(entry, dict) and entry.get("name") == "NEXUS_PAPERLESS_TOKEN"
    ]
    assert len(entries) == 1, optional
    entry = entries[0]
    assert entry.get("password") is True
    assert entry.get("description")
    required = manifest.get("requires_env") or []
    assert all(
        (item.get("name") if isinstance(item, dict) else item) != "NEXUS_PAPERLESS_TOKEN"
        for item in required
    ), "an optional secret must not disable the plugin when unset"


# ── Reading through the profile secret scope ──────────────────────────


def test_reads_token_through_get_secret_not_process_env(monkeypatch):
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", ENV_LEAK)
    calls = _install_secret_scope(monkeypatch, lambda name: PROFILE_A)
    assert nx._paperless_token_from_secret_scope() == PROFILE_A
    assert calls == ["NEXUS_PAPERLESS_TOKEN"]


def test_two_profiles_keep_their_own_token(monkeypatch):
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", ENV_LEAK)
    current = {"token": PROFILE_A}
    _install_secret_scope(monkeypatch, lambda name: current["token"])
    assert nx._paperless_token_from_secret_scope() == PROFILE_A
    current["token"] = PROFILE_B
    assert nx._paperless_token_from_secret_scope() == PROFILE_B
    current["token"] = None
    assert nx._paperless_token_from_secret_scope() == ""


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_token_is_empty_and_never_falls_back_to_env(monkeypatch, value):
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", ENV_LEAK)
    _install_secret_scope(monkeypatch, lambda name: value)
    assert nx._paperless_token_from_secret_scope() == ""


def test_get_secret_failure_fails_closed_without_logging_value(monkeypatch, caplog):
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", ENV_LEAK)

    def fail(name):
        raise RuntimeError("UnscopedSecretError: " + ENV_LEAK)

    _install_secret_scope(monkeypatch, fail)
    with caplog.at_level(logging.WARNING):
        assert nx._paperless_token_from_secret_scope() == ""
    assert ENV_LEAK not in caplog.text


def test_missing_secret_scope_module_is_empty_and_ignores_env(monkeypatch):
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", ENV_LEAK)
    monkeypatch.setitem(sys.modules, "agent", None)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", None)
    assert nx._paperless_token_from_secret_scope() == ""


# ── Passing the token to the service subprocess ───────────────────────


def test_service_env_uses_scoped_token_not_process_env(monkeypatch):
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", ENV_LEAK)
    monkeypatch.setenv("NEXUS_SERVE_PORT", "9123")
    env = nx._embed_service_env(PROFILE_A)
    assert env["NEXUS_PAPERLESS_TOKEN"] == PROFILE_A
    assert env["NEXUS_SERVE_PORT"] == "9123"
    assert ENV_LEAK not in env.values()

    empty = nx._embed_service_env("")
    assert empty["NEXUS_PAPERLESS_TOKEN"] == ""
    assert ENV_LEAK not in empty.values()


def test_ensure_embed_service_passes_token_to_popen(monkeypatch, tmp_path):
    fake_py = tmp_path / "python3"
    fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(nx, "_plugin_venv_python", lambda: fake_py)
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", ENV_LEAK)
    captured = {}
    state = {"started": False}

    def healthz():
        return bool(state["started"])

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env")
            state["started"] = True

    monkeypatch.setattr(nx, "_embed_service_healthz", healthz)
    monkeypatch.setattr(nx.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(nx.time, "sleep", lambda _seconds: None)

    ok, process = nx._ensure_embed_service(paperless_token=PROFILE_A)
    assert ok is True
    assert process is not None
    env = captured["env"]
    assert env["NEXUS_PAPERLESS_TOKEN"] == PROFILE_A
    assert ENV_LEAK not in env.values()


def test_embedder_forwards_scoped_token_to_service_start(monkeypatch):
    calls = []
    monkeypatch.setattr(nx, "_embed_in_host_enabled", lambda: False)

    def fake_start(paperless_token=""):
        calls.append(paperless_token)
        return True, None

    monkeypatch.setattr(nx, "_ensure_embed_service", fake_start)
    embedder = nx._Embedder(paperless_token=PROFILE_A)
    assert calls == [PROFILE_A]
    assert embedder._paperless_token == PROFILE_A


def test_embedder_without_token_starts_service_as_before(monkeypatch):
    calls = []
    monkeypatch.setattr(nx, "_embed_in_host_enabled", lambda: False)
    monkeypatch.setattr(
        nx, "_ensure_embed_service",
        lambda *args, **kwargs: calls.append((args, kwargs)) or (True, None),
    )
    embedder = nx._Embedder()
    assert calls == [((), {})]
    assert embedder._paperless_token == ""


# ── initialize(): bind to self and hand the token to the embedder ─────


def test_initialize_reads_token_via_secret_scope_and_binds_to_self(monkeypatch, tmp_path):
    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", ENV_LEAK)
    calls = _install_secret_scope(monkeypatch, lambda name: PROFILE_A)
    seen = {}

    class FakeEmbedder:
        def __init__(self, paperless_token=""):
            seen["token"] = paperless_token
            self._paperless_token = paperless_token
            self._impl = None
            self.dim = 1

    monkeypatch.setattr(nx, "QdrantClient", lambda **kwargs: object())
    monkeypatch.setattr(nx, "qmodels", object())
    monkeypatch.setattr(nx, "_Embedder", FakeEmbedder)
    monkeypatch.setattr(nx, "_discover_vector_name", lambda *a, **k: None)
    monkeypatch.setattr(nx, "write_agent_selfcheck", lambda *a, **k: None)

    provider = nx.NexusMemoryProvider()
    provider._write_loop = lambda: None
    monkeypatch.setattr(provider, "_load_config", lambda: {"collection_name": "test"})
    monkeypatch.setattr(provider, "_read_private_chat_ids", lambda cfg: frozenset())
    monkeypatch.setattr(provider, "_apply_turn_signals", lambda kwargs: None)
    monkeypatch.setattr(provider, "_owner_user_id", lambda: None)
    monkeypatch.setattr(provider, "_start_embed_warmup", lambda: None)
    monkeypatch.setattr(provider, "_check_nexus_update", lambda: None)
    monkeypatch.setattr(provider, "_start_auto_backup", lambda: None)

    provider.initialize("test-session", hermes_home=str(tmp_path))

    assert calls == ["NEXUS_PAPERLESS_TOKEN"]
    assert provider._paperless_token == PROFILE_A
    assert seen["token"] == PROFILE_A
    assert provider._paperless_token != ENV_LEAK
    provider._write_stop.set()


# ── Service works without a token (existing behavior) ──────────────────


def test_service_paperless_map_without_token_returns_empty(monkeypatch):
    import nexus_memory.mcp_server as mcp

    monkeypatch.setenv("NEXUS_PAPERLESS_TOKEN", "")
    monkeypatch.setattr(mcp, "_PAPERLESS_CACHE", {})
    assert mcp._paperless_map("correspondents") == {}
