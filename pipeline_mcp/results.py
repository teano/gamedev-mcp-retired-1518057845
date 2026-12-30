"""Versioned read projections. Workflow decisions never enter this store."""

import json
import math
import time

from . import catalog, navigation, workflow
from .workspace import encode, fingerprint, normalize, require

FORMAT = 1
MAX_PAGES = 256
MAX_BYTES = 32 * 1024 * 1024
MAX_REPLY = 64000
MAX_PAGE = 60000
LIFETIME = 24 * 3600
DEFAULTS = dict(view="modules", focus="", path="", limit=12, offset=0, depth=1)
SHORT = {
    "types": "module unit owner files declaration_lines methods fields nested serialized ambiguous incomplete first",
    "parts": "owner module path line last ambiguous",
    "symbols": "owner name kind path line last",
    "boundary": "path id parent objects components shape order children incoming in_fields outgoing external asset_fields file_in links warning matches ids more_ids",
    "boundary_links": "direction id warning links owner field target object line script path source guid file_id",
    "objects": "id name class src field dst known line stripped",
    "files": "path kind lines module warning unknown",
}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS map_results(
        ticket TEXT PRIMARY KEY, binding TEXT NOT NULL, payload TEXT NOT NULL,
        checksum TEXT NOT NULL, written REAL NOT NULL, size INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS results_by_time ON map_results(written)")


def normalize_query(query):
    require(
        isinstance(query, dict) and set(query) <= set(DEFAULTS) and "view" in query,
        "Expected a map view and its parameters",
    )
    args = {**DEFAULTS, **query}
    require(
        isinstance(args["path"], str) and isinstance(args["view"], str), "Invalid map arguments"
    )
    if args["path"]:
        args["path"] = normalize(args["path"])
    return args


def binding(ws, db, run, role, task, version):
    require(role in navigation.ROLES, "Unknown map role")
    workflow.token(run)
    generation = None
    if task:
        state = workflow.load(db, run)
        require(
            task in state["tasks"] and workflow.valid(ws, state["plan"]),
            "Task missing or plan has changed",
        )
        generation = state["tasks"][task]["generation"]
    return fingerprint(
        [ws.key, ws.edits, version, catalog.PARSER_VERSION, FORMAT, run, role, task, generation]
    )


def current(db):
    row = db.execute("SELECT version,gaps FROM snapshot WHERE id=1").fetchone()
    require(
        row and json.loads(row["gaps"]).get("parser") == catalog.PARSER_VERSION,
        "Index missing or incompatible. Refresh the map",
    )
    return row["version"]


def read_page(db, scope, ticket):
    require(isinstance(ticket, str) and len(ticket) == 64, "Invalid ticket")
    row = db.execute(
        "SELECT * FROM map_results WHERE ticket=? AND binding=?", (ticket, scope)
    ).fetchone()
    if not row or not isinstance(row["payload"], str) or not isinstance(row["size"], int):
        return None
    if row["size"] != len(row["payload"].encode()):
        return None
    written = row["written"]
    if (
        not isinstance(written, (int, float))
        or not math.isfinite(written)
        or not time.time() - LIFETIME <= written <= time.time()
    ):
        return None
    if fingerprint([scope, ticket, row["payload"]]) != row["checksum"]:
        return None
    try:
        return json.loads(row["payload"])
    except (ValueError, RecursionError):
        return None


def compact(page, ticket, hit, limit):
    header = {
        k: v for k, v in page.items() if k not in ("items", "project", "version", "role", "age_s")
    }
    fields = SHORT.get(page["view"])
    present = {k for row in page["items"] for k in row}
    columns = [k for k in fields.split() if k in present] if fields else sorted(present)
    omitted = sorted(present - set(columns))
    rows = []
    result = dict(**header, ticket=ticket, cached=hit, columns=columns, rows=rows)
    if omitted:
        result["detail_fields"] = omitted
    for item in page["items"]:
        rows.append([item.get(c) for c in columns])
        if len(encode(result)) > limit:
            result.update(truncated=True, page_rows=len(page["items"]))
            while rows and len(encode(result)) > limit:
                rows.pop()
            if not rows:
                # A long header or a single oversized row can consume the whole budget.
                result = dict(
                    view=page["view"],
                    ticket=ticket,
                    cached=hit,
                    truncated=True,
                    page_rows=len(page["items"]),
                    next=page["next"],
                    rows=[],
                    columns=[],
                    warning="Open ticket or narrow query before continuing",
                )
            break
    if len(encode(result)) > limit:
        result = dict(
            view=page["view"],
            ticket=ticket,
            cached=hit,
            truncated=True,
            page_rows=len(page["items"]),
            next=page["next"],
            rows=[],
            columns=[],
            warning="Open ticket for full header",
        )
    return result


def write_pages(db, scope, pages, protected):
    now = time.time()
    db.execute(
        """DELETE FROM map_results WHERE written<? OR written>? OR
        typeof(written) NOT IN ('real','integer') OR typeof(size)!='integer'
        OR size<0 OR size> ? OR typeof(payload)!='text'""",
        (now - LIFETIME, now, 4 * MAX_PAGE),
    )
    for ticket, page in pages.items():
        raw = encode(page)
        size = len(raw.encode())
        require(len(raw) <= MAX_PAGE, "Map page too large. Reduce limit or narrow focus")
        db.execute(
            """INSERT OR REPLACE INTO map_results VALUES(?,?,?,?,?,?)""",
            (ticket, scope, raw, fingerprint([scope, ticket, raw]), now, size),
        )
    records = db.execute(
        "SELECT ticket,size FROM map_results ORDER BY written DESC,ticket"
    ).fetchall()
    pinned = {r["ticket"] for r in records if r["ticket"] in protected}
    require(pinned == protected, "Ticket expired or was evicted. Query again")
    count = len(pinned)
    used = sum(r["size"] for r in records if r["ticket"] in pinned)
    require(count <= MAX_PAGES and used <= MAX_BYTES, "Batch exceeds cache capacity")
    evict = []
    for r in records:
        if r["ticket"] in pinned:
            continue
        if count >= MAX_PAGES or used + r["size"] > MAX_BYTES:
            evict.append((r["ticket"],))
        else:
            count += 1
            used += r["size"]
    db.executemany("DELETE FROM map_results WHERE ticket=?", evict)


def validate_tree(ws, db):
    # Re-check all indexed content before the batch becomes visible. No cache hit
    # may depend solely on file length, timestamps, or the interactive map TTL.
    expected = {r["path"]: r["sha"] for r in db.execute("SELECT path,sha FROM files")}
    found = catalog.inventory(ws)
    gaps = json.loads(db.execute("SELECT gaps FROM snapshot").fetchone()[0])
    require(
        found.keys() == expected.keys() and sorted(ws.gaps) == gaps["excluded"],
        "Map membership changed. Retry",
    )
    for path, (p, stamp) in found.items():
        if p.stat().st_size > catalog.MAX_TEXT or catalog.kind(path) == "media":
            actual = ws.hash_file(path)
        else:
            actual = catalog.digest(p.read_bytes())
        require(
            actual == expected[path] and catalog.file_stamp(p.stat()) == stamp,
            "Map content changed. Retry",
        )
    require(
        catalog.inventory(ws) == found and sorted(ws.gaps) == gaps["excluded"],
        "Map changed during validation. Retry",
    )


def get_pages(ws, run, role, queries, task="", version="", budget=4800):
    """Fetch one coherent batch. An identifier request returns a stored full page."""
    if isinstance(queries, dict):
        queries = [queries]
    require(isinstance(queries, list) and 1 <= len(queries) <= 16, "Send 1 to 16 map queries")
    require(type(budget) is int and 512 <= budget <= 12000, "Invalid compact page budget")
    normalized = []
    for q in queries:
        if isinstance(q, dict) and set(q) == {"ticket"}:
            normalized.append(q)
        else:
            normalized.append(normalize_query(q))
    # A complete hit still gets one full content check. Reuse an indexed page
    # only if the stored snapshot matches the live tree at delivery.
    try:
        hit = resolve(ws, run, role, normalized, task, version, budget, only_cached=True)
    except (ValueError, FileNotFoundError):
        hit = None
    if hit is not None:
        return hit
    catalog.refresh(ws, strict=True)
    return resolve(ws, run, role, normalized, task, version, budget, only_cached=False)


def resolve(ws, run, role, normalized, task, version, budget, *, only_cached):
    with ws.connect() as db:
        snapshot = current(db)
        require(not version or version == snapshot, "Map changed. Restart the query")
        scope = binding(ws, db, run, role, task, snapshot)
        output = []
        fresh = {}
        for q in normalized:
            if "ticket" in q:
                page = read_page(db, scope, q["ticket"])
                require(page is not None, "Expired, corrupt or incompatible ticket. Query again")
                output.append(dict(ticket=q["ticket"], cached=True, full=page))
                continue
            ticket = fingerprint([scope, q])
            page = fresh.get(ticket) or read_page(db, scope, ticket)
            hit = page is not None
            if not hit and only_cached:
                return None
            if not hit:
                page = navigation.project_page(ws, db, role=role, version=snapshot, **q)
                page.pop("age_s", None)
                fresh[ticket] = page
            output.append(compact(page, ticket, hit, budget))
        require(len(encode(output)) <= MAX_REPLY, "Reply too large. Request fewer or smaller pages")
    # An authorized patch in another client must wait for the final file check,
    # even when every page is already stored.
    with ws.connect(write=True) as db:
        require(
            current(db) == snapshot and binding(ws, db, run, role, task, snapshot) == scope,
            "Context changed during read. Retry",
        )
        validate_tree(ws, db)
        protected = {z["ticket"] for z in output}
        require(
            all(read_page(db, scope, t) is not None for t in protected - fresh.keys()),
            "Ticket expired or was evicted. Query again",
        )
        if fresh:
            write_pages(db, scope, fresh, protected)
    return dict(project=ws.key[:16], version=snapshot, role=role, results=output)
