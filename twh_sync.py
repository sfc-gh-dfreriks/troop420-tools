"""Sync TroopWebHost -> Troop 420 Volunteer Points (Supabase): families, adults, youth, activities.

Hierarchy kept in Supabase: FAMILY -> ADULTS -> YOUTH.
  * 57107 Adult Involvement: which adults share which Scouts -> families, scout_links
  * 46013 Adult Directory / 46012 Scout Directory: the full adult and Scout rosters
  * 53104 Export Events To Excel: activities (date, name, type, leaders)
  * 45935 Export Event Participation: who attended each activity (adults and youth)

People no longer in TroopWebHost are marked inactive, never deleted; points lines are untouched.
Points suggestions still come from the app's Committee -> Import tab (upload the saved CSVs).

    python3 twh_sync.py --email you@example.org --dry-run     # pull + show what would change
    T420_ADMIN_PASSWORD=... python3 twh_sync.py --email you@example.org

You log in to TroopWebHost yourself (reCAPTCHA). Supabase access is a committee login, so the
database's row-level security applies; no service key is used. Youth names are never printed.
"""
import argparse
import csv
import io
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROSTER_IDS = {"involvement": "57107", "adults": "46013", "scouts": "46012", "events": "53104", "attendance": "45935",
              "planned": "59976", "drivers": "62731"}
# Money (charges, balances, budgets) and medical / SYT compliance columns are never read.
NAME_COLS = ["Name", "Full Name", "Scout", "Scout Name", "Adult", "Adult Name", "Participant"]
FIRST_COLS, LAST_COLS = ["First Name", "First"], ["Last Name", "Last"]


class SyncError(Exception):
    pass


# ---------------------------------------------------------------- parsing (pure, unit-tested)
def read_csv(text):
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    h = next((i for i, r in enumerate(rows) if any(c.strip() in NAME_COLS + FIRST_COLS + ["Event"] for c in r)), None)
    if h is None:
        return [], []
    head = [c.strip().lstrip("\ufeff") for c in rows[h]]
    return head, [dict(zip(head, (c.strip() for c in r))) for r in rows[h + 1:] if any(c.strip() for c in r)]


def clean(s):
    return re.sub(r"\s+", " ", re.sub(r'"[^"]*"', "", str(s or ""))).strip()


def person(s):
    """'Shafer, Matt' -> 'Matt Shafer'; nicknames in quotes dropped."""
    s = clean(s)
    if "," in s:
        last, first = [clean(x) for x in s.split(",", 1)]
        s = f"{first} {last}".strip()
    return s


def surname(n):
    return n.split(" ")[-1] if n else ""


def name_of(row, head, report):
    for c in NAME_COLS:
        if c in head and row.get(c):
            return person(row[c])
    f = next((c for c in FIRST_COLS if c in head), None)
    l = next((c for c in LAST_COLS if c in head), None)
    if f and l:
        return clean(f"{row.get(f, '')} {row.get(l, '')}")
    raise SyncError(f"{report}: no name column found. Headers are: {', '.join(head)}. Add one to NAME_COLS.")


def iso_date(s):
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", str(s or ""))
    if not m:
        return None
    y = int(m.group(3)) + (2000 if len(m.group(3)) == 2 else 0)
    return f"{y:04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"


def split_leaders(s):
    return [clean(x) for x in re.split(r"(?<=[a-z])(?=[A-Z][a-z]+\s)|\s*[;,\n]\s*", str(s or "")) if clean(x)]


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def is_adult(v):
    return str(v or "").strip().lower().startswith("y")


def make_matcher(roster):
    """'Matt Shafer' / 'Shafer, Matt' -> roster 'Matthew Shafer' (same rule as the app's ingest.js)."""
    ppl = [(n, n.lower().split()[0], n.lower().split()[-1]) for n in roster if n.split()]
    ok = lambda a, b: a == b or (len(a) >= 3 and len(b) >= 3 and (a.startswith(b) or b.startswith(a)))

    def match(raw):
        parts = re.sub(r"[^a-z\s'-]", "", person(raw).lower()).split()
        if len(parts) < 2:
            return None
        hits = [n for n, f, l in ppl if l == parts[-1] and ok(f, parts[0])]
        return hits[0] if len(hits) == 1 else None
    return match


