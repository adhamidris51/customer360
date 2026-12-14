"""Task-owned finding inspection and explicit, retry-safe correction."""
from .query import _customer_scope


def require_customer(c, access, record_id):
    scope, params = _customer_scope(access, alias="c")
    if not c.execute(f"SELECT 1 FROM customers c WHERE c.record_id=%s AND ({scope})",
                     (record_id, *params)).fetchone():
        raise PermissionError("Finding customer is outside the run's current access.")


def read_findings(c, job, access, after=None):
    scope, params = _customer_scope(access, alias="c")
    rows = c.execute(
        f"""SELECT f.finding_id,f.record_id,f.payload FROM automation_findings f
        JOIN customers c ON c.record_id=f.record_id WHERE f.run_id=%s
        AND f.finding_id>%s AND ({scope}) ORDER BY f.finding_id LIMIT 101""",
        (job["run_id"], after or "", *params),
    ).fetchall()
    return {"findings": rows[:100], "next_cursor": rows[99]["finding_id"] if len(rows) > 100 else None}


def correct_finding(c, job, access, value):
    from .automation_store import finding_id_for, FINDING_PAYLOAD_BYTES
    import json

    replacement = value.replacement
    new_id = None
    if replacement is not None:
        encoded = json.dumps(replacement.payload, sort_keys=True, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode()) > FINDING_PAYLOAD_BYTES:
            raise ValueError("A finding payload exceeds the 64 KiB limit.")
        require_customer(c, access, replacement.record_id)
        new_id = finding_id_for(job["run_id"], replacement.record_id, replacement.payload)
    receipt = c.execute("SELECT * FROM automation_finding_changes WHERE finding_id=%s AND run_id=%s",
                        (value.finding_id, job["run_id"])).fetchone()
    if receipt:
        require_customer(c, access, receipt["record_id"])
        if receipt["replacement_id"] != new_id:
            raise ValueError("This finding was already changed. Read current findings before correcting it.")
        return {"finding_id": value.finding_id, "replacement_id": new_id, "already_applied": True}
    previous = c.execute("SELECT * FROM automation_findings WHERE finding_id=%s AND run_id=%s FOR UPDATE",
                         (value.finding_id, job["run_id"])).fetchone()
    if previous is None:
        raise ValueError("Finding is not a current record of this run.")
    require_customer(c, access, previous["record_id"])
    if new_id == value.finding_id:
        return {"finding_id": value.finding_id, "replacement_id": new_id, "unchanged": True}
    if new_id and c.execute("SELECT 1 FROM automation_finding_changes WHERE finding_id=%s", (new_id,)).fetchone():
        raise ValueError("That replacement was previously superseded. Read current findings first.")
    if replacement:
        c.execute("""INSERT IGNORE INTO automation_findings
            (finding_id,run_id,automation_id,record_id,payload) VALUES (%s,%s,%s,%s,%s)""",
            (new_id, job["run_id"], job["automation_id"], replacement.record_id, replacement.payload))
    c.execute("""INSERT INTO automation_finding_changes
        (finding_id,run_id,record_id,previous_payload,replacement_id,reason) VALUES (%s,%s,%s,%s,%s,%s)""",
        (value.finding_id, job["run_id"], previous["record_id"], previous["payload"], new_id, value.reason))
    c.execute("DELETE FROM automation_findings WHERE finding_id=%s AND run_id=%s", (value.finding_id, job["run_id"]))
    return {"finding_id": value.finding_id, "replacement_id": new_id, "already_applied": False}
