#!/usr/bin/env python3
"""Nexus Memory — Agent Auto-Detection.

Scans the system for installed AI agents and returns which ones
are available for Nexus Memory connection.

Detected agents (Top 15 from OpenRouter coding leaderboard):
- Hermes Agent (config dir, CLI)         #1
- Kilo Code (config dir, CLI)            #2
- OpenClaw (config dir, CLI)             #3
- Claude Code (config dir, CLI)          #4
- pi (CLI)                               #5
- Cline (config dir)                     #6
- Codex CLI (CLI)                        #7
- OpenHands (config dir, CLI)            #8
- Roo Code (config dir)                  #9
- Qwen Code (CLI)                        #10
- Cursor (config dir)                    #11
- Gemini CLI (CLI)                       #12
- OpenCode (CLI)                         #13
- Windsurf (config dir)                  #14
- Crush (CLI)                            #15

Usage:
    python3 agent_detect.py detect
    → JSON list of detected agents
"""

# fcntl is POSIX-only and msvcrt is Windows-only: importing either one at
# module scope made this module unimportable on the other platform, which
# took the setup flow and the whole test-suite down on Windows. Both are
# optional now; ``_lock_file``/``_unlock_file`` pick whichever exists.
try:  # POSIX
    import fcntl
    _HAVE_FCNTL = True
except ImportError:  # Windows
    fcntl = None
    _HAVE_FCNTL = False

try:  # Windows
    import msvcrt
    _HAVE_MSVCRT = True
except ImportError:  # POSIX
    msvcrt = None
    _HAVE_MSVCRT = False

import hashlib
import json
import logging
import os
import re
import shutil
import socket
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def _instance_id(agent_type: str, location: str) -> str:
    """Stable six-character id for ONE installation.

    Same type, same host and same location always yield the same id, so a
    re-detected installation is recognised as the one already in the registry.
    A different location (other profile, other config dir, other machine) yields
    a different id — two installations of the same type never collapse into one.
    """
    host = ""
    try:
        host = socket.gethostname()
    except Exception:
        host = ""
    raw = f"{agent_type}|{host}|{location}".encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest()[:6]


def _check_hermes() -> dict:
    """Detect Hermes Agent — ONE installation (profiles are roles, not agents)."""
    main_dir = Path.home() / ".hermes"
    cli = shutil.which("hermes")
    # A bare ~/.hermes with only config.yaml (e.g. Nexus settings) is not a
    # Hermes installation: require the CLI or the real hermes-agent tree.
    agent_tree = main_dir / "hermes-agent"
    detected = bool(cli or agent_tree.exists())

    return {
        "id": _instance_id("hermes", str(main_dir)),
        "type": "hermes",
        "name": "Hermes Agent",
        "icon": "",
        "plugin_available": True,
        "mcp_available": True,
        "config_dir": str(main_dir) if detected else None,
        "profile": None,
        "cli_path": cli,
        "nexus_installed": (agent_tree / "plugins" / "memory" / "nexus").exists(),
        "detected": detected,
    }


def _check_openclaw() -> dict:
    """Detect OpenClaw."""
    info = {"id": "openclaw", "name": "OpenClaw", "icon": "", "plugin_available": True, "mcp_available": True}
    
    config_dir = Path.home() / ".openclaw"
    info["config_dir"] = str(config_dir) if config_dir.exists() else None
    
    cli = shutil.which("openclaw")
    info["cli_path"] = cli
    
    # Check if nexus plugin already in openclaw config
    openclaw_json = config_dir / "openclaw.json"
    if openclaw_json.exists():
        try:
            cfg = json.loads(openclaw_json.read_text())
            paths = cfg.get("plugins", {}).get("load", {}).get("paths", [])
            info["nexus_installed"] = any("nexus" in str(p).lower() for p in paths)
        except Exception:
            info["nexus_installed"] = False
    else:
        info["nexus_installed"] = False
    
    info["detected"] = bool(config_dir.exists() or cli)
    return info


def _check_claude_code() -> dict:
    """Detect Claude Code."""
    info = {"id": "claude-code", "name": "Claude Code", "icon": "", "plugin_available": True, "mcp_available": True}
    
    config_dir = Path.home() / ".claude"
    info["config_dir"] = str(config_dir) if config_dir.exists() else None
    
    cli = shutil.which("claude")
    info["cli_path"] = cli
    
    # Check if nexus plugin already installed
    plugin_dir = config_dir / "plugins" / "nexus-memory"
    info["nexus_installed"] = plugin_dir.exists()
    
    info["detected"] = bool(config_dir.exists() or cli)
    return info


def _check_deepseek_harness() -> dict:
    """Detect DeepSeek Harness (CLI ``dsh``) — ONE installation.

    ``~/.dsh/profiles`` holds modes of the same installation (headless, web),
    not separate agents: the program and the config root are shared.
    """
    config_dir = Path.home() / ".dsh"
    cli = shutil.which("dsh")

    return {
        "id": _instance_id("deepseek-harness", str(config_dir)),
        "type": "deepseek-harness",
        "name": "DSH",
        "icon": "",
        "plugin_available": True,
        "mcp_available": True,
        "config_dir": str(config_dir) if config_dir.exists() else None,
        "profile": None,
        "cli_path": cli,
        "nexus_installed": False,
        "detected": bool(config_dir.exists() or cli),
    }


def _check_codex() -> dict:
    """Detect Codex CLI."""
    info = {"id": "codex", "name": "Codex CLI", "icon": "🔮", "plugin_available": False, "mcp_available": True}
    
    cli = shutil.which("codex")
    info["cli_path"] = cli
    info["config_dir"] = str(Path.home() / ".codex") if (Path.home() / ".codex").exists() else None
    
    info["nexus_installed"] = False
    info["detected"] = bool(cli)
    return info


def _check_cursor() -> dict:
    """Detect Cursor.

    Strict install signals only: the Cursor app bundle or the ``cursor``
    CLI. A bare ``~/.cursor`` directory does NOT count — tools (e.g. our
    own skill deployments) create it without Cursor ever being installed.
    """
    info = {"id": "cursor", "name": "Cursor", "icon": "🖱️", "plugin_available": False, "mcp_available": True}

    cli = shutil.which("cursor")
    info["cli_path"] = cli

    app_dir = Path("/Applications/Cursor.app")
    home_cursor = Path.home() / ".cursor"
    mcp_json = home_cursor / "mcp.json"
    if mcp_json.exists():
        try:
            cfg = json.loads(mcp_json.read_text())
            info["nexus_installed"] = "nexus" in json.dumps(cfg).lower()
        except Exception:
            info["nexus_installed"] = False
    else:
        info["nexus_installed"] = False

    info["config_dir"] = str(home_cursor) if home_cursor.exists() else None
    info["detected"] = bool(cli or app_dir.exists())
    return info


def _check_antigravity_cli() -> dict:
    """Detect Antigravity CLI (#12 OpenRouter, replaces Gemini CLI as of June 18 2026).
    Google retired Gemini CLI for free/Pro/Ultra users. Antigravity CLI (agy) is the successor.
    """
    info = {"id": "antigravity-cli", "name": "Antigravity CLI", "icon": "🪐", "plugin_available": False, "mcp_available": True}

    cli = shutil.which("agy")
    info["cli_path"] = cli
    config_dir = Path.home() / ".agy"
    info["config_dir"] = str(config_dir) if config_dir.exists() else None

    # Check MCP config
    mcp_json = config_dir / "mcp.json" if config_dir.exists() else None
    if mcp_json and mcp_json.exists():
        try:
            cfg = json.loads(mcp_json.read_text())
            info["nexus_installed"] = "nexus" in json.dumps(cfg).lower()
        except Exception:
            info["nexus_installed"] = False
    else:
        info["nexus_installed"] = False

    info["detected"] = bool(cli or config_dir.exists())
    return info