def build(reports, existing, year, alias=None):
    """reports: {kind: (head, rows)}; existing: {'adults': {name: family}, 'youth': {name: family}, 'families': set()}.
    Returns the rows to upsert plus a report of what changed. Pure: no I/O."""
    alias = alias or {}
    fam_of = dict(existing.get("adults", {}))           # committee household moves win
    match = make_matcher(list(fam_of))
    canon = lambda raw: match(raw) or person(raw)       # keep the roster's spelling of an existing adult
    head, inv = reports.get("involvement", ([], []))
    match_known_youth = make_matcher(list(existing.get("youth", {})))
    links, scouts_of = [], {}
    for r in inv:
        adult = canon(name_of(r, head, "57107"))
        for sc in (clean(x) for x in re.split(r"[;,]", r.get("Scouts", "")) if clean(x)):
            sc = match_known_youth(sc) or sc
            links.append({"year": year, "scout_name": sc, "adult_name": adult, "source": "twh"})
            scouts_of.setdefault(adult, []).append(sc)
    adults_seen = set(scouts_of) | {r["adult_name"] for r in links}
    ah, arows = reports.get("adults", ([], []))
    adults_seen |= {canon(name_of(r, ah, "46013")) for r in arows}
    adults_seen.discard("")

    # Families: adults sharing a Scout are one household (union-find), whatever their surnames.
    parent = {a: a for a in adults_seen}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    adults_of = {}
    for l in links:
        adults_of.setdefault(l["scout_name"], []).append(l["adult_name"])
    for group in adults_of.values():
        for a in group[1:]:
            parent[find(a)] = find(group[0])
    groups = {}
    for a in adults_seen:
        groups.setdefault(find(a), []).append(a)
    new_adults = []
    for members in groups.values():
        known = sorted({fam_of[a] for a in members if a in fam_of})
        if known:
            fam = known[0]
        else:
            sur = sorted({surname(a) for a in members})
            sur = [s for s in sur if not any(o != s and s.lower() in re.split(r"[\s-]+", o.lower()) for o in sur)]
            fam = "-".join(sur)
        fam = alias.get(fam, fam)
        for a in members:
            if a not in fam_of:
                fam_of[a] = fam
                new_adults.append(a)

    # Youth: the family of their linked adults; otherwise by surname.
    yh, yrows = reports.get("scouts", ([], []))
    ymatch = make_matcher(sorted(set(adults_of) | set(existing.get("youth", {}))))
    youth_seen = set(adults_of) | {ymatch(n) or n for n in (name_of(r, yh, "46012") for r in yrows)}
    youth_seen.discard("")
    families = set(existing.get("families", set())) | set(fam_of.values())
    youth, conflicts = {}, 0
    for y in sorted(youth_seen):
        homes = sorted({fam_of[a] for a in adults_of.get(y, []) if a in fam_of})
        if len(homes) > 1:
            conflicts += 1
        if homes:
            fam = homes[0]
        elif y in existing.get("youth", {}):
            fam = existing["youth"][y]
        else:
            s = surname(y)
            fam = next((f for f in sorted(families) if s.lower() in re.split(r"[\s-]+", f.lower())), s)
        youth[y] = alias.get(fam, fam)
    families |= set(youth.values())

    # Activities + participation (who led, drove, attended or signed up). No money or medical columns.
    eh, erows = reports.get("events", ([], []))
    acts = {}

    def act(d, name, **kw):
        aid = f"{d}|{clean(name)}"
        a = acts.setdefault(aid, {"id": aid, "year": int(d[:4]), "date": d, "name": clean(name), "type": None,
                                  "leaders": [], "location": None, "end_date": None, "shifts": 0})
        for k, v in kw.items():
            if v and not a.get(k):
                a[k] = v
        return a
    for r in erows:
        d = iso_date(r.get("Start") or r.get("Date"))
        if not d or not r.get("Event"):
            continue
        a = act(d, r["Event"], type=clean(r.get("Type")) or None, location=clean(r.get("Location")) or None,
                end_date=iso_date(r.get("End")))
        a["shifts"] += 1                                  # tree lot etc.: several timed shifts on one day
        for l in split_leaders(r.get("Leaders")):
            if l not in a["leaders"]:
                a["leaders"].append(l)
    ph, prows = reports.get("attendance", ([], []))
    match_adult, match_youth = make_matcher(sorted(adults_seen)), make_matcher(sorted(youth))
    att = {}

    def mark(aid, raw, adult, role=None, status="attended", nights=0.0, hours=0.0):
        who = (match_adult if adult else match_youth)(raw) or person(raw)
        rec = att.setdefault((aid, who), {"activity_id": aid, "person_name": who, "is_adult": adult,
                                          "nights": 0.0, "hours": 0.0, "roles": [], "status": status})
        if role and role not in rec["roles"]:
            rec["roles"].append(role)
        if status == "attended":
            rec["status"] = "attended"                    # attended beats a sign-up
        rec["nights"] = max(rec["nights"], nights)
        rec["hours"] = max(rec["hours"], hours)
    for r in prows:
        d = iso_date(r.get("Date") or r.get("Start"))
        if not d or not r.get("Event") or not r.get("Participant"):
            continue
        a = act(d, r["Event"], type=clean(r.get("Event Type")) or None, location=clean(r.get("Location")) or None)
        for l in (clean(r.get("Event Leader 1")), clean(r.get("Event Leader 2"))):
            if l and person(l) not in a["leaders"]:
                a["leaders"].append(person(l))
        adult = is_adult(r.get("Adult?"))
        mark(a["id"], r["Participant"], adult, "driver" if is_adult(r.get("Driver?")) else None, "attended",
             num(r.get("Camping Nights")) + num(r.get("Cabin Camping")), num(r.get("Service Hours")) + num(r.get("Conservation Hours")))
    # Future sign-ups (59976) and drivers who drove but did not attend (62731).
    fh, frows = reports.get("planned", ([], []))
    for r in frows:
        d = iso_date(r.get("Date"))
        if d and r.get("Event") and r.get("Participant"):
            raw = r["Participant"]
            adult = bool(match_adult(raw)) or not match_youth(raw)
            mark(act(d, r["Event"])["id"], raw, adult, None, "planned")
    dh, drows = reports.get("drivers", ([], []))
    for r in drows:
        d = iso_date(r.get("Date"))
        if d and r.get("Event") and r.get("Driver"):
            a = act(d, r["Event"], type=clean(r.get("Event Type")) or None, location=clean(r.get("Location")) or None)
            mark(a["id"], r["Driver"], True, "driver", "attended")
    # Leaders named on the event count as adults in charge of it, whether or not attendance was taken.
    today = datetime.now().strftime("%Y-%m-%d")
    for a in acts.values():
        for l in a["leaders"]:
            adult = bool(match_adult(l)) or not match_youth(l)   # a Scout can lead (e.g. SPL) - keep them youth
            mark(a["id"], l, adult, "leader", "attended" if a["date"] <= today else "planned")

    # Only a full roster can say someone has left: without 46013 / 46012, nobody is marked inactive.
    full_adults, full_youth = bool(arows), bool(yrows)
    gone_adults = sorted(set(existing.get("active_adults", set())) - adults_seen) if full_adults else []
    gone_youth = sorted(set(existing.get("active_youth", set())) - youth_seen) if full_youth else []
    return {
        "families": sorted(families), "adults": {a: fam_of[a] for a in sorted(adults_seen)}, "youth": youth,
        "links": links, "activities": list(acts.values()), "attendance": list(att.values()),
        "gone_adults": gone_adults, "gone_youth": gone_youth,
        "summary": {"families": len(families), "adults": len(adults_seen), "new_adults": len(new_adults),
                    "youth": len(youth), "new_youth": len(set(youth) - set(existing.get("youth", {}))),
                    "links": len(links), "activities": len(acts), "attendance": len(att),
                    "led": sum("leader" in x["roles"] for x in att.values()), "drove": sum("driver" in x["roles"] for x in att.values()),
                    "planned": sum(x["status"] == "planned" for x in att.values()),
                    "adults_gone": len(gone_adults), "youth_gone": len(gone_youth), "youth_family_conflicts": conflicts},
        "new_adult_names": sorted(new_adults), "gone_adult_names": gone_adults,   # adult names are published anyway
    }


