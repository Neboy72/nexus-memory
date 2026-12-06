#!/usr/bin/env python3
"""Den Messplatz aus einer unveraenderlichen Quelle neu aufbauen.

Warum: Ein Rücksetzen, das von der LEBENDEN Sammlung kopiert, kopiert einen
bewegten Zustand — zwei Messungen mit "gleichem" Ausgangslage sind dann nicht
vergleichbar (Befund 28.11.2026: 46 von 46 Fragen abweichend). Deshalb:

    nexus_hf_master   einmal aus nexus_hf gefuellt, danach NIE beschrieben
    nexus_hf_test     wird fuer jede Messung aus dem Master neu aufgebaut

Aufruf:
    python3 tools/testfeld_reset.py --build-master   # einmalig: Master anlegen
    python3 tools/testfeld_reset.py --reset          # Messplatz neu aufbauen
    python3 tools/testfeld_reset.py                  # nur den Zustand zeigen

Ohne --build-master und ohne --reset wird nur gelesen. Der Master wird nie
ueberschrieben: existiert er, bricht --build-master ab.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

DEFAULT_QDRANT = "http://127.0.0.1:6333"
DEFAULT_SOURCE = "nexus_hf"
DEFAULT_MASTER = "nexus_hf_master"
DEFAULT_BENCH = "nexus_hf_test"
BATCH = 128


def _request(method: str, url: str, body: dict | None = None,
             timeout: float = 120.0) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError("HTTP %s bei %s %s: %s"
                           % (exc.code, method, url, exc.read()[:200]))
    return json.loads(raw) if raw.strip() else {}


def collections(base: str) -> list:
    return [c["name"] for c in
            _request("GET", base + "/collections")["result"]["collections"]]


def collection_info(base: str, name: str) -> dict:
    return _request("GET", base + "/collections/%s" % name)["result"]


def point_count(base: str, name: str) -> int:
    out = _request("POST", base + "/collections/%s/points/count" % name,
                   {"exact": True})
    return int(out["result"]["count"])


def vector_config(info: dict) -> dict:
    """Die Vektorkonfiguration, so wie sie zum Anlegen gebraucht wird."""
    params = (info.get("config") or {}).get("params") or {}
    vectors = params.get("vectors") or {}
    # Benannte Vektoren kommen als {name: {size, distance, ...}}, unbenannte
    # als {size, distance, ...}. Beides muss beim Anlegen wieder so aussehen.
    if vectors and all(isinstance(v, dict) and "size" in v for v in vectors.values()):
        return {name: {k: v[k] for k in ("size", "distance") if k in v}
                for name, v in vectors.items()}
    return {k: vectors[k] for k in ("size", "distance") if k in vectors}


def copy_points(base: str, source: str, target: str, limit: int = 0) -> int:
    """Scrollt die Quelle und schreibt sie ins Ziel — Payload und Vektoren."""
    kopiert = 0
    offset = None
    while True:
        body = {"limit": BATCH, "with_payload": True, "with_vector": True}
        if offset is not None:
            body["offset"] = offset
        result = _request("POST", base + "/collections/%s/points/scroll" % source,
                          body)["result"]
        points = result.get("points") or []
        if points:
            _request("PUT", base + "/collections/%s/points?wait=true" % target,
                     {"points": points}, timeout=300)
            kopiert += len(points)
            if kopiert % (BATCH * 20) == 0:
                print("  ... %d Punkte kopiert" % kopiert, flush=True)
        offset = result.get("next_page_offset")
        if not offset or not points or (limit and kopiert >= limit):
            break
    return kopiert


def build_master(base: str, source: str, master: str) -> int:
    vorhanden = collections(base)
    if master in vorhanden:
        print("FEHLER: %s existiert schon — der Master wird NIE ueberschrieben."
              % master, file=sys.stderr)
        return 1
    if source not in vorhanden:
        print("FEHLER: Quelle %s fehlt." % source, file=sys.stderr)
        return 1
    info = collection_info(base, source)
    vectors = vector_config(info)
    print("Lege %s an (aus %s: %s Punkte) ..." % (master, source,
                                                 info.get("points_count")))
    _request("PUT", base + "/collections/%s" % master,
             {"vectors": vectors}, timeout=300)
    kopiert = copy_points(base, source, master)
    ist = point_count(base, master)
    print("Master: %d Punkte kopiert, %d gezaehlt" % (kopiert, ist))
    if ist != kopiert:
        print("FEHLER: Zaehlung weicht ab.", file=sys.stderr)
        return 1
    return 0


def reset_bench(base: str, master: str, bench: str) -> int:
    vorhanden = collections(base)
    if master not in vorhanden:
        print("FEHLER: %s fehlt — erst --build-master." % master, file=sys.stderr)
        return 1
    info = collection_info(base, master)
    vectors = vector_config(info)
    if bench in vorhanden:
        print("Loesche %s ..." % bench)
        _request("DELETE", base + "/collections/%s" % bench, timeout=300)
    print("Baue %s aus %s neu auf ..." % (bench, master))
    _request("PUT", base + "/collections/%s" % bench, {"vectors": vectors},
             timeout=300)
    kopiert = copy_points(base, master, bench)
    soll, ist = point_count(base, master), point_count(base, bench)
    print("Messplatz: %d Punkte kopiert, gezaehlt %d (Master: %d)"
          % (kopiert, ist, soll))
    if ist != soll:
        print("FEHLER: Messplatz und Master stimmen nicht ueberein.", file=sys.stderr)
        return 1
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Messplatz aus dem Master neu aufbauen.")
    ap.add_argument("--qdrant", default=DEFAULT_QDRANT)
    ap.add_argument("--source", default=DEFAULT_SOURCE)
    ap.add_argument("--master", default=DEFAULT_MASTER)
    ap.add_argument("--bench", default=DEFAULT_BENCH)
    ap.add_argument("--build-master", action="store_true",
                    help="Master einmalig aus der Quelle anlegen (nie ueberschreiben)")
    ap.add_argument("--reset", action="store_true",
                    help="Messplatz aus dem Master neu aufbauen")
    ap.add_argument("--limit", type=int, default=0,
                    help="nur so viele Punkte kopieren (Probelauf)")
    args = ap.parse_args(argv)
    base = args.qdrant.rstrip("/")

    try:
        vorhanden = collections(base)
    except Exception as exc:
        print("FEHLER: Qdrant %s nicht erreichbar: %s" % (base, exc), file=sys.stderr)
        return 1

    print("Qdrant              : %s" % base)
    for name in (args.source, args.master, args.bench):
        if name in vorhanden:
            print("  %-18s %7d Punkte" % (name, point_count(base, name)))
        else:
            print("  %-18s fehlt" % name)

    if args.build_master:
        rc = build_master(base, args.source, args.master)
        if rc:
            return rc
    if args.reset:
        return reset_bench(base, args.master, args.bench)
    if not (args.build_master or args.reset):
        print("\nNur gelesen. Mit --build-master den Master anlegen, mit --reset "
              "den Messplatz neu aufbauen.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