def _check_opencode() -> dict:
    """Detect OpenCode."""
    info = {"id": "opencode", "name": "OpenCode", "icon": "📂", "plugin_available": False, "mcp_available": True}
    
    cli = shutil.which("opencode")
    info["cli_path"] = cli
    config_dir = Path.home() / ".opencode"
    info["config_dir"] = str(config_dir) if config_dir.exists() else None
    info["detected"] = bool(cli or config_dir.exists())
    info["nexus_installed"] = False
    return info


def _check_kilo_code() -> dict:
    """Detect Kilo Code (#2 OpenRouter). VS Code / JetBrains extension, CLI.

    Strict install signals only: a ``kilo`` binary or a ``~/.kilo`` config
    dir counts. The mere presence of ``~/.vscode/extensions`` does NOT
    (any VS Code install would otherwise register as Kilo Code).
    """
    info = {"id": "kilo-code", "name": "Kilo Code", "icon": "⚡", "plugin_available": False, "mcp_available": True}

    cli = shutil.which("kilo")
    info["cli_path"] = cli

    kilo_dir = Path.home() / ".kilo"
    mcp_json = kilo_dir / "mcp.json"
    if mcp_json.exists():
        try:
            cfg = json.loads(mcp_json.read_text())
            info["nexus_installed"] = "nexus" in json.dumps(cfg).lower()
        except Exception:
            info["nexus_installed"] = False
    else:
        info["nexus_installed"] = False

    # Config-dir install: presence of ~/.kilo counts. Nr 450: an EMPTY dir used
    # to report not-installed while config_dir was still set — inconsistent with
    # the cleanup predicate and with the other detectors (which test is_dir).
    kilo_cfg = kilo_dir.is_dir()

    info["config_dir"] = str(kilo_dir) if kilo_dir.exists() else None
    info["detected"] = bool(cli or kilo_cfg)
    return info


def _check_pi() -> dict:
    """Detect pi (#5 OpenRouter). CLI agent."""
    info = {"id": "pi", "name": "pi", "icon": "π", "plugin_available": False, "mcp_available": True}

    cli = shutil.which("pi")
    info["cli_path"] = cli
    config_dir = Path.home() / ".pi"
    info["config_dir"] = str(config_dir) if config_dir.exists() else None
    info["detected"] = bool(cli or config_dir.exists())
    info["nexus_installed"] = False
    return info


def _check_cline() -> dict:
    """Detect Cline (#6 OpenRouter). VS Code extension.

    Real Cline extension ids on disk are ``saoudrizwan.claude-dev-<version>``.
    Roo Code ships ``rooveterinaryinc.roo-cline-<version>`` — a DIFFERENT
    extension whose folder name merely contains "cline". Matching a bare
    "cline" substring therefore mis-flagged Roo Code as Cline; only the real
    publisher id or a folder literally starting with "cline" counts, and
    roo-cline folders are explicitly excluded.
    """
    info = {"id": "cline", "name": "Cline", "icon": "🤖", "plugin_available": False, "mcp_available": True}

    # VS Code extension directory
    vscode_ext = Path.home() / ".vscode" / "extensions"
    info["config_dir"] = str(vscode_ext) if vscode_ext.exists() else None

    # Check for Cline extension folder
    cline_found = False
    if vscode_ext.exists():
        for item in vscode_ext.iterdir():
            name = item.name.lower()
            if "roo-cline" in name:
                continue  # Roo Code, not Cline
            if "saoudrizwan.claude-dev" in name or name.startswith("cline"):
                cline_found = True
                break
    info["detected"] = cline_found
    info["nexus_installed"] = False
    return info


def _check_openhands() -> dict:
    """Detect OpenHands (#8 OpenRouter). CLI agent."""
    info = {"id": "openhands", "name": "OpenHands", "icon": "🙌", "plugin_available": False, "mcp_available": True}

    cli = shutil.which("openhands")
    info["cli_path"] = cli
    config_dir = Path.home() / ".openhands"
    info["config_dir"] = str(config_dir) if config_dir.exists() else None
    info["detected"] = bool(cli or config_dir.exists())
    info["nexus_installed"] = False
    return info


def _check_roo_code() -> dict:
    """Detect Roo Code (#9 OpenRouter). VS Code extension.

    Real Roo Code extension ids on disk are
    ``rooveterinaryinc.roo-cline-<version>`` — note the name has no "code"
    substring, so the old ``"roo" and "code"`` predicate never matched it.
    """
    info = {"id": "roo-code", "name": "Roo Code", "icon": "🦘", "plugin_available": False, "mcp_available": True}

    vscode_ext = Path.home() / ".vscode" / "extensions"
    info["config_dir"] = str(vscode_ext) if vscode_ext.exists() else None

    roo_found = False
    if vscode_ext.exists():
        for item in vscode_ext.iterdir():
            name = item.name.lower()
            if "roo-cline" in name or "rooveterinaryinc" in name:
                roo_found = True
                break
    info["detected"] = roo_found
    info["nexus_installed"] = False
    return info


def _check_qwen_code() -> dict:
    """Detect Qwen Code (#10 OpenRouter). CLI tool."""
    info = {"id": "qwen-code", "name": "Qwen Code", "icon": "🔤", "plugin_available": False, "mcp_available": True}

    cli = shutil.which("qwen")
    info["cli_path"] = cli
    config_dir = Path.home() / ".qwen"
    info["config_dir"] = str(config_dir) if config_dir.exists() else None
    info["detected"] = bool(cli or config_dir.exists())
    info["nexus_installed"] = False
    return info


def _check_windsurf() -> dict:
    """Detect Windsurf (#14 OpenRouter). IDE."""
    info = {"id": "windsurf", "name": "Windsurf", "icon": "🏄", "plugin_available": False, "mcp_available": True}

    config_dir = Path.home() / ".codeium" / "windsurf"
    info["config_dir"] = str(config_dir) if config_dir.exists() else None

    cli = shutil.which("windsurf")
    info["cli_path"] = cli

    # Check MCP config — Windsurf uses mcp_config.json (NOT mcp.json);
    # "nexus" anywhere in the config means Nexus Memory is connected.
    nexus_installed = False
    for mcp_name in ("mcp_config.json", "mcp.json"):
        mcp_json = config_dir / mcp_name if config_dir.exists() else None
        if mcp_json and mcp_json.exists():
            try:
                cfg = json.loads(mcp_json.read_text())
                if "nexus" in json.dumps(cfg).lower():
                    nexus_installed = True
                    break
            except Exception:
                pass
    info["nexus_installed"] = nexus_installed

    info["detected"] = bool(config_dir.exists() or cli)
    return info


def _check_crush() -> dict:
    """Detect Crush (#15 OpenRouter). CLI by charm.land."""
    info = {"id": "crush", "name": "Crush", "icon": "⭐", "plugin_available": False, "mcp_available": True}

    cli = shutil.which("crush")
    info["cli_path"] = cli
    config_dir = Path.home() / ".crush"
    info["config_dir"] = str(config_dir) if config_dir.exists() else None
    info["detected"] = bool(cli or config_dir.exists())
    info["nexus_installed"] = False
    return info


def detect_all_agents() -> dict:
    """Scan system for all known AI agents. Returns JSON for chat display."""
    detectors = [
        _check_hermes,
        _check_kilo_code,
        _check_openclaw,
        _check_claude_code,
        _check_deepseek_harness,
        _check_pi,
        _check_cline,
        _check_codex,
        _check_openhands,
        _check_roo_code,
        _check_qwen_code,
        _check_cursor,
        _check_antigravity_cli,
        _check_opencode,
        _check_windsurf,
        _check_crush,
    ]
    
    results = []
    for detector in detectors:
        try:
            info = detector()
            # A detector may return ONE agent or a LIST of installations
            # (profiles of the same program are separate instances).
            if isinstance(info, list):
                results.extend(info)
            else:
                results.append(info)
        except Exception as e:
            results.append({
                "id": "unknown",
                "name": "Unknown",
                "icon": "❓",
                "detected": False,
                "error": str(e)
            })
    
    detected = [r for r in results if r.get("detected")]
    not_detected = [r for r in results if not r.get("detected")]
    
    return {
        "step": "agent_detection",
        "title": "Nexus Memory - Agent Detection",
        "detected_agents": detected,
        "not_detected": not_detected,
        "instructions": "For each detected agent, choose a trust level (1=Public, 2=Trusted, 3=Private). Reply with: agent_id=trust_level (e.g. hermes=2,claude-code=1)"
    }


