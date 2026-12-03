"""Overlapping exposure-window attribution for qualifying dwell events.

Windows emitted by :mod:`service.domain.policy` are materialized here. Windows of
the same visitor and stall are connected whenever their attribution intervals
overlap; each connected component is one attribution group. A group is matched
only once every window in it is sealed by both signal watermarks.

Matching is a bipartite maximum matching between qualifying dwell events and
windows. Maximum cardinality is optimized first ("配满"); among all maximum
matchings the lexicographically largest one under the late-exposure-first window
ordering is chosen ("同样多时优先较晚曝光"). Every recomputation stores a new
basis version so labels and evidence always trace to the version that was in
force when they were read.
"""
from ..codec import decode
from ..errors import ServiceError
from . import revisions, signals
from .policy import OBSERVATIONS

# A group is bounded by the number of exposures a single market run can fan out.
MAX_GROUP_WINDOWS = 200


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS exposure_window (
            decision TEXT PRIMARY KEY,
            key TEXT NOT NULL,
            visitor TEXT NOT NULL,
            created INTEGER NOT NULL,
            label_until INTEGER NOT NULL,
            dwell_threshold INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS exposure_window_pair
        ON exposure_window(visitor, key, created, decision)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS exposure_window_item (
            decision TEXT NOT NULL,
            exposure_id TEXT NOT NULL,
            stall INTEGER NOT NULL,
            position INTEGER NOT NULL,
            PRIMARY KEY(decision, exposure_id)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS exposure_window_stall
        ON exposure_window_item(stall, decision)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS attribution_group (
            group_id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL,
            visitor TEXT NOT NULL,
            stall INTEGER NOT NULL,
            basis_version INTEGER NOT NULL DEFAULT 0,
            sealed INTEGER NOT NULL DEFAULT 0,
            matched INTEGER NOT NULL DEFAULT 0,
            dirty INTEGER NOT NULL DEFAULT 0,
            UNIQUE(key, visitor, stall)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS attribution_member (
            group_id INTEGER NOT NULL,
            decision TEXT NOT NULL,
            exposure_id TEXT NOT NULL,
            PRIMARY KEY(group_id, decision, exposure_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS dwell_assignment (
            group_id INTEGER NOT NULL,
            basis_version INTEGER NOT NULL,
            event TEXT NOT NULL,
            decision TEXT NOT NULL,
            exposure_id TEXT NOT NULL,
            dwell_time INTEGER NOT NULL,
            PRIMARY KEY(group_id, basis_version, event)
        )
    """)


def register_windows(db, key, decision_id, created, body):
    """Materialize the windows of a freshly committed exposure decision."""
    db.execute(
        """INSERT INTO exposure_window VALUES (?,?,?,?,?,?)""",
        (decision_id, revisions.identifier(key), body["visitor"], revisions.number(created),
         revisions.number(body["label_until"]), revisions.number(body["dwell_threshold"])),
    )
    for exposure in body["exposures"]:
        db.execute(
            "INSERT INTO exposure_window_item VALUES (?,?,?,?)",
            (decision_id, exposure["id"], revisions.number(exposure["stall"]),
             revisions.number(exposure["position"])),
        )
        group = require_group(db, key, body["visitor"], exposure["stall"])
        db.execute(
            "INSERT OR IGNORE INTO attribution_member VALUES (?,?,?)",
            (group, decision_id, exposure["id"]),
        )
        db.execute("UPDATE attribution_group SET dirty=1 WHERE group_id=?", (group,))


def require_group(db, key, visitor, stall):
    key = revisions.identifier(key)
    visitor = revisions.identifier(visitor)
    stall = revisions.number(stall)
    row = db.execute(
        "SELECT group_id FROM attribution_group WHERE key=? AND visitor=? AND stall=?",
        (key, visitor, stall),
    ).fetchone()
    if row:
        return row[0]
    cursor = db.execute(
        "INSERT INTO attribution_group(key, visitor, stall, dirty) VALUES (?,?,?,1)",
        (key, visitor, stall),
    )
    return cursor.lastrowid


def groups_for_decision(db, decision_id):
    return [row[0] for row in db.execute(
        "SELECT DISTINCT group_id FROM attribution_member WHERE decision=?", (decision_id,
    ))]


def mark_correction(db, key, event):
    """Mark every group that could contain the corrected dwell as needing work."""
    key = revisions.identifier(key)
    groups = {row[0] for row in db.execute(
        """SELECT DISTINCT m.group_id FROM attribution_member m
             JOIN exposure_window w ON w.decision=m.decision
             JOIN exposure_window_item i ON i.decision=m.decision AND i.exposure_id=m.exposure_id
            WHERE w.key=? AND w.visitor=? AND i.stall=?""",
        (key, event["details"]["visitor"], event["details"]["stall"]),
    )}
    # A correction can move the dwell onto another stall or visitor; the caller
    # invokes this for both the old and new pairs so neither group is missed.
    for group in groups:
        db.execute("UPDATE attribution_group SET dirty=1 WHERE group_id=?", (group,))
    return sorted(groups)


def window_sealed(db, window_row):
    return min(signals.watermark(db, kind) for kind in OBSERVATIONS) >= window_row["label_until"]


def group_windows(db, group_id):
    rows = db.execute(
        """SELECT w.decision, w.key, w.created, w.label_until, w.dwell_threshold,
                  w.visitor, m.exposure_id, i.stall, i.position
             FROM attribution_member m
             JOIN exposure_window w ON w.decision=m.decision
             JOIN exposure_window_item i ON i.decision=m.decision AND i.exposure_id=m.exposure_id
            WHERE m.group_id=?
            ORDER BY w.created DESC, w.decision DESC, i.position DESC, m.exposure_id DESC""",
        (group_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def qualifying_dwells(db, window):
    """Qualifying dwells of this visitor-stall pair whose event time is in-window.

    A dwell is stored once against the decision that observed it, but it can fall
    inside several overlapping windows of the same visitor and physical stall.
    Matching keys on the stall number (not a catalog candidate id) and collects
    across every decision of the pair.
    """
    rows = db.execute(
        """SELECT event, at AS time, value, details FROM observation
            WHERE kind='stall-dwell' AND at>=? AND at<?
              AND json_extract(details, '$.visitor')=?
              AND json_extract(details, '$.stall')=?
              AND subject IN (SELECT decision FROM exposure_window WHERE key=?)""",
        (window["created"], window["label_until"], window["visitor"],
         window["stall"], window["key"]),
    ).fetchall()
    result = []
    for row in rows:
        details = decode(row["details"].encode())
        if row["value"] >= window["dwell_threshold"]:
            result.append({"event": row["event"], "time": row["time"],
                           "value": row["value"], "details": details})
    return result


def build_edges(db, windows):
    """Return dwell nodes and adjacency (window index -> set of dwell indices)."""
    dwells = {}
    edges = {window_index: set() for window_index in range(len(windows))}
    for window_index, window in enumerate(windows):
        for row in qualifying_dwells(db, window):
            if row["event"] not in dwells:
                dwells[row["event"]] = {"event": row["event"], "time": row["time"],
                                        "value": row["value"], "details": row["details"]}
    dwell_index = {event: index for index, event in enumerate(dwells)}
    for window_index, window in enumerate(windows):
        for row in qualifying_dwells(db, window):
            edges[window_index].add(dwell_index[row["event"]])
    return list(dwells.values()), edges


def _hungarian(cost_matrix):
    """Minimum-cost square assignment; returns each row's assigned column.

    Standard O(n^3) Kuhn-Munkres with potentials, 1-based bookkeeping.
    """
    n = len(cost_matrix)
    u = [0] * (n + 1)
    v = [0] * (n + 1)
    p = [0] * (n + 1)  # p[column] = row currently assigned to that column
    way = [0] * (n + 1)
    for i in range(1, n + 1):
        p[0] = i
        minv = [None] * (n + 1)
        used = [False] * (n + 1)
        j0 = 0
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = None
            j1 = 0
            for j in range(1, n + 1):
                if used[j]:
                    continue
                cur = cost_matrix[i0 - 1][j - 1] - u[i0] - v[j]
                if minv[j] is None or cur < minv[j]:
                    minv[j] = cur
                    way[j] = j0
                if delta is None or minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while j0:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
    assignment = [-1] * n
    for column in range(1, n + 1):
        assignment[p[column] - 1] = column - 1
    return assignment


def lexicographic_maximum(window_count, edges, dwell_count):
    """Maximum matching, breaking ties toward the late-exposure-first windows.

    A square minimum-cost assignment over ``window_count + dwell_count`` rows and
    columns, where the extra rows/columns are dummy dwells/windows, encodes both
    objectives. Every cell has a finite cost:

    * real window -> real dwell through an edge: its small priority weight;
    * real window -> dummy dwell (window unmatched): the big charge ``C``;
    * dummy window -> real dwell (dwell unmatched): the big charge ``C``;
    * dummy window -> dummy dwell: zero.

    ``C`` exceeds the sum of all priority weights. Pairing a real window with a
    real dwell replaces two ``C`` charges (one unmatched window, one unmatched
    dwell) with one small weight, so each extra real match strictly lowers cost:
    the optimum is maximum cardinality first ("配满"). Among maximum matchings the
    later-exposure (lower index) windows carry smaller exponential weights, giving
    the lexicographically latest-exposure-first occupied vector ("同样多时优先
    较晚曝光"). Impossible real window/dwell pairings are forbidden.
    """
    if window_count == 0:
        return []
    base = window_count + 1
    # A later-exposure window has a smaller index and therefore a smaller cost;
    # base exceeds the window count so the sum of occupied weights is a carry-free
    # encoding of the occupied set, making minimum cost equal to the
    # lexicographically latest-exposure-first occupancy among equal cardinalities.
    priority = [base ** i for i in range(window_count)]
    big = sum(priority) + 1
    dimension = window_count + dwell_count
    forbidden = big * dimension + 1
    matrix = [[0] * dimension for _ in range(dimension)]
    for row in range(dimension):
        for column in range(dimension):
            real_window = row < window_count
            real_dwell = column < dwell_count
            if real_window and real_dwell:
                matrix[row][column] = (priority[row]
                                       if column in edges.get(row, set()) else forbidden)
            elif real_window or real_dwell:
                matrix[row][column] = big
            else:
                matrix[row][column] = 0

    assignment = _hungarian(matrix)
    match_window = [None] * window_count
    for window_index in range(window_count):
        column = assignment[window_index]
        if column < dwell_count and column in edges.get(window_index, set()):
            match_window[window_index] = column
    return match_window


def recompute_group(db, group_id):
    group = db.execute(
        "SELECT * FROM attribution_group WHERE group_id=?", (group_id,),
    ).fetchone()
    if group is None:
        raise ServiceError(404, "group_missing", "No such attribution group")
    windows = group_windows(db, group_id)
    if len(windows) > MAX_GROUP_WINDOWS:
        raise ServiceError(409, "group_overflow", "Attribution group has too many windows")
    sealed = all(window_sealed(db, row) for row in windows)
    if not sealed:
        db.execute(
            "UPDATE attribution_group SET sealed=0, dirty=0 WHERE group_id=?", (group_id,),
        )
        return {"group_id": group_id, "sealed": False, "basis_version": group["basis_version"]}

    dwells, edges = build_edges(db, windows)
    match_window = lexicographic_maximum(len(windows), edges, len(dwells))
    next_version = group["basis_version"] + 1
    for window_index, dwell_index in enumerate(match_window):
        if dwell_index is None:
            continue
        window = windows[window_index]
        dwell = dwells[dwell_index]
        db.execute(
            "INSERT INTO dwell_assignment VALUES (?,?,?,?,?,?)",
            (group_id, next_version, dwell["event"], window["decision"],
             window["exposure_id"], dwell["time"]),
        )
    matched = sum(partner is not None for partner in match_window)
    db.execute(
        "UPDATE attribution_group SET basis_version=?, sealed=1, matched=?, dirty=0 WHERE group_id=?",
        (next_version, matched, group_id),
    )
    return {"group_id": group_id, "sealed": True, "basis_version": next_version,
            "matched": matched, "windows": len(windows), "dwells": len(dwells)}


def sync_group(db, group_id):
    """Recompute only when sealing state or dwell inputs may have moved."""
    group = db.execute(
        "SELECT * FROM attribution_group WHERE group_id=?", (group_id,),
    ).fetchone()
    windows = group_windows(db, group_id)
    sealed = bool(windows) and all(window_sealed(db, row) for row in windows)
    if group["dirty"] or (sealed and not group["sealed"]):
        return recompute_group(db, group_id)
    return {"group_id": group_id, "sealed": bool(group["sealed"]),
            "basis_version": group["basis_version"], "matched": group["matched"]}


def sync_decision_groups(db, decision_id):
    return [sync_group(db, group_id) for group_id in groups_for_decision(db, decision_id)]


def assignment_for(db, decision_id, exposure_id):
    row = db.execute(
        """SELECT a.* FROM dwell_assignment a
             JOIN attribution_member m ON m.group_id=a.group_id
            WHERE a.decision=? AND a.exposure_id=?
              AND a.basis_version=(SELECT basis_version FROM attribution_group
                                    WHERE group_id=a.group_id)""",
        (decision_id, exposure_id),
    ).fetchone()
    return None if row is None else dict(row)


def group_basis(db, group_id):
    row = db.execute(
        "SELECT * FROM attribution_group WHERE group_id=?", (group_id,),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "group_missing", "No such attribution group")
    return dict(row)
