"""Generate versioned training labels from ceramic market exposures and dwell events."""
from math import log1p

from ..errors import ServiceError
from . import catalog, decisions, revisions, signals

ACTION = "sample-stall-exposure"
OBSERVATIONS = {"stall-dwell", "stall-pass"}
DISPOSITIONS = {"exported", "quarantined"}


def candidate(data):
    return catalog.require_features(data, {"popularity": (0, 100), "category": (1, 20),
                                           "stall": (1, 1000), "covered": (0, 1)})


def validate(data):
    return catalog.require_features(data, {"label_delay": (1, 86400), "dwell_minimum": (1, 3600),
                                           "max_exposures": (1, 15), "repeat_minutes": (1, 120),
                                           "prior_weight": (0, 100), "covered_weight": (0, 100)})


def check_signal(db, data):
    entry = _signal_identity(db, data)
    issue = decisions.read(db, entry.subject)
    if not issue["created"] <= entry.time < issue["body"]["label_until"]:
        raise ServiceError(409, "outside_attribution_window", "Signal falls outside the label window")
    _signal_value(entry)
    return entry


def _signal_identity(db, data):
    entry = signals.Observation.parse(data)
    if entry.kind not in OBSERVATIONS:
        raise ValueError("Only dwell and pass events qualify")
    issue = decisions.read(db, entry.subject)
    body = issue["body"]
    item = next((exposure for exposure in body["exposures"]
                 if exposure["id"] == entry.details.get("id")), None)
    if entry.details.get("visitor") != body["visitor"] or item is None:
        raise ServiceError(422, "exposure_mismatch", "Signal does not identify a sampled stall and visitor")
    if entry.details.get("position") != item["position"]:
        raise ServiceError(422, "position_mismatch", "Signal position differs from the emitted sample")
    if entry.details.get("stall") not in (None, item["stall"]):
        raise ServiceError(422, "stall_mismatch", "Signal stall differs from the emitted sample")
    if "stall" not in entry.details:
        # Backfill the physical stall so attribution groups can key on it even
        # when the producer omitted it from the event details.
        entry.details["stall"] = item["stall"]
    return entry


def _signal_value(entry):
    if entry.kind == "stall-pass":
        revisions.number(entry.value, 0, 0)
    else:
        revisions.number(entry.value, 1, 3600)


def check_correction(db, data):
    # A correction may legitimately move event time after the window closed; only
    # the subject/stall/position identity and the value domain are validated.
    entry = _signal_identity(db, data)
    _signal_value(entry)
    return entry


def recent_ids(db, key, visitor, now, horizon):
    rows = db.execute(
        "SELECT decision FROM delivered_decision WHERE key=? AND created>=? AND created<=? "
        "ORDER BY created DESC,decision DESC LIMIT 100", (key, max(0, now-horizon), now),
    ).fetchall()
    seen = set()
    for row in rows:
        saved = decisions.read(db, row["decision"])["body"]
        if saved["visitor"] == visitor:
            seen.update(item["id"] for item in saved["exposures"])
    return seen


def compute(db, listing, current, when, data):
    category = revisions.number(data["category"], 1, 20)
    visitor = revisions.identifier(data["visitor"])
    config = current.content
    candidates = catalog.qualified(listing, when)
    older = recent_ids(db, listing.key, visitor, when, config["repeat_minutes"]*60)
    scored = []
    for item in candidates:
        f = item["facets"]
        if f["category"] != category or item["id"] in older:
            continue
        score = log1p(f["popularity"]) * config["prior_weight"] + f["covered"] * config["covered_weight"]
        scored.append((score, f["stall"], item["id"]))
    scored.sort(key=lambda rank: (-rank[0], rank[1], rank[2]))
    exposed = []
    used_stalls = set()
    for _, stall, key in scored:
        if stall in used_stalls:
            continue
        used_stalls.add(stall)
        exposed.append({"id": key, "stall": stall, "position": len(exposed)+1})
        if len(exposed) == config["max_exposures"]:
            break
    return {"exposures": exposed, "visitor": visitor, "label_until": when+config["label_delay"],
            "dwell_threshold": config["dwell_minimum"], "count": len(exposed)}


def labels(db, data):
    issue = decisions.read(db, data["decision"])
    facts = issue["body"]
    ended = facts["label_until"]
    closed = min(signals.watermark(db, kind) for kind in OBSERVATIONS)
    if closed < ended:
        return {"label_status": "awaiting_events", "sample": [], "closed_before": closed}
    # Reconcile every group this decision belongs to. Overlapping windows of the
    # same visitor-stall pair are matched together, never window by window.
    from . import attribution
    for synced in attribution.sync_decision_groups(db, issue["decision"]):
        if not synced["sealed"]:
            return {"label_status": "awaiting_events", "sample": [], "closed_before": closed}
    passes = signals.window(db, issue["decision"], "stall-pass", issue["created"], ended-1, 1000)
    if len(passes) == 1000:
        raise ServiceError(409, "label_overflow", "Too many signals for a bounded attribution window")
    results = []
    for exposure in facts["exposures"]:
        assignment = attribution.assignment_for(db, issue["decision"], exposure["id"])
        evidence = [] if assignment is None else [assignment["event"]]
        maximum_dwell = 0
        if assignment is not None:
            maximum_dwell = signals.read_one(db, assignment["event"])["value"]
        results.append(exposure | {"label": int(assignment is not None),
                                   "maximum_dwell": maximum_dwell,
                                   "signals": evidence})
    return {"label_status": "ready", "sample": results, "closed_before": closed,
            "catalog_generation": issue["sources"][0]["generation"],
            "label_policy": issue["sources"][1]["revision"]}


def cohort_report(db, data):
    since = revisions.number(data["since"])
    key = revisions.identifier(data["key"])
    decisions_tail = decisions.list_recent(db, {"key": key, "since": since, "limit": 100})
    tally = {"pending": 0, "ready": 0, "positive": 0}
    for issue in decisions_tail["decisions"]:
        row = labels(db, {"decision": issue["decision"]})
        if row["label_status"] == "ready":
            tally["ready"] += 1
            tally["positive"] += sum(item["label"] for item in row["sample"])
        else:
            tally["pending"] += 1
    return {"key": key, "since": since, "counts": tally}


EXTRA_ACTIONS = {"export-stall-training-labels": labels, "inspect-sample-cohort": cohort_report}


def inspect_signal_quality(db, data):
    decision = decisions.read(db, data["decision"])
    until = decision["body"]["label_until"]
    inclusive = min(revisions.number(data["time"]), until - 1)
    if inclusive < decision["created"]:
        raise ValueError("Signal inspection precedes this exposure")
    spans = {}
    for kind in sorted(OBSERVATIONS):
        rows = signals.window(db, decision["decision"], kind, decision["created"], inclusive)
        spans[kind] = {"events": len(rows), "seen": sorted({r["details"]["id"] for r in rows}),
                       "closed_before": signals.watermark(db, kind)}
    return {"decision": decision["decision"], "signals": spans,
            "exposed": [row["id"] for row in decision["body"]["exposures"]]}


EXTRA_ACTIONS["inspect-sample-signals"] = inspect_signal_quality