# ── Agent Registry (agents.json) ──────────────────────────────────────────

# Locally detectable agent ids (must stay in sync with the ``_check_*``
# detectors below). register_remote_agent() refuses these so a remote
# pre-registration can never shadow a real local agent.
LOCAL_AGENT_IDS = frozenset({
    "hermes", "kilo-code", "openclaw", "claude-code", "pi", "cline",
    "codex", "openhands", "roo-code", "qwen-code", "cursor",
    "antigravity-cli", "opencode", "windsurf", "crush",
})

# Review fix (MEDIUM :587): ghost horizon for explicitly registered REMOTE
# agents. Their regular cleanup conditions are always true (never detected,
# no config_dir), so without this horizon the sweep would delete every
# remote seat after grace_days. 30 days gives a seat whose agent never
# called back a fair window before it is reaped.
REMOTE_GHOST_DAYS = 30


def _get_agents_registry_path() -> Path:
    """Get the path to the agents registry file."""
    return Path.home() / ".nexus-memory" / "agents.json"


def _registry_lock_path() -> Path:
    """Advisory-lock file for the agents registry.

    Lives in the SAME directory as the registry, so redirected registry
    paths (tests, custom installs) automatically get their own lock.
    """
    path = _get_agents_registry_path()
    return path.with_name(path.name + ".lock")


@contextmanager
def _registry_lock(exclusive: bool = True):
    """Cross-process lock around a WHOLE registry read-modify-write cycle.

    The lock must span read AND write: locking only the write would leave
    the read-modify-write window open and parallel writers would silently
    lose each other's registrations/trust changes. flock() conflicts across
    file descriptors, so it serializes other processes AND other threads
    (every caller opens its own fd on the lock file).
    """
    lock_path = _registry_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as lock_file:
        _lock_file(lock_file.fileno(), exclusive=exclusive)
        try:
            yield
        finally:
            _unlock_file(lock_file.fileno())


# Windows: msvcrt has no shared lock mode, so a "shared" request takes an
# exclusive lock there — correct, just less permissive.
_MSVCRT_LOCK_BYTES = 1
_LOCK_ACQUIRE_TIMEOUT_SEC = 10.0
_LOCK_RETRY_INTERVAL_SEC = 0.05
_LOCK_UNAVAILABLE_WARNED = False


def _warn_lock_unavailable() -> None:
    """Log the no-locking fallback exactly once per process."""
    global _LOCK_UNAVAILABLE_WARNED
    if _LOCK_UNAVAILABLE_WARNED:
        return
    _LOCK_UNAVAILABLE_WARNED = True
    logging.getLogger(__name__).warning(
        "registry lock unavailable on this platform — writes are not "
        "serialized against other processes"
    )


def _lock_file(fd: int, exclusive: bool = True) -> None:
    """Take the registry lock on ``fd``.

    POSIX uses ``fcntl.flock`` (exclusive or shared). Windows uses
    ``msvcrt.locking`` on a single byte at offset 0; it has no shared mode,
    so ``exclusive=False`` also locks exclusively. Acquisition is
    non-blocking and retried for up to ``_LOCK_ACQUIRE_TIMEOUT_SEC`` so a
    stuck peer produces a clear error instead of a hung process. With
    neither module available it only warns and proceeds — a registry write
    without a lock still beats refusing to register agents at all.
    """
    if _HAVE_FCNTL:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        return
    if _HAVE_MSVCRT:
        deadline = time.monotonic() + _LOCK_ACQUIRE_TIMEOUT_SEC
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, _MSVCRT_LOCK_BYTES)
                return
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "could not acquire the agents registry lock within "
                        f"{_LOCK_ACQUIRE_TIMEOUT_SEC:.0f}s "
                        f"({_registry_lock_path()})"
                    ) from exc
                time.sleep(_LOCK_RETRY_INTERVAL_SEC)
    _warn_lock_unavailable()


def _unlock_file(fd: int) -> None:
    """Release the lock taken by ``_lock_file`` on ``fd``."""
    if _HAVE_FCNTL:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    if _HAVE_MSVCRT:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, _MSVCRT_LOCK_BYTES)
        return
    _warn_lock_unavailable()


#: Frueherer Name eines Agenten (Punkt 4a). Eine Kennung ist gleichzeitig
#: Bereich und Eigentuemer-Feld; wer umbenannt wird, verliert ohne Uebergang
#: seine bisherigen Protokolle. ``formerly`` haelt den alten Namen beim neuen
#: Eintrag: ein Aufrufer, der sich noch als ``hermes`` ausweist, wird als
#: ``hermes-mac-mini`` behandelt. Die Kennung im Eintrag und im Protokoll ist
#: immer die neue — der Alias wirkt nur beim LESEN des Absenders.
FORMERLY_FIELD = "formerly"


def _former_names(entry: dict) -> list[str]:
    """Die ``formerly``-Namen eines Eintrags — nie ``None``, nie kaputte Werte."""
    names = entry.get(FORMERLY_FIELD)
    if not isinstance(names, list):
        return []
    return [name.strip() for name in names
            if isinstance(name, str) and name.strip()]


def _validate_formerly(registry: dict) -> None:
    """Ein Name darf nur EINEM Agenten als ``formerly`` gehoeren.

    Doppelte Zuordnung ist mehrdeutig: derselbe Aufrufer waere zwei Agenten
    zuzuordnen, und welche Protokolle er dann sieht, waere geraten. Fail
    closed: laut scheitern, statt zu raten — wie beim kaputten JSON.
    """
    owners: dict[str, str] = {}
    for entry in registry.get("agents", []):
        if not isinstance(entry, dict):
            continue
        agent_id = str(entry.get("id") or "").strip()
        names = entry.get(FORMERLY_FIELD)
        if names is None:
            continue
        if not isinstance(names, list):
            raise ValueError(
                f"agents registry: {FORMERLY_FIELD!r} of {agent_id!r} must be a list")
        for name in _former_names(entry):
            owner = owners.get(name)
            if owner is not None and owner != agent_id:
                raise ValueError(
                    f"agents registry: {name!r} is listed as {FORMERLY_FIELD!r} "
                    f"by both {owner!r} and {agent_id!r} — ambiguous, refusing to load")
            owners[name] = agent_id


def _load_registry_unlocked() -> dict:
    """Read the registry file without taking the lock.

    Callers either hold the registry lock already or accept a snapshot
    read. A parse error is NOT treated as an empty registry: swallowing it
    made the next save overwrite every existing entry with an empty list.
    Fail closed instead — raise so the caller aborts without writing.

    The same holds for an ambiguous ``formerly`` mapping (one name claimed by
    two agents): an identity that cannot be resolved must not be resolved by
    guessing.
    """
    path = _get_agents_registry_path()
    if not path.exists():
        return {"agents": []}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError("agents registry must be a JSON object")
    _validate_formerly(data)
    return data


def load_agents_registry() -> dict:
    """Load the agents registry (shared lock, parse errors fail closed)."""
    with _registry_lock(exclusive=False):
        return _load_registry_unlocked()


def _save_registry_unlocked(registry: dict) -> None:
    """Atomically replace the registry file. Caller MUST hold the lock.

    Writes a unique temp file next to the registry (flushed + fsynced) and
    os.replace()s it into place, so readers see either the old or the new
    complete document — never a half-written registry.
    """
    path = _get_agents_registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(registry, indent=2) + "\n"
    tmp_path = path.with_name(
        f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    )
    try:
        with open(tmp_path, "w") as tmp_file:
            tmp_file.write(payload)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def save_agents_registry(registry: dict) -> None:
    """Save the agents registry (exclusive lock + atomic replace).

    Kept for external callers; the in-module read-modify-write cycles use
    the lock plus the unlocked load/save helpers directly so the ENTIRE
    cycle stays inside one critical section.
    """
    with _registry_lock():
        _save_registry_unlocked(registry)