# ---------------------------------------------------------------- Supabase (REST, committee login)
def site_config(path):
    text = Path(path).read_text(encoding="utf-8")
    get = lambda k: (re.search(rf'{k}:\s*"([^"]*)"', text) or [None, ""])[1]
    url, key = get("SUPABASE_URL").rstrip("/"), get("SUPABASE_ANON_KEY")
    if not url or not key:
        raise SyncError(f"SUPABASE_URL / SUPABASE_ANON_KEY not set in {path}")
    if re.search(r"TEST_MODE:\s*true", text):
        raise SyncError("config.js has TEST_MODE: true. Youth data is admin-only: turn test mode off first.")
    return url, key


class Supa:
    def __init__(self, url, key, email, password):
        self.url, self.key = url, key
        r = httpx.post(f"{url}/auth/v1/token?grant_type=password", headers={"apikey": key},
                       json={"email": email, "password": password}, timeout=30)
        if r.status_code != 200:
            raise SyncError(f"Supabase sign-in failed for {email} (HTTP {r.status_code}).")
        self.h = {"apikey": key, "Authorization": f"Bearer {r.json()['access_token']}", "Content-Type": "application/json"}
        me = self.get("admins", {"select": "email", "email": f"eq.{email}"})
        if not me:
            raise SyncError(f"{email} signed in but is not on the admins list.")

    def _ok(self, r):
        if r.status_code >= 300:
            raise SyncError(f"Supabase {r.request.method} {r.request.url.path}: HTTP {r.status_code} {r.text[:300]}")
        return r

    def get(self, table, params):
        return self._ok(httpx.get(f"{self.url}/rest/v1/{table}", headers=self.h, params=params, timeout=60)).json()

    def upsert(self, table, rows, on_conflict, ignore=False):
        prefer = "resolution=ignore-duplicates" if ignore else "resolution=merge-duplicates"
        for i in range(0, len(rows), 500):
            self._ok(httpx.post(f"{self.url}/rest/v1/{table}", headers={**self.h, "Prefer": prefer},
                                params={"on_conflict": on_conflict}, json=rows[i:i + 500], timeout=120))

    def insert(self, table, row):
        self._ok(httpx.post(f"{self.url}/rest/v1/{table}", headers=self.h, json=row, timeout=60))

    def patch(self, table, params, body):
        self._ok(httpx.patch(f"{self.url}/rest/v1/{table}", headers=self.h, params=params, json=body, timeout=60))

    def delete(self, table, params):
        self._ok(httpx.delete(f"{self.url}/rest/v1/{table}", headers=self.h, params=params, timeout=60))


