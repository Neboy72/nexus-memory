#!/usr/bin/env python3
"""fuel_chain.py — multi-provider LLM fuel discovery for the consolidation daemon.

The tank-station design (2026-09-06): the daemon is a MITFAHRER — it never
needs its own account or setup step. At fuel time it tries stations in
cheapness order, skipping dead ones, waiting (fail-safe) if all are closed:

  1. local Ollama            (free,   NEXUS_OLLAMA_BASE,  default 127.0.0.1:11434)
  2. OpenRouter              (user's existing OPENROUTER_API_KEY, cheapest model)
  3. OpenAI-compatible keys  (OPENAI_API_KEY / NOUS_API_KEY / NEXUS_FUEL_BASE+KEY)
  4. all closed              -> None; caller sleeps and retries next tick

The explicit custom station (NEXUS_FUEL_BASE+KEY+MODEL) has a SECOND source:
the Nexus config (~/.nexus-memory/config.json, key "fuel"), which the dashboard
form writes. The environment ALWAYS wins when it carries a fuel address or key,
so existing installs and systemd units behave exactly as before. Config is
read at CALL time (build_chain), never at import — a form save is visible to
the running daemon without a restart.

Cost guard: NEXUS_FUEL_BUDGET_USD (default 5.00/month). The tracker counts the
provider-reported API usage per month in ~/.nexus-memory/fuel_spend.json
(OpenRouter's actual cost wins when present; otherwise model-specific
reference prices on token counts; unknown models use a deliberately
conservative fallback price so the budget never under-counts).

Safety invariants (fail-closed on the PAID side, fail-safe for the daemon):

* get_fuel returns a DISPATCHER, not a pre-bound generator: stations are
  probed again at generation time, a provider error during generation moves
  on to the next eligible station, and when nothing can serve the dispatcher
  raises FuelUnavailableError — callers treat that exactly like None
  (sleep + retry, never crash).
* The monthly budget is re-checked before EVERY paid call. Each paid call
  first reserves a conservative max-spend slot under a cross-process file
  lock (fcntl.flock) and reconciles the reservation with the real cost
  afterwards, so a long-lived wrapper can never overspend the month.
* A missing/corrupt budget state, a failed persistence or an invalid budget
  value locks PAID stations only (free Ollama keeps the daemon running).
"""
# fcntl is POSIX-only and msvcrt is Windows-only: importing either one at
# module scope made this module unimportable on the other platform, so the
# consolidation daemon could not start and the test-suite failed to collect
# on Windows. Both are optional now; ``_lock_budget_file``/``_unlock_budget_file``
# pick whichever exists and fall back to the in-process lock alone.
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

import json
import logging
import math
import os
import shutil
import threading
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("nexus.fuel")

# Nr 460: FUEL_BASE/FUEL_KEY/FUEL_MODEL module constants were dead — build_chain()
# reads NEXUS_FUEL_BASE/KEY/MODEL from the environment at CALL time (import-time
# binding would freeze whatever the process started with, so a .env loaded later
# would be ignored). No constants here on purpose: single source of truth is the
# live environment inside build_chain().

DEFAULT_FUEL_BUDGET_USD = 5.00
DEFAULT_MAX_PER_CALL_USD = 0.01  # conservative ceiling per paid call


def _validate_amount(value: Any) -> Optional[float]:
    """Accept only finite, non-negative numbers (bools rejected)."""
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return parsed


def _budget_from_env() -> float:
    """Validate NEXUS_FUEL_BUDGET_USD; fall back to the default on garbage."""
    raw = os.environ.get("NEXUS_FUEL_BUDGET_USD", "")
    if raw.strip() == "":
        return DEFAULT_FUEL_BUDGET_USD
    parsed = _validate_amount(raw)
    if parsed is None:
        log.warning("fuel: invalid NEXUS_FUEL_BUDGET_USD=%r — using default %.2f",
                    raw, DEFAULT_FUEL_BUDGET_USD)
        return DEFAULT_FUEL_BUDGET_USD
    return parsed


def _max_per_call_from_env() -> float:
    raw = os.environ.get("NEXUS_FUEL_MAX_PER_CALL_USD", "")
    if raw.strip() == "":
        return DEFAULT_MAX_PER_CALL_USD
    parsed = _validate_amount(raw)
    if parsed is None:
        log.warning("fuel: invalid NEXUS_FUEL_MAX_PER_CALL_USD=%r — using default %.4f",
                    raw, DEFAULT_MAX_PER_CALL_USD)
        return DEFAULT_MAX_PER_CALL_USD
    return parsed


FUEL_BUDGET_USD = _budget_from_env()
MAX_PER_CALL_USD = _max_per_call_from_env()
FUEL_STATE = Path(os.environ.get(
    "NEXUS_FUEL_STATE", str(Path.home() / ".nexus-memory" / "fuel_spend.json")))

# Second source for the explicit custom station: the Nexus config the setup
# form writes (same file/location as chat_wizard._get_config_path()). Read at
# call time only — never bind its contents at import time.
NEXUS_CONFIG_PATH = Path.home() / ".nexus-memory" / "config.json"

# Config keys inside the "fuel" object. One place writes them (dashboard
# server) and one place reads them (here), so both tiles share the binding.
FUEL_CONFIG_KEY = "fuel"

