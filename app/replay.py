"""Inquiry replay ledger.

A replay replays a batch of historical inquiries against one pinned certificate
generation.  Equivalent ranges written in different units (``20 kPa`` vs
``20000 Pa``) normalize to one canonical inquiry key, so retrying the same
inquiry inside the same generation never creates a second ledger row.

Every ledger row stores the generation it was evaluated against; the replay
never mixes snapshots: the generation is pinned once and all candidate rows are
read from that generation's immutable ``release_documents``.
"""

import codecs
import hashlib
import json
import re
import sys
import time
import uuid

from app import policies, releases
from app.domain.engine import compile_records, evaluate_compiled
from app.domain.measurements import (Interval, canonical_text, day, integer,
                                     symbol, unit)
from app.errors import BusinessError, Conflict, Missing, Unavailable
from app.jsoncodec import digest, dump, integer as checked_integer, load

BATCH_CHUNK = 1000
MAX_INLINE_QUERIES = 200_000
INPUT_CHUNK = 65_536


# ---------------------------------------------------------------------------
# Canonical inquiry identity
# ---------------------------------------------------------------------------

def canonical_inquiry(query, policy):
    """Return ``(inquiry_key, normalized_query)`` for one raw inquiry.

    The normalized query uses base units (Pa/N) with canonical plain decimal
    endpoints and the effective policy defaults, so Pa/kPa (and casing /
    spacing) variants of the same physical inquiry share one key.
    """
    if type(query) is not dict:
        raise BusinessError("Replay entry must be an inquiry object")
    method = query.get("method")
    if method not in ("pressure", "force"):
        raise ValueError("请输入校准方法")
    model = symbol(query.get("model", ""))
    prior = symbol(query.get("prior_lab", ""))
    scale = unit(query.get("unit"), method)
    requested = Interval.measure(query.get("low"), query.get("high"), scale)
    due = day(query.get("due"))
    tolerance = integer(query.get("max_uncertainty"), 1, 100000)
    max_days = integer(query.get("max_days", policy["max_days"]), 1, 365)
    limit = integer(query.get("limit", policy["limit"]), 1, policy["limit"])
    base_unit = "pa" if method == "pressure" else "n"
    normalized = {
        "method": method,
        "model": model,
        "prior_lab": prior,
        "low": canonical_text(requested.start),
        "high": canonical_text(requested.stop),
        "unit": base_unit,
        "due": due.isoformat(),
        "max_uncertainty": tolerance,
        "max_days": max_days,
        "limit": limit,
    }
    return digest(normalized), normalized


# ---------------------------------------------------------------------------
# Streaming input
# ---------------------------------------------------------------------------

class _ChunkTextReader:
    """Incremental text buffer fed from a binary stream in fixed chunks."""

    def __init__(self, binary, prefix=b""):
        self.binary = binary
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.buffer = self.decoder.decode(prefix) if prefix else ""
        self.eof = False

    def fill(self):
        if self.eof:
            return False
        chunk = self.binary.read(INPUT_CHUNK)
        if not chunk:
            self.eof = True
            self.buffer += self.decoder.decode(b"", final=True)
            return False
        self.buffer += self.decoder.decode(chunk)
        return True


def _iter_array_elements(reader, anchor=None):
    """Yield decoded values inside the target JSON array of the stream."""
    decoder = json.JSONDecoder()
    if anchor is not None:
        while anchor not in reader.buffer:
            if reader.eof or not reader.fill():
                raise BusinessError(f"Replay input is missing the {anchor} array")
        reader.buffer = reader.buffer[reader.buffer.index(anchor) + len(anchor):]
    while "[" not in reader.buffer:
        if reader.eof or not reader.fill():
            if "[" not in reader.buffer:
                raise BusinessError("Replay input must contain a JSON array of inquiries")
    reader.buffer = reader.buffer[reader.buffer.index("[") + 1:]
    while True:
        reader.buffer = reader.buffer.lstrip(" \t\r\n,")
        if not reader.buffer:
            if reader.eof or not reader.fill():
                raise BusinessError("Replay input array is incomplete")
            continue
        if reader.buffer[0] == "]":
            return
        try:
            value, end = decoder.raw_decode(reader.buffer)
        except json.JSONDecodeError:
            if reader.eof:
                raise BusinessError("Replay input contains malformed JSON")
            reader.fill()
            continue
        reader.buffer = reader.buffer[end:]
        yield value