def unregister_agent(agent_id: str) -> bool:
    """Remove an agent from the registry (dashboard Disconnect semantics).

    Returns True when an entry was removed, False when the id was not
    registered. The whole read-modify-write cycle runs under the registry
    lock, so a parallel connect/trust write cannot be lost.
    """
    with _registry_lock():
        registry = _load_registry_unlocked()
        agents = registry.get("agents", [])
        remaining = [a for a in agents if a.get("id") != agent_id]
        if len(remaining) == len(agents):
            return False
        registry["agents"] = remaining
        _save_registry_unlocked(registry)
        return True


def register_agent(agent_id: str, name: str, icon: str, trust_level: str,
                   install_type: str, config_dir: str = None) -> dict:
    """Register or update an agent in the registry.

    Re-registration refreshes install metadata but PRESERVES the original
    connected_at and usage stats (reads/writes) — otherwise every re-run
    of the setup wizard would reset the dashboard counters.

    Review fixes:
    - MEDIUM :430: trust_level is validated (public/trusted/private) —
      a direct registration can no longer inject an unknown level.
    - MEDIUM :660: local detector registration refuses ids that belong to
      an explicitly registered REMOTE host (host_type="remote") so a
      coincidental local match cannot clobber a remote seat.
    - Punkt 4c: a name that appears in some entry's ``formerly`` is resolved
      to that entry's CURRENT id BEFORE the lookup. A renamed agent must
      never reappear as a second entry under its old name. Such a call only
      refreshes ``last_seen`` — the alias must not overwrite the label, trust
      level or install type the user set on the renamed entry.
    """
    valid_trust = ("public", "trusted", "private")
    if trust_level not in valid_trust:
        return {"error": f"Invalid trust level: {trust_level}. Must be one of: {list(valid_trust)}"}
    now = _now_iso()
    with _registry_lock():
        registry = _load_registry_unlocked()
        agents = registry.setdefault("agents", [])

        # Punkt 4c: alter Name → heutige Kennung, BEVOR ein Eintrag entsteht.
        resolved_id = _resolve_former_name_in(registry, agent_id)
        aliased = resolved_id != (agent_id or "").strip()
        agent_id = resolved_id

        # Find existing or create new
        agent = None
        for a in agents:
            if a.get("id") == agent_id:
                agent = a
                break

        # Review fix (MEDIUM :660): an id explicitly registered as REMOTE
        # must not be overwritten by local detection — different host,
        # different seat. Local registration of such an id is refused.
        if agent is not None and agent.get("host_type") == "remote":
            return {"error": (
                f"Agent id '{agent_id}' is registered as a REMOTE host "
                f"(host_type=remote). Local detection must not overwrite it; "
                f"use a different agent id or update the remote entry explicitly.")}

        if agent is None:
            agent = {
                "id": agent_id,
                "name": name,
                "icon": icon,
                "trust_level": trust_level,
                "install_type": install_type,  # "plugin+mcp", "mcp_only"
                "config_dir": config_dir,
                "connected_at": now,
                "last_seen": now,
                "reads": 0,
                "writes": 0,
            }
            agents.append(agent)
        elif aliased:
            agent["last_seen"] = now
        else:
            agent.update({
                "name": name,
                "icon": icon,
                "trust_level": trust_level,
                "install_type": install_type,
                "config_dir": config_dir,
                "last_seen": now,
            })
            agent.setdefault("connected_at", now)
            agent.setdefault("reads", 0)
            agent.setdefault("writes", 0)

        # Registration via local detection = this machine (never clobbers an
        # explicitly-registered remote host's fields, since those entries are
        # not re-registered by detectors).
        annotate_host(agent, host_type="local")

        _save_registry_unlocked(registry)
    return agent


# Nr 451: update_agent_stats runs on EVERY MCP call, and the old code paid a
# flush + os.fsync() of the whole registry file each time — durability cost on
# the hot path for pure telemetry. The atomic temp-file replace (the actual
# corruption guard) stays; only the fsync is skipped for stats updates. The
# durability we lose is limited: a hard crash right at write time can leave
# the previously persisted registry (stats are telemetry, not memory). A
# buffered/coalesced variant was reviewed and REJECTED: the delta buffer is
# per-process, so stats from short-lived subprocesses would be lost on exit
# (no atexit guarantee), and a corrupt registry file would only surface at
# flush time instead of immediately — breaking the fail-closed contract
# (tests/test_agent_registry_concurrency.py).


def _write_registry_unlocked_nofsync(registry: dict) -> None:
    """Atomically replace the registry file WITHOUT fsync (stats hot path).

    Same temp-file + os.replace() scheme as ``_save_registry_unlocked`` —
    readers still never see a partial file — but skips the fsync that made
    every stats update pay a disk flush (Nr 451). Caller MUST hold the lock.
    """
    path = _get_agents_registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(registry, indent=2) + "\n"
    tmp_path = path.with_name(
        f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    )
    try:
        with open(tmp_path, "w") as tmp_file:
            tmp_file.write(payload)
            tmp_file.flush()
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


# Universal access counting (24.10.): every memory read/write is attributed to
# the caller — whoever it is. The id comes from an explicit argument (a client
# that knows its own name) or ``NEXUS_AGENT_ID``; when neither exists the call
# is STILL counted, under this fixed label, instead of being dropped. That way
# no usage stays invisible in the dashboard just because a client never went
# through the setup wizard.
UNIDENTIFIED_AGENT_ID = "unidentified"

# Neutral placeholder for an auto-registered entry — a generic socket icon,
# not an agent identity (an auto-registered entry has no known identity yet).
_DEFAULT_AGENT_ICON = "🔌"

# Self-tests are not agents. A watchdog or probe that writes a test memory to
# prove the pipeline works used to auto-register itself as a dashboard card
# (`wache-selftest`, install_type UNKNOWN). With ``NEXUS_AGENT_SELFTEST=1``
# (or "true") this process registers nothing and increments no counter.
SELFTEST_ENV = "NEXUS_AGENT_SELFTEST"

# Rollen (15.11.2026): bis hierher durfte jeder Aufrufer jedes Werkzeug. Drei
# Stufen ersetzen das „darf alles": ``know`` liest und schreibt, ``work``
# zusaetzlich Graph und fremde Eintraege, ``admin`` verwaltet (Backups,
# Webhooks, Guardrail-Override, Kosten). Welche Werkzeuge das im Einzelnen
# sind, steht in ``nexus_memory/roles.py`` — hier steht nur, WER welche Stufe
# hat.
ROLE_FIELD = "role"
ROLE_ADMIN = "admin"
ROLE_WORK = "work"
ROLE_KNOW = "know"
AGENT_ROLES = (ROLE_ADMIN, ROLE_WORK, ROLE_KNOW)
#: Fehlt die Rolle (Altbestand, neuer Agent), gilt die schwaechste Stufe.
#: Fail-closed: ein Eintrag ohne Aussage darf nicht verwalten.
DEFAULT_AGENT_ROLE = ROLE_KNOW

# Ein Dienst ist kein Agent (10.12.2026): ein Hintergrundjob wie der
# Paperless-Import haelt einen eigenen Schluessel, hat aber keinen Detektor,
# keinen ``config_dir`` und keine Sitzung. Das Dashboard stellt ihn in die
# schmale Service-Zeile statt auf eine Agentenkarte, die dauerhaft 0/0 zeigt.
# Das Etikett beschreibt die Bauart des Harness, nicht eine Nutzer-Einstellung.
KIND_FIELD = "kind"
KIND_SERVICE = "service"
SERVICE_NOTE_FIELD = "service_note"


def is_selftest() -> bool:
    """True when this process is a self-test, not a real agent access."""
    return os.environ.get(SELFTEST_ENV, "").strip().lower() in ("1", "true")


