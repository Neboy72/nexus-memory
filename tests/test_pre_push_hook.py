"""Tests fuer das Pre-Push-Release-Gate (``tools/hooks/pre-push``).

Der Haken blockiert einen Push, solange die Version auf ``origin/main`` nicht
vollstaendig veroeffentlicht ist. Diese Datei prueft die Regeln aus dem
Auftrag, jede mit einem echten Aufruf des Hakens in einem Temp-Repo:

  1. Katalog + ClawHub fehlen  -> blockt (exit 1) und nennt die FEHLT-Zeilen
  2. alles ausgeliefert        -> laesst durch (exit 0), schweigt
  3. Pruefer nicht messbar (2) -> laesst durch, warnt deutlich
  4. Prueferdatei fehlt        -> laesst durch, warnt deutlich
  5. Version auf origin/main nicht lesbar -> laesst durch, warnt
  6. gelesen wird origin/main, nicht der Arbeitsbaum
  7. "Source Commit" allein blockt NICHT (Vergleich gegen HEAD, kein Riegel)
  8. unbekannte FEHLT-Zeile blockt (im Zweifel halten)
  9. "Scan-Urteil: malicious" blockt
 10. der Installer legt einen vorhandenen Haken beiseite und ruft beide auf
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "tools" / "hooks" / "pre-push"
INSTALLER = ROOT / "tools" / "hooks" / "install.sh"


def _git(args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, check=True)


@pytest.fixture()
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(["init", "-q", "-b", "main"], path)
    _git(["config", "user.email", "test@example.invalid"], path)
    _git(["config", "user.name", "Test"], path)
    return path


def _set_origin_main(repo, version):
    """origin/main auf eine Version setzen — ohne Netz, nur ein Ref."""
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "nexus-memory"\nversion = "%s"\n' % version,
        encoding="utf-8")
    _git(["add", "-A"], repo)
    _git(["commit", "-qm", "version %s" % version], repo)
    head = _git(["rev-parse", "HEAD"], repo).stdout.strip()
    _git(["update-ref", "refs/remotes/origin/main", head], repo)
    return head


def _stub(tmp_path, name, body):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run(repo, checker=None, verbose=False, env_extra=None, eingabe=""):
    """Ruft den Haken ueber `sh` auf.

    Windows kann ein Shell-Skript nicht direkt starten — der Aufruf endet mit
    ``OSError [WinError 193]`` (im CI am 06.12.2026 aufgefallen, Linux war gruen).
    """
    env = dict(os.environ)
    env["NEXUS_PYTHON"] = sys.executable
    # Diese Datei prueft das Release-Gate. Die Privat-Stufe wird hier gezielt
    # ausgeschaltet, damit die Tests nicht am privaten Gedaechtnis des Rechners
    # haengen, auf dem sie laufen; eigene Tests dafuer stehen am Dateiende.
    env["NEXUS_PRIVAT_ABGLEICH"] = "0"
    if checker is not None:
        env["NEXUS_RELEASE_CHECK"] = str(checker)
    if verbose:
        env["NEXUS_PREPUSH_VERBOSE"] = "1"
    env.update(env_extra or {})
    return subprocess.run(["sh", str(HOOK)], cwd=str(repo), input=eingabe,
                          capture_output=True, text=True, env=env)


BLOCKING_STUB = '''import sys
print("  FEHLT: Katalog / Genau ein Katalog-PR auf 0.22.79 — keiner; offene Nexus-Katalog-PRs: keine")
print("  FEHLT: ClawHub / Latest — 1.22.77 (erwartet 1.22.79)")
print("GESAMTURTEIL: NICHT FERTIG (2 FEHLT)")
sys.exit(1)
'''

OK_STUB = "import sys\nsys.exit(0)\n"

SKIP_STUB = '''import sys
print("NICHT PRUEFBAR: Katalog / Offene Katalog-PRs — gh: no network")
sys.exit(2)
'''


# ── 1. der Block ──────────────────────────────────────────────────────────

def test_blocks_when_catalog_and_clawhub_are_missing(repo, tmp_path):
    _set_origin_main(repo, "0.22.79")
    stub = _stub(tmp_path, "block.py", BLOCKING_STUB)

    result = _run(repo, checker=stub)

    assert result.returncode == 1, result.stderr
    err = result.stderr
    assert "BLOCKIERT" in err and "0.22.79" in err, err
    assert "FEHLT: Katalog / Genau ein Katalog-PR auf 0.22.79" in err, err
    assert "FEHLT: ClawHub / Latest" in err, err
    # der Satz, was zu tun ist, nennt beide Ziele mit der richtigen Fassung
    assert "Katalog-PR auf 0.22.79" in err, err
    assert "ClawHub auf 1.22.79 mit Source Ref v0.22.79" in err, err


def test_block_names_the_version_after_the_patch_number(repo, tmp_path):
    _set_origin_main(repo, "0.23.4")
    stub = _stub(tmp_path, "block2.py",
                 'import sys\nprint("  FEHLT: ClawHub / Latest — 1.22.77")\nsys.exit(1)\n')
    result = _run(repo, checker=stub)
    assert result.returncode == 1
    assert "ClawHub auf 1.22.4" in result.stderr, result.stderr


# ── 2. durchlassen, wenn alles draussen ist ───────────────────────────────

def test_passes_silently_when_everything_is_released(repo, tmp_path):
    _set_origin_main(repo, "0.22.79")
    stub = _stub(tmp_path, "ok.py", OK_STUB)
    result = _run(repo, checker=stub)
    assert result.returncode == 0
    assert result.stderr.strip() == "", result.stderr


def test_verbose_says_ok(repo, tmp_path):
    _set_origin_main(repo, "0.22.79")
    stub = _stub(tmp_path, "ok2.py", OK_STUB)
    result = _run(repo, checker=stub, verbose=True)
    assert result.returncode == 0
    assert "OK: 0.22.79" in result.stderr, result.stderr


# ── 3./4./5. nicht messbar -> durch, aber laut ────────────────────────────

def test_passes_with_warning_when_the_checker_cannot_measure(repo, tmp_path):
    _set_origin_main(repo, "0.22.79")
    stub = _stub(tmp_path, "skip.py", SKIP_STUB)
    result = _run(repo, checker=stub)
    assert result.returncode == 0, result.stderr
    assert "WARNUNG" in result.stderr and "nicht messen" in result.stderr
    assert "gh: no network" in result.stderr


def test_passes_with_warning_when_the_checker_file_is_missing(repo, tmp_path):
    _set_origin_main(repo, "0.22.79")
    result = _run(repo, checker=tmp_path / "gibt-es-nicht.py")
    assert result.returncode == 0, result.stderr
    assert "WARNUNG" in result.stderr and "nicht gefunden" in result.stderr


def test_passes_with_warning_when_the_version_is_unreadable(repo, tmp_path):
    # kein origin/main -> Version unbekannt
    (repo / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    _git(["add", "-A"], repo)
    _git(["commit", "-qm", "ohne version"], repo)
    stub = _stub(tmp_path, "ok3.py", OK_STUB)
    result = _run(repo, checker=stub)
    assert result.returncode == 0, result.stderr
    assert "WARNUNG" in result.stderr and "origin/main" in result.stderr


# ── 6. origin/main, nicht der Arbeitsbaum ─────────────────────────────────

def test_reads_the_version_from_origin_main_not_the_worktree(repo, tmp_path):
    _set_origin_main(repo, "0.22.79")
    # Arbeitsbaum steht schon auf der naechsten Version
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "nexus-memory"\nversion = "0.22.80"\n', encoding="utf-8")
    _git(["add", "-A"], repo)
    _git(["commit", "-qm", "next"], repo)
    stub = _stub(tmp_path, "echo.py",
                 'import sys\nprint("  FEHLT: Katalog / X — keiner")\n'
                 'print("VERSION=" + sys.argv[1])\nsys.exit(1)\n')
    result = _run(repo, checker=stub)
    assert result.returncode == 1
    assert "BLOCKIERT: 0.22.79" in result.stderr, result.stderr
    assert "0.22.80" not in result.stderr, "der Arbeitsbaum darf nicht zaehlen"


# ── 7. die eine Zeile, die kein Riegel ist ────────────────────────────────

def test_source_commit_blocks(repo, tmp_path):
    """Seit der Pruefer gegen den Tag v<version> misst, ist die Zeile ein
    echter Riegel — vorher war sie ein Hinweis, weil sie gegen HEAD verglich."""
    _set_origin_main(repo, "0.22.79")
    stub = _stub(tmp_path, "commit.py",
                 'import sys\n'
                 'print("  FEHLT: ClawHub / Source Commit — 3dc12427c8bc (Tag v0.22.79 zeigt auf 018092e3cdda)")\n'
                 'sys.exit(1)\n')
    result = _run(repo, checker=stub)
    assert result.returncode == 1, result.stderr
    assert "FEHLT: ClawHub / Source Commit" in result.stderr
    assert "Hinweis" not in result.stderr


def test_source_commit_does_not_hide_a_real_blocker(repo, tmp_path):
    _set_origin_main(repo, "0.22.79")
    stub = _stub(tmp_path, "both.py",
                 'import sys\n'
                 'print("  FEHLT: ClawHub / Source Commit — 3dc12427c8bc (Tag v0.22.79 zeigt auf 0180)")\n'
                 'print("  FEHLT: ClawHub / Latest — 1.22.77")\n'
                 'sys.exit(1)\n')
    result = _run(repo, checker=stub)
    assert result.returncode == 1
    assert "FEHLT: ClawHub / Latest" in result.stderr
    assert "FEHLT: ClawHub / Source Commit" in result.stderr


# ── 8./9. im Zweifel halten ───────────────────────────────────────────────

def test_an_unknown_fehl_line_blocks(repo, tmp_path):
    _set_origin_main(repo, "0.22.79")
    stub = _stub(tmp_path, "unknown.py",
                 'import sys\nprint("  FEHLT: Irgendwas / Neues — kaputt")\nsys.exit(1)\n')
    result = _run(repo, checker=stub)
    assert result.returncode == 1, result.stderr
    assert "Irgendwas / Neues" in result.stderr


def test_a_malicious_scan_blocks(repo, tmp_path):
    _set_origin_main(repo, "0.22.79")
    stub = _stub(tmp_path, "mal.py",
                 'import sys\nprint("  FEHLT: ClawHub / Scan-Urteil — malicious")\nsys.exit(1)\n')
    result = _run(repo, checker=stub)
    assert result.returncode == 1, result.stderr
    assert "Scan-Urteil" in result.stderr


# ── 10. der Installer ─────────────────────────────────────────────────────

def test_installer_keeps_an_existing_hook_and_runs_both(repo, tmp_path):
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    legacy = hooks / "pre-push"
    legacy.write_text("#!/bin/sh\necho legacy >> \"$(git rev-parse --show-toplevel)/legacy.ran\"\n",
                      encoding="utf-8")
    legacy.chmod(0o755)

    (repo / "tools" / "hooks").mkdir(parents=True)
    (repo / "tools" / "hooks" / "pre-push").write_text(
        HOOK.read_text(encoding="utf-8"), encoding="utf-8")
    (repo / "tools" / "hooks" / "pre-push").chmod(0o755)
    _set_origin_main(repo, "0.22.79")
    stub = _stub(tmp_path, "ok4.py", OK_STUB)

    result = subprocess.run(["sh", str(INSTALLER)], cwd=str(repo),
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (hooks / "pre-push.local").exists(), "der alte Haken darf nicht verschwinden"
    installed = (hooks / "pre-push").read_text(encoding="utf-8")
    assert "installiert von tools/hooks/install.sh" in installed

    env = dict(os.environ)
    env["NEXUS_PYTHON"] = sys.executable
    env["NEXUS_RELEASE_CHECK"] = str(stub)
    # Der Privat-Abgleich gehoert zum Haken, haengt aber am Gedaechtnis des
    # Rechners. Hier laeuft ein Stub, der durchlaesst — sonst waere der Test auf
    # jeder Maschine ohne ~/.hermes rot (am 06.12. im CI aufgefallen).
    privat_ok = _stub(tmp_path, "privat_ok.py", PRIVAT_OK_STUB)
    env["NEXUS_PRIVAT_ABGLEICH"] = "1"
    env["NEXUS_PRIVAT_PRUEFER"] = str(privat_ok)
    run = subprocess.run(["sh", str(hooks / "pre-push"), "origin", "http://example.invalid"],
                         cwd=str(repo), input="refs/heads/main abc refs/heads/main def\n",
                         capture_output=True, text=True, env=env)
    assert run.returncode == 0, run.stderr
    assert (repo / "legacy.ran").exists(), "der alte Haken muss weiterlaufen"


def test_installer_writes_a_runnable_dispatcher(repo, tmp_path):
    (repo / "tools" / "hooks").mkdir(parents=True)
    (repo / "tools" / "hooks" / "pre-push").write_text(
        HOOK.read_text(encoding="utf-8"), encoding="utf-8")
    _set_origin_main(repo, "0.22.79")
    assert subprocess.run(["sh", str(INSTALLER)], cwd=str(repo),
                          capture_output=True).returncode == 0
    installed = repo / ".git" / "hooks" / "pre-push"
    assert os.access(installed, os.X_OK)
    assert subprocess.run(["sh", "-n", str(installed)]).returncode == 0


# ── Privat-Abgleich (Nebo, Regel Nr. 1, 06.12.2026) ────────────────────────

PRIVAT_BLOCK_STUB = '''import sys
print("PRIVAT-ABGLEICH | BLOCKIERT — das darf so nicht raus:", file=sys.stderr)
print("  commit x: Wortfolge steht im Gedaechtnis", file=sys.stderr)
sys.exit(1)
'''

PRIVAT_OK_STUB = "import sys\nsys.exit(0)\n"


def _privat_umgebung(tmp_path, pruefer):
    return {"NEXUS_PRIVAT_ABGLEICH": "1", "NEXUS_PRIVAT_PRUEFER": str(pruefer)}


def _push_zeile(repo):
    """Eine Commit mehr als origin/main, dazu die Refs-Zeile wie von git geliefert."""
    (repo / "neu.txt").write_text("inhalt\n", encoding="utf-8")
    _git(["add", "-A"], repo)
    _git(["commit", "-qm", "neu"], repo)
    head = _git(["rev-parse", "HEAD"], repo).stdout.strip()
    basis = _git(["rev-parse", "refs/remotes/origin/main"], repo).stdout.strip()
    return "refs/heads/main %s refs/heads/main %s\n" % (head, basis)


def test_privat_abgleich_blockt_den_push(repo, tmp_path):
    """Anschlag des Privat-Abgleichs haelt den Push auf — vor dem Release-Gate."""
    _set_origin_main(repo, "0.22.79")
    zeile = _push_zeile(repo)
    ok = _stub(tmp_path, "ok.py", OK_STUB)
    block = _stub(tmp_path, "privat.py", PRIVAT_BLOCK_STUB)

    result = _run(repo, checker=ok, env_extra=_privat_umgebung(tmp_path, block),
                  eingabe=zeile)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "privates Material" in result.stderr


def test_privat_abgleich_laesst_sauberen_push_durch(repo, tmp_path):
    _set_origin_main(repo, "0.22.79")
    zeile = _push_zeile(repo)
    ok = _stub(tmp_path, "ok.py", OK_STUB)
    sauber = _stub(tmp_path, "sauber.py", PRIVAT_OK_STUB)

    result = _run(repo, checker=ok, env_extra=_privat_umgebung(tmp_path, sauber),
                  eingabe=zeile)

    assert result.returncode == 0, result.stderr


def test_fehlender_privat_pruefer_blockt_fail_closed(repo, tmp_path):
    """Ohne Pruefer geht nichts raus: eine blinde Pruefung ist keine Freigabe."""
    _set_origin_main(repo, "0.22.79")
    ok = _stub(tmp_path, "ok.py", OK_STUB)

    result = _run(repo, checker=ok,
                  env_extra={"NEXUS_PRIVAT_ABGLEICH": "1",
                             "NEXUS_PRIVAT_PRUEFER": str(tmp_path / "gibtsnicht.py")})

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Privat-Abgleich fehlt" in result.stderr