def load_existing(db, year):
    adults = db.get("adults", {"select": "name,family_name,active", "year": f"eq.{year}"})
    youth = db.get("youth", {"select": "name,family_name,active", "year": f"eq.{year}"})
    fams = db.get("families", {"select": "name", "year": f"eq.{year}"})
    settings = db.get("settings", {"select": "family_overrides", "year": f"eq.{year}"})
    alias = ((settings[0].get("family_overrides") or {}) if settings else {}).get("__familyAlias", {})
    return ({"adults": {a["name"]: a["family_name"] for a in adults}, "youth": {y["name"]: y["family_name"] for y in youth},
             "families": {f["name"] for f in fams},
             "active_adults": {a["name"] for a in adults if a.get("active", True)},
             "active_youth": {y["name"] for y in youth if y.get("active", True)}}, alias)


def in_list(names):
    return "in.(" + ",".join(json.dumps(x) for x in names) + ")"


def write(db, plan, year, started):
    now = datetime.now(timezone.utc).isoformat()
    db.upsert("families", [{"year": year, "name": f} for f in plan["families"]], "year,name", ignore=True)
    db.upsert("adults", [{"year": year, "name": a, "family_name": f, "active": True, "last_seen": now}
                         for a, f in plan["adults"].items()], "year,name")
    db.upsert("youth", [{"year": year, "name": y, "family_name": f, "active": True, "last_seen": now}
                        for y, f in plan["youth"].items()], "year,name")
    # Exactly the people build() reported as gone (never deleted; points untouched).
    for table, names in (("adults", plan["gone_adults"]), ("youth", plan["gone_youth"])):
        for i in range(0, len(names), 100):
            db.patch(table, {"year": f"eq.{year}", "name": in_list(names[i:i + 100])}, {"active": False})
    db.delete("scout_links", {"year": f"eq.{year}", "source": "eq.twh"})
    db.upsert("scout_links", plan["links"], "year,scout_name,adult_name", ignore=True)
    if plan["activities"]:
        db.upsert("activities", [{**a, "last_seen": now} for a in plan["activities"]], "id")
        ids = sorted({a["activity_id"] for a in plan["attendance"]})
        for i in range(0, len(ids), 100):
            db.delete("attendance", {"activity_id": in_list(ids[i:i + 100])})
        db.upsert("attendance", plan["attendance"], "activity_id,person_name")
    db.insert("sync_runs", {"started_at": started, "status": "ok", "counts": plan["summary"]})