def _iter_top_values(reader):
    """Yield successive top-level JSON values (JSONL or concatenated docs)."""
    decoder = json.JSONDecoder()
    while True:
        reader.buffer = reader.buffer.lstrip(" \t\r\n")
        if not reader.buffer:
            if reader.eof or not reader.fill():
                return
            continue
        try:
            value, end = decoder.raw_decode(reader.buffer)
        except json.JSONDecodeError:
            if reader.eof:
                raise BusinessError("Replay input contains malformed JSON")
            reader.fill()
            continue
        reader.buffer = reader.buffer[end:]
        yield value


def _unwrap(entry):
    if isinstance(entry, dict) and isinstance(entry.get("queries"), list):
        return entry["queries"]
    if isinstance(entry, dict) and isinstance(entry.get("query"), dict) and "method" not in entry:
        return [entry["query"]]
    return [entry]


class _HashingReader:
    def __init__(self, binary):
        self.binary = binary
        self.hasher = hashlib.sha256()

    def read(self, size=-1):
        chunk = self.binary.read(size)
        if chunk:
            self.hasher.update(chunk)
        return chunk

    def hexdigest(self):
        return self.hasher.hexdigest()


def iter_replay_path(path):
    """Yield raw inquiry entries from a replay file or ``-`` (stdin).

    Accepted shapes: a bare JSON array, an object with a ``queries`` array,
    JSON Lines (one inquiry per line, optionally ``{"query": {...}}``), or a
    single inquiry JSON object.  Parsing is incremental so a 50k-entry file
    never materializes the whole document.
    """
    if path == "-":
        binary = _HashingReader(sys.stdin.buffer)
        owned = False
    else:
        binary = _HashingReader(open(path, "rb"))
        owned = True
    try:
        prefix = binary.read(4096)
        if not prefix:
            raise BusinessError("Replay input is empty")
        head = prefix.lstrip(b"\xef\xbb\xbf \t\r\n")
        reader = _ChunkTextReader(binary, prefix)
        if head[:1] == b"[":
            for value in _iter_array_elements(reader):
                yield from _unwrap(value)
        elif head[:1] == b"{" and b'"queries"' in prefix:
            for value in _iter_array_elements(reader, anchor='"queries"'):
                yield from _unwrap(value)
        elif head[:1] == b"{":
            for value in _iter_top_values(reader):
                yield from _unwrap(value)
        else:
            # Bare JSON Lines without a leading object/bracket is not valid
            # JSON; surface a structured error instead of a traceback.
            raise BusinessError("Replay input must be a JSON array, a queries object, or JSON Lines")
    finally:
        if owned:
            binary.binary.close()


def file_digest(path):
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(INPUT_CHUNK), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


# ---------------------------------------------------------------------------
# Generation pinning
# ---------------------------------------------------------------------------

def pin_catalog(store):
    """Pin the active release and compile its immutable document snapshot."""
    with store.transaction() as db:
        current = releases.active(db)
        if current is None:
            raise Missing("Publish a catalog before replaying")
        release = dict(current)
        rows = releases.checked_snapshot(db, release)
        policy = policies.get(db, release["revision"])
        compiled = compile_records([body for _, _, body in rows])
    return {"generation": release["generation"], "revision": release["revision"],
            "checksum": release["checksum"], "policy": policy, "compiled": compiled}


def _write_tx(store, operation, attempts=10):
    """Run ``operation(db)`` in one write transaction, retrying lock contention.

    Every statement here is idempotent (ledger inserts use
    ``ON CONFLICT DO NOTHING``), so a retried chunk never doubles rows.
    """
    for attempt in range(attempts):
        try:
            with store.transaction(write=True) as db:
                return operation(db)
        except Unavailable:
            if attempt == attempts - 1:
                raise
            time.sleep(min(0.05 * (2 ** attempt), 1.0))


# ---------------------------------------------------------------------------
# Ledger execution
# ---------------------------------------------------------------------------

def _receipt_key(actor, key):
    key = str(key or "").strip()
    if not key or len(key) > 96 or any(ord(ch) < 32 for ch in key):
        raise BusinessError("Idempotency key must have 1–96 characters")
    return key