# Per-model reference prices (USD per 1M tokens, input/output) — used only
# when the API does not report usage. Keyed by exact model id, lower-case.
# The budget tracker never hardcodes a flagship: the chain always picks the
# cheapest model per station, and unknown models hit the conservative fallback.
MODEL_PRICES: Dict[str, Dict[str, float]] = {
    "openai/gpt-5.6-luna": {"in": 0.10, "out": 0.50},   # openrouter mini tier
    "gpt-5.6-luna": {"in": 0.20, "out": 1.20},          # first-party mini tier
}
# Unknown models: deliberately expensive so an arbitrarily priced model can
# never silently under-count against the monthly budget.
FALLBACK_MODEL_PRICE = {"in": 0.50, "out": 2.00}

BUDGET_LOCK = threading.RLock()   # in-process guard (threads)
_persist_failed = False           # latched: paid stations stay locked until repair


def _latch_persist_failure() -> None:
    global _persist_failed
    _persist_failed = True


def _current_month() -> str:
    return time.strftime("%Y-%m")


def _state_lock_path() -> Path:
    state = Path(str(FUEL_STATE))
    return state.with_suffix(state.suffix + ".lock")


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
    log.warning("fuel: cross-process budget lock unavailable on this platform — "
                "budget writes are NOT serialized against other processes "
                "(in-process lock only)")


def _lock_budget_file(fd: int) -> None:
    """Take the exclusive cross-process budget lock on ``fd``.

    POSIX uses ``fcntl.flock`` exactly as before. Windows uses
    ``msvcrt.locking`` on a single byte at offset 0; msvcrt has no blocking
    mode, so acquisition is non-blocking and retried for up to
    ``_LOCK_ACQUIRE_TIMEOUT_SEC``. With neither module available it warns
    once and proceeds — the in-process lock still guards the single daemon.
    """
    if _HAVE_FCNTL:
        fcntl.flock(fd, fcntl.LOCK_EX)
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
                        "could not acquire the fuel budget lock within "
                        f"{_LOCK_ACQUIRE_TIMEOUT_SEC:.0f}s ({_state_lock_path()})"
                    ) from exc
                time.sleep(_LOCK_RETRY_INTERVAL_SEC)
    _warn_lock_unavailable()


def _unlock_budget_file(fd: int) -> None:
    """Release the lock taken by ``_lock_budget_file`` on ``fd``."""
    if _HAVE_FCNTL:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    if _HAVE_MSVCRT:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, _MSVCRT_LOCK_BYTES)
        except OSError:
            pass
        return
    _warn_lock_unavailable()


@contextmanager
def _budget_lock():
    """Cross-process file lock on <state>.lock, nested inside the in-process lock.

    The file lock (flock on POSIX, msvcrt.locking on Windows) makes concurrent
    daemon + MCP server processes safe. If neither is available the in-process
    lock still guards the single daemon and a warning is logged once.
    """
    with BUDGET_LOCK:
        handle = None
        locked = False
        try:
            try:
                _state_lock_path().parent.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            handle = open(_state_lock_path(), "a+")
            try:
                _lock_budget_file(handle.fileno())
                locked = True
            except Exception:
                pass  # keep going under the in-process lock
            yield
        finally:
            if handle is not None:
                if locked:
                    try:
                        _unlock_budget_file(handle.fileno())
                    except Exception:
                        pass
                try:
                    handle.close()
                except Exception:
                    pass


def _damaged_state() -> Dict[str, Any]:
    """State for a month whose ledger is unreadable/corrupt: treated as
    over-budget so paid stations stay locked (fail-closed).

    Nr 308: the current month is also latched as already-notified. Without
    this, a state read while damaged (spent=inf) returns notified_month=False,
    and once the ledger is repaired within the same month the budget notice
    fires a second time. Marking it here follows the same month-keyed
    reset convention as the ordinary state.
    """
    return {
        "year_month": _current_month(),
        "spent_usd": math.inf,
        "notified_month": _current_month(),
    }


def _load_state_unlocked() -> Dict[str, Any]:
    """Read the budget state; a missing file is a fresh month, a CORRUPT one
    is over-budget. Month turnover resets the spend to 0 for comparisons."""
    try:
        raw = FUEL_STATE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"year_month": _current_month(), "spent_usd": 0.0}
    except Exception as exc:
        log.warning("fuel: budget state unreadable (%s) — treating as damaged", exc)
        return _damaged_state()
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        log.warning("fuel: budget state corrupt (%s) — treating as damaged", exc)
        return _damaged_state()
    if not isinstance(parsed, dict):
        log.warning("fuel: budget state has unexpected shape — treating as damaged")
        return _damaged_state()
    if parsed.get("year_month") != _current_month():
        # Month turned over: previous spend no longer counts.
        return {"year_month": _current_month(), "spent_usd": 0.0}
    spend = _validate_amount(parsed.get("spent_usd"))
    if spend is None:
        log.warning("fuel: budget state has invalid spend %r — treating as damaged",
                    parsed.get("spent_usd"))
        return _damaged_state()
    result: Dict[str, Any] = {"year_month": parsed["year_month"], "spent_usd": spend}
    # Carry the notification latch across reads: rebuilding the state dropped
    # it, so budget_notification_pending() could never observe its own marker
    # (and every writer silently erased it). Only this known field is kept.
    if parsed.get("notified_month"):
        result["notified_month"] = parsed["notified_month"]
    return result