def main(argv=None):
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="Sync TroopWebHost families, adults, youth and activities into Supabase.")
    ap.add_argument("--email", required=True, help="your committee (admins) login for the points site")
    ap.add_argument("--year", type=int, default=datetime.now().year)
    ap.add_argument("--config", default=str(here.parent / "troop420-volunteer-points" / "config.js"))
    ap.add_argument("--from-dir", help="use CSVs already in this folder (report_<id>_*.csv) instead of pulling")
    ap.add_argument("--dry-run", action="store_true", help="pull and compare, write nothing")
    ap.add_argument("--out", default=str(here / "exports"))
    ap.add_argument("--profile", default=str(here / ".browser-profile"))
    a = ap.parse_args(argv)
    started = datetime.now(timezone.utc).isoformat()
    try:
        url, key = site_config(a.config)
        password = os.environ.get("T420_ADMIN_PASSWORD")
        if not password and sys.stdin.isatty():
            import getpass                                  # typed at the prompt, never echoed or stored
            password = getpass.getpass(f"Points-site password for {a.email}: ")
        if not password:
            raise SyncError("Set T420_ADMIN_PASSWORD or run in a terminal to be asked for the password.")
        db = Supa(url, key, a.email, password)           # fail fast, before the TroopWebHost login

        if a.from_dir:
            files = {k: max(Path(a.from_dir).glob(f"report_{mid}_*.csv"), default=None) for k, mid in ROSTER_IDS.items()}
        else:
            from twh_export import export_reports, PRESETS
            # The whole preset, so exports/ also has 54040 positions for the app's Import tab.
            pull = list(dict.fromkeys(list(ROSTER_IDS.values()) + PRESETS["volunteer-points"]))
            res = export_reports(pull, a.out, profile=a.profile, login=True)
            by_id = {r["menu_id"]: r["path"] for r in res}
            files = {k: by_id.get(mid) for k, mid in ROSTER_IDS.items()}
        missing = [f"{k} ({ROSTER_IDS[k]})" for k, p in files.items() if not p]
        if "involvement (57107)" in missing:
            raise SyncError("Adult Involvement (57107) is required: it links Scouts to families.")
        reports = {k: read_csv(Path(p).read_text(encoding="utf-8")) for k, p in files.items() if p}

        existing, alias = load_existing(db, a.year)
        plan = build(reports, existing, a.year, alias)
        print(json.dumps(plan["summary"], indent=2))
        if missing:
            print("Not pulled (skipped):", ", ".join(missing))
        if plan["new_adult_names"]:
            print("New adults:", ", ".join(plan["new_adult_names"]))
        if plan["gone_adult_names"]:
            print("Adults to mark inactive:", ", ".join(plan["gone_adult_names"]))
        if a.dry_run:
            print("Dry run: nothing written.")
            return 0
        write(db, plan, a.year, started)
        print(f"Synced {a.year}. For points suggestions, upload the CSVs in {a.out} on Committee -> Import.")
        return 0
    except SyncError as e:
        print(f"Sync stopped: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
