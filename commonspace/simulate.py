"""Synthetic-user simulation: watch the data stores fill as people use CommonSpace.

Each synthetic user follows one persona taken from our research (round 1 and round 2
interviews, the Creative Chem Co. barista, the Carnegie Library staff interview). On every
step the sim clock moves forward and each user whose turn has come does the next thing a
real person would do: go through the preference intake, search, book, tap the coaster to
check in, step away, come back, finish, or walk in from the table-mat QR without the app.

Every action goes through the same backend functions the app uses, so it writes to the
same stores (preferences, funnel_events, searches, bookings, device_events) and to the
unified event log (B1). The state view then shows, per space and amenity, how many distinct
people the demand figures rest on, and when each cell clears the privacy floor (R-PRIV-01)
so a recommendation can be shown.

    POST /api/sim/reset {mode: "empty" | "seeded", seed?}
    POST /api/sim/step  {minutes, population, since?}
    GET  /api/sim/state?since=<event id>
"""
import random
from datetime import timedelta

from . import bookings, clock, config, db, insights, matching, puck, spaces
from .errors import ApiError

# persona -> behaviour. "source" is the research the persona is drawn from.
PERSONAS = {
    "founder": {
        "label": "Student founder", "source": "P1, round 2 concept test",
        "finding": "Packing up to step away is the pain; wants a visible away timer.",
        "mode": "focus", "needs": ["outlet"], "extra": {"quiet": 0.4, "whiteboard": 0.15},
        "hoods": ["Oakland", "Bloomfield"], "away": 0.65, "no_show": 0.06, "hours": [2, 3],
        "ahead": [10, 20, 30], "intake": 0.8, "weight": 3, "color": "#7c4dff"},
    "contractor": {
        "label": "Remote contractor", "source": "P2, round 2 concept test",
        "finding": "\"I just need to find a seat\"; chargers non-negotiable; books ~10 min ahead.",
        "mode": "calls", "needs": ["outlet"], "extra": {"phone_booth": 0.55, "monitor": 0.25},
        "hoods": ["Lawrenceville", "Bloomfield", "Strip District"], "away": 0.3, "no_show": 0.05,
        "hours": [2, 3, 4], "ahead": [10], "intake": 0.75, "weight": 3, "color": "#2f5bd6"},
    "freelancer": {
        "label": "Freelance consultant", "source": "Round 1 interviews",
        "finding": "Confidential calls across time zones; needs private, quiet space.",
        "mode": "calls", "needs": ["outlet"], "extra": {"phone_booth": 0.7, "quiet": 0.5, "monitor": 0.3},
        "hoods": ["Downtown", "Shadyside", "Strip District"], "away": 0.25, "no_show": 0.08,
        "hours": [1, 2, 3], "ahead": [15, 30, 60], "intake": 0.7, "weight": 2, "color": "#0f9d8a"},
    "researcher": {
        "label": "Researcher", "source": "Carnegie Library staff interview",
        "finding": "Professionals need printers and scanners; the library 'was not built for professionals'.",
        "mode": "focus", "needs": ["quiet"], "extra": {"printer": 0.6, "outlet": 0.5},
        "hoods": ["Oakland", "Squirrel Hill"], "away": 0.45, "no_show": 0.07, "hours": [2, 3, 4],
        "ahead": [20, 30, 60], "intake": 0.65, "weight": 2, "color": "#c2410c"},
    "team": {
        "label": "Small team", "source": "P3, round 2; library large-room finding",
        "finding": "Whiteboard-rich spaces; large rooms should go to groups, not one person.",
        "mode": "meeting", "needs": ["large_table"], "extra": {"whiteboard": 0.6},
        "hoods": ["Downtown", "Lawrenceville"], "away": 0.15, "no_show": 0.1, "hours": [1, 2],
        "ahead": [30, 60], "intake": 0.6, "weight": 1, "color": "#b45309"},
    "walkin": {
        "label": "Walk-in, no app", "source": "Jessica Bayless, Carnegie Library",
        "finding": "Walk-ins collide with later bookings; scan the table mat to see free-until.",
        "walkin": True, "hoods": ["Oakland", "Bloomfield", "Shadyside", "Squirrel Hill"],
        "weight": 2, "color": "#6f6f6c"},
}

