#!/usr/bin/env python3
"""Nachtragen der Betragsfelder fuer Paperless-Belege in Qdrant.

Neue Belege kommen nachts vom Paperless-Sync (``source=paperless``) ohne
Betrag und ohne Menge. Dieses Skript liest den gespeicherten Text und setzt
``amount``, ``amount_currency``, ``amount_label``, ``amount_conf`` sowie
``quantity`` und ``quantity_unit`` — ohne neu einzubetten und ohne Modell.
Es schreibt nur Felder, die sich aendern, und laesst Punkte in Ruhe, die
schon die aktuelle Extraktionsversion tragen (``amounts_extract_v``).

Aufruf (aus dem Repo, mit der Umgebung des Dienstes):
    python tools/nexus_doc_amounts_backfill.py
    NEXUS_QDRANT_URL=... NEXUS_COLLECTION=... python tools/nexus_doc_amounts_backfill.py

Gedacht fuer einen systemd-Timer kurz nach dem Paperless-Sync. Ein Lauf
ueber rund 2.700 Belege dauert wenige Sekunden, weil nur Payload-Felder
geschrieben werden.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

from nexus_memory.document_amounts import VERSION, enrich_payload

QDRANT = (os.environ.get("NEXUS_QDRANT_URL") or "http://127.0.0.1:6333").rstrip("/")
COLLECTION = os.environ.get("NEXUS_COLLECTION", "nexus")
SOURCE = os.environ.get("NEXUS_DOC_SOURCE", "paperless")


def _post(path: str, body: dict) -> dict:
    req = urllib.request.Request(
        QDRANT + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def scroll(offset=None, limit: int = 256):
    body = {
        "limit": limit,
        "filter": {"must": [{"key": "source", "match": {"value": SOURCE}}]},
        "with_payload": True,
        "with_vector": False,
    }
    if offset:
        body["offset"] = offset
    return _post(f"/collections/{COLLECTION}/points/scroll", body)["result"]


def main() -> int:
    seen = updated = skipped = failed = 0
    offset = None
    while True:
        result = scroll(offset)
        points = result.get("points") or []
        for point in points:
            seen += 1
            payload = point.get("payload") or {}
            update = enrich_payload(payload)
            if not update:
                skipped += 1
                continue
            current = {key: payload.get(key) for key in update}
            if payload.get("amounts_extract_v") == VERSION and \
                    all(current[k] == update[k] for k in update if k != "amounts_extract_v"):
                skipped += 1
                continue
            try:
                _post(f"/collections/{COLLECTION}/points/payload?wait=true",
                      {"payload": update, "points": [point["id"]]})
                updated += 1
            except urllib.error.URLError as exc:
                failed += 1
                print(f"Punkt {point['id']}: {exc}", file=sys.stderr)
        offset = result.get("next_page_offset")
        if not offset:
            break
    print(json.dumps({"version": VERSION, "seen": seen, "updated": updated,
                      "skipped": skipped, "failed": failed}))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
