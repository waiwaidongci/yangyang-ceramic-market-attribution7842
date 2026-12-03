"""Training-label batches with sign-off, voiding and immutable replacement.

A batch snapshots the labels produced by the current attribution basis of one or
more exposure decisions. Reissuing a batch after an attribution recomputation:

* voids every unsigned batch of the affected groups (its labels are discarded);
* never rewrites a signed batch: the original stays readable with its own labels
  and basis, and is superseded as a group by a fresh replacement batch.

The batch identifier is a natural key, so retries and re-delivery never create a
second batch and always read back the labels and evidence captured at issue time.
"""
from ..codec import encode
import json
from ..errors import ServiceError
from . import attribution, decisions, revisions
from .signals import read_one

UNSIGNED = "unsigned"
SIGNED = "signed"
VOID = "void"
SUPERSEDED = "superseded"
TERMINAL = {SIGNED, VOID, SUPERSEDED}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS training_batch (
            batch TEXT PRIMARY KEY,
            key TEXT NOT NULL,
            issued INTEGER NOT NULL,
            state TEXT NOT NULL,
            basis_versions TEXT NOT NULL,
            catalog_generation INTEGER NOT NULL,
            policy_revision INTEGER NOT NULL,
            replacement_of TEXT,
            signed INTEGER,
            sign_note TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS training_batch_label (
            batch TEXT NOT NULL,
            decision TEXT NOT NULL,
            exposure_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            label INTEGER NOT NULL,
            maximum_dwell INTEGER NOT NULL,
            basis_version INTEGER NOT NULL,
            evidence TEXT NOT NULL,
            PRIMARY KEY(batch, decision, exposure_id)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS training_batch_state ON training_batch(key, state, issued)
    """)


def _issue_basis(db, group_ids):
    versions = []
    for group_id in group_ids:
        basis = attribution.group_basis(db, group_id)
        if not basis["sealed"]:
            return None
        versions.append({"group_id": group_id, "basis_version": basis["basis_version"]})
    return sorted(versions, key=lambda item: item["group_id"])


def _label_rows(db, decision_id, record):
    facts = record["body"]
    for exposure in facts["exposures"]:
        assignment = attribution.assignment_for(db, decision_id, exposure["id"])
        yield {
            "decision": decision_id, "id": exposure["id"], "stall": exposure["stall"],
            "position": exposure["position"],
            "label": int(assignment is not None),
            "maximum_dwell": 0 if assignment is None else read_one(db, assignment["event"])["value"],
            "basis_version": 0 if assignment is None else assignment["basis_version"],
            "evidence": [] if assignment is None else [assignment["event"]],
        }


def _obsolete_batches(db, group_basis_pairs):
    """Return batch rows whose captured basis no longer matches its groups."""
    obsolete = []
    rows = db.execute(
        "SELECT * FROM training_batch WHERE state IN (?,?)", (UNSIGNED, SIGNED),
    ).fetchall()
    wanted = {pair["group_id"]: pair["basis_version"] for pair in group_basis_pairs}
    for row in rows:
        versions = json.loads(row["basis_versions"])
        if any(wanted.get(item["group_id"]) not in (None, item["basis_version"])
               for item in versions):
            obsolete.append(row)
    return obsolete


def _retire_obsolete(db, group_basis_pairs):
    for row in _obsolete_batches(db, group_basis_pairs):
        if row["state"] == UNSIGNED:
            db.execute(
                "UPDATE training_batch SET state=? WHERE batch=?", (VOID, row["batch"]),
            )
        # Signed batches are retired only when an explicit replacement is issued.


def create_batch(db, data):
    batch = revisions.identifier(data["batch"])
    key = revisions.identifier(data["key"])
    when = revisions.number(data["time"])
    decision_ids = [revisions.identifier(item) for item in data["decisions"]]
    if not decision_ids or len(decision_ids) != len(set(decision_ids)):
        raise ValueError("Provide one or more distinct exposure decisions")
    replacement_of = data.get("replacement_of")
    if replacement_of is not None:
        replacement_of = revisions.identifier(replacement_of)

    existing = db.execute("SELECT * FROM training_batch WHERE batch=?", (batch,)).fetchone()
    if existing:
        result = read_batch(db, batch)
        if result["key"] != key or result["decisions"] != decision_ids:
            raise ServiceError(409, "batch_changed",
                               "Batch identifier already binds different decisions")
        return result | {"inserted": False}

    group_ids = []
    for decision_id in decision_ids:
        record = decisions.read(db, decision_id)
        if record["key"] != key:
            raise ServiceError(422, "decision_key_mismatch", "Decision belongs to another key")
        for synced in attribution.sync_decision_groups(db, decision_id):
            if not synced["sealed"]:
                raise ServiceError(409, "group_unsealed",
                                   "Attribution group is not fully sealed; close its windows first")
        group_ids.extend(attribution.groups_for_decision(db, decision_id))
    group_ids = sorted(set(group_ids))
    basis = _issue_basis(db, group_ids)
    _retire_obsolete(db, basis)

    if replacement_of is not None:
        prior = db.execute(
            "SELECT * FROM training_batch WHERE batch=?", (replacement_of,),
        ).fetchone()
        if prior is None:
            raise ServiceError(404, "batch_missing", "Replacement target batch does not exist")
        if prior["state"] != SIGNED:
            raise ServiceError(409, "batch_not_signed", "Only signed batches are replaced")
        if prior["key"] != key:
            raise ServiceError(422, "decision_key_mismatch", "Replacement target belongs to another key")

    labels = []
    catalog_generation = policy_revision = None
    for decision_id in decision_ids:
        record = decisions.read(db, decision_id)
        catalog_generation = record["sources"][0]["generation"]
        policy_revision = record["sources"][1]["revision"]
        for row in _label_rows(db, decision_id, record):
            labels.append(row)
    db.execute(
        """INSERT INTO training_batch
           (batch,key,issued,state,basis_versions,catalog_generation,policy_revision,
            replacement_of,signed,sign_note)
           VALUES (?,?,?,?,?,?,?,?,NULL,NULL)""",
        (batch, key, when, UNSIGNED, encode(basis), catalog_generation, policy_revision,
         replacement_of),
    )
    for row in labels:
        db.execute(
            "INSERT INTO training_batch_label VALUES (?,?,?,?,?,?,?,?)",
            (batch, row["decision"], row["id"], row["position"], row["label"],
             row["maximum_dwell"], row["basis_version"], encode(row["evidence"])),
        )
    if replacement_of is not None:
        db.execute(
            "UPDATE training_batch SET state=? WHERE batch=?", (SUPERSEDED, replacement_of),
        )
    return read_batch(db, batch) | {"inserted": True}


def read_batch(db, batch):
    row = db.execute(
        "SELECT * FROM training_batch WHERE batch=?", (revisions.identifier(batch),),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "batch_missing", "No training batch with this identifier")
    labels = []
    for item in db.execute(
        "SELECT * FROM training_batch_label WHERE batch=? ORDER BY decision,position",
            (row["batch"],)):
        label = dict(item)
        label["evidence"] = json.loads(label["evidence"])
        if label["basis_version"] == 0:
            label["basis_version"] = None
        labels.append(label)
    decisions_in_batch = [item["decision"] for item in db.execute(
        "SELECT DISTINCT decision FROM training_batch_label WHERE batch=? ORDER BY decision",
        (row["batch"],),
    )]
    sign_off = None
    if row["signed"] is not None:
        sign_off = {"time": row["signed"], "note": row["sign_note"]}
    replacement = None
    if row["state"] == SUPERSEDED:
        replacement = db.execute(
            "SELECT batch FROM training_batch WHERE replacement_of=? ORDER BY issued DESC LIMIT 1",
            (row["batch"],),
        ).fetchone()
        replacement = replacement["batch"] if replacement else None
    return {
        "batch": row["batch"], "key": row["key"], "issued": row["issued"],
        "state": row["state"], "decisions": decisions_in_batch,
        "basis": json.loads(row["basis_versions"]),
        "catalog_generation": row["catalog_generation"],
        "policy_revision": row["policy_revision"],
        "replacement_of": row["replacement_of"], "replaced_by": replacement,
        "sign_off": sign_off, "labels": labels,
    }


def sign_batch(db, data, permitted_note=240):
    batch = revisions.identifier(data["batch"])
    when = revisions.number(data["time"])
    note = data.get("note", "")
    if not isinstance(note, str) or len(note) > permitted_note:
        raise ValueError("Provide a note no longer than 240 characters")
    row = db.execute("SELECT state,signed,sign_note,issued FROM training_batch WHERE batch=?",
                     (batch,)).fetchone()
    if row is None:
        raise ServiceError(404, "batch_missing", "No training batch with this identifier")
    if row["state"] == SIGNED:
        if (row["signed"], row["sign_note"]) == (when, note):
            return read_batch(db, batch) | {"closed": False}
        raise ServiceError(409, "batch_signed", "This batch already has a different sign-off")
    if row["state"] in TERMINAL:
        raise ServiceError(409, "batch_final", f"A {row['state']} batch cannot be signed")
    db.execute(
        "UPDATE training_batch SET state=?, signed=?, sign_note=? WHERE batch=?",
        (SIGNED, when, note, batch),
    )
    return read_batch(db, batch) | {"closed": True}


def list_batches(db, data):
    key = revisions.identifier(data["key"])
    since = revisions.number(data.get("since", 0))
    limit = revisions.number(data.get("limit", 20), 1, 100)
    rows = db.execute(
        "SELECT batch,issued,state,replacement_of FROM training_batch "
        "WHERE key=? AND issued>=? ORDER BY issued DESC,batch DESC LIMIT ?",
        (key, since, limit),
    )
    return {"key": key, "since": since,
            "batches": [dict(row) for row in rows]}