def _persist_state_unlocked(state: Dict[str, Any]) -> bool:
    """Atomically write the budget state (temp file + fsync + os.replace).

    Returns False on failure and latches the paid-station lock (fail-closed):
    a spend we could not persist must not be treated as 'not spent'.
    """
    state_path = Path(str(FUEL_STATE))
    tmp_path = state_path.parent / (state_path.name + ".tmp")
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(state))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, state_path)
        global _persist_failed
        _persist_failed = False
        return True
    except Exception as exc:
        log.warning("fuel: persisting budget state failed (%s) — paid stations locked", exc)
        _latch_persist_failure()
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        return False


def reset_spend() -> dict:
    """Reset this month's counted spending to $0.00.

    The existing ledger is backed up next to itself as
    ``<FUEL_STATE>.bak-<YYYYmmdd-HHMMSS>`` before the zeros are written
    atomically through ``_persist_state_unlocked`` (so a damaged ledger is
    repaired and ``_persist_failed`` clears on success). The backup is
    best-effort: a failed copy is logged without values and does not abort.
    Returns ``{"ok": bool, "previous_usd": float|None, "spent_usd": 0.0}``.
    Never raises.
    """
    previous_usd: Optional[float] = None
    ok = False
    try:
        with _budget_lock():
            state_path = Path(str(FUEL_STATE))
            try:
                raw = state_path.read_text(encoding="utf-8")
                parsed = json.loads(raw)
                if (
                    isinstance(parsed, dict)
                    and parsed.get("year_month") == _current_month()
                ):
                    previous_usd = _validate_amount(parsed.get("spent_usd"))
            except FileNotFoundError:
                previous_usd = None
            except Exception:
                previous_usd = None  # corrupt or old ledger: no previous amount
            if state_path.exists():
                try:
                    backup = Path(
                        str(state_path)
                        + ".bak-"
                        + datetime.now().strftime("%Y%m%d-%H%M%S")
                    )
                    shutil.copy2(state_path, backup)
                except Exception as exc:
                    log.warning(
                        "fuel: backing up budget state before reset failed (%s)",
                        type(exc).__name__,
                    )
            ok = _persist_state_unlocked(
                {"year_month": _current_month(), "spent_usd": 0.0}
            )
    except Exception as exc:
        log.warning("fuel: reset failed (%s)", type(exc).__name__)
    return {"ok": bool(ok), "previous_usd": previous_usd, "spent_usd": 0.0}


def budget_exhausted() -> bool:
    """True when paid-fuel calls are blocked for this month (free stations
    unaffected).

    The current month's spend is always compared against the budget — a
    missing state file or a month turnover counts as 0 spent, so an explicit
    NEXUS_FUEL_BUDGET_USD=0 blocks paid calls from the very first request.
    Corrupt/unreadable state and invalid runtime budgets count as exhausted.
    """
    budget = _validate_amount(FUEL_BUDGET_USD) if not isinstance(FUEL_BUDGET_USD, bool) else None
    if budget is None:
        return True  # fail closed on invalid runtime budget
    try:
        with _budget_lock():
            state = _load_state_unlocked()
    except Exception as exc:
        log.warning("fuel: budget check failed (%s) — assuming exhausted", exc)
        return True
    return float(state.get("spent_usd", 0.0)) >= budget


def fuel_exhausted_info() -> dict:
    """Status for the user-facing notice (the maintainer's GO 07.09.: the user's agent
    tells them IN CHAT when the budget is reached — in the user's language,
    because the agent speaks it).

    Returns: {"exhausted": bool, "budget_usd": float, "spent_usd": float,
              "month": "YYYY-MM", "reset": "1st of next month"}
    Never raises — any error reports exhausted+zeros (fail-closed display).
    """
    budget = _validate_amount(FUEL_BUDGET_USD) if not isinstance(FUEL_BUDGET_USD, bool) else None
    if budget is None:
        budget = 0.0
    spent = 0.0
    try:
        with _budget_lock():
            state = _load_state_unlocked()
        spent = float(state.get("spent_usd", 0.0))
    except Exception as exc:
        log.warning("fuel: exhausted-info read failed (%s) — reporting exhausted", exc)
    # A corrupt ledger reads as inf; keep the reported value finite so the
    # JSON serializer never breaks — reported as 0, while budget_exhausted()
    # still flags the month as exhausted.
    if not math.isfinite(spent):
        spent = 0.0
    month = _current_month()
    return {
        "exhausted": budget_exhausted(),
        "budget_usd": round(budget, 2),
        "spent_usd": round(spent, 2),
        "month": month,
        "reset": "1st of next month",
    }


def _mark_budget_notified_unlocked() -> None:
    """Latch the notification marker assuming the caller HOLDS ``_budget_lock``.

    Split out so a read-check-write can happen atomically inside one lock
    acquisition (``_budget_lock`` opens a fresh fd and re-flocking it from the
    same process would deadlock, so it must not be entered twice).
    """
    state = _load_state_unlocked()
    if state.get("notified_month") != _current_month():
        state["notified_month"] = _current_month()
        _persist_state_unlocked(state)