def _check_batch_key(store, actor_name, key, identity):
    if not key:
        return None
    with store.transaction() as db:
        saved = db.execute("SELECT fingerprint,response FROM requests WHERE actor=? AND key=?",
                           (actor_name, key)).fetchone()
    if saved is not None:
        if saved["fingerprint"] != identity:
            raise Conflict("Idempotency key belongs to different content")
        return load(saved["response"])
    return None


def _store_batch_receipt(store, actor_name, key, identity, summary):
    if not key:
        return

    def persist(db):
        db.execute("INSERT OR REPLACE INTO requests(actor,key,fingerprint,response) VALUES (?,?,?,?)",
                   (actor_name, key, identity, dump(summary)))

    _write_tx(store, persist)


def run_replay(store, actor_name, entries, source="inline", key=None, content_identity=None):
    """Replay an iterable of raw inquiry dicts into the generation ledger."""
    if not isinstance(actor_name, str):
        actor_name = getattr(actor_name, "name", str(actor_name))
    key = _receipt_key(actor_name, key) if key else None
    if key is not None:
        identity = content_identity or digest(["replay", source])
        cached = _check_batch_key(store, actor_name, key, identity)
        if cached is not None:
            cached["reused_batch_key"] = True
            return cached

    pin = pin_catalog(store)
    generation, revision = pin["generation"], pin["revision"]
    policy, compiled = pin["policy"], pin["compiled"]
    batch_id = uuid.uuid4().hex

    def create_batch(db):
        db.execute(
            "INSERT INTO replay_batches(batch_id,actor,generation,revision,source) VALUES (?,?,?,?,?)",
            (batch_id, actor_name, generation, revision, str(source)[:500]))

    _write_tx(store, create_batch)

    started = time.monotonic()
    total = inserted = reused = failed = 0
    pending = []
    error_samples = []

    def flush(rows):
        nonlocal inserted, reused
        if not rows:
            return

        def insert_all(db):
            chunk_inserted = chunk_reused = 0
            for record in rows:
                cursor = db.execute(
                    "INSERT INTO replay_records(record_id,batch_id,actor,generation,inquiry_key,"
                    "canonical_query,result,result_digest) VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(generation,inquiry_key) DO NOTHING",
                    record)
                if cursor.rowcount == 1:
                    chunk_inserted += 1
                else:
                    chunk_reused += 1
            return chunk_inserted, chunk_reused

        chunk_inserted, chunk_reused = _write_tx(store, insert_all)
        inserted += chunk_inserted
        reused += chunk_reused

    for entry in entries:
        total += 1
        try:
            inquiry_key, normalized = canonical_inquiry(entry, policy)
            result = evaluate_compiled(normalized, compiled, policy)
            result_text = dump(result)
            result_digest = digest(result)
            record_id = digest([generation, inquiry_key])
            pending.append((record_id, batch_id, actor_name, generation, inquiry_key,
                            dump(normalized), result_text, result_digest))
            if len(pending) >= BATCH_CHUNK:
                flush(pending)
                pending.clear()
        except (BusinessError, ValueError, TypeError, KeyError, OverflowError) as error:
            failed += 1
            if len(error_samples) < 5:
                error_samples.append({"index": total, "message": str(error)[:200]})
    flush(pending)
    elapsed = round(time.monotonic() - started, 6)

    def finalize(db):
        db.execute("UPDATE replay_batches SET total=?,inserted=?,reused=?,failed=?,elapsed_seconds=? "
                   "WHERE batch_id=?", (total, inserted, reused, failed, elapsed, batch_id))
        return db.execute("SELECT COUNT(*) FROM replay_records WHERE generation=?",
                          (generation,)).fetchone()[0]

    ledger_records = _write_tx(store, finalize)

    summary = {
        "batch_id": batch_id,
        "generation": generation,
        "revision": revision,
        "source": str(source)[:500],
        "total": total,
        "inserted": inserted,
        "reused": reused,
        "failed": failed,
        "recorded": inserted,
        "duplicates": reused,
        "ledger_records": ledger_records,
        "elapsed_seconds": elapsed,
        "errors": error_samples,
    }
    if key is not None:
        _store_batch_receipt(store, actor_name, key, identity, summary)
    return summary


