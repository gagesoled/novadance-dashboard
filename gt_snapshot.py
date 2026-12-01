#!/usr/bin/env python3
"""
NOVAdance Giving Tuesday hourly snapshot.

Pulls just the all-time BEPOS Team Report total (one request), appends it to
data/gt_snapshots.csv, and rewrites site/giving_tuesday.json with everything
the dashboard's Giving Tuesday tab needs: last year's hourly pace (from
config/giving_tuesday.json), the pre-Giving-Tuesday baseline (all-time total
through the day before, from site/data.json), and today's snapshots.

Giving Tuesday cumulative at any snapshot = snapshot total - baseline, which
matches the pacing sheet's math (today's running total starts at $0). The
payload also carries a per-team breakdown for today (team_today): each team's
current all-time total minus its pre-Giving-Tuesday baseline from data.json's
daily rows (supporter baselines come from data.json's team snapshot, and are
only used while that snapshot predates Giving Tuesday).

Snapshots are only recorded inside the window [Giving Tuesday 00:00 ET,
next day 06:00 ET) so a stray run on another day changes nothing. The JSON
payload and CSV are rewritten on every run regardless, so the workflow's
commit step always has its files.

Credentials come from BEPOS_EMAIL / BEPOS_PASSWORD, same as bepos_sync.py.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

from bepos_sync import CONFIG, DATA, SITE, Bepos, SyncError, load_goals, ET

SNAP_FIELDS = ["ts", "received", "due", "supporters", "participants"]


def load_pacing() -> dict:
    return json.loads((CONFIG / "giving_tuesday.json").read_text())


def compute_baseline(data: dict, gt_date: str) -> tuple[float, int | None]:
    """All-time received / supporters strictly before gt_date, from data.json."""
    if data.get("daily_totals"):
        rec = round(sum(r[1] for r in data["daily_totals"] if r[0] < gt_date), 2)
        sup = sum(r[2] for r in data["daily_totals"] if r[0] < gt_date)
        return rec, sup
    rec = round(sum(r[2] for r in data.get("daily", []) if r[0] < gt_date), 2)
    return rec, None


def compute_team_baseline(data: dict, gt_date: str) -> dict:
    """Per-team all-time received strictly before gt_date, from daily rows."""
    base: dict[str, float] = {}
    for row in data.get("daily", []):
        date, team, rec = row[0], row[1], row[2]
        if date < gt_date:
            base[team] = round(base.get(team, 0.0) + rec, 2)
    return base


def compute_team_supporter_baseline(data: dict, gt_date: str) -> dict | None:
    """Per-team supporters through data['through']; only a valid baseline if
    that date predates Giving Tuesday (after today's daily sync lands, the
    snapshot already includes part of today, so it cannot be used)."""
    if not data.get("through") or data["through"] >= gt_date:
        return None
    return {t["team"]: t["supporters"] for t in data.get("teams", [])}


def compute_team_today(report: list[dict], base: dict, sup_base) -> list[dict]:
    """Per-team Giving Tuesday amounts: current report minus baseline."""
    out = []
    for r in report:
        if r["is_total"]:
            continue
        today = round(r["received"] - base.get(r["team"], 0.0), 2)
        sup = None if sup_base is None else r["supporters"] - sup_base.get(r["team"], 0)
        if today == 0 and not sup:
            continue
        out.append({"team": r["team"], "today": today,
                    "supporters": sup, "total": r["received"]})
    out.sort(key=lambda x: -x["today"])
    return out


def snap_json(row: dict) -> dict:
    ts = datetime.fromisoformat(row["ts"])
    return {
        "ts": row["ts"],
        "et_date": ts.date().isoformat(),
        "et_hour": ts.hour + ts.minute / 60 + ts.second / 3600,
        "et_label": ts.strftime("%-I:%M %p"),
        "received": float(row["received"]),
        "due": float(row["due"]),
        "supporters": int(row["supporters"]),
        "participants": int(row["participants"]),
    }


def build_payload(pacing: dict, baseline_rec: float, baseline_sup,
                  rows: list[dict], updated: str, team_today=None) -> dict:
    return {
        "date": pacing["date"],
        "ly_date": pacing["ly_date"],
        "ly_total": pacing["ly_total"],
        "spillover": pacing["spillover"],
        "buckets": pacing["buckets"],
        "footer_note": pacing["footer_note"],
        "baseline_received": baseline_rec,
        "baseline_supporters": baseline_sup,
        "snapshots": [snap_json(r) for r in rows],
        "team_today": team_today or [],
        "updated": updated,
    }


def read_snaps(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_snaps(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=SNAP_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)


def main() -> int:
    pacing = load_pacing()
    gt = pacing["date"]
    now = datetime.now(ET)
    day_start = datetime.combine(datetime.fromisoformat(gt).date(), time.min, ET)
    window_end = day_start + timedelta(days=1, hours=6)
    in_window = day_start <= now < window_end

    snap_path = DATA / "gt_snapshots.csv"
    rows = read_snaps(snap_path)

    data = json.loads((SITE / "data.json").read_text())
    baseline_rec, baseline_sup = compute_baseline(data, gt)
    team_base = compute_team_baseline(data, gt)
    team_sup_base = compute_team_supporter_baseline(data, gt)

    team_today = None
    gt_json = SITE / "giving_tuesday.json"
    if gt_json.exists():
        try:
            team_today = json.loads(gt_json.read_text()).get("team_today")
        except (ValueError, AttributeError):
            team_today = None

    if in_window:
        settings, _, _ = load_goals()
        email, password = os.environ.get("BEPOS_EMAIL"), os.environ.get("BEPOS_PASSWORD")
        if not email or not password:
            raise SyncError("BEPOS_EMAIL and BEPOS_PASSWORD must be set.")
        client = Bepos(os.environ.get("BEPOS_BASE_URL", settings["base_url"]),
                       settings["eventtag"], email, password,
                       delay=float(settings.get("request_delay_seconds", 0.3)))
        client.login()
        report = client.team_report()
        total = next((r for r in report if r["is_total"]), None)
        if total is None:
            raise SyncError("All-time Team Report had no total row")
        team_today = compute_team_today(report, team_base, team_sup_base)
        ts = now.isoformat(timespec="minutes")
        if not any(r["ts"] == ts for r in rows):
            rows.append({"ts": ts, "received": total["received"],
                         "due": total["due"], "supporters": total["supporters"],
                         "participants": total["participants"]})
            rows.sort(key=lambda r: r["ts"])
        print(f"Snapshot {ts}: received {total['received']}, "
              f"supporters {total['supporters']}, "
              f"{len(team_today)} team(s) active today")
    else:
        print(f"Outside the Giving Tuesday window ({gt}); no snapshot taken.")

    write_snaps(snap_path, rows)

    payload = build_payload(pacing, baseline_rec, baseline_sup, rows,
                            now.isoformat(timespec="minutes"), team_today)
    SITE.mkdir(exist_ok=True)
    (SITE / "giving_tuesday.json").write_text(json.dumps(payload, separators=(",", ":")))
    print(f"Baseline through {gt}: {baseline_rec}; "
          f"{len(rows)} snapshot(s) on file.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SyncError as e:
        print(f"GT SNAPSHOT FAILED: {e}", file=sys.stderr)
        sys.exit(1)
