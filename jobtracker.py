#!/usr/bin/env python3
"""
jobtracker — a command line job application tracker.

Stores applications in a local SQLite database and reports on pipeline
health: how many you sent, what came back, and where things stall.

Usage:
    python3 jobtracker.py add "Morgan Stanley" "Technology Analyst"
    python3 jobtracker.py list --status applied
    python3 jobtracker.py status 3 phone_screen
    python3 jobtracker.py stats
    python3 jobtracker.py stale
    python3 jobtracker.py export applications.csv
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

DB_PATH = Path.home() / ".jobtracker.db"

# Ordered pipeline. Index position is used to measure how far an
# application progressed, so keep this in funnel order.
PIPELINE = [
    "applied",
    "screen",
    "assessment",
    "phone_screen",
    "onsite",
    "offer",
]
TERMINAL = ["rejected", "ghosted", "withdrawn", "offer"]
ALL_STATUSES = PIPELINE + [s for s in TERMINAL if s not in PIPELINE]

STALE_AFTER_DAYS = 14


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------

@dataclass
class Application:
    id: int | None
    company: str
    role: str
    applied_on: str
    status: str
    source: str
    location: str
    salary: str
    link: str
    notes: str
    updated_on: str

    @property
    def days_since_update(self) -> int:
        last = datetime.strptime(self.updated_on, "%Y-%m-%d").date()
        return (date.today() - last).days

    @property
    def is_open(self) -> bool:
        return self.status not in ("rejected", "ghosted", "withdrawn")


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

class Store:
    """Thin SQLite wrapper. Owns the schema and all queries."""

    def __init__(self, path: Path = DB_PATH):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self._migrate()

    def _migrate(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS applications (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                company    TEXT NOT NULL,
                role       TEXT NOT NULL,
                applied_on TEXT NOT NULL,
                status     TEXT NOT NULL DEFAULT 'applied',
                source     TEXT DEFAULT '',
                location   TEXT DEFAULT '',
                salary     TEXT DEFAULT '',
                link       TEXT DEFAULT '',
                notes      TEXT DEFAULT '',
                updated_on TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS history (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                app_id  INTEGER NOT NULL,
                status  TEXT NOT NULL,
                on_date TEXT NOT NULL,
                FOREIGN KEY (app_id) REFERENCES applications(id)
            )
            """
        )
        self.conn.commit()

    # -- writes ------------------------------------------------------------

    def add(self, app: Application) -> int:
        cur = self.conn.execute(
            """INSERT INTO applications
               (company, role, applied_on, status, source, location,
                salary, link, notes, updated_on)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (app.company, app.role, app.applied_on, app.status, app.source,
             app.location, app.salary, app.link, app.notes, app.updated_on),
        )
        app_id = cur.lastrowid
        self._log(app_id, app.status, app.applied_on)
        self.conn.commit()
        return app_id

    def set_status(self, app_id: int, status: str) -> bool:
        today = date.today().isoformat()
        cur = self.conn.execute(
            "UPDATE applications SET status=?, updated_on=? WHERE id=?",
            (status, today, app_id),
        )
        if cur.rowcount == 0:
            return False
        self._log(app_id, status, today)
        self.conn.commit()
        return True

    def note(self, app_id: int, text: str) -> bool:
        row = self.conn.execute(
            "SELECT notes FROM applications WHERE id=?", (app_id,)
        ).fetchone()
        if row is None:
            return False
        stamped = f"[{date.today().isoformat()}] {text}"
        merged = f"{row['notes']}\n{stamped}".strip()
        self.conn.execute(
            "UPDATE applications SET notes=?, updated_on=? WHERE id=?",
            (merged, date.today().isoformat(), app_id),
        )
        self.conn.commit()
        return True

    def delete(self, app_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM applications WHERE id=?", (app_id,))
        self.conn.execute("DELETE FROM history WHERE app_id=?", (app_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def _log(self, app_id: int, status: str, on_date: str) -> None:
        self.conn.execute(
            "INSERT INTO history (app_id, status, on_date) VALUES (?,?,?)",
            (app_id, status, on_date),
        )

    # -- reads -------------------------------------------------------------

    def all(self, status: str | None = None, company: str | None = None
            ) -> list[Application]:
        sql = "SELECT * FROM applications"
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if company:
            clauses.append("company LIKE ?")
            params.append(f"%{company}%")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY date(applied_on) DESC, id DESC"
        return [Application(**dict(r)) for r in self.conn.execute(sql, params)]

    def furthest_stage(self, app_id: int) -> int:
        """Highest pipeline index this application ever reached."""
        rows = self.conn.execute(
            "SELECT status FROM history WHERE app_id=?", (app_id,)
        ).fetchall()
        reached = [PIPELINE.index(r["status"]) for r in rows
                   if r["status"] in PIPELINE]
        return max(reached) if reached else 0


# --------------------------------------------------------------------------
# reporting
# --------------------------------------------------------------------------

def render_table(apps: list[Application]) -> str:
    if not apps:
        return "No applications match that filter."
    head = f"{'ID':>3}  {'COMPANY':<24} {'ROLE':<30} {'APPLIED':<11} {'STATUS':<13} {'AGE':>4}"
    lines = [head, "-" * len(head)]
    for a in apps:
        lines.append(
            f"{a.id:>3}  {a.company[:24]:<24} {a.role[:30]:<30} "
            f"{a.applied_on:<11} {a.status:<13} {a.days_since_update:>3}d"
        )
    lines.append(f"\n{len(apps)} application(s).")
    return "\n".join(lines)


def render_stats(store: Store) -> str:
    apps = store.all()
    if not apps:
        return "Nothing tracked yet. Add one with:  jobtracker add \"Company\" \"Role\""

    total = len(apps)
    by_status: dict[str, int] = {}
    for a in apps:
        by_status[a.status] = by_status.get(a.status, 0) + 1

    # Funnel: how many applications ever reached each stage.
    funnel = {stage: 0 for stage in PIPELINE}
    for a in apps:
        reached = store.furthest_stage(a.id)
        for i, stage in enumerate(PIPELINE):
            if i <= reached:
                funnel[stage] += 1

    responded = sum(1 for a in apps if store.furthest_stage(a.id) > 0)
    rejected = by_status.get("rejected", 0)
    open_apps = sum(1 for a in apps if a.is_open)

    # Applications sent in the last 7 and 30 days.
    today = date.today()
    week = sum(1 for a in apps
               if (today - datetime.strptime(a.applied_on, "%Y-%m-%d").date()).days < 7)
    month = sum(1 for a in apps
                if (today - datetime.strptime(a.applied_on, "%Y-%m-%d").date()).days < 30)

    out = ["", "PIPELINE", "-" * 46]
    widest = max(funnel.values()) or 1
    for stage in PIPELINE:
        n = funnel[stage]
        bar = "#" * int(24 * n / widest)
        pct = (100 * n / total) if total else 0
        out.append(f"{stage:<13} {n:>3}  {bar:<24} {pct:5.1f}%")

    out += ["", "SUMMARY", "-" * 46]
    out.append(f"{'Total applications':<26} {total}")
    out.append(f"{'Still open':<26} {open_apps}")
    out.append(f"{'Rejected':<26} {rejected}")
    out.append(f"{'Response rate':<26} {100*responded/total:.1f}%")
    out.append(f"{'Sent last 7 days':<26} {week}")
    out.append(f"{'Sent last 30 days':<26} {month}")

    stale = [a for a in apps
             if a.is_open and a.days_since_update >= STALE_AFTER_DAYS]
    if stale:
        out.append(f"{'Needs follow up':<26} {len(stale)}  (run: stale)")
    return "\n".join(out)


def render_stale(store: Store) -> str:
    cutoff = STALE_AFTER_DAYS
    apps = [a for a in store.all()
            if a.is_open and a.days_since_update >= cutoff]
    apps.sort(key=lambda a: a.days_since_update, reverse=True)
    if not apps:
        return f"Nothing has been quiet for {cutoff}+ days. You're current."
    header = f"Open with no movement in {cutoff}+ days:\n"
    return header + render_table(apps)


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------

def cmd_add(store: Store, args) -> int:
    applied = args.date or date.today().isoformat()
    try:
        datetime.strptime(applied, "%Y-%m-%d")
    except ValueError:
        print("Date must be YYYY-MM-DD.", file=sys.stderr)
        return 1

    app = Application(
        id=None, company=args.company, role=args.role, applied_on=applied,
        status="applied", source=args.source, location=args.location,
        salary=args.salary, link=args.link, notes=args.notes,
        updated_on=applied,
    )
    new_id = store.add(app)
    print(f"Added #{new_id}: {args.company} — {args.role} ({applied})")
    return 0


def cmd_list(store: Store, args) -> int:
    if args.status and args.status not in ALL_STATUSES:
        print(f"Unknown status. Choose from: {', '.join(ALL_STATUSES)}",
              file=sys.stderr)
        return 1
    print(render_table(store.all(status=args.status, company=args.company)))
    return 0


def cmd_status(store: Store, args) -> int:
    if args.new_status not in ALL_STATUSES:
        print(f"Unknown status. Choose from: {', '.join(ALL_STATUSES)}",
              file=sys.stderr)
        return 1
    if not store.set_status(args.id, args.new_status):
        print(f"No application with id {args.id}.", file=sys.stderr)
        return 1
    print(f"#{args.id} → {args.new_status}")
    return 0


def cmd_note(store: Store, args) -> int:
    if not store.note(args.id, args.text):
        print(f"No application with id {args.id}.", file=sys.stderr)
        return 1
    print(f"Note added to #{args.id}.")
    return 0


def cmd_show(store: Store, args) -> int:
    matches = [a for a in store.all() if a.id == args.id]
    if not matches:
        print(f"No application with id {args.id}.", file=sys.stderr)
        return 1
    a = matches[0]
    print(f"""
#{a.id}  {a.company} — {a.role}
{'-' * 52}
Applied     {a.applied_on}
Status      {a.status}  (updated {a.updated_on}, {a.days_since_update}d ago)
Source      {a.source or '—'}
Location    {a.location or '—'}
Salary      {a.salary or '—'}
Link        {a.link or '—'}

Notes:
{a.notes or '  (none)'}
""".rstrip())
    return 0


def cmd_delete(store: Store, args) -> int:
    if not store.delete(args.id):
        print(f"No application with id {args.id}.", file=sys.stderr)
        return 1
    print(f"Deleted #{args.id}.")
    return 0


def cmd_stats(store: Store, args) -> int:
    print(render_stats(store))
    return 0


def cmd_stale(store: Store, args) -> int:
    print(render_stale(store))
    return 0


def cmd_export(store: Store, args) -> int:
    apps = store.all()
    fields = ["id", "company", "role", "applied_on", "status", "source",
              "location", "salary", "link", "notes", "updated_on"]
    with open(args.path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for a in apps:
            writer.writerow({f: getattr(a, f) for f in fields})
    print(f"Exported {len(apps)} application(s) to {args.path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="jobtracker",
        description="Track job applications and see where the pipeline stalls.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    a = sub.add_parser("add", help="record a new application")
    a.add_argument("company")
    a.add_argument("role")
    a.add_argument("--date", help="date applied, YYYY-MM-DD (default: today)")
    a.add_argument("--source", default="", help="LinkedIn, referral, careers page")
    a.add_argument("--location", default="")
    a.add_argument("--salary", default="")
    a.add_argument("--link", default="")
    a.add_argument("--notes", default="")
    a.set_defaults(func=cmd_add)

    l = sub.add_parser("list", help="list applications")
    l.add_argument("--status", help=f"filter by status ({', '.join(ALL_STATUSES)})")
    l.add_argument("--company", help="filter by company substring")
    l.set_defaults(func=cmd_list)

    s = sub.add_parser("status", help="move an application to a new stage")
    s.add_argument("id", type=int)
    s.add_argument("new_status", help=", ".join(ALL_STATUSES))
    s.set_defaults(func=cmd_status)

    n = sub.add_parser("note", help="append a dated note")
    n.add_argument("id", type=int)
    n.add_argument("text")
    n.set_defaults(func=cmd_note)

    sh = sub.add_parser("show", help="show one application in full")
    sh.add_argument("id", type=int)
    sh.set_defaults(func=cmd_show)

    d = sub.add_parser("delete", help="remove an application")
    d.add_argument("id", type=int)
    d.set_defaults(func=cmd_delete)

    st = sub.add_parser("stats", help="funnel and summary numbers")
    st.set_defaults(func=cmd_stats)

    sl = sub.add_parser("stale", help="open applications with no recent movement")
    sl.set_defaults(func=cmd_stale)

    e = sub.add_parser("export", help="write everything to CSV")
    e.add_argument("path")
    e.set_defaults(func=cmd_export)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = Store()
    return args.func(store, args)


if __name__ == "__main__":
    raise SystemExit(main())