STAGES = ["new", "idle", "booked", "at_desk", "away"]
DAY_START, DAY_END = 8, 21          # synthetic people act between 8 AM and 9 PM
MAX_ACTIONS_PER_STEP = 80
_rng = random.Random(7)


# ---------- reset ----------

def reset(conn, data=None):
    """mode "empty": wipe every user-generated store and start the clock at 8 AM, so the stores
    fill from zero. mode "seeded": keep the six weeks of seeded history and add synthetic users."""
    global _rng
    data = data if isinstance(data, dict) else {}
    mode = data.get("mode", "empty")
    if mode not in ("empty", "seeded"):
        raise ApiError("mode must be empty or seeded")
    _rng = random.Random(int(data.get("seed", 7)))
    conn.execute("DELETE FROM sim_agents")
    if mode == "empty":
        for t in ("events", "device_events", "funnel_events", "searches", "bookings",
                  "preferences", "rentals", "users"):
            conn.execute(f"DELETE FROM {t}")
        now = clock.now()
        start = now.replace(hour=DAY_START, minute=0, second=0)
        if now.weekday() >= 5:                                  # start on a weekday
            start += timedelta(days=7 - now.weekday())
        clock.set_fixed(start)
    return state(conn, 0)


# ---------- one step ----------

def step(conn, data=None):
    data = data if isinstance(data, dict) else {}
    minutes = db.req_float(data, "minutes", 10)
    if not 1 <= minutes <= 240:
        raise ApiError("minutes must be between 1 and 240")
    population = int(db.req_float(data, "population", 60))
    if not 1 <= population <= 400:
        raise ApiError("population must be between 1 and 400")
    since = int(db.req_float(data, "since", 0))

    _keep_daytime()
    clock.advance(minutes)
    bookings.tick(conn)
    _spawn(conn, population)
    now = clock.now()
    due = conn.execute("SELECT * FROM sim_agents WHERE next_at <= ? ORDER BY next_at LIMIT ?",
                       (clock.fmt(now), MAX_ACTIONS_PER_STEP)).fetchall()
    for a in due:
        try:
            _act(conn, a, now)
        except ApiError:
            _set(conn, a["user_id"], "idle", None, now + timedelta(minutes=_rng.randint(20, 90)))
    return state(conn, since)


def _keep_daytime():
    now = clock.now()
    if now.hour >= DAY_END or now.hour < DAY_START:
        nxt = now.replace(hour=DAY_START, minute=0, second=0)
        if now.hour >= DAY_END:
            nxt += timedelta(days=1)
        clock.advance((nxt - now).total_seconds() / 60)