def _mark_budget_notified() -> None:
    """Latch the one-shot 'budget reached' notification per month (a marker
    field in the fuel state; cleared automatically by month turnover)."""
    try:
        with _budget_lock():
            _mark_budget_notified_unlocked()
    except Exception as exc:
        log.warning("fuel: budget-notify marker failed: %s", exc)


def budget_notification_pending() -> bool:
    """True exactly once per month when the budget is freshly exhausted
    (drives the chat notice; free stations keep running regardless)."""
    if not budget_exhausted():
        return False
    already = True  # unreadable state → never spam
    try:
        # Read-check-write inside ONE lock hold: otherwise two concurrent
        # callers could both read "not yet notified" and both return True.
        with _budget_lock():
            state = _load_state_unlocked()
            already = state.get("notified_month") == _current_month()
            if not already:
                _mark_budget_notified_unlocked()
    except Exception as exc:
        log.warning("fuel: budget-notify marker failed: %s", exc)
        return False
    return not already


def reserve_budget(max_spend: Optional[float] = None) -> Optional[float]:
    """Reserve budget for ONE paid request under the shared lock.

    Returns the reserved (conservative) amount, or None when the reservation
    must be refused: budget spent, damaged state, failed persistence or a
    non-positive cap. The reservation is persisted immediately, so parallel
    processes cannot both spend the last free slot. Callers reconcile with
    commit_budget() (or release_budget() on abort).
    """
    cap = _validate_amount(MAX_PER_CALL_USD if max_spend is None else max_spend)
    if cap is None or cap <= 0.0:
        return None
    ceiling = _validate_amount(MAX_PER_CALL_USD)
    if ceiling is None or ceiling <= 0.0:
        return None
    cap = min(cap, ceiling)  # the configured per-call ceiling is a hard limit
    try:
        with _budget_lock():
            if _persist_failed:
                log.warning("fuel: budget persistence broken — paid calls locked")
                return None
            budget = _validate_amount(FUEL_BUDGET_USD) if not isinstance(FUEL_BUDGET_USD, bool) else None
            if budget is None:
                return None
            state = _load_state_unlocked()
            spent = float(state.get("spent_usd", 0.0))
            if not math.isfinite(spent) or spent < 0.0:
                return None  # damaged ledger
            remaining = budget - spent
            if remaining <= 0.0:
                log.info("fuel: monthly budget spent (%.4f/%.4f USD) — paid calls paused",
                         spent, budget)
                return None
            reserved = min(cap, remaining)
            if reserved <= 0.0:
                return None
            state["year_month"] = _current_month()
            state["spent_usd"] = spent + reserved
            if not _persist_state_unlocked(state):
                return None
            return reserved
    except Exception as exc:
        log.warning("fuel: budget reservation failed (%s) — refusing paid call", exc)
        _latch_persist_failure()
        return None


def commit_budget(reserved: Optional[float], actual: Optional[float]) -> None:
    """Reconcile a reservation with the real cost of the completed call.

    Unknown actual cost keeps the conservative reservation (never under-count).
    If the month turned over while the request was in flight, the real cost is
    recorded for the NEW month so the budget comparison still sees it.
    """
    actual_spend = _validate_amount(actual) if actual is not None else None
    if actual_spend is None:
        return  # keep the conservative reservation in place
    try:
        with _budget_lock():
            state = _load_state_unlocked()
            spent = float(state.get("spent_usd", 0.0))
            if state.get("year_month") != _current_month() \
                    or not math.isfinite(spent) or spent < 0.0:
                new_spent = actual_spend
            else:
                res = _validate_amount(reserved) if reserved is not None else None
                new_spent = max(spent - (res or 0.0), 0.0) + actual_spend
            state["year_month"] = _current_month()
            state["spent_usd"] = new_spent
            _persist_state_unlocked(state)
    except Exception as exc:
        log.warning("fuel: budget commit failed (%s) — paid stations locked", exc)
        _latch_persist_failure()


def release_budget(reserved: Optional[float]) -> None:
    """Give back a reservation whose paid call never happened.

    A failed release only over-counts spend (conservative direction), so it
    does not lock paid stations.
    """
    amount = _validate_amount(reserved) if reserved is not None else None
    if amount is None or amount <= 0.0:
        return
    try:
        with _budget_lock():
            state = _load_state_unlocked()
            spent = float(state.get("spent_usd", 0.0))
            if state.get("year_month") == _current_month() \
                    and math.isfinite(spent) and spent >= 0.0:
                state["spent_usd"] = max(spent - amount, 0.0)
                _persist_state_unlocked(state)
    except Exception as exc:
        log.warning("fuel: budget release failed (%s) — keeping reservation", exc)


def _budget_add(usd: float) -> None:
    """Legacy direct spend add (kept for tests/back-compat): locked, atomic,
    amount re-validated."""
    amount = _validate_amount(usd)
    if amount is None or amount <= 0.0:
        return
    try:
        with _budget_lock():
            state = _load_state_unlocked()
            spent = float(state.get("spent_usd", 0.0))
            if not math.isfinite(spent) or spent < 0.0:
                spent = 0.0
            state["year_month"] = _current_month()
            state["spent_usd"] = spent + amount
            _persist_state_unlocked(state)
    except Exception as exc:
        log.warning("fuel: budget add failed (%s)", exc)


