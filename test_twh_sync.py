"""Unit tests for twh_sync.build (pure; made-up names, no network). Run: python3 -m unittest test_twh_sync"""
import unittest

from twh_sync import build, read_csv, write, SyncError

INV = "Name,Scouts,Leadership\n\"Rainwater, Hannah\",Alex Rainwater; Jo Rainwater,\n\"Rainwater, Sam\",Alex Rainwater,\n" \
      "\"Lindqvist, Erik\",Nils Lindqvist,\n\"Okafor, Grace\",Nils Lindqvist,\n"
ADULTS = "Last Name,First Name,Email\nRainwater,Hannah,x\nRainwater,Sam,x\nLindqvist,Erik,x\nOkafor,Grace,x\nHalvorsen,Anders,x\n"
SCOUTS = "Name,Patrol\n\"Rainwater, Alex\",Eagles\n\"Rainwater, Jo\",Eagles\n\"Lindqvist, Nils\",Hawks\n\"Chen, Mei\",Hawks\n"
EVENTS = "Event,Start,Type,Leaders\nFall Campout,10/03/26,Campout,Hannah RainwaterErik Lindqvist\nFood Drive,11/15/26,Service,Grace Okafor\n"
ATT = "Event,Date,Participant,Adult?,Camping Nights,Service Hours,Driver?\nFall Campout,10/03/26,\"Rainwater, Hannah\",Yes,2,0,Y\n" \
      "Fall Campout,10/03/26,\"Rainwater, Alex\",No,2,0,\nFood Drive,11/15/26,\"Lindqvist, Nils\",No,0,3,\n"
PLANNED = ",Participant,Date,Event\n,\"Okafor, Grace\",01/09/27,Winter Campout\n,\"Rainwater, Jo\",01/09/27,Winter Campout\n"
DRIVERS = "Event,Event Type,Date,Location,Event Leader 1,Event Leader 2,Driver,Driving To / From\nFood Drive,Service,11/15/26,Store,,,\"Rainwater, Sam\",To\n"


def reports(**skip):
    r = {"involvement": INV, "adults": ADULTS, "scouts": SCOUTS, "events": EVENTS, "attendance": ATT, "planned": PLANNED, "drivers": DRIVERS}
    return {k: read_csv(v) for k, v in r.items() if k not in skip}


