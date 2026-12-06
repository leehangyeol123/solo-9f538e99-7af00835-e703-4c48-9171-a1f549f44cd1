"""Shared CI build cache with conflict quarantine and maintainer re-verification.

State machine per cache key (rounds):
  round 1 ("normal"):
    empty       -- first upload confirms the digest -> available
    available   -- an upload with a different digest -> quarantined
    quarantined -- downloads blocked; maintainer may open a re-verification
  round >= 2 ("re-verification", opened by a maintainer):
    reverifying -- downloads blocked; restored to available only when TWO
                   DISTINCT workers submit the SAME digest in this round.
                   Old receipts (previous rounds) are rejected.
"""
import hashlib
import io
import mimetypes
import os
import posixpath
import re
import secrets
import sqlite3
import time
import zipfile
from datetime import datetime, timezone

from flask import (Flask, Response, jsonify, redirect, render_template,
                   request, send_file)

DB_PATH = os.environ.get("DB_PATH", "/data/cache.db")
MAINTAINER_TOKEN = os.environ.get("MAINTAINER_TOKEN", "dev-token")
MAX_WAIT_SECONDS = 30

# Preview pages run in a script-disabled sandbox. Styles and images may only
# come from the same preview bundle (the ZIP); nothing else is allowed.
PREVIEW_CSP = (
    "sandbox allow-same-origin; default-src 'none'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self'; font-src 'self'; "
    "media-src 'self'; script-src 'none'; object-src 'none'; "
    "frame-src 'none'; frame-ancestors 'none'; connect-src 'none'; "
    "base-uri 'none'; form-action 'none'"
)
PREVIEW_HEADERS = {
    "Content-Security-Policy": PREVIEW_CSP,
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}
PREVIEW_TTL_SECONDS = 6 * 3600
MAX_UNPACKED_BYTES = 512 * 1024 * 1024

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024 * 1024  # 256 MiB bundle cap

SCHEMA = """
CREATE TABLE IF NOT EXISTS keys (
    cache_key   TEXT PRIMARY KEY,
    round       INTEGER NOT NULL DEFAULT 1,
    state       TEXT NOT NULL DEFAULT 'empty',  -- empty|available|quarantined|reverifying
    digest      TEXT,                            -- confirmed digest when available
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    token      TEXT PRIMARY KEY,
    cache_key  TEXT NOT NULL,
    worker_id  TEXT NOT NULL,
    round      INTEGER NOT NULL,
    consumed   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bundles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    cache_key  TEXT NOT NULL,
    round      INTEGER NOT NULL,
    worker_id  TEXT NOT NULL,
    digest     TEXT NOT NULL,
    size       INTEGER NOT NULL,
    data       BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bundles_key ON bundles(cache_key, round, digest);
CREATE TABLE IF NOT EXISTS previews (
    token      TEXT PRIMARY KEY,
    cache_key  TEXT NOT NULL,
    round      INTEGER NOT NULL,
    digest     TEXT NOT NULL,
    entry      TEXT NOT NULL,
    expires_at REAL NOT NULL,
    created_at TEXT NOT NULL
);
"""

MISS_REASONS = {
    "empty": "no_artifact",
    "quarantined": "quarantined",
    "reverifying": "reverifying",
}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with get_db() as conn:
        conn.executescript(SCHEMA)


def err(status, message, **extra):
    payload = {"error": message}
    payload.update(extra)
    return jsonify(payload), status


def key_payload(row):
    """Public JSON view of a key row."""
    if row is None:
        return {"hit": False, "state": "empty", "miss_reason": "no_artifact",
                "round": None, "digest": None}
    hit = row["state"] == "available"
    return {
        "hit": hit,
        "state": row["state"],
        "miss_reason": None if hit else MISS_REASONS.get(row["state"]),
        "round": row["round"],
        "digest": row["digest"],
        "updated_at": row["updated_at"],
    }


# ---------------------------------------------------------------- receipts

