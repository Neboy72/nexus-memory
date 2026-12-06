#!/bin/sh
# Installiert das Release-Gate als .git/hooks/pre-push — ohne einen schon
# vorhandenen Haken zu ersetzen. .git/hooks ist nicht versioniert; deshalb
# liegt der Haken im Repo (tools/hooks/pre-push) und wird von hier aus
# eingehaengt. Nach einem Neu-Klonen: dieses Skript einmal ausfuehren.
#
# Was passiert:
#   1. Ein vorhandener, fremder pre-push wandert nach .git/hooks/pre-push.local
#      und laeuft weiter — zuerst, mit denselben Argumenten und derselben
#      Eingabe. In diesem Repo ist das die Sperre gegen den alten Verlauf.
#   2. .git/hooks/pre-push wird ein kleiner Verteiler: lokaler Haken, dann
#      tools/hooks/pre-push.
#
# Wiederholbar: ein zweiter Lauf schreibt nur den Verteiler neu.
set -eu

repo=$(git rev-parse --show-toplevel 2>/dev/null) || {
  echo "FEHLER: kein Git-Repo." >&2; exit 1; }
hookdir="$repo/.git/hooks"
src="$repo/tools/hooks/pre-push"
target="$hookdir/pre-push"
local="$hookdir/pre-push.local"

[ -f "$src" ] || { echo "FEHLER: $src fehlt." >&2; exit 1; }
mkdir -p "$hookdir"
chmod +x "$src"

if [ -f "$target" ] && ! grep -q 'installiert von tools/hooks/install.sh' "$target" 2>/dev/null; then
  if [ -f "$local" ]; then
    echo "FEHLER: $target ist ein fremder Haken und $local existiert schon." >&2
    echo "        Bitte von Hand entscheiden, welcher erhalten bleibt." >&2
    exit 1
  fi
  mv "$target" "$local"
  echo "Vorhandener Haken gesichert: $local"
  echo "  (laeuft weiter, zuerst, mit denselben Argumenten)"
fi

cat > "$target" <<'DISPATCHER'
#!/bin/sh
# Verteiler — installiert von tools/hooks/install.sh
# Reihenfolge: vorhandener lokaler Haken (pre-push.local), dann das
# Release-Gate aus dem Repo. Die Refs-Eingabe wird fuer beide zwischen-
# gespeichert, sonst saehe der zweite Haken nichts.
set -u
root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
tmp=$(mktemp 2>/dev/null) || tmp="${TMPDIR:-/tmp}/pre-push.$$"
cat > "$tmp"
rc=0
if [ -x "$root/.git/hooks/pre-push.local" ]; then
  "$root/.git/hooks/pre-push.local" "$@" < "$tmp" || rc=$?
fi
if [ "$rc" -eq 0 ] && [ -x "$root/tools/hooks/pre-push" ]; then
  "$root/tools/hooks/pre-push" "$@" < "$tmp" || rc=$?
fi
rm -f "$tmp"
exit "$rc"
DISPATCHER
chmod +x "$target"

echo "Installiert: $target"
if [ -f "$local" ]; then
  echo "  lokaler Haken : $local (zuerst)"
fi
echo "  Release-Gate  : $src"
echo "Pruefen: sh -n \"$target\" && sh -n \"$src\""