def _resolve_former_name_in(registry: dict, name: str) -> str:
    """``formerly``-Alias gegen ein BEREITS geladenes Verzeichnis.

    Der Lock-freie Kern von ``resolve_former_name``. Jede Stelle, die einen
    Eintrag ANLEGT, haelt den Verzeichnis-Lock schon — ein zweiter
    ``load_agents_registry()`` aus dem kritischen Abschnitt heraus wuerde auf
    denselben Lock warten und sich selbst blockieren. Deshalb wird hier
    gegen das geladene Verzeichnis aufgeloest.

    Reihenfolge: eine Kennung, die es gibt, bleibt sie selbst; erst danach
    greift der Uebergangs-Alias. Ein unbekannter Name bleibt unveraendert.
    """
    wanted = (name or "").strip()
    if not wanted:
        return wanted
    agents = [entry for entry in registry.get("agents", [])
              if isinstance(entry, dict)]
    for entry in agents:
        if entry.get("id") == wanted:
            return wanted
    for entry in agents:
        if wanted in _former_names(entry):
            owner = entry.get("id")
            if isinstance(owner, str) and owner.strip():
                return owner.strip()
    return wanted


def resolve_former_name(name: str) -> str:
    """Der heutige Name eines Aufrufers: ``formerly`` → die neue Kennung.

    Reihenfolge (Punkt 4a): eine Kennung, die es gibt, bleibt sie selbst
    (ein alter Name, den inzwischen ein anderer Agent traegt, gewinnt NICHT
    gegen den Eintrag); erst danach greift der Uebergangs-Alias. Ein Name,
    der weder existiert noch als ``formerly`` eingetragen ist, bleibt
    unveraendert — er ist dann einfach ein neuer Aufrufer.

    Ist das Verzeichnis unlesbar (kaputt oder mehrdeutig), bleibt der
    deklarierte Name stehen und es wird gewarnt: eine Zuordnung ist
    Telemetrie, sie darf keinen Schreibvorgang verhindern. ``--list``, Rollen
    und eigene Schluessel scheitern in diesem Fall laut (``load_agents_registry``).
    """
    wanted = (name or "").strip()
    if not wanted:
        return wanted
    try:
        registry = load_agents_registry()
    except Exception as exc:  # noqa: BLE001 — siehe Docstring
        logging.getLogger(__name__).warning(
            "agents registry unreadable — %r stays as declared: %s", wanted, exc)
        return wanted
    return _resolve_former_name_in(registry, wanted)


class MissingAgentIdError(RuntimeError):
    """A write was refused because no agent identity could be established.

    Raised by :func:`require_agent_id` — the write paths call it instead of
    :func:`resolve_agent_id`, so an unnamed caller learns why nothing was
    stored instead of leaving a point behind that nobody owns.
    """


def require_agent_id(explicit: Optional[str] = None) -> str:
    """Like :func:`resolve_agent_id`, but a missing identity is an error.

    Writes use this: a stored memory names its author, so refusing is the
    honest answer when nobody can be named. The identity still comes from the
    CONTEXT of the call — the agent key of the request, the plugin's own
    ``NEXUS_AGENT_ID`` — never from a field the caller may invent.
    """
    ident = resolve_agent_id(explicit)
    if ident == UNIDENTIFIED_AGENT_ID:
        raise MissingAgentIdError(
            "No agent identity: this memory would have no author, so nothing "
            "was stored. Send the request with an agent key (MCP/HTTP) or set "
            "NEXUS_AGENT_ID for the plugin. Old points without the field stay "
            "as they are."
        )
    return ident


def resolve_agent_id(explicit: Optional[str] = None) -> str:
    """Return the id an access is attributed to — never empty.

    Order: explicit parameter (the caller states who it is) → the
    ``NEXUS_AGENT_ID`` environment variable → ``UNIDENTIFIED_AGENT_ID``.
    Nothing is guessed from hostnames, install paths or which agents happen
    to be installed on this machine: an id is only ever what the caller or
    the environment declares.

    Writes do not use this function directly but :func:`require_agent_id`:
    the placeholder is fine for reading and counting, never for storing.

    A declared name that is a former name of a renamed agent is reported
    under that agent's CURRENT id (``resolve_former_name``): the caller keeps
    working, the entry and the log carry the new name.
    """
    for candidate in (explicit, os.environ.get("NEXUS_AGENT_ID")):
        if isinstance(candidate, str) and candidate.strip():
            return resolve_former_name(candidate.strip())
    return UNIDENTIFIED_AGENT_ID


# Which INSTALLATION a memory came from. The agent id says which KIND of
# agent wrote ("hermes"); two Hermes instances on two machines — or in two
# profiles — are still the same id without this.
INSTANCE_ID_ENV = "NEXUS_INSTANCE_ID"
# The id file is named after the instance seed, so profiles that share one
# Nexus home still get one file each: ``instance-<8 hex of sha256(seed)>.json``.
INSTANCE_ID_FILE_PREFIX = "instance-"
# The installation's OWN home. Hermes sets it per profile, so several profiles
# on one machine that share one Nexus data dir still get separate ids.
HERMES_HOME_ENV = "HERMES_HOME"


def _nexus_home() -> Path:
    """The Nexus data directory: ``NEXUS_HOME`` or ``~/.nexus-memory``.

    Same resolution ``consolidation.py`` uses for its state files.
    """
    return Path(os.environ.get("NEXUS_HOME") or (Path.home() / ".nexus-memory"))


def _instance_seed() -> str:
    """The text a NEW instance id is derived from: the installation's homes.

    ``HERMES_HOME`` and ``NEXUS_HOME`` (a profile's own folder and the
    memory's folder); when neither is set, the resolved Nexus home. Both
    are install locations — the seed says where the store lives, it does
    not claim anything about the person or the machine.
    """
    hermes_home = os.environ.get(HERMES_HOME_ENV, "").strip()
    nexus_home = os.environ.get("NEXUS_HOME", "").strip()
    if hermes_home or nexus_home:
        return f"{hermes_home}\x00{nexus_home}"
    return str(_nexus_home().resolve())


def _instance_file_name(seed: str) -> str:
    """The id file belonging to ONE home: the seed's first 8 hex chars name it.

    Shared Nexus homes therefore hold one file per profile instead of one
    file that every profile overwrites — the name carries the start value.
    """
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
    return f"{INSTANCE_ID_FILE_PREFIX}{digest}.json"