class FuelUnavailableError(RuntimeError):
    """Raised by the dispatching generate function when no eligible station
    could serve the request at generation time. Callers must treat it like
    get_fuel() returning None: sleep and retry — never crash the daemon."""


class Station:
    """One fuel station: name + (probe, generate, cost_estimator)."""

    def __init__(self, name: str, probe: Callable[[], bool],
                 generate: Optional[Callable[[str], str]],
                 estimate: Optional[Callable[..., float]] = None,
                 paid: bool = False,
                 model: str = "",
                 flat: bool = False):
        self.name = name
        self.probe = probe
        self.generate = generate
        self.estimate = estimate
        self.paid = paid
        self.model = model
        self.flat = bool(flat)
        self.last_usage: Optional[Dict[str, Any]] = None  # provider usage of the last call


def _openai_compat_generate(base: str, key: str, model: str, prompt: str,
                            timeout: int = 120) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Minimal OpenAI-compatible /v1/chat/completions call (stations #2 and #3).

    Returns (text, usage) so the budget tracker can bill the provider-reported
    token usage (and OpenRouter's actual cost when present) instead of guessing.
    """
    body = json.dumps({"model": model, "temperature": 0.1,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions", data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    from nexus_memory.safe_http import open_url as _safe_open
    with _safe_open(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
        usage = data.get("usage")
        text = data["choices"][0]["message"]["content"] or ""
        return text, usage if isinstance(usage, dict) else None


def _token_count(*candidates: Any) -> Optional[float]:
    for value in candidates:
        parsed = _validate_amount(value)
        if parsed is not None:
            return parsed
    return None


def _model_prices(model: str) -> Dict[str, float]:
    key = (model or "").strip().lower()
    if key:
        for name, prices in MODEL_PRICES.items():
            if name.lower() == key:
                return prices
    return FALLBACK_MODEL_PRICE


def _estimate_cost(model: str, prompt: str, out: str,
                   usage: Optional[Dict[str, Any]] = None) -> float:
    """Cost of one paid call.

    Priority: OpenRouter's reported actual cost -> provider token usage at
    model-specific prices -> conservative char-based estimate (~4 chars/token).
    Unknown models use the expensive fallback price so the budget never
    under-counts.
    """
    prices = _model_prices(model)
    in_tok = out_tok = None
    if isinstance(usage, dict):
        # Actual cost reported by the API (OpenRouter: usage.cost, USD).
        for key in ("cost", "total_cost"):
            real = _validate_amount(usage.get(key))
            if real is not None and real > 0.0:
                return real
        in_tok = _token_count(usage.get("prompt_tokens"), usage.get("input_tokens"))
        out_tok = _token_count(usage.get("completion_tokens"), usage.get("output_tokens"))
    if in_tok is None:
        in_tok = max(len(prompt or "") // 4, 1)
    if out_tok is None:
        out_tok = max(len(out or "") // 4, 1)
    return (in_tok * prices["in"] + out_tok * prices["out"]) / 1_000_000


def _ollama_reachable(ollama_base: str, timeout: float = 5) -> bool:
    """Cheap HTTP pre-check against ``{ollama_base}/api/tags``.

    Fuel time and the status call ask the SAME question ("is local Ollama
    there?"), so they share one probe instead of drifting apart. Only the
    patience differs: the daemon can wait, the surface must answer fast.
    """
    try:
        req = urllib.request.Request(ollama_base + "/api/tags")
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except Exception:
        return False


def _fuel_from_nexus_config() -> Tuple[str, str, str, Optional[str]]:
    """``(base, key, model, error)`` from the Nexus config's ``fuel`` object.

    A missing file or a file without a fuel block is simply "no binding"
    (``error is None``). An unreadable/corrupt config is an explicit error:
    the caller must report it, never pretend there is no station. Values are
    never logged — only the field names and the failure kind.
    """
    try:
        raw = NEXUS_CONFIG_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "", "", "", None
    except Exception as exc:
        return "", "", "", f"config.json unreadable ({type(exc).__name__})"
    try:
        config = json.loads(raw)
    except Exception:
        return "", "", "", "config.json is not valid JSON"
    if not isinstance(config, dict):
        return "", "", "", "config.json is not a JSON object"
    fuel = config.get(FUEL_CONFIG_KEY)
    if fuel is None:
        return "", "", "", None
    if not isinstance(fuel, dict):
        return "", "", "", f"'{FUEL_CONFIG_KEY}' in config.json is not an object"
    values = [fuel.get(name) for name in ("base_url", "api_key", "model")]
    if any(value is not None and not isinstance(value, str) for value in values):
        return "", "", "", f"'{FUEL_CONFIG_KEY}' values in config.json must be strings"
    base, key, model = (value.strip() if value else "" for value in values)
    return base, key, model, None


def flat_rate_enabled() -> bool:
    """Effective flat state: the env var wins over the config file."""
    return _flat_rate_enabled()


def _flat_rate_enabled() -> bool:
    """True when the explicit custom station is on a flat-rate plan.

    Source 1 is NEXUS_FUEL_FLAT (1/true/yes/on or 0/false/no/off, case- and
    whitespace-insensitive); an explicit 0 always wins. Empty/unknown falls
    through to source 2: ``fuel.flat`` in the Nexus config, only when it is a
    real bool. Missing/corrupt config or anything else -> False. Never raises,
    never logs values.
    """
    try:
        env = os.environ.get("NEXUS_FUEL_FLAT", "").strip().lower()
        if env in ("1", "true", "yes", "on"):
            return True
        if env in ("0", "false", "no", "off"):
            return False
        try:
            raw = NEXUS_CONFIG_PATH.read_text(encoding="utf-8")
        except Exception:
            return False
        config = json.loads(raw)
        if not isinstance(config, dict):
            return False
        fuel = config.get(FUEL_CONFIG_KEY)
        if not isinstance(fuel, dict):
            return False
        flat = fuel.get("flat")
        return flat if isinstance(flat, bool) else False
    except Exception:
        return False


def _fuel_binding() -> Tuple[str, str, str, Optional[str]]:
    """The custom station's ``(base, key, model, error)``.

    The environment wins whenever it names a base OR a key (the historical
    behavior is kept exactly: a half env door is still no door). Only when the
    environment carries neither is the Nexus config consulted.
    """
    env_base = os.environ.get("NEXUS_FUEL_BASE", "")
    env_key = os.environ.get("NEXUS_FUEL_KEY", "")
    env_model = os.environ.get("NEXUS_FUEL_MODEL", "")
    if env_base or env_key:
        return env_base, env_key, env_model, None  # env wins, always
    return _fuel_from_nexus_config()


def build_chain(ollama_base: str, ollama_model: str,
                ollama_generate: Optional[Callable[[str], str]] = None) -> List[Station]:
    """Build the station list in cheapness order. Injected ollama_generate keeps
    tests mockable; production passes consolidation._ollama_generate."""
    stations: List[Station] = []

    # ── 1. local Ollama (free) ──────────────────────────────────────
    injected = ollama_generate is not None
    def _probe() -> bool:
        if injected:
            return True  # injected generate = trusted open station (test/embed mode)
        return _ollama_reachable(ollama_base)
    stations.append(Station(
        "ollama", _probe,
        ollama_generate or (lambda p: _default_ollama_generate(ollama_base, ollama_model, p)),
        paid=False, model=ollama_model))

    # ── 2/3. keyed stations, cheap-model-first, only if a key exists ─
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "")
    if openrouter_key:
        stations.append(_openai_compat_station(
            "openrouter", "https://openrouter.ai/api/v1", openrouter_key,
            os.environ.get("NEXUS_FUEL_MODEL_OPENROUTER", "openai/gpt-5.6-luna")))
    openai_key = os.environ.get("OPENAI_API_KEY", "")
    if openai_key:
        stations.append(_openai_compat_station(
            "openai", "https://api.openai.com/v1", openai_key,
            os.environ.get("NEXUS_FUEL_MODEL_OPENAI", "gpt-5.6-luna")))
    nous_key = os.environ.get("NOUS_API_KEY", "")
    if nous_key:
        stations.append(_openai_compat_station(
            "nous", "https://portal.nousresearch.com/v1", nous_key,
            os.environ.get("NEXUS_FUEL_MODEL_NOUS", "gpt-5.6-luna")))
    fuel_base, fuel_key, fuel_model, config_error = _fuel_binding()
    if config_error:
        # Honest, not silent: the station is missing because the config could
        # not be read. station_status() surfaces the same text to the surface.
        log.warning("fuel: %s — no custom station from the Nexus config",
                    config_error)
    if fuel_base and fuel_key:  # explicit station always wins its place (after ollama)
        stations.insert(1, _openai_compat_station(
            "custom", fuel_base, fuel_key, fuel_model or "gpt-5.6-luna",
            flat=_flat_rate_enabled()))
    return stations


def _openai_compat_station(name: str, base: str, key: str, model: str,
                           flat: bool = False) -> Station:
    # The probe is a cheap pre-check only: real availability is validated at
    # generation time by the dispatcher, which handles provider errors.
    station = Station(name, probe=lambda: True, generate=None,
                      estimate=None, paid=not flat, model=model,
                      flat=bool(flat))

    def _estimate(prompt: str, out: str, usage: Optional[Dict[str, Any]] = None) -> float:
        return _estimate_cost(station.model, prompt, out, usage)

    def _gen(prompt: str, _st: Station = station) -> str:
        result = _openai_compat_generate(base, key, _st.model, prompt)
        if isinstance(result, tuple) and len(result) == 2:
            text, usage = result
        else:  # legacy plain-string mocks / wrappers: no usage data
            text, usage = result, None
        _st.last_usage = usage if isinstance(usage, dict) else None
        return text

    station.estimate = _estimate
    station.generate = _gen
    return station


def _default_ollama_generate(base: str, model: str, prompt: str) -> str:
    body = json.dumps({"model": model, "prompt": prompt, "stream": False,
                       "options": {"temperature": 0.1}}).encode()
    req = urllib.request.Request(base + "/api/generate", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read()).get("response", "")


FUEL_TOGGLE_PATH = Path(os.environ.get(
    "NEXUS_FUEL_TOGGLE_FILE", os.path.expanduser("~/.nexus-memory/fuel_paid_enabled")))


def _ensure_toggle_default_on() -> None:  # noqa: D401 - kept as a no-op alias
    """Deprecated no-op. Paid stations are opt-IN now (catalog review 05.10.2026).

    This used to create the toggle file on first import, which silently turned
    paid fuel stations ON for every fresh install. Nothing may write user state
    as an import side effect, and a download must never start spending provider
    keys on its own. Kept as a named function so older callers keep importing
    cleanly; it intentionally does nothing.
    """
    return None


def _paid_enabled() -> bool:
    """Opt-IN gate for PAID stations. Paid stations are OFF unless enabled.

    Enable by either:
      * a dashboard toggle click (writes the toggle file), or
      * ``NEXUS_FUEL_PAID=1`` in the environment (headless setups).

    Disable explicitly with ``NEXUS_FUEL_PAID=0``, which always wins.

    Ollama (free, local or cloud) is never affected by this gate. Nothing here
    creates the toggle file: an untouched install stays closed, so a fresh
    download never starts spending the user's provider keys on its own.
    """
    env = os.environ.get("NEXUS_FUEL_PAID", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    return FUEL_TOGGLE_PATH.exists()


def _paid_station_allowed(station: Station) -> bool:
    """Budget + persistence + user-toggle gate, re-checked before every paid call."""
    if not _paid_enabled():
        log.info("fuel: user disabled paid stations (toggle off) — skipping %s",
                 station.name)
        return False
    if _persist_failed:
        log.warning("fuel: budget state persistence broken — paid station %s locked",
                    station.name)
        return False
    if budget_exhausted():
        log.info("fuel: budget exhausted — skipping paid station %s", station.name)
        return False
    return True


def _call_station(station: Station, prompt: str) -> str:
    """One generation with reservation + reconciliation (paid) or plain
    generation (free). Raises when the paid call cannot be afforded."""
    if not station.paid:
        station.last_usage = None
        gen = station.generate
        if gen is None:
            raise FuelUnavailableError(f"free station {station.name} has no generator")
        return gen(prompt)

    reserved = reserve_budget()
    if reserved is None:
        # Budget ran out between get_fuel() and this call — fail closed.
        raise FuelUnavailableError(
            f"budget reservation refused for paid station {station.name}")
    try:
        out = station.generate(prompt)
    except Exception:
        release_budget(reserved)
        raise
    estimate = None
    try:
        if station.estimate is not None:
            estimate = station.estimate(prompt, out, station.last_usage)
        else:
            estimate = _estimate_cost(station.model, prompt, out, station.last_usage)
    except Exception as exc:
        log.warning("fuel: cost estimate failed for %s (%s) — keeping reservation",
                    station.name, exc)
        estimate = None
    if estimate is None or not isinstance(estimate, (int, float)) \
            or not math.isfinite(float(estimate)) or estimate < 0.0:
        commit_budget(reserved, None)  # unknown cost: keep conservative reservation
    else:
        commit_budget(reserved, float(estimate))
    return out


def get_fuel(ollama_base: str, ollama_model: str,
             ollama_generate: Optional[Callable[[str], str]] = None
             ) -> Optional[Callable[[str], str]]:
    """Return a generate DISPATCHER from the cheapest currently-open station,
    or None when no station can serve right now. Never raises.

    Unlike a plain generator, the dispatcher re-probes stations and re-checks
    the budget AT GENERATION TIME, handles provider errors by moving on to
    the next eligible station, and raises FuelUnavailableError when a call
    cannot be served — callers treat that exactly like None (sleep + retry).
    """
    chain = build_chain(ollama_base, ollama_model, ollama_generate)
    if not chain:
        log.warning("fuel: no stations configured — daemon sleeps until next tick")
        return None

    def dispatch(prompt: str) -> str:
        failures: List[str] = []
        for station in chain:
            if station.paid and not _paid_station_allowed(station):
                failures.append(f"{station.name}: budget/persistence lock")
                continue
            try:
                if not station.probe():
                    failures.append(f"{station.name}: closed (probe failed)")
                    log.info("fuel: station %s closed (probe failed)", station.name)
                    continue
            except Exception as exc:
                failures.append(f"{station.name}: probe error: {exc}")
                log.info("fuel: station %s probe error: %s", station.name, exc)
                continue
            try:
                out = _call_station(station, prompt)
            except FuelUnavailableError as exc:
                failures.append(f"{station.name}: {exc}")
                continue
            except Exception as exc:
                # Provider failed AT GENERATION TIME (auth, missing model,
                # dead endpoint) — try the next eligible station instead of
                # returning a broken generator.
                failures.append(f"{station.name}: generate error: {exc}")
                log.info("fuel: station %s failed at generation: %s", station.name, exc)
                continue
            log.info("fuel: used station %s", station.name)
            return out
        log.warning("fuel: all stations failed at generation (%s) — daemon sleeps",
                    "; ".join(failures) or "no stations")
        raise FuelUnavailableError("; ".join(failures) or "no fuel station available")

    # Pre-flight: keep the historical None contract when nothing is even
    # reachable right now (the dispatcher still re-checks everything per call).
    for station in chain:
        if station.paid and not _paid_station_allowed(station):
            continue
        try:
            if station.probe():
                return dispatch
        except Exception:
            continue
    log.warning("fuel: all stations closed — daemon sleeps until next tick")
    return None


def station_status(ollama_base: Optional[str] = None,
                   probe: Optional[Callable[[str], bool]] = None) -> Dict[str, Any]:
    """Which station the chain would take RIGHT NOW — and is that name verified?

    The doors of this chain were never explained anywhere, and the surface that
    showed them could not be trusted: the dashboard's fuel tile answered from a
    hard-coded default model plus a guess at the provider, so a user with
    neither Ollama nor a key saw a model he could never reach (defect of
    12.10.2026, same family as the embedding tile: a name that is not the
    truth). The truth about the chain belongs in the chain — this is the ONE
    source the surface reads, so the setup/status path never rebuilds the
    chain from its own guess.

    Stations are listed in the order the chain tries them (cheapness order,
    see build_chain): local Ollama first, then the explicit
    ``NEXUS_FUEL_BASE``+``NEXUS_FUEL_KEY`` station (environment first, else the
    ``fuel`` block in ``~/.nexus-memory/config.json``), then the keyed stations
    OpenRouter / OpenAI / Nous. Only Ollama is checkable up front; a key
    station is verified at call time, so it is at most "ready", never "open".

    ``probe``: optional ``callable(name) -> bool`` replacing the real Ollama
    probe (tests). Without it, ``{ollama_base}/api/tags`` is touched, timeout
    2 s.

    BLOCKING (HTTP probe, chain build) — callers MUST run this through
    ``asyncio.to_thread``; doing it inside the event loop stalls every endpoint
    (outage of 12.10.). Never raises: a broken chain reports the honest zero
    case (no station, empty model name) rather than a guessed name.
    """
    out: Dict[str, Any] = {
        "enabled": True,          # user switch (_paid_enabled()); paid = opt-IN
        "open_station": None,     # first station PROVEN open (only Ollama is)
        "next_station": None,     # what the chain would take here and now
        "model": "",              # "" when no station is there -> no name at all
        "provider": "",
        "verified": False,
        "stations": [],
        "config_error": "",       # honest reason when config.json is unusable
    }
    try:
        out["enabled"] = _paid_enabled()
    except Exception:
        pass  # switch unreadable -> keep the default ON (as before)

    # A broken Nexus config must be NAMED, not silently swallowed: otherwise a
    # user who saved a model sees the same dead tile as someone who saved none.
    try:
        out["config_error"] = _fuel_binding()[3] or ""
    except Exception:
        pass

    base = ollama_base or os.environ.get("NEXUS_OLLAMA_BASE", "http://127.0.0.1:11434")

    # ONE standard for the model name: consolidation.resolve_consolidation_model()
    # is the SAME resolver the daemon uses, so the tile can only show the name
    # the call would really use — and "" when nothing is configured (no guessed
    # name, no second copy of a default string here or in the surface).
    try:
        from nexus_memory.consolidation import resolve_consolidation_model
        model = resolve_consolidation_model()
    except Exception:
        model = os.environ.get("NEXUS_CONSOLIDATION_MODEL", "")

    if probe is None:
        def probe(_name: str) -> bool:
            """Real Ollama probe — blocks up to 2 s, so only via to_thread."""
            return _ollama_reachable(base, timeout=2)

    try:
        chain = build_chain(base, model)
    except Exception as exc:
        log.warning("fuel: station_status could not build the chain: %s", exc)
        return out

    stations: List[Dict[str, Any]] = []
    for station in chain:
        # Only Ollama is checkable (HTTP). Key stations are verified on the
        # real call — until then "bereit", never "offen". "kein_schluessel"
        # cannot arise from build_chain: a station without a key is not built
        # in the first place (the key IS the door handle).
        if station.name == "ollama":
            try:
                offen = bool(probe(station.name))
            except Exception as exc:
                log.debug("fuel: station_status probe(%s) failed: %s", station.name, exc)
                offen = False
            state = "offen" if offen else "zu"
        elif station.paid or getattr(station, "flat", False):
            state = "bereit"
        else:
            state = "zu"
        stations.append({
            "name": station.name,
            "model": station.model,
            "paid": bool(station.paid),
            "flat": bool(getattr(station, "flat", False)),
            "state": state,
        })
    out["stations"] = stations

    for entry in stations:
        if out["open_station"] is None and entry["state"] == "offen":
            out["open_station"] = entry["name"]
        if out["next_station"] is None and entry["state"] in ("offen", "bereit"):
            out["next_station"] = entry["name"]
    if out["next_station"] is not None:
        nxt = next(e for e in stations if e["name"] == out["next_station"])
        out["model"] = nxt["model"]
        out["provider"] = nxt["name"]
    # "verified" means the displayed name is PROVEN reachable, not merely
    # expected. Only then may the surface state it as a fact.
    out["verified"] = (out["next_station"] is not None
                       and out["next_station"] == out["open_station"])
    return out

# Paid stations are opt-IN: nothing is written to the user's home at import
# time (see _ensure_toggle_default_on, now a deliberate no-op).
