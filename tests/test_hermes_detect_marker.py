"""Hermes detection requires a real installation marker.

A bare ~/.hermes/config.yaml (Nexus settings only) must not count as a Hermes
installation — the dashboard would otherwise offer a duplicate Hermes seat.
"""

from pathlib import Path

from nexus_memory import agent_detect as ad


def _home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))


def test_config_only_is_not_detected(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    (tmp_path / ".hermes").mkdir()
    (tmp_path / ".hermes" / "config.yaml").write_text("memory: nexus\n", encoding="utf-8")
    monkeypatch.setattr(ad.shutil, "which", lambda name: None)

    info = ad._check_hermes()

    assert info["detected"] is False
    assert info["config_dir"] is None


def test_hermes_agent_tree_is_detected(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    (tmp_path / ".hermes" / "hermes-agent").mkdir(parents=True)
    monkeypatch.setattr(ad.shutil, "which", lambda name: None)

    info = ad._check_hermes()

    assert info["detected"] is True
    assert info["config_dir"] == str(tmp_path / ".hermes")


def test_cli_alone_is_detected(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    monkeypatch.setattr(
        ad.shutil, "which", lambda name: "/usr/local/bin/hermes" if name == "hermes" else None
    )

    info = ad._check_hermes()

    assert info["detected"] is True
