"""Read-only continuity for runs of the currently authorized automation."""

from .automation_reporting import task_record
from .automation_findings import read_findings
from .query import _customer_scope


def read_history(store, c, job, access, value):
    if value.history_run_id:
        row = c.execute(
            """SELECT r.*,a.owner_id,a.corp_id,a.name FROM automation_runs r
            JOIN automations a ON a.automation_id=r.automation_id
            WHERE r.run_id=%s AND r.automation_id=%s""",
            (value.history_run_id, job["automation_id"]),
        ).fetchone()
        if row is None:
            raise PermissionError("History is limited to this automation's runs.")
        # Summaries/files can mix customers, so check the whole report against
        # the current execution scope, including a group-origin restriction.
        scope, params = _customer_scope(access, alias="c")
        if c.execute(
            f"""SELECT 1 FROM automation_findings f LEFT JOIN customers c ON c.record_id=f.record_id
            WHERE f.run_id=%s AND (c.record_id IS NULL OR NOT COALESCE(({scope}),FALSE)) LIMIT 1""",
            (row["run_id"], *params),
        ).fetchone():
            raise PermissionError("Current task access does not cover this historical report.")
        outcome = store.task_outcome(c, row, job["owner_id"])
        result = {"history_run": outcome, **read_findings(c, row, access, value.after)}
        if not value.after:
            result["history_report"] = {
                "workspace_id": row["run_id"],
                "files": outcome["accepted_report_files"] or outcome["draft_report_files"],
                "draft": not outcome["outputs_saved"],
            }
        return result

    params = [job["automation_id"], job["run_id"]]
    before = ""
    if value.after:
        anchor = c.execute(
            "SELECT created_at,run_id FROM automation_runs WHERE run_id=%s AND automation_id=%s",
            (value.after, job["automation_id"]),
        ).fetchone()
        if anchor is None:
            raise ValueError("History cursor is not a run of this automation.")
        before = "AND (created_at<%s OR (created_at=%s AND run_id<%s))"
        params.extend([anchor["created_at"], anchor["created_at"], anchor["run_id"]])
    rows = c.execute(
        f"""SELECT run_id,status,since_at,through_at,created_at,completed_at FROM automation_runs
        WHERE automation_id=%s AND run_id<>%s {before}
        ORDER BY created_at DESC,run_id DESC LIMIT 51""", params,
    ).fetchall()
    return {
        "history_runs": [{key: val.isoformat() if hasattr(val, "isoformat") else val
                          for key, val in row.items()} for row in rows[:50]],
        "next_cursor": rows[49]["run_id"] if len(rows) > 50 else None,
    }


def recent_runs(store, c, job, access):
    """Small factual overview; full reports remain available through history."""
    rows = c.execute(
        "SELECT run_id,status,since_at,through_at,completed_at FROM automation_runs "
        "WHERE automation_id=%s AND run_id<>%s ORDER BY created_at DESC,run_id DESC LIMIT 5",
        (job['automation_id'], job['run_id']),
    ).fetchall()
    scope, params = _customer_scope(access, alias='c')
    for row in rows:
        task = task_record(c, row['run_id'])
        result = (task or {}).get('result') or {}
        record = result.get('run_state') or {}
        # An old summary may mention customers no longer in the current scope.
        restricted = c.execute(
            "SELECT 1 FROM automation_findings f LEFT JOIN customers c ON c.record_id=f.record_id "
            f"WHERE f.run_id=%s AND (c.record_id IS NULL OR NOT COALESCE(({scope}),FALSE)) LIMIT 1",
            (row['run_id'], *params),
        ).fetchone()
        row['summary'] = None if restricted else record.get('summary')
        row['population'] = None if restricted else result.get('population')
        row['delivery_requested'] = record.get('deliver', True)
        row['delivery'] = {r['status']: r['n'] for r in c.execute(
            "SELECT status,COUNT(*) n FROM automation_jobs WHERE run_id=%s AND phase='deliver' GROUP BY status",
            (row['run_id'],),
        ).fetchall()}
    return {'recent_runs': [{k: v.isoformat() if hasattr(v, 'isoformat') else v for k, v in row.items()} for row in rows]}