@app.post("/api/receipts")
def claim_receipt():
    body = request.get_json(silent=True) or request.form
    cache_key = (body.get("cache_key") or "").strip()
    worker_id = (body.get("worker_id") or "").strip()
    if not cache_key or not worker_id:
        return err(400, "cache_key and worker_id are required")
    token = secrets.token_urlsafe(24)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT round FROM keys WHERE cache_key=?",
                           (cache_key,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO keys(cache_key, round, state, updated_at)"
                " VALUES(?, 1, 'empty', ?)", (cache_key, now()))
            rnd = 1
        else:
            rnd = row["round"]
        conn.execute(
            "INSERT INTO receipts(token, cache_key, worker_id, round, created_at)"
            " VALUES(?,?,?,?,?)", (token, cache_key, worker_id, rnd, now()))
    return jsonify({"receipt": token, "cache_key": cache_key,
                    "worker_id": worker_id, "round": rnd})


# ------------------------------------------------------------------ upload

@app.post("/api/upload")
def upload():
    token = request.form.get("receipt", "")
    f = request.files.get("bundle")
    if not token or f is None:
        return err(400, "receipt and bundle file are required")
    data = f.read()
    if not data:
        return err(400, "empty bundle")
    digest = hashlib.sha256(data).hexdigest()

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT * FROM receipts WHERE token=?",
                         (token,)).fetchone()
        if r is None:
            return err(404, "unknown receipt")
        if r["consumed"]:
            return err(409, "receipt already used")
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (r["cache_key"],)).fetchone()
        if k is None or r["round"] != k["round"]:
            return err(409, "stale receipt: key moved to a new round",
                       cache_key=r["cache_key"], receipt_round=r["round"],
                       current_round=None if k is None else k["round"])

        conn.execute("UPDATE receipts SET consumed=1 WHERE token=?", (token,))
        conn.execute(
            "INSERT INTO bundles(cache_key, round, worker_id, digest, size,"
            " data, created_at) VALUES(?,?,?,?,?,?,?)",
            (r["cache_key"], r["round"], r["worker_id"], digest, len(data),
             data, now()))

        state, confirmed = k["state"], k["digest"]
        new_state, new_digest = state, confirmed
        if state in ("empty", "reverifying"):
            if r["round"] == 1:
                # normal round: first package of a new key becomes downloadable
                new_state, new_digest = "available", digest
            else:
                # re-verification round: need 2 DISTINCT workers, same digest
                n = conn.execute(
                    "SELECT COUNT(DISTINCT worker_id) AS c FROM bundles"
                    " WHERE cache_key=? AND round=? AND digest=?",
                    (r["cache_key"], r["round"], digest)).fetchone()["c"]
                if n >= 2:
                    new_state, new_digest = "available", digest
                else:
                    new_state, new_digest = "reverifying", None
        elif state == "available" and digest != confirmed:
            # same round, different digest -> quarantine, stop downloads
            new_state, new_digest = "quarantined", None
        # quarantined: bundle is recorded but state does not change

        conn.execute("UPDATE keys SET state=?, digest=?, updated_at=?"
                     " WHERE cache_key=?",
                     (new_state, new_digest, now(), r["cache_key"]))

    return jsonify({"cache_key": r["cache_key"], "round": r["round"],
                    "worker_id": r["worker_id"], "sha256": digest,
                    "size": len(data), "state": new_state})


# ------------------------------------------------------------------- query

@app.get("/api/keys/<cache_key>")
def query_key(cache_key):
    try:
        wait = min(float(request.args.get("wait", 0) or 0), MAX_WAIT_SECONDS)
    except ValueError:
        return err(400, "wait must be a number of seconds")
    deadline = time.monotonic() + max(wait, 0)
    while True:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                               (cache_key,)).fetchone()
        payload = key_payload(row)
        payload["cache_key"] = cache_key
        # Only re-verification misses are worth waiting out.
        if payload["state"] != "reverifying" or time.monotonic() >= deadline:
            if payload["hit"]:
                payload["download_url"] = f"/download/{cache_key}"
            return jsonify(payload)
        time.sleep(0.2)


