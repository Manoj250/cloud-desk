"""Running cost estimates (list prices x uptime + measured egress) and the session history database.

Estimates only: the real bill, with credits and taxes, is in Cloud Billing.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import urllib.parse

from . import compute, config, gcp, state, util

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  instance_id TEXT UNIQUE NOT NULL,
  project TEXT, region TEXT, zone TEXT,
  machine TEXT, vcpu INTEGER, ram_gb REAL, gpu TEXT, gpu_count INTEGER, spot INTEGER,
  res TEXT, max_hours REAL,
  rate_fixed_hr REAL, rate_egress_gib REAL, rates_json TEXT,
  started TEXT NOT NULL, last_seen TEXT, ended TEXT, end_reason TEXT,
  hours REAL DEFAULT 0, egress_gib REAL DEFAULT 0, ingress_gib REAL DEFAULT 0,
  fixed_cost REAL DEFAULT 0, egress_cost REAL DEFAULT 0, total_cost REAL DEFAULT 0,
  kind TEXT DEFAULT 'desktop', name TEXT
);
"""


def traffic_gib(st: dict, start: dt.datetime, end: dt.datetime, direction: str = "sent") -> float | None:
    """GiB the VM sent or received, from Cloud Monitoring byte counters (lag ~3-4 min)."""
    if not st.get("instance_id"):
        return None
    q = {
        "filter": (
            f'metric.type="compute.googleapis.com/instance/network/{direction}_bytes_count" '
            f'AND resource.labels.instance_id="{st["instance_id"]}"'
        ),
        "interval.startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "interval.endTime": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "aggregation.alignmentPeriod": f"{max(60, int((end - start).total_seconds()))}s",
        "aggregation.perSeriesAligner": "ALIGN_SUM",
    }
    try:
        data = gcp.api_get(
            f"https://monitoring.googleapis.com/v3/projects/{st['project']}/timeSeries?" + urllib.parse.urlencode(q)
        )
    except OSError:
        return None
    total = sum(int(p["value"].get("int64Value", 0)) for ts in data.get("timeSeries", []) for p in ts.get("points", []))
    return total / 2**30


def free_gcs_gib(st: dict, end: dt.datetime) -> float:
    """GiB a profile VM sent to Cloud Storage (sync, ~/Cloud): same-region traffic, so not billed as egress.

    The VM counts it (guest attribute cdesk/gapi-bytes); the highest value seen is kept in the session state.
    """
    if not st.get("profile"):
        return 0.0
    if end >= util.now() - dt.timedelta(minutes=2):
        try:
            seen = int(compute.guest_attrs(st).get("gapi-bytes") or 0)
        except (ValueError, util.CdeskError):
            seen = 0
        if seen > st.get("gapi_bytes", 0):
            st["gapi_bytes"] = seen
            cur = state.load()
            if cur and cur.get("instance_id") == st.get("instance_id"):
                state.save(st)
    return st.get("gapi_bytes", 0) / 2**30


def estimate(
    rates: dict,
    hours: float,
    egress_gib: float | None,
    ingress_gib: float | None,
    deadline: dt.datetime | None,
    end: dt.datetime,
) -> dict:
    c = {
        "hours": hours,
        "fixed": hours * rates["fixed_hr"],
        "egress_gib": egress_gib,
        "ingress_gib": ingress_gib,
        "egress": (egress_gib or 0.0) * rates["egress_gib"],
    }
    c["total"] = c["fixed"] + c["egress"]
    c["left_min"] = max(0, (deadline - end).total_seconds() / 60) if deadline else None
    return c


def format_line(c: dict, end: dt.datetime) -> str:
    h, m = divmod(int(c["hours"] * 60), 60)
    eg = f"{c['egress_gib']:.2f} GiB = ${c['egress']:.3f}" if c["egress_gib"] is not None else "n/a yet"
    ing = f"{c['ingress_gib']:.2f} GiB (free)" if c["ingress_gib"] is not None else "n/a yet"
    left = f" | auto-delete in {int(c['left_min'] // 60)}h{int(c['left_min'] % 60):02d}m" if c["left_min"] else ""
    return (
        f"[{end.astimezone().strftime('%H:%M')}] up {h}h{m:02d}m | VM ${c['fixed']:.3f} "
        f"| out {eg} | in {ing} | TOTAL ~${c['total']:.3f}{left}"
    )


def cost_now(st: dict, end: dt.datetime | None = None, record: bool = True) -> dict:
    """Cost of a session so far (or up to `end`); also updates its history row unless record=False."""
    start = dt.datetime.fromisoformat(st["created"])
    end = end or util.now()
    sent = traffic_gib(st, start, end, "sent")
    if sent is not None:
        sent = max(0.0, sent - free_gcs_gib(st, end))
    deadline = dt.datetime.fromisoformat(st["deadline"]) if st.get("deadline") else None
    c = estimate(
        st["rates"],
        max(0.0, (end - start).total_seconds() / 3600),
        sent,
        traffic_gib(st, start, end, "received"),
        deadline,
        end,
    )
    c["line"] = format_line(c, end)
    if record:
        try:
            record_cost(st, c, end)
        except sqlite3.Error as e:
            util.log(f"(history not saved: {e})")
    return c