def run_replay_file(store, actor_name, path, key=None):
    if path == "-":
        entries = iter_replay_path("-")
        # The hashing reader owns stdin; recover the digest by wrapping is not
        # exposed, so keyed stdin replays use a stream-independent identity.
        identity = None
    else:
        identity = "file-sha256:" + file_digest(path)
        entries = iter_replay_path(path)
    return run_replay(store, actor_name, entries, source=path, key=key,
                      content_identity=identity or digest(["replay-stdin"]))


# ---------------------------------------------------------------------------
# Ledger reads and verification
# ---------------------------------------------------------------------------

def list_records(store, generation=None, after=0, limit=50, inquiry_key=None):
    limit = checked_integer(limit, "limit", 1, 200)
    after = checked_integer(after, "after", 0, 2**31 - 1)
    clauses = ["ledger_no > ?"]
    params = [after]
    if generation is not None:
        generation = checked_integer(generation, "generation", 1)
        clauses.append("generation=?")
        params.append(generation)
    if inquiry_key:
        if not isinstance(inquiry_key, str) or not re.fullmatch(r"[0-9a-f]{64}", inquiry_key):
            raise BusinessError("inquiry_key must be a SHA-256 hex digest")
        clauses.append("inquiry_key=?")
        params.append(inquiry_key)
    where = " WHERE " + " AND ".join(clauses)
    with store.transaction() as db:
        rows = db.execute(
            f"SELECT * FROM replay_records{where} ORDER BY ledger_no LIMIT ?",
            (*params, limit)).fetchall()
        total = db.execute(
            "SELECT COUNT(*) FROM replay_records" +
            (" WHERE " + " AND ".join(c for c in clauses if c != "ledger_no > ?")
             if len(clauses) > 1 else ""),
            tuple(params[1:])).fetchone()[0]
    records = []
    for row in rows:
        item = dict(row)
        item["canonical_query"] = load(row["canonical_query"])
        item["result"] = load(row["result"])
        records.append(item)
    next_after = records[-1]["ledger_no"] if len(records) == limit else after
    return {"records": records, "total": total, "after": after, "next_after": next_after,
            "limit": limit}


def verify_record(store, record_id):
    """Recompute one ledger row from its pinned generation and compare digests."""
    if not isinstance(record_id, str) or not record_id or len(record_id) > 128:
        raise BusinessError("Invalid record id")
    with store.transaction() as db:
        row = db.execute("SELECT * FROM replay_records WHERE record_id=?", (record_id,)).fetchone()
        if row is None:
            raise Missing("Replay record does not exist")
        stored = dict(row)
        release = releases.get_release(db, stored["generation"])
        rows = releases.checked_snapshot(db, release)
        policy = policies.get(db, release["revision"])
        canonical = load(stored["canonical_query"])
        stored_result = load(stored["result"])
        compiled = compile_records([body for _, _, body in rows])
        fresh = evaluate_compiled(canonical, compiled, policy)
        key_ok = digest(canonical) == stored["inquiry_key"]
        result_ok = digest(fresh) == stored["result_digest"] and fresh == stored_result
    return {
        "record_id": record_id,
        "generation": stored["generation"],
        "inquiry_key": stored["inquiry_key"],
        "key_matches_canonical": key_ok,
        "result_matches_generation_snapshot": result_ok,
        "matches": key_ok and result_ok,
        "candidate_ids": [item["id"] for item in stored_result.get("items", [])],
        "excluded": stored_result.get("excluded", {}),
    }


def generation_summary(store, generation):
    with store.transaction() as db:
        release = None
        try:
            release = releases.get_release(db, generation)
        except Missing:
            pass
        count = db.execute("SELECT COUNT(*) FROM replay_records WHERE generation=?",
                           (generation,)).fetchone()[0]
        batches = db.execute("SELECT COUNT(*),COALESCE(SUM(total),0),COALESCE(SUM(inserted),0),"
                             "COALESCE(SUM(reused),0),COALESCE(SUM(failed),0) "
                             "FROM replay_batches WHERE generation=?", (generation,)).fetchone()
    return {"generation": generation, "release_exists": release is not None,
            "records": count, "batches": batches[0], "entries_total": batches[1],
            "inserted": batches[2], "reused": batches[3], "failed": batches[4]}


# Convenience aliases for callers that prefer the feature name as a function.
replay = run_replay
replay_file = run_replay_file
ledger = list_records