class BuildTests(unittest.TestCase):
    def test_family_adults_youth(self):
        p = build(reports(), {}, 2026)
        self.assertEqual(p["adults"]["Hannah Rainwater"], "Rainwater")
        self.assertEqual(p["adults"]["Erik Lindqvist"], p["adults"]["Grace Okafor"])     # share Nils -> one family
        self.assertEqual(p["adults"]["Erik Lindqvist"], "Lindqvist-Okafor")
        self.assertEqual(p["youth"]["Nils Lindqvist"], "Lindqvist-Okafor")               # youth sits in that family
        self.assertEqual(p["youth"]["Alex Rainwater"], "Rainwater")
        self.assertEqual(p["youth"]["Mei Chen"], "Chen")                                 # no adult: surname family
        self.assertEqual(p["adults"]["Anders Halvorsen"], "Halvorsen")                   # adult with no Scout listed

    def test_existing_household_wins_and_nickname_matches(self):
        ex = {"adults": {"Hannah Rainwater": "Rainwater-Gurney", "Erik Lindqvist": "Lindqvist"}, "families": {"Lindqvist"}}
        p = build(reports(), ex, 2026)
        self.assertEqual(p["youth"]["Alex Rainwater"], "Rainwater-Gurney")
        self.assertEqual(p["adults"]["Grace Okafor"], "Lindqvist")                       # joins Erik's existing family

    def test_activities_and_attendance(self):
        p = build(reports(), {}, 2026)
        acts = {a["id"]: a for a in p["activities"]}
        self.assertEqual(acts["2026-10-03|Fall Campout"]["leaders"], ["Hannah Rainwater", "Erik Lindqvist"])
        att = {(a["activity_id"], a["person_name"]): a for a in p["attendance"]}
        self.assertTrue(att[("2026-10-03|Fall Campout", "Hannah Rainwater")]["is_adult"])
        self.assertFalse(att[("2026-10-03|Fall Campout", "Alex Rainwater")]["is_adult"])
        self.assertEqual(att[("2026-11-15|Food Drive", "Nils Lindqvist")]["hours"], 3)

    def test_participation_roles(self):
        p = build(reports(), {}, 2026)
        att = {(a["activity_id"], a["person_name"]): a for a in p["attendance"]}
        h = att[("2026-10-03|Fall Campout", "Hannah Rainwater")]
        self.assertEqual(sorted(h["roles"]), ["driver", "leader"])                       # led and drove
        self.assertEqual(att[("2026-10-03|Fall Campout", "Erik Lindqvist")]["roles"], ["leader"])  # leader, no attendance row
        self.assertEqual(att[("2026-11-15|Food Drive", "Sam Rainwater")]["roles"], ["driver"])     # drove, did not attend
        w = att[("2027-01-09|Winter Campout", "Grace Okafor")]
        self.assertEqual((w["status"], w["is_adult"]), ("planned", True))
        self.assertFalse(att[("2027-01-09|Winter Campout", "Jo Rainwater")]["is_adult"])            # a Scout's sign-up stays youth
        self.assertEqual(p["summary"]["planned"], 2)

    def test_mark_inactive_only_with_full_roster(self):
        ex = {"active_adults": {"Old Parent", "Hannah Rainwater"}, "active_youth": {"Old Scout", "Alex Rainwater"}}
        p = build(reports(), ex, 2026)
        self.assertEqual(p["gone_adults"], ["Old Parent"])
        self.assertEqual(p["gone_youth"], ["Old Scout"])
        p2 = build(reports(adults=1, scouts=1), ex, 2026)                                # directories not pulled
        self.assertEqual(p2["gone_adults"], [])
        self.assertEqual(p2["gone_youth"], [])

    def test_idempotent(self):
        a, b = build(reports(), {}, 2026), build(reports(), {}, 2026)
        self.assertEqual(a["summary"], b["summary"])
        self.assertEqual(a["youth"], b["youth"])

    def test_scout_spelled_differently_is_one_youth(self):
        r = reports()
        r["scouts"] = read_csv(SCOUTS.replace("Rainwater, Alex", "Rainwater, Alexander"))
        p = build(r, {}, 2026)
        self.assertIn("Alex Rainwater", p["youth"])
        self.assertNotIn("Alexander Rainwater", p["youth"])

    def test_unknown_name_columns_stop(self):
        bad = {"involvement": read_csv(INV),
               "scouts": (["Who", "Patrol"], [{"Who": "x", "Patrol": "y"}])}
        with self.assertRaises(SyncError):
            build(bad, {}, 2026)


class FakeDb:
    def __init__(self):
        self.calls = []

    def __getattr__(self, verb):
        return lambda table, *a, **k: self.calls.append((verb, table, a))


class WriteTests(unittest.TestCase):
    def test_write_never_deletes_people_and_marks_only_gone(self):
        ex = {"active_adults": {"Old Parent"}, "active_youth": {"Old Scout"}}
        plan = build(reports(), ex, 2026)
        db = FakeDb()
        write(db, plan, 2026, "2026-12-22T00:00:00+00:00")
        deletes = {t for v, t, _ in db.calls if v == "delete"}
        self.assertEqual(deletes, {"scout_links", "attendance"})                         # people are never deleted
        patches = [(t, a[0]["name"], a[1]) for v, t, a in db.calls if v == "patch"]
        self.assertIn(("adults", 'in.("Old Parent")', {"active": False}), patches)
        self.assertIn(("youth", 'in.("Old Scout")', {"active": False}), patches)
        self.assertEqual([t for v, t, _ in db.calls if v == "insert"], ["sync_runs"])
        self.assertEqual(db.calls[0][:2], ("upsert", "families"))


if __name__ == "__main__":
    unittest.main()