# ----------------------------------------------------------------------------- history
def db() -> sqlite3.Connection:
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(config.DB_FILE, timeout=10)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    cols = {r["name"] for r in con.execute("PRAGMA table_info(sessions)")}
    for col, decl in (("kind", "TEXT DEFAULT 'desktop'"), ("name", "TEXT")):  # databases from older versions
        if col not in cols:
            con.execute(f"ALTER TABLE sessions ADD COLUMN {col} {decl}")
    return con


def record_launch(st: dict) -> None:
    sp = st.get("spec") or {}
    created = dt.datetime.fromisoformat(st["created"])
    max_h = (dt.datetime.fromisoformat(st["deadline"]) - created).total_seconds() / 3600 if st.get("deadline") else None
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO sessions (instance_id, project, region, zone, machine, vcpu, ram_gb, gpu,"
            " gpu_count, spot, res, max_hours, rate_fixed_hr, rate_egress_gib, rates_json, started, last_seen,"
            " kind, name) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                st["instance_id"],
                st["project"],
                st["region"],
                st["zone"],
                sp.get("machine"),
                sp.get("vcpu"),
                sp.get("ram_gb"),
                sp.get("gpu", "none"),
                sp.get("gpu_count", 0),
                int(bool(sp.get("spot"))),
                st.get("res"),
                max_h,
                st["rates"]["fixed_hr"],
                st["rates"]["egress_gib"],
                json.dumps(st["rates"]),
                st["created"],
                st["created"],
                st.get("kind", "desktop"),
                st.get("name"),
            ),
        )


def record_cost(st: dict, c: dict, end: dt.datetime, ended_reason: str | None = None) -> None:
    """Update a session's totals; with ended_reason, close it. A closed session is never rewritten."""
    record_launch(st)
    with db() as con:
        row = con.execute("SELECT ended FROM sessions WHERE instance_id=?", (st["instance_id"],)).fetchone()
        if row and row["ended"]:
            return
        con.execute(
            "UPDATE sessions SET hours=?, egress_gib=?, ingress_gib=?, fixed_cost=?, egress_cost=?,"
            " total_cost=?, last_seen=?, ended=?, end_reason=? WHERE instance_id=?",
            (
                c["hours"],
                c["egress_gib"] or 0,
                c["ingress_gib"] or 0,
                c["fixed"],
                c["egress"],
                c["total"],
                end.isoformat(),
                end.isoformat() if ended_reason else None,
                ended_reason,
                st["instance_id"],
            ),
        )


def close(st: dict, reason: str, end: dt.datetime | None = None) -> dict:
    """Final cost of a session, recorded as ended."""
    end = end or util.now()
    c = cost_now(st, end, record=False)
    record_cost(st, c, end, reason)
    return c


def session_closed(st: dict) -> bool:
    with db() as con:
        row = con.execute("SELECT ended FROM sessions WHERE instance_id=?", (st["instance_id"],)).fetchone()
    return bool(row and row["ended"])


def finalize_gone(st: dict) -> None:
    """The VM vanished without a teardown: close its row at the deadline or the last time it was seen."""
    if not st or session_closed(st):
        return
    deadline = dt.datetime.fromisoformat(st["deadline"]) if st.get("deadline") else None
    if deadline and util.now() >= deadline:
        end, reason = deadline, "auto-deleted (time limit)"
    else:
        with db() as con:
            row = con.execute("SELECT last_seen FROM sessions WHERE instance_id=?", (st["instance_id"],)).fetchone()
        end = dt.datetime.fromisoformat(row["last_seen"]) if row and row["last_seen"] else util.now()
        reason = "gone (spot reclaim or deleted elsewhere)"
    close(st, reason, end)


def history(limit: int = 200) -> list[dict]:
    with db() as con:
        return [dict(r) for r in con.execute("SELECT * FROM sessions ORDER BY started DESC LIMIT ?", (limit,))]


def history_rows() -> list[dict]:
    """History formatted for display (CLI and GUI)."""
    out = []
    for r in history():
        start = dt.datetime.fromisoformat(r["started"]).astimezone()
        h, m = divmod(int((r["hours"] or 0) * 60), 60)
        out.append(
            {
                "id": r["id"],
                "date": start.strftime("%Y-%m-%d %H:%M"),
                "region": r["region"],
                "machine": r["machine"],
                "spec": f"{r['vcpu']} vCPU / {r['ram_gb']:g} GB",
                "gpu": "-" if r["gpu"] in (None, "none") else f"{r['gpu_count']}x {r['gpu'].upper()}",
                "type": "spot" if r["spot"] else "on-demand",
                "res": r["res"] or "",
                "duration": f"{h}h{m:02d}m",
                "out": f"{r['egress_gib'] or 0:.2f}",
                "in": f"{r['ingress_gib'] or 0:.2f}",
                "rate": f"{r['rate_fixed_hr'] or 0:.4f}",
                "total": r["total_cost"] or 0.0,
                "status": r["end_reason"] or "running",
                "kind": r["kind"] or "desktop",
                "name": r["name"] or "",
            }
        )
    return out