def _spawn(conn, population):
    have = conn.execute("SELECT COUNT(*) FROM sim_agents").fetchone()[0]
    if have >= population:
        return
    keys = list(PERSONAS)
    weights = [PERSONAS[k]["weight"] for k in keys]
    now = clock.now()
    for _ in range(min(population - have, max(1, population // 30))):   # arrivals ramp up over the first day
        persona = _rng.choices(keys, weights)[0]
        p = PERSONAS[persona]
        n = conn.execute("SELECT COUNT(*) FROM sim_agents").fetchone()[0] + 1
        phone = None
        cur = conn.execute("INSERT INTO users(name) VALUES (?)", (f"Sim {n:03d}",))
        if p.get("walkin"):                                  # walk-ins sign in by phone at the mat
            phone = f"4127{cur.lastrowid:06d}"
            conn.execute("UPDATE users SET phone=? WHERE id=?", (phone, cur.lastrowid))
        conn.execute("INSERT INTO sim_agents(user_id, persona, stage, next_at, home, phone) VALUES (?,?,?,?,?,?)",
                     (cur.lastrowid, persona, "new",
                      clock.fmt(now + timedelta(minutes=_rng.randint(0, 20))), _rng.choice(p["hoods"]), phone))


def _set(conn, uid, stage, booking_id, next_at, been_away=None):
    if been_away is None:
        conn.execute("UPDATE sim_agents SET stage=?, booking_id=?, next_at=? WHERE user_id=?",
                     (stage, booking_id, clock.fmt(next_at), uid))
    else:
        conn.execute("UPDATE sim_agents SET stage=?, booking_id=?, next_at=?, been_away=? WHERE user_id=?",
                     (stage, booking_id, clock.fmt(next_at), been_away, uid))


def _booking(conn, a):
    if a["booking_id"] is None:
        return None
    return conn.execute("SELECT * FROM bookings WHERE id=?", (a["booking_id"],)).fetchone()


def _tap(conn, b, kind, uid):
    """Use the coaster when there is one (writes a device event), else the app."""
    p = conn.execute("SELECT id FROM pucks WHERE desk_id=?", (b["desk_id"],)).fetchone()
    if p:
        puck.gesture(conn, p["id"], {"user_id": uid, "kind": kind})
    else:
        action = {"tap": {"reserved": "checkin", "checked_in": "away", "away": "return"}[b["state"]],
                  "hold": "end"}[kind]
        bookings.act(conn, b["id"], action, {"user_id": uid})


def _act(conn, a, now):
    p, uid, stage = PERSONAS[a["persona"]], a["user_id"], a["stage"]
    rnd = _rng
    if p.get("walkin"):
        return _act_walkin(conn, a, p, now)

    if stage == "new":                                     # preference intake (D-11)
        matching.funnel_event(conn, uid, {"step": "prompt", "action": "shown", "entry": "first_open"})
        if rnd.random() < p["intake"]:
            for st in ("mode", "needs", "where"):
                matching.funnel_event(conn, uid, {"step": st, "action": "next", "entry": "first_open"})
            matching.funnel_event(conn, uid, {"step": "where", "action": "save", "entry": "first_open"})
            matching.save_prefs(conn, uid, {"amenities": p["needs"], "work_mode": p["mode"],
                                            "max_km": rnd.choice([2.0, 3.0, 3.0, 5.0]), "source": "onboarding"})
        else:
            st = rnd.choice(["prompt", "mode", "needs"])
            matching.funnel_event(conn, uid, {"step": st, "action": "skip", "entry": "first_open"})
        _set(conn, uid, "idle", None, now + timedelta(minutes=rnd.randint(5, 60)))

    elif stage == "idle":                                  # search, then book the best match
        ahead = rnd.choice(p["ahead"])
        start = now + timedelta(minutes=ahead)
        start = start.replace(minute=(start.minute // 5) * 5, second=0)
        must = list(p["needs"]) + [x for x, pr in p["extra"].items() if rnd.random() < pr]
        hood = a["home"] if rnd.random() < 0.8 else rnd.choice(p["hoods"])
        res = matching.search(conn, {"user_id": uid, "neighborhood": hood, "start": clock.fmt(start),
                                     "duration_hours": rnd.choice(p["hours"]),
                                     "amenities": must, "work_mode": p["mode"]})
        if not res["results"]:                             # an unmet search: a demand signal
            _set(conn, uid, "idle", None, now + timedelta(minutes=rnd.randint(90, 360)))
            return
        pick = rnd.choice(res["results"][:3])
        dur = (clock.parse(res["end"]) - clock.parse(res["start"])).total_seconds() / 3600
        b = bookings.create(conn, {"user_id": uid, "desk_id": pick["desk_id"],
                                   "start": res["start"], "duration_hours": dur})
        if rnd.random() < p["no_show"]:                    # never turns up: R-BOOK-01 releases it
            _set(conn, uid, "idle", None, start + timedelta(minutes=config.NO_SHOW_MINUTES + 30))
        else:
            _set(conn, uid, "booked", b["id"], start - timedelta(minutes=rnd.randint(0, 8)))

    elif stage == "booked":                                # arrive and tap the coaster
        b = _booking(conn, a)
        if b is None or b["state"] != "reserved":
            return _set(conn, uid, "idle", None, now + timedelta(minutes=rnd.randint(30, 120)))
        _tap(conn, b, "tap", uid)
        end = clock.parse(b["end_at"])
        if rnd.random() < p["away"]:
            nxt = now + timedelta(minutes=rnd.randint(25, 70))
        else:
            nxt = end - timedelta(minutes=rnd.randint(0, 15))
        _set(conn, uid, "at_desk", b["id"], min(nxt, end - timedelta(minutes=1)), been_away=0)

    elif stage == "at_desk":
        b = _booking(conn, a)
        if b is None or b["state"] not in ("checked_in",):
            return _set(conn, uid, "idle", None, now + timedelta(minutes=rnd.randint(120, 480)))
        end = clock.parse(b["end_at"])
        if not a["been_away"] and rnd.random() < p["away"] and end - now > timedelta(minutes=30):
            _tap(conn, b, "tap", uid)                      # step away: away timer starts (R-BOOK-02)
            back = rnd.randint(4, 15) if rnd.random() < 0.85 else config.AWAY_MINUTES + 5
            _set(conn, uid, "away", b["id"], now + timedelta(minutes=back), been_away=1)
        else:
            _tap(conn, b, "hold", uid)                     # hold the coaster to finish
            _set(conn, uid, "idle", None, now + timedelta(minutes=rnd.randint(180, 900)))

    elif stage == "away":
        b = _booking(conn, a)
        if b is None or b["state"] != "away":              # timed out and released
            return _set(conn, uid, "idle", None, now + timedelta(minutes=rnd.randint(120, 480)))
        _tap(conn, b, "tap", uid)
        end = clock.parse(b["end_at"])
        _set(conn, uid, "at_desk", b["id"], max(now + timedelta(minutes=5), end - timedelta(minutes=rnd.randint(0, 15))))


def _act_walkin(conn, a, p, now):
    """No app: sit at a free table, scan the mat, hold it by phone; leave later."""
    uid, rnd = a["user_id"], _rng
    if a["stage"] in ("new", "idle"):
        hood = db.neighborhood(conn, a["home"])
        cands = []
        for sp in conn.execute("SELECT * FROM spaces WHERE walkins=1"):
            if db.haversine_km(hood["lat"], hood["lon"], sp["lat"], sp["lon"]) > config.DEFAULT_MAX_KM:
                continue
            for d in conn.execute("SELECT id FROM desks WHERE space_id=? AND bookable=1 AND kind='desk'",
                                  (sp["id"],)):
                cands.append(d["id"])
        rnd.shuffle(cands)
        for desk_id in cands[:6]:
            st = spaces.desk_status(conn, desk_id)
            if st["status"] == "free" and st["free_minutes"] >= 30:
                h = spaces.hold_desk(conn, desk_id, {"phone": a["phone"]})
                stay = min(st["free_minutes"] - 1, rnd.randint(40, 150))
                return _set(conn, uid, "at_desk", h["id"], now + timedelta(minutes=stay))
        _set(conn, uid, "idle", None, now + timedelta(minutes=rnd.randint(60, 240)))
    else:
        b = _booking(conn, a)
        if b is not None and b["state"] in db.OPEN_STATES:
            bookings.act(conn, b["id"], "end", {"user_id": uid})
        _set(conn, uid, "idle", None, now + timedelta(minutes=rnd.randint(240, 1200)))


# ---------- state for the simulation view ----------

STORES = [
    ("preferences", "Preference profiles", "SELECT COUNT(*) FROM preferences"),
    ("funnel_events", "Intake funnel steps", "SELECT COUNT(*) FROM funnel_events"),
    ("searches", "Searches (demand signal)", "SELECT COUNT(*) FROM searches"),
    ("bookings", "Bookings", "SELECT COUNT(*) FROM bookings"),
    ("device_events", "Coaster events", "SELECT COUNT(*) FROM device_events WHERE kind != 'heartbeat'"),
    ("rentals", "Add-on trials", "SELECT COUNT(*) FROM rentals"),
]


def state(conn, since=0):
    bookings.tick(conn)
    now = clock.now()
    stores = [{"key": k, "label": lab, "count": conn.execute(q).fetchone()[0]} for k, lab, q in STORES]
    zero = conn.execute("SELECT COUNT(*) FROM searches WHERE result_count=0").fetchone()[0]
    agents = conn.execute("SELECT a.*, u.name FROM sim_agents a JOIN users u ON u.id=a.user_id ORDER BY a.user_id").fetchall()
    persona_of = {a["user_id"]: a["persona"] for a in agents}
    rows = conn.execute("SELECT * FROM events WHERE id > ? ORDER BY id DESC LIMIT 250", (since,)).fetchall()
    names = {s["id"]: s["name"] for s in conn.execute("SELECT id, name FROM spaces")}
    events = [{"id": e["id"], "ts": e["ts"], "kind": e["kind"], "store": e["store"],
               "persona": persona_of.get(e["user_id"]), "user": e["user_id"],
               "space": names.get(e["space_id"]), "detail": e["detail"]} for e in reversed(rows)]
    last_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]

    feats = {f["amenity"]: f for f in conn.execute("SELECT * FROM features")}
    readiness = []
    for sp in conn.execute("SELECT * FROM spaces ORDER BY id").fetchall():
        _, n, _, table = insights.demand_table(conn, sp["id"])
        cells = [{"amenity": r["amenity"], "people": r["people"], "searches": r["searches"],
                  "gap": r["gap"], "suppressed": r["suppressed"],
                  "est": r["est_bookings_per_week"]} for r in table]
        cells.sort(key=lambda c: config.AMENITIES.index(c["amenity"]))
        active = {r["amenity"] for r in insights.list_rentals(conn, sp["id"])["active"]}
        recs = [r for r in table if not r["suppressed"] and r["gap"] > 0 and r["amenity"] in feats
                and r["amenity"] not in active]
        recs.sort(key=lambda r: -r["est_bookings_per_week"])
        desks = conn.execute("SELECT COUNT(*) FROM desks WHERE space_id=? AND bookable=1", (sp["id"],)).fetchone()[0]
        in_use = conn.execute(
            f"SELECT COUNT(*) FROM bookings b JOIN desks d ON d.id=b.desk_id WHERE d.space_id=? "
            f"AND b.state IN ('checked_in','away') ", (sp["id"],)).fetchone()[0]
        readiness.append({
            "space_id": sp["id"], "name": sp["name"], "kind": sp["kind"], "nearby_searches": n,
            "cells_ready": sum(1 for c in cells if not c["suppressed"]), "cells": cells,
            "desks": desks, "in_use": in_use, "active_trials": sorted(active),
            "recommendation": None if not recs else {
                "feature_id": feats[recs[0]["amenity"]]["id"], "feature": feats[recs[0]["amenity"]]["name"],
                "amenity": recs[0]["amenity"], "people": recs[0]["people"],
                "est_bookings_per_week": recs[0]["est_bookings_per_week"],
                "weekly_cost": feats[recs[0]["amenity"]]["weekly_cost"]},
        })

    by_stage = {s: 0 for s in STAGES}
    for a in agents:
        by_stage[a["stage"]] = by_stage.get(a["stage"], 0) + 1
    return {
        "now": clock.fmt(now), "privacy_min_people": config.PRIVACY_MIN_PEOPLE,
        "personas": {k: {kk: v[kk] for kk in ("label", "source", "finding", "color")} for k, v in PERSONAS.items()},
        "agents": [{"user_id": a["user_id"], "persona": a["persona"], "stage": a["stage"]} for a in agents],
        "by_stage": by_stage, "stores": stores, "zero_result_searches": zero,
        "event_total": conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        "events": events, "last_event_id": last_id, "readiness": readiness,
        "violations": violations(conn),
    }


def violations(conn):
    """Rule checks over the whole bookings store: anything here is a bug."""
    out = []
    dbl = conn.execute(
        "SELECT COUNT(*) FROM bookings a JOIN bookings b ON a.desk_id=b.desk_id AND a.id<b.id "
        "WHERE a.state IN ('reserved','checked_in','away') AND b.state IN ('reserved','checked_in','away') "
        "AND a.start_at < b.end_at AND b.start_at < a.end_at").fetchone()[0]
    if dbl:
        out.append(f"{dbl} overlapping open bookings on one desk")
    over = conn.execute(
        "SELECT user_id, COUNT(*) c FROM bookings WHERE state IN ('reserved','checked_in','away') "
        "GROUP BY user_id HAVING c > ?", (config.MAX_OPEN_BOOKINGS,)).fetchall()
    if over:
        out.append(f"{len(over)} users over the open-booking limit")
    now = clock.now()
    late = conn.execute("SELECT COUNT(*) FROM bookings WHERE state='reserved' AND start_at <= ?",
                        (clock.fmt(now - timedelta(minutes=config.NO_SHOW_MINUTES)),)).fetchone()[0]
    if late:
        out.append(f"{late} no-shows not released")
    return out
