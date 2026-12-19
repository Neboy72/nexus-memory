#!/usr/bin/env python3
"""Flat-rate station: a plan without per-token charges must not count as paid.

A user with a flat-rate plan (e.g. Ollama Cloud) binds the model via
NEXUS_FUEL_BASE/KEY/MODEL. That custom station must not reserve budget, write
the monthly ledger or stop when the ledger is exhausted.
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from nexus_memory import fuel_chain

TOTE_ADRESSE = "http://127.0.0.1:59999"


def _clean(tmp_path, monkeypatch):
    for name in ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "NOUS_API_KEY",
                 "NEXUS_FUEL_FLAT", "NEXUS_FUEL_BASE", "NEXUS_FUEL_KEY",
                 "NEXUS_FUEL_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEXUS_FUEL_PAID", "1")
    monkeypatch.setattr(fuel_chain, "FUEL_TOGGLE_PATH", tmp_path / "fuel_paid_enabled")
    monkeypatch.setattr(fuel_chain, "FUEL_STATE", tmp_path / "fuel_spend.json")
    monkeypatch.setattr(fuel_chain, "NEXUS_CONFIG_PATH", tmp_path / "config.json")


def _bind_custom(monkeypatch):
    monkeypatch.setenv("NEXUS_FUEL_BASE", "https://flat.example/v1")
    monkeypatch.setenv("NEXUS_FUEL_KEY", "sk-flat")
    monkeypatch.setenv("NEXUS_FUEL_MODEL", "deepseek-v4.1-flash")


def _by_name(chain):
    return {s.name: s for s in chain}


def test_env_flat_marks_custom_station_and_leaves_ollama_free(tmp_path, monkeypatch):
    _clean(tmp_path, monkeypatch)
    _bind_custom(monkeypatch)
    monkeypatch.setenv("NEXUS_FUEL_FLAT", "1")
    chain = _by_name(fuel_chain.build_chain(TOTE_ADRESSE, "m"))
    assert chain["custom"].paid is False
    assert chain["custom"].flat is True
    assert chain["ollama"].paid is False
    assert chain["ollama"].flat is False


def test_without_flat_env_custom_is_paid(tmp_path, monkeypatch):
    _clean(tmp_path, monkeypatch)
    _bind_custom(monkeypatch)
    chain = _by_name(fuel_chain.build_chain(TOTE_ADRESSE, "m"))
    assert chain["custom"].paid is True
    assert chain["custom"].flat is False


def test_env_zero_wins_over_config_and_config_alone_enables_flat(tmp_path, monkeypatch):
    _clean(tmp_path, monkeypatch)
    _bind_custom(monkeypatch)
    fuel_chain.NEXUS_CONFIG_PATH.write_text(
        json.dumps({"fuel": {"flat": True}}), encoding="utf-8")

    monkeypatch.setenv("NEXUS_FUEL_FLAT", "0")
    chain = _by_name(fuel_chain.build_chain(TOTE_ADRESSE, "m"))
    assert chain["custom"].paid is True
    assert chain["custom"].flat is False

    monkeypatch.delenv("NEXUS_FUEL_FLAT")
    chain = _by_name(fuel_chain.build_chain(TOTE_ADRESSE, "m"))
    assert chain["custom"].paid is False
    assert chain["custom"].flat is True


def test_flat_rate_enabled_reflects_config_and_env(tmp_path, monkeypatch):
    _clean(tmp_path, monkeypatch)
    fuel_chain.NEXUS_CONFIG_PATH.write_text(
        json.dumps({"fuel": {"flat": True}}), encoding="utf-8")
    assert fuel_chain.flat_rate_enabled() is True
    monkeypatch.setenv("NEXUS_FUEL_FLAT", "0")
    assert fuel_chain.flat_rate_enabled() is False


def test_flat_call_does_not_touch_ledger_while_paid_call_does(tmp_path, monkeypatch):
    _clean(tmp_path, monkeypatch)
    _bind_custom(monkeypatch)
    monkeypatch.setattr(fuel_chain, "_openai_compat_generate",
                        lambda *a, **k: ("ok", {"prompt_tokens": 5000,
                                               "completion_tokens": 1000}))

    monkeypatch.setenv("NEXUS_FUEL_FLAT", "1")
    fn = fuel_chain.get_fuel(TOTE_ADRESSE, "m")
    assert fn is not None
    assert fn("prompt") == "ok"
    if fuel_chain.FUEL_STATE.exists():
        state = json.loads(fuel_chain.FUEL_STATE.read_text(encoding="utf-8"))
        assert state.get("spent_usd", 0.0) == 0.0
    else:
        assert True  # no ledger written at all

    monkeypatch.delenv("NEXUS_FUEL_FLAT")
    fn = fuel_chain.get_fuel(TOTE_ADRESSE, "m")
    assert fn is not None
    assert fn("prompt") == "ok"
    state = json.loads(fuel_chain.FUEL_STATE.read_text(encoding="utf-8"))
    assert state["spent_usd"] > 0.0
    assert abs(state["spent_usd"] - 0.0045) < 1e-6


def test_flat_station_runs_on_exhausted_budget_without_touching_ledger(tmp_path, monkeypatch):
    _clean(tmp_path, monkeypatch)
    _bind_custom(monkeypatch)
    monkeypatch.setattr(fuel_chain, "FUEL_BUDGET_USD", 5.0)
    monkeypatch.setenv("NEXUS_FUEL_FLAT", "1")
    month = time.strftime("%Y-%m")
    fuel_chain.FUEL_STATE.write_text(
        json.dumps({"year_month": month, "spent_usd": 5.0}), encoding="utf-8")
    monkeypatch.setattr(fuel_chain, "_openai_compat_generate",
                        lambda *a, **k: ("ok", {"prompt_tokens": 5000,
                                               "completion_tokens": 1000}))

    fn = fuel_chain.get_fuel(TOTE_ADRESSE, "m")
    assert fn is not None
    assert fn("prompt") == "ok"
    state = json.loads(fuel_chain.FUEL_STATE.read_text(encoding="utf-8"))
    assert state["spent_usd"] == 5.0


def test_station_status_reports_flat_flag(tmp_path, monkeypatch):
    _clean(tmp_path, monkeypatch)
    _bind_custom(monkeypatch)
    monkeypatch.setenv("NEXUS_FUEL_FLAT", "1")
    status = fuel_chain.station_status(
        ollama_base=TOTE_ADRESSE, probe=lambda n: False)
    entries = {s["name"]: s for s in status["stations"]}
    assert entries["custom"]["paid"] is False
    assert entries["custom"]["flat"] is True
    assert entries["ollama"]["flat"] is False


def test_reset_spend_backs_up_and_zeroes_the_ledger(tmp_path, monkeypatch):
    _clean(tmp_path, monkeypatch)
    monkeypatch.setattr(fuel_chain, "FUEL_BUDGET_USD", 5.0)
    month = time.strftime("%Y-%m")
    fuel_chain.FUEL_STATE.write_text(
        json.dumps({"year_month": month, "spent_usd": 3.29}), encoding="utf-8")

    result = fuel_chain.reset_spend()

    assert result["ok"] is True
    assert result["spent_usd"] == 0.0
    assert result["previous_usd"] == 3.29
    state = json.loads(fuel_chain.FUEL_STATE.read_text(encoding="utf-8"))
    assert state["spent_usd"] == 0.0
    assert state["year_month"] == month
    backups = list(tmp_path.glob("fuel_spend.json.bak-*"))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text(encoding="utf-8"))["spent_usd"] == 3.29
    assert fuel_chain.fuel_exhausted_info()["spent_usd"] == 0.0


def test_reset_spend_repairs_a_corrupt_ledger(tmp_path, monkeypatch):
    _clean(tmp_path, monkeypatch)
    monkeypatch.setattr(fuel_chain, "FUEL_BUDGET_USD", 5.0)
    fuel_chain.FUEL_STATE.write_text("kaputt", encoding="utf-8")

    result = fuel_chain.reset_spend()

    assert result["ok"] is True
    assert result["previous_usd"] is None
    state = json.loads(fuel_chain.FUEL_STATE.read_text(encoding="utf-8"))
    assert state["year_month"] == time.strftime("%Y-%m")
    assert state["spent_usd"] == 0.0
    assert fuel_chain.budget_exhausted() is False