@app.get("/api/keys")
def list_keys():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM keys ORDER BY updated_at DESC").fetchall()
        bundles = conn.execute(
            "SELECT cache_key, round, worker_id, digest, size, created_at"
            " FROM bundles ORDER BY id DESC LIMIT 50").fetchall()
    return jsonify({
        "keys": [dict(key_payload(r), cache_key=r["cache_key"]) for r in rows],
        "recent_bundles": [dict(b) for b in bundles],
    })


# ----------------------------------------------------------------- download

@app.get("/download/<cache_key>")
def download(cache_key):
    with get_db() as conn:
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (cache_key,)).fetchone()
        if k is None or k["state"] != "available":
            payload = key_payload(k)
            return err(409, "not downloadable",
                       cache_key=cache_key, miss_reason=payload["miss_reason"])
        b = conn.execute(
            "SELECT data, digest FROM bundles"
            " WHERE cache_key=? AND round=? AND digest=?"
            " ORDER BY id DESC LIMIT 1",
            (cache_key, k["round"], k["digest"])).fetchone()
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", cache_key)
    return send_file(io.BytesIO(b["data"]), mimetype="application/zip",
                     as_attachment=True,
                     download_name=f"{safe}-{b['digest'][:12]}.zip")


# ---------------------------------------------------------------- preview
#
# A preview is bound to (cache_key, round, digest) at the moment it is opened.
# Every page and asset request re-checks that binding against the live key row,
# so an isolation, a new round, or a key change invalidates old links. Links are
# also invalidated when the key later returns to the same digest in a new round.

