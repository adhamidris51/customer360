"""Scoped execution summaries shared by the portal and progress delivery."""

from .query import _customer_scope


def run_overview(service, run, access):
    scope, params = _customer_scope(access, alias="c")
    with service.db.connection() as c:
        counts = c.execute(
            f"""SELECT j.phase,j.status,COUNT(*) count FROM automation_jobs j
            LEFT JOIN customers c ON c.record_id=j.record_id WHERE j.run_id=%s
            AND (j.record_id IS NULL OR ({scope})) GROUP BY j.phase,j.status""",
            (run["run_id"], *params),
        ).fetchall()
        task = run["definition"].get("selection") is None
        if task:
            summary = c.execute(
                f"""SELECT COUNT(*) findings,COUNT(DISTINCT f.record_id) records
                FROM automation_findings f JOIN customers c ON c.record_id=f.record_id
                WHERE f.run_id=%s AND ({scope})""", (run["run_id"], *params),
            ).fetchone()
        else:
            summary = c.execute(
                f"""SELECT COUNT(*) selected,COUNT(DISTINCT j.record_id) records,
                SUM(k.duration_seconds) duration_seconds,MIN(k.occurred_at) first_call_at,
                MAX(k.occurred_at) last_call_at,
                GROUP_CONCAT(DISTINCT k.region ORDER BY k.region SEPARATOR ', ') regions
                FROM automation_jobs j JOIN customers c ON c.record_id=j.record_id
                LEFT JOIN calls k ON k.call_id=JSON_UNQUOTE(JSON_EXTRACT(j.payload,'$.call_id'))
                WHERE j.run_id=%s AND j.phase='analyze' AND ({scope})""",
                (run["run_id"], *params),
            ).fetchone()
        notifications = c.execute(
            "SELECT kind,status,last_error,delivered_at FROM automation_notifications WHERE run_id=%s ORDER BY notification_id",
            (run["run_id"],),
        ).fetchall() if task else []
        cards = c.execute(
            """SELECT status,error,last_update,destination FROM automation_progress
            WHERE run_id=%s ORDER BY out_track_id""", (run["run_id"],),
        ).fetchall(json_columns=("destination",))
    definition = run["definition"]
    preparation = any(x["phase"] == "plan" for x in counts)
    is_calls = definition.get("selection") == "new_calls" or (
        (definition.get("query") or {}).get("entity") == "calls"
        and not (definition.get("query") or {}).get("group_by")
    )
    recipients = []
    for item in definition["destinations"]:
        try:
            recipients.append(service.destination(run["corp_id"], item)["display_name"])
        except PermissionError:
            recipients.append("Recipient access unavailable")
    return {
        "run_id": run["run_id"], "automation_id": run["automation_id"],
        "name": definition["name"] if preparation else run["name"],
        "status": run["status"], "paused": bool(run["paused"]),
        "created_at": run["created_at"], "started_at": run["started_at"],
        "completed_at": run["completed_at"], "timezone": definition["timezone"],
        "counts": counts, "summary": summary, "task": task, "unit": "calls" if is_calls else "customers",
        "delivery": definition["delivery"], "output_instructions": definition.get("output_instructions", ""),
        "report_destinations": recipients,
        "progress_cards": cards, "notifications": notifications,
    }