def _new_instance_id(seed: Optional[str] = None) -> str:
    """A new installation id: 16 hex chars of sha256 over the instance seed.

    Deterministic ON PURPOSE. The first id of an installation is derived
    from its home, so four profiles sharing one data dir do not collapse
    into one id. The value is written to the home's own id file immediately
    and from then on only ever read back — it is a stable label for one home,
    not a guess about the user or the machine.
    """
    if seed is None:
        seed = _instance_seed()
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _write_instance_id(path: Path, instance_id: str) -> None:
    """Atomically write ``{"instance_id": ..., "created_at": ...}`` to ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(
        f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as tmp_file:
            json.dump({"instance_id": instance_id,
                       "created_at": _now_iso()}, tmp_file)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def resolve_instance_id() -> str:
    """Return this installation's id — never empty, never guessed.

    Order: ``NEXUS_INSTANCE_ID`` → this home's own id file → a NEW id derived
    from the installation's home, written to that file (or returned in memory
    if the file cannot be written).

    The file is named after the seed —
    ``instance-<8 hex of sha256(seed)>.json`` in the Nexus home — so profiles
    that SHARE one Nexus home keep one file each instead of reading and
    overwriting a single shared one.

    The path is only the SEED for a new id, never the id itself. The first
    call derives 16 hex chars from ``HERMES_HOME``/``NEXUS_HOME`` (or the
    resolved Nexus home), writes them, and every later call returns that
    stored value — even if the environment or the path changes afterwards.
    An existing id is NEVER recomputed; that is deliberate, not a bug.

    This is what separates it from a guessed id (hostname, user name,
    port): the seed describes where the store lives, it claims nothing about
    the person or the machine, and once the id is written it is never derived
    again. Hermes sets ``HERMES_HOME`` per profile, so four profiles sharing
    one data dir keep four ids. A broken file is never used as an id; and no
    read/write error may break the caller — storing a memory must not fail
    because of an id.

    The older ``instance.json`` is deliberately NOT read any more: it was one
    shared file, so reading it would hand the same id to every profile again —
    the exact bug this split fixes. It is left on disk, unread and unmigrated.
    """
    env = os.environ.get(INSTANCE_ID_ENV, "")
    if env.strip():
        return env.strip()

    try:
        seed = _instance_seed()
        path = _nexus_home() / _instance_file_name(seed)
        if path.exists():
            value = None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                value = data.get("instance_id") if isinstance(data, dict) else None
            except Exception as exc:
                logging.debug("instance id file %s unreadable: %s", path, exc)
            if isinstance(value, str) and value.strip():
                return value.strip()
            # Broken file (unparsable, or no usable instance_id): replace it —
            # a corrupt file must never become the id.
            logging.debug(
                "instance id file %s carries no usable instance_id — replacing it",
                path,
            )
        instance_id = _new_instance_id(seed)
        _write_instance_id(path, instance_id)
        return instance_id
    except Exception as exc:
        logging.debug("instance id unavailable (%s) — using an in-memory id", exc)
        return _new_instance_id()


def update_agent_stats(agent_id: Optional[str] = None, read: bool = False,
                       write: bool = False) -> None:
    """Update last_seen, reads, writes for an agent.

    An id that is not in the registry is REGISTERED on first sight instead of
    being discarded — otherwise every client that never ran the setup wizard
    (native plugins, hooks, CLI, HTTP, future clients) reported into the void.
    The auto-created entry uses the id as ``name``, ``trust_level="public"``
    (the safe default: an unknown caller gains no visibility), ``connected_at``
    = now, ``install_type="unknown"`` until a detector or the user says
    otherwise, and the host fields of this machine.

    Nr 451: writes via ``_write_registry_unlocked_nofsync`` — atomic replace
    without fsync (the fsync was the per-MCP-call durability cost the fund
    names). Fail-closed semantics are unchanged: a corrupt registry file
    still raises at the read, immediately, on every call. Callers on a memory
    path use ``record_agent_access``, which turns that into a debug log.

    A self-test process (``NEXUS_AGENT_SELFTEST``) is not counted at all.
    The guard sits here as well as in ``record_agent_access`` because the
    Hermes plugin counts through this function directly.
    """
    if is_selftest():
        return
    agent_id = resolve_agent_id(agent_id)
    now = _now_iso()
    with _registry_lock():
        registry = _load_registry_unlocked()
        agents = registry.setdefault("agents", [])
        for a in agents:
            if a.get("id") == agent_id:
                a["last_seen"] = now
                if read:
                    a["reads"] = a.get("reads", 0) + 1
                if write:
                    a["writes"] = a.get("writes", 0) + 1
                _write_registry_unlocked_nofsync(registry)
                return
        # First contact: register the caller, then count this access.
        # The FIRST agent in an empty registry is the owner: it gets private
        # visibility and the admin role, otherwise nobody could ever manage
        # this installation. Every later caller starts with no visibility.
        is_first = not agents
        agent = {
            "id": agent_id,
            "name": agent_id,
            "icon": _DEFAULT_AGENT_ICON,
            "trust_level": "private" if is_first else "public",
            "role": "admin" if is_first else "know",
            "install_type": "unknown",
            "config_dir": None,
            "connected_at": now,
            "last_seen": now,
            "reads": 1 if read else 0,
            "writes": 1 if write else 0,
        }
        annotate_host(agent, host_type="local")
        agents.append(agent)
        _write_registry_unlocked_nofsync(registry)


def record_agent_access(agent_id: Optional[str] = None, read: bool = False,
                        write: bool = False) -> None:
    """Count one memory access — this is the fail-open counting entry point.

    Every memory path (core store, plugins, CLI, HTTP, future clients) calls
    this. Counting is telemetry: it must never break a memory operation, so
    every error (corrupt registry, read-only home, locked path) is swallowed
    and logged at DEBUG level only.
    """
    if not (read or write):
        return
    # Self-tests are not agents: a probe must not appear in the dashboard.
    if is_selftest():
        return
    try:
        update_agent_stats(agent_id, read=read, write=write)
    except Exception as exc:
        logging.debug("Agent access count skipped: %s", exc)


def update_agent_seen(agent_id: Optional[str] = None) -> None:
    """Update last_seen timestamp for an agent (backward compat)."""
    update_agent_stats(agent_id)


def touch_last_seen(agent_id: str, min_interval_seconds: int = 3600) -> bool:
    """Refresh ``last_seen`` of an EXISTING registry entry, rate-limited.

    A consumer that only calls a data endpoint (``/embed``) has no detector
    and no config_dir, so for it two of the three removal conditions in
    ``cleanup_removed_agents`` are always true. If its ``last_seen`` is not
    refreshed by actual use, the sweep drops a working agent after
    ``AGENT_REMOVAL_GRACE_DAYS`` — the entry looks like a corpse while the
    key is used every day.

    Nothing is created here: an id that is not registered returns False. The
    write only happens when the stored timestamp is missing or older than
    ``min_interval_seconds`` (no fsync — this sits on a request path, same
    reasoning as Nr 451 for ``update_agent_stats``). Returns True only when
    the registry file was written.
    """
    now = datetime.now(timezone.utc)
    with _registry_lock():
        registry = _load_registry_unlocked()
        for agent in registry.get("agents", []):
            if agent.get("id") != agent_id:
                continue
            raw = agent.get("lastSeen") or agent.get("last_seen") or ""
            try:
                last_seen = datetime.fromisoformat(raw) if raw else None
            except Exception:
                last_seen = None
            if last_seen is not None and last_seen.tzinfo is None:
                # Hand-crafted timezone-less values are UTC, exactly as in
                # ``cleanup_removed_agents`` — no naive/aware mix-up.
                last_seen = last_seen.replace(tzinfo=timezone.utc)
            if (last_seen is not None
                    and (now - last_seen).total_seconds() < min_interval_seconds):
                return False
            agent["last_seen"] = now.isoformat()
            _write_registry_unlocked_nofsync(registry)
            return True
        return False


# An agent must be undetectable AND have lost its config dir for this many
# days before the registry treats it as removed (protects against transient
# detection hiccups and short uninstall/reinstall windows).
AGENT_REMOVAL_GRACE_DAYS = 14


def _local_host_label() -> str:
    """Human-readable name of the machine this code runs on.

    ``NEXUS_HOST_LABEL`` wins (explicit config), else the macOS hostname.
    Used to auto-annotate locally-detected agents in the registry.

    Universal fallback (maintainer, 07.09.): a raw technical hostname like
    "Mac-mini-von-Alex.local" is prettified for the badge — suffixes
    (.local/.lan) stripped, dashes/underscores become spaces, first
    letters capitalised. A user who never set NEXUS_HOST_LABEL still
    gets a readable "Mac Mini Von Alex" instead of the raw mDNS name.
    """
    env = os.environ.get("NEXUS_HOST_LABEL", "").strip()
    if env:
        return env
    try:
        name = socket.gethostname().strip()
        if not name:
            return "this machine"
        # Prettify: strip mDNS/DNS suffixes, split camel-case + separators.
        # Device-core rule (maintainer, 07.09.): collect LEADING device words only —
        # "Mac-mini-von-Alex.local" → "Mac Mini" (owner suffix dropped, the
        # badge shows the machine TYPE like every other card in the fleet).
        name = name.split(".")[0]
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)          # camelCase
        name = re.sub(r"[-_]+", " ", name)                         # dash/underscore
        DEVICE_WORDS = {"mac": "Mac", "mini": "Mini", "pc": "PC", "windows": "Windows",
                        "pro": "Pro", "air": "Air", "studio": "Studio", "ultra": "Ultra",
                        "server": "Server", "laptop": "Laptop", "book": "Book",
                        "desktop": "Desktop", "workstation": "Workstation",
                        "gaming": "Gaming", "nas": "NAS", "homelab": "Homelab",
                        "office": "Office", "arbeits": "Arbeits", "buero": "Büro",
                        "home": "Home"}
        words = []
        for word in name.split():
            low = word.lower()
            if low in DEVICE_WORDS:
                words.append(DEVICE_WORDS[low])
            elif not words:
                continue                     # owner prefix before device words
            else:
                break                        # owner suffix after device words
        if not words:
            # No recognised device word: fall back to prettified full name.
            for word in name.split():
                low = word.lower()
                if word.isupper() and len(word) >= 4:
                    words.append(word)       # DESKTOP / AB12CD3 — serial-like
                elif word.islower():
                    words.append(word[0].upper() + word[1:])
                else:
                    words.append(word)       # Mixed case = real name, keep
        return " ".join(words) or "this machine"
    except Exception:
        return "this machine"


def annotate_host(agent: dict, host_type: Optional[str] = None,
                  host_label: Optional[str] = None) -> dict:
    """Fill host fields on a registry entry without clobbering existing ones.

    host_type: "local" (this machine) or "remote" (VPS/other machine).
    host_label: human-readable seat, e.g. "Mac Mini" or "Hetzner CX22".
    host_provider: optional vendor, e.g. "Hetzner".
    """
    agent.setdefault("host_type", host_type or "local")
    agent.setdefault("host_label", host_label or _local_host_label())
    # Universal self-heal (maintainer, 07.09.): registry entries that carry a raw
    # technical hostname (with .local/.lan suffix) get prettified too — a
    # user who connected BEFORE the prettify-fix existed still sees a
    # readable badge.
    current = (agent.get("host_label") or "").strip()
    try:
        raw_hostname = socket.gethostname().strip()
    except Exception:
        raw_hostname = ""
    if current and raw_hostname and (current == raw_hostname or current == raw_hostname.split(".")[0]
                                     or current.endswith(".local") or current.endswith(".lan")):
        agent["host_label"] = _local_host_label()
    return agent


def cleanup_removed_agents(grace_days: int = AGENT_REMOVAL_GRACE_DAYS) -> dict:
    """Drop registry entries for agents that are no longer on this machine.

    An entry is only removed when ALL of the following hold:
      - detect_all_agents() no longer reports it (its detector says
        not "detected", or the id no longer has a detector at all),
      - its stored config_dir no longer exists on disk (a re-install
        or config-dir-only remnant keeps the entry alive),
      - its last_seen is older than ``grace_days`` (fresh entries always
        survive; active agents never hit the timeout anyway).

    Returns a report dict; never raises for individual entries.
    """
    try:
        detected = detect_all_agents()
    except Exception as e:
        return {"status": "error", "error": f"detect failed: {e}"}

    # id -> detected flag. detect_all_agents() returns a wizard-shaped dict
    # with the list under "detected_agents" (older callers/tests may build a
    # bare {"agents": [...]}). Detectors report "detected" per entry; ids
    # without any detection info are treated as undetectable too.
    raw_list = (
        detected.get("detected_agents")
        if isinstance(detected, dict) else None
    ) or detected.get("agents", [])
    detection_map = {
        d.get("id"): bool(d.get("detected", False))
        for d in raw_list
        if isinstance(d, dict) and d.get("id")
    }

    # Detection scans the filesystem — keep it OUTSIDE the lock. The whole
    # registry read-modify-write below runs under the exclusive lock with
    # an atomic replace.
    with _registry_lock():
        registry = _load_registry_unlocked()
        kept, removed = [], []
        changed = False
        now = datetime.now(timezone.utc)

        for agent in registry.get("agents", []):
            aid = agent.get("id", "")
            # Ein Dienst wird hier NIE angefasst (10.12.2026): der
            # Paperless-Import hat keinen Detektor und keinen ``config_dir``,
            # also sind zwei der drei Loeschbedingungen fuer ihn immer wahr —
            # der Lauf kann ihn nicht von einer Leiche unterscheiden. Ob er
            # noch lebt, sagt sein Schluessel (und seit 10.12. auch das
            # fortgeschriebene ``last_seen``), nicht die Erkennung. Ein Dienst
            # verschwindet damit nur durch eine bewusste Entscheidung im
            # Dashboard, nie durch Funkstille.
            if str(agent.get(KIND_FIELD) or "").strip().lower() == KIND_SERVICE:
                kept.append(aid)
                continue
            # Review fix (MEDIUM :587): explicitly registered REMOTE agents
            # are never locally detectable and have no config_dir by design
            # (config_dir=None) — both regular cleanup conditions are ALWAYS
            # true for them, so the sweep would delete every registered
            # remote agent after grace_days. Remote seats therefore use a
            # much longer ghost horizon (30 days stale last_seen instead of
            # grace_days): user intent is protected, but a seat whose agent
            # NEVER called back still gets reaped eventually.
            if agent.get("host_type") == "remote":
                last_seen_raw_r = agent.get("lastSeen") or agent.get("last_seen") or ""
                try:
                    ls_r = datetime.fromisoformat(last_seen_raw_r) if last_seen_raw_r else None
                except Exception:
                    ls_r = None
                if ls_r is not None and ls_r.tzinfo is None:
                    ls_r = ls_r.replace(tzinfo=timezone.utc)
                remote_stale_days = (now - ls_r).days if ls_r else REMOTE_GHOST_DAYS + 1
                if remote_stale_days > REMOTE_GHOST_DAYS:
                    removed.append({"id": aid, "last_seen": last_seen_raw_r})
                else:
                    kept.append(aid)
                continue
            undetected = not detection_map.get(aid, False)
            # Ein umbenannter Agent (Punkt 4a) wird unter seinem ALTEN Namen
            # erkannt: ``hermes-mac-mini`` hat keinen Detektor, aber das
            # ``formerly`` ``hermes`` schon. Ohne diese Zeile wuerde der
            # Aufraeumlauf den umbenannten Eintrag nach der Gnadenfrist
            # loeschen, sobald sein Konfigordner einmal fehlt.
            if undetected and any(detection_map.get(name, False)
                                  for name in _former_names(agent)):
                undetected = False
            config_dir = agent.get("config_dir")
            dir_gone = (not config_dir) or (not Path(config_dir).exists())

            # last_seen may be missing on hand-crafted entries -> treat as stale.
            last_seen_raw = agent.get("lastSeen") or agent.get("last_seen") or ""
            try:
                last_seen = datetime.fromisoformat(last_seen_raw) if last_seen_raw else None
            except Exception:
                last_seen = None
            if last_seen is not None and last_seen.tzinfo is None:
                # This module always writes tz-aware ISO timestamps; treat
                # hand-crafted timezone-less values as UTC so the naive/
                # aware subtraction below cannot crash the whole cleanup.
                last_seen = last_seen.replace(tzinfo=timezone.utc)
            stale_days = (now - last_seen).days if last_seen else grace_days + 1

            if undetected and dir_gone and stale_days > grace_days:
                removed.append({"id": aid, "last_seen": last_seen_raw})
            else:
                kept.append(aid)

        if removed:
            registry["agents"] = [a for a in registry.get("agents", []) if a.get("id") in set(kept)]
            changed = True

        # Backfill host annotations for legacy entries (pre-host-fields).
        for agent in registry.get("agents", []):
            if not agent.get("host_type"):
                annotate_host(agent, host_type="local")
                changed = True

        if changed:
            _save_registry_unlocked(registry)

    return {
        "status": "ok",
        "removed": removed,
        "kept": kept,
        "grace_days": grace_days,
        "time": _now_iso(),
    }


def set_agent_trust_level(agent_id: str, trust_level: str) -> dict:
    """Change the trust level for an agent (used by dashboard)."""
    valid = ["public", "trusted", "private"]
    if trust_level not in valid:
        return {"error": f"Invalid trust level: {trust_level}"}
    
    with _registry_lock():
        registry = _load_registry_unlocked()
        for a in registry.get("agents", []):
            if a.get("id") == agent_id:
                a["trust_level"] = trust_level
                _save_registry_unlocked(registry)
                return {"agent_id": agent_id, "trust_level": trust_level, "status": "updated"}

    return {"error": f"Agent not found: {agent_id}"}


def agent_role(agent_id: Optional[str]) -> str:
    """Die Rolle von ``agent_id`` — ``DEFAULT_AGENT_ROLE``, wenn unbekannt.

    Fail-closed in beide Richtungen: ein fehlendes Feld, ein unbekannter Wert
    und ein gar nicht registrierter Aufrufer ergeben alle ``know``. Damit kann
    weder ein alter Eintrag noch ein Tippfehler in der Datei Verwaltungsrechte
    verleihen; ``admin`` muss ausdruecklich dastehen.
    """
    wanted = (agent_id or "").strip()
    if not wanted:
        return DEFAULT_AGENT_ROLE
    try:
        registry = load_agents_registry()
    except Exception as exc:  # noqa: BLE001 — unlesbar heisst: keine Rechte
        logging.getLogger(__name__).error(
            "agents registry unreadable; falling back to role %r: %s",
            DEFAULT_AGENT_ROLE, exc)
        return DEFAULT_AGENT_ROLE
    for entry in registry.get("agents", []):
        if not isinstance(entry, dict) or entry.get("id") != wanted:
            continue
        role = entry.get(ROLE_FIELD)
        return role if role in AGENT_ROLES else DEFAULT_AGENT_ROLE
    return DEFAULT_AGENT_ROLE


def agent_trust_level(agent_id: Optional[str]) -> str:
    """Die gespeicherte Sicht-Stufe von ``agent_id`` — ``public``, wenn unbekannt.

    Das ist die OBERGRENZE beim Lesen. Fail-closed in beide Richtungen: ein
    fehlendes Feld, ein unbekannter Wert und ein nicht registrierter Aufrufer
    ergeben alle ``public``. Ein Tippfehler in der Datei darf keine Sicht
    verleihen; ``private`` muss ausdruecklich dastehen.
    """
    wanted = (agent_id or "").strip()
    if not wanted:
        return "public"
    try:
        registry = load_agents_registry()
    except Exception as exc:  # noqa: BLE001 — unlesbar heisst: keine Sicht
        logging.getLogger(__name__).error(
            "agents registry unreadable; falling back to level 'public': %s", exc)
        return "public"
    for entry in registry.get("agents", []):
        if not isinstance(entry, dict) or entry.get("id") != wanted:
            continue
        level = entry.get("trust_level")
        return level if level in ("public", "trusted", "private") else "public"
    return "public"


def set_agent_role(agent_id: str, role: str) -> dict:
    """Setze die Rolle eines Agenten; lege den Eintrag an, wenn er fehlt.

    Anlegen wie bei ``issue_key``: die Rolle ist eine Aussage ueber einen
    Aufrufer, den es schon gibt (er hat gerade geschrieben oder sich gemeldet).
    Ein fehlender Eintrag wird deshalb mit den neutralen Vorgaben erzeugt,
    statt die Zuweisung zu verweigern. Eine unbekannte Rolle wird abgewiesen.

    Punkt 4c: ein ``formerly``-Name wird auf die heutige Kennung aufgeloest,
    bevor nachgeschlagen oder angelegt wird — sonst entstuende neben dem
    umbenannten Agenten ein zweiter Eintrag unter dem alten Namen.
    """
    if role not in AGENT_ROLES:
        return {"error": f"Invalid role: {role}"}
    if not isinstance(agent_id, str) or not agent_id.strip():
        return {"error": "Agent id required"}
    agent_id = agent_id.strip()

    with _registry_lock():
        registry = _load_registry_unlocked()
        agents = registry.setdefault("agents", [])
        agent_id = _resolve_former_name_in(registry, agent_id)
        for entry in agents:
            if not isinstance(entry, dict) or entry.get("id") != agent_id:
                continue
            entry[ROLE_FIELD] = role
            _save_registry_unlocked(registry)
            return {"agent_id": agent_id, "role": role, "status": "updated"}
        entry = {
            "id": agent_id,
            "name": agent_id,
            "icon": _DEFAULT_AGENT_ICON,
            "trust_level": "public",
            "install_type": "unknown",
            "config_dir": None,
            "connected_at": _now_iso(),
            "last_seen": _now_iso(),
            "reads": 0,
            "writes": 0,
            ROLE_FIELD: role,
        }
        annotate_host(entry, host_type="local")
        agents.append(entry)
        _save_registry_unlocked(registry)
    return {"agent_id": agent_id, "role": role, "status": "created"}


def register_remote_agent(agent_id: str, name: str, trust_level: str = "trusted",
                          host_label: str = "", host_provider: str = "",
                          icon: str = "🌐", install_type: str = "mcp",
                          notes: str = "") -> dict:
    """Pre-register a REMOTE agent (VPS / other machine) in the registry.

    The remote harness is not on this machine, so detection will never
    confirm it: the entry is created host_type="remote" and stats start
    counting with its first real call (NEXUS_AGENT_ID set on the remote
    side). Trust defaults to "trusted" because remote agents are expected
    to talk to this Qdrant over the network by explicit user intent.
    """
    valid = ["public", "trusted", "private"]
    if trust_level not in valid:
        return {"error": f"Invalid trust level: {trust_level}"}
    if agent_id in LOCAL_AGENT_IDS:
        return {"error": f"Refusing to shadow a local agent id: {agent_id}"}

    entry = {
        "id": agent_id,
        "name": name or agent_id,
        "icon": icon if len(icon) <= 4 else "🌐",
        "trust_level": trust_level,
        "install_type": install_type,
        "config_dir": None,
        "connected_at": _now_iso(),
        "last_seen": _now_iso(),
        "reads": 0,
        "writes": 0,
        "host_type": "remote",
        "host_label": host_label or "unknown host",
        "host_provider": host_provider or "",
    }
    if notes:
        entry["notes"] = notes

    # Duplicate check + append + save inside ONE critical section: two
    # concurrent registrations of the same id must not both pass the check.
    with _registry_lock():
        registry = _load_registry_unlocked()
        # Punkt 4c: ein ``formerly``-Name gehoert bereits einem Eintrag.
        # Ihn als REMOTE anzulegen wuerde den umbenannten Agenten verdoppeln.
        current = _resolve_former_name_in(registry, agent_id)
        if current != agent_id:
            return {"error": (
                f"Agent id '{agent_id}' is a former name of '{current}' — "
                f"register the current id instead")}
        if any(a.get("id") == agent_id for a in registry.get("agents", [])):
            return {"error": f"Agent id already registered: {agent_id}"}
        registry.setdefault("agents", []).append(entry)
        _save_registry_unlocked(registry)
    return {"status": "registered", "agent": entry, "next_step": (
        "On the remote machine: install nexus-memory, set "
        f"NEXUS_AGENT_ID={agent_id} and NEXUS_QDRANT_HOST to this "
        "machine's Tailscale IP. Dashboard shows stats on first call.")}


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


# ── CLI ────────────────────────────────────────────────────────────────────

def main():
    if len(sys.argv) < 2:
        print(json.dumps({"error": "Usage: agent_detect.py [detect|register|list|trust]"}))
        sys.exit(1)
    
    command = sys.argv[1]
    
    if command == "detect":
        result = detect_all_agents()
    elif command == "register":
        # register <agent_id> <name> <icon> <trust_level> <install_type> [config_dir]
        if len(sys.argv) < 7:
            print(json.dumps({"error": "Usage: agent_detect.py register <id> <name> <icon> <trust> <install_type> [config_dir]"}))
            sys.exit(1)
        result = register_agent(
            sys.argv[2], sys.argv[3], sys.argv[4],
            sys.argv[5], sys.argv[6],
            sys.argv[7] if len(sys.argv) > 7 else None
        )
    elif command == "list":
        result = load_agents_registry()
    elif command == "trust":
        # trust <agent_id> <level>
        if len(sys.argv) < 4:
            print(json.dumps({"error": "Usage: agent_detect.py trust <agent_id> <level>"}))
            sys.exit(1)
        result = set_agent_trust_level(sys.argv[2], sys.argv[3])
    elif command == "cleanup":
        # Remove registry entries for agents no longer on this machine.
        grace = int(sys.argv[2]) if len(sys.argv) > 2 else AGENT_REMOVAL_GRACE_DAYS
        result = cleanup_removed_agents(grace)
    else:
        result = {"error": f"Unknown command: {command}"}
    
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()