def _zip_index(data):
    """Return (files, duplicate) where files maps normalized ZIP names to bytes.

    Names are normalized to POSIX paths and must stay inside the archive.
    A duplicate normalized path anywhere in the archive makes it unservable.
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        names = zf.namelist()
    except (zipfile.BadZipFile, OSError):
        return None, False
    files = {}
    seen = set()
    total = 0
    infos = zf.infolist()
    for raw, info in zip(names, infos):
        name = raw.replace("\\", "/")
        if name.startswith("/") or ".." in name.split("/"):
            return None, False
        norm = posixpath.normpath(name)
        if norm in seen:
            return None, True
        seen.add(norm)
        if info.is_dir() or norm.endswith("/"):
            continue
        total += info.file_size
        if total > MAX_UNPACKED_BYTES:
            return None, False
        try:
            files[norm] = zf.read(info)
        except (zipfile.BadZipFile, OSError, KeyError, RuntimeError):
            return None, False
    return files, False


def _load_available_bundle(cache_key, round_, digest):
    with get_db() as conn:
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (cache_key,)).fetchone()
        if (k is None or k["state"] != "available" or k["round"] != round_
                or k["digest"] != digest):
            return None
        return conn.execute(
            "SELECT data FROM bundles WHERE cache_key=? AND round=? AND digest=?"
            " ORDER BY id DESC LIMIT 1", (cache_key, round_, digest)).fetchone()


def _preview_ctx(token):
    """Live preview row, or None if the link no longer matches its key."""
    with get_db() as conn:
        p = conn.execute("SELECT * FROM previews WHERE token=?",
                         (token,)).fetchone()
        if p is None or p["expires_at"] < time.time():
            return None
        return p


def _lookup_preview_bundle(p):
    b = _load_available_bundle(p["cache_key"], p["round"], p["digest"])
    return b, _zip_index(b["data"]) if b else (None, False)


def _encode_path(path):
    from urllib.parse import quote
    return quote(path, safe="/")


@app.post("/api/keys/<cache_key>/preview")
def open_preview(cache_key):
    body = request.get_json(silent=True) or request.form
    entry = (body.get("entry") or "").strip().replace("\\", "/")
    with get_db() as conn:
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (cache_key,)).fetchone()
    if k is None or k["state"] != "available":
        payload = key_payload(k)
        return err(409, "not previewable", cache_key=cache_key,
                   miss_reason=payload["miss_reason"])
    b = _load_available_bundle(cache_key, k["round"], k["digest"])
    if b is None:
        return err(409, "bundle unavailable")
    files, dup = _zip_index(b["data"])
    if files is None:
        if dup:
            return err(409, "duplicate path in bundle")
        return err(409, "unreadable bundle")
    if not entry:
        return err(400, "entry is required")
    if entry.startswith("/") or ".." in entry.split("/"):
        return err(400, "entry must be inside the bundle")
    norm = posixpath.normpath(entry)
    if norm not in files:
        return err(404, "entry not found in bundle", entry=norm)
    if not norm.lower().endswith((".html", ".htm")):
        return err(400, "entry must be an HTML file")
    token = secrets.token_urlsafe(24)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO previews(token, cache_key, round, digest, entry,"
            " expires_at, created_at) VALUES(?,?,?,?,?,?,?)",
            (token, cache_key, k["round"], k["digest"], norm,
             time.time() + PREVIEW_TTL_SECONDS, now()))
    url = f"/preview/{token}/" + _encode_path(norm)
    return jsonify({"preview_url": url, "token": token,
                    "cache_key": cache_key, "round": k["round"],
                    "digest": k["digest"], "entry": norm})


@app.get("/preview/<token>/")
def preview_root(token):
    p = _preview_ctx(token)
    if p is None:
        return err(410, "preview expired or invalid")
    return redirect(f"/preview/{token}/" + _encode_path(p["entry"]))


@app.get("/preview/<token>/<path:asset>")
def preview_file(token, asset):
    """Serve the preview entry page and every asset from the same bundle.

    The URL mirrors the ZIP entry path, so relative links inside the bundle
    resolve exactly as they would in the archive.
    """
    p = _preview_ctx(token)
    if p is None:
        return err(410, "preview expired or invalid")
    b, indexed = _lookup_preview_bundle(p)
    if b is None:
        return err(410, "preview no longer matches the cache key")
    files, dup = indexed
    if files is None:
        return err(409 if dup else 410, "bundle no longer previewable")
    name = asset.replace("\\", "/")
    if name.startswith("/") or ".." in name.split("/"):
        return err(404, "asset not found")
    norm = posixpath.normpath(name)
    if norm not in files:
        return err(404, "asset not found")
    data = files[norm]
    if norm == p["entry"]:
        return Response(data.decode("utf-8", "replace"), mimetype="text/html",
                        headers=PREVIEW_HEADERS)
    ctype = mimetypes.guess_type(norm)[0] or "application/octet-stream"
    headers = dict(PREVIEW_HEADERS)
    if ctype.startswith("text/") and "charset" not in ctype:
        ctype += "; charset=utf-8"
    return Response(data, content_type=ctype, headers=headers)


# ---------------------------------------------------------------- re-verify

@app.post("/api/keys/<cache_key>/reverify")
def reverify(cache_key):
    body = request.get_json(silent=True) or request.form
    token = request.headers.get("X-Maintainer-Token") or body.get("token", "")
    if token != MAINTAINER_TOKEN:
        return err(403, "invalid maintainer token")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        k = conn.execute("SELECT * FROM keys WHERE cache_key=?",
                         (cache_key,)).fetchone()
        if k is None:
            return err(404, "unknown cache key")
        if k["state"] != "quarantined":
            return err(409, "only quarantined keys can be re-verified",
                       state=k["state"])
        conn.execute(
            "UPDATE keys SET round=round+1, state='reverifying', digest=NULL,"
            " updated_at=? WHERE cache_key=?", (now(), cache_key))
        rnd = k["round"] + 1
    return jsonify({"cache_key": cache_key, "round": rnd,
                    "state": "reverifying"})


# --------------------------------------------------------------------- page

@app.get("/")
def index():
    return render_template("index.html")


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
            threaded=True)
