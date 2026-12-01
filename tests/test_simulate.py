"""Simulation tests: synthetic users drive the real backend; every store fills and no rule breaks."""
import unittest
from datetime import datetime

from commonspace import clock, config, db, seed, simulate


class SimulationTests(unittest.TestCase):
    def setUp(self):
        clock.set_fixed(datetime(2026, 12, 2, 10, 30))   # a Wednesday
        self.conn = db.connect(":memory:")
        seed.seed(self.conn)

    def tearDown(self):
        self.conn.close()
        clock.use_real_time()

    def run_sim(self, steps, population=60, minutes=15):
        st = simulate.reset(self.conn, {"mode": "empty"})
        for _ in range(steps):
            st = simulate.step(self.conn, {"minutes": minutes, "population": population})
        return st

    def counts(self, st):
        return {s["key"]: s["count"] for s in st["stores"]}

    def test_reset_empty_clears_every_user_store(self):
        st = simulate.reset(self.conn, {"mode": "empty"})
        self.assertEqual(sum(self.counts(st).values()), 0)
        self.assertEqual(st["event_total"], 0)
        self.assertEqual(clock.now().hour, simulate.DAY_START)

    def test_stores_fill_as_synthetic_users_act(self):
        st = self.run_sim(60)
        c = self.counts(st)
        for key in ("preferences", "funnel_events", "searches", "bookings", "device_events"):
            self.assertGreater(c[key], 0, key)
        self.assertEqual(len(st["agents"]), 60)

    def test_every_action_lands_in_the_unified_event_log_B1(self):
        st = self.run_sim(40)
        n_search = self.conn.execute("SELECT COUNT(*) FROM searches").fetchone()[0]
        logged = self.conn.execute("SELECT COUNT(*) FROM events WHERE store='searches'").fetchone()[0]
        self.assertEqual(n_search, logged)
        made = self.conn.execute("SELECT COUNT(*) FROM bookings WHERE kind='prebook'").fetchone()[0]
        self.assertEqual(made, self.conn.execute("SELECT COUNT(*) FROM events WHERE kind='booked'").fetchone()[0])

    def test_full_simulated_days_break_no_rule(self):
        st = self.run_sim(160, population=120)          # about two simulated working days
        self.assertEqual(st["violations"], [])
        kinds = {r[0] for r in self.conn.execute("SELECT DISTINCT kind FROM events")}
        for k in ("search", "search_zero", "booked", "checkin", "away", "return", "walkin_hold", "coaster_tap"):
            self.assertIn(k, kinds)

    def test_R_PRIV_01_hidden_cells_never_recommend(self):
        st = self.run_sim(6, population=20)
        for sp in st["readiness"]:
            for c in sp["cells"]:
                self.assertEqual(c["suppressed"], c["people"] < config.PRIVACY_MIN_PEOPLE)
            if sp["recommendation"]:
                self.assertGreaterEqual(sp["recommendation"]["people"], config.PRIVACY_MIN_PEOPLE)

    def test_readiness_grows_with_more_people(self):
        early = self.run_sim(3, population=60)
        ready_early = sum(s["cells_ready"] for s in early["readiness"])
        for _ in range(60):
            late = simulate.step(self.conn, {"minutes": 15, "population": 60})
        self.assertGreater(sum(s["cells_ready"] for s in late["readiness"]), ready_early)

    def test_events_since_returns_only_new(self):
        st = self.run_sim(10)
        last = st["last_event_id"]
        st2 = simulate.step(self.conn, {"minutes": 15, "population": 60, "since": last})
        self.assertTrue(all(e["id"] > last for e in st2["events"]))

    def test_invalid_input_rejected(self):
        from commonspace.errors import ApiError
        with self.assertRaises(ApiError):
            simulate.reset(self.conn, {"mode": "other"})
        with self.assertRaises(ApiError):
            simulate.step(self.conn, {"minutes": 0})
