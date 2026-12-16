"""Tests de la telemetria del bot. Ejecutar:  python -m unittest tests.test_telemetry -v   (desde la raiz del repo)"""
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from web_app import telemetry as T
from web_app import telemetry_report as R


class Clock:
    def __init__(self, s="2026-12-16T10:00:00"):
        self.now = datetime.fromisoformat(s).replace(tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def set(self, s):
        self.now = datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.clock = Clock()
        os.environ.pop("TELEMETRY_KEY", None)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self):
        return T.Telemetry(self.dir, self.clock)


class Classify(unittest.TestCase):
    def test_commands(self):
        self.assertEqual(T.metric_for_command("squad"), "squad_cmd")
        self.assertEqual(T.metric_for_command("feed setup"), "feeds_cmd")
        self.assertEqual(T.metric_for_command("follow"), "follow_cmd")
        self.assertEqual(T.metric_for_command("raro"), "other_cmd")
        self.assertEqual(T.metric_for_command(""), "other_cmd")

    def test_components(self):
        c = T.classify_component
        self.assertEqual(c("private_gamenews_menu"), "feed_menu")
        self.assertEqual(c("private_gamenews_abc123_index_1"), "feed_page")
        self.assertEqual(c("private_gamenews_abc123_0"), "feed_page")
        self.assertEqual(c("private_gamenews_abc123_2"), "feed_page")
        self.assertEqual(c("private_gamenews_abc123_1"), "feed_readmore")
        self.assertEqual(c("gamenews_menu"), "news_int")
        self.assertEqual(c("gamenews_x_3"), "news_int")
        self.assertEqual(c("store_shelf_1"), "store_int")
        self.assertIsNone(c("otra_cosa"))
        self.assertIsNone(c(None))


class Counting(Base):
    def test_guild_dedupe_and_no_raw_id(self):
        t = self.make()
        for _ in range(3):
            t.record("squad_cmd", 123456789012345678)
        t.record("news_cmd", 999)
        t.record("news_cmd")                       # sin guild (DM): cuenta, no suma guild
        t.save()
        raw = (self.dir / T.STATE_FILE).read_text()
        self.assertNotIn("123456789012345678", raw)
        data = json.loads(raw)
        self.assertEqual(len(data["unique_guilds"]), 2)
        self.assertEqual(data["interactions"]["squad_cmd"], 3)
        self.assertEqual(data["interactions"]["news_cmd"], 2)

    def test_unknown_metric_is_other(self):
        t = self.make()
        t.record("lo_que_sea")
        self.assertEqual(t._interactions["other_cmd"], 1)
        self.assertNotIn("lo_que_sea", t._interactions)

    def test_token_changes_by_day_and_key(self):
        t = self.make()
        a = t.guild_token(1, "2026-12-16")
        self.assertEqual(a, t.guild_token(1, "2026-12-16"))
        self.assertNotEqual(a, t.guild_token(1, "2026-12-17"))
        with mock.patch.dict(os.environ, {"TELEMETRY_KEY": "otra"}):
            other = T.Telemetry(Path(self.tmp.name) / "b", self.clock)
        self.assertNotEqual(a, other.guild_token(1, "2026-12-16"))

    def test_rollover_and_reset(self):
        t = self.make()
        t.record("squad_cmd", 1)
        t.record("squad_cmd", 2)
        self.clock.set("2026-12-17T00:00:05")
        t.record("store_cmd", 1)
        self.assertEqual(t._temp["2026-12-16"]["unique_guilds"], 2)
        self.assertEqual(t._temp["2026-12-16"]["interactions"]["squad_cmd"], 2)
        self.assertEqual(t._interactions["squad_cmd"], 0)
        self.assertEqual(len(t._guilds), 1)
        self.assertEqual(t._date, "2026-12-17")

    def test_persist_across_restart(self):
        t = self.make()
        t.record("squad_cmd", 5)
        t.save()
        t2 = self.make()
        t2.record("squad_cmd", 5)                  # misma guild, mismo dia: sigue contando 1
        self.assertEqual(t2._interactions["squad_cmd"], 2)
        self.assertEqual(len(t2._guilds), 1)

    def test_restart_after_midnight_moves_to_temp(self):
        t = self.make()
        t.record("squad_cmd", 5)
        t.save()
        self.clock.set("2026-12-17T03:00:00")
        t2 = self.make()
        self.assertIn("2026-12-16", t2._temp)
        self.assertEqual(t2._guilds, set())

    def test_corrupt_state(self):
        (self.dir / T.STATE_FILE).write_text("{no json")
        t = self.make()
        self.assertTrue((self.dir / (T.STATE_FILE + ".corrupt")).exists())
        t.record("squad_cmd")
        t.save()
        json.loads((self.dir / T.STATE_FILE).read_text())

    def test_key_file_created(self):
        self.make()
        self.assertTrue((self.dir / T.KEY_FILE).exists())


class Processing(Base):
    def closed_day(self):
        t = self.make()
        t.record("squad_cmd", 1)
        t.record("feed_menu", 2)
        self.clock.set("2026-12-17T00:02:00")
        return t

    def test_process_ok(self):
        t = self.closed_day()
        res = t.process_pending(lambda d: {"squad": 4, "profile": 1, "zzz": 99})
        self.assertEqual(res[0]["activity"], "ok")
        entry = t.history()["days"]["2026-12-16"]
        self.assertEqual(entry["bot"]["total"], 2)
        self.assertEqual(entry["bot"]["unique_guilds"], 2)
        self.assertEqual(entry["activity"]["total"], 5)
        self.assertEqual(entry["total"], 7)
        self.assertNotIn("zzz", entry["activity"]["interactions"])
        self.assertEqual(t._temp, {})
        self.assertFalse(t.needs_processing())
        lines = T.format_daily_report("2026-12-16", entry)
        self.assertIn("total=7", lines[0])

    def test_activity_off(self):
        t = self.closed_day()
        t.process_pending(lambda d: None)
        entry = t.history()["days"]["2026-12-16"]
        self.assertIsNone(entry["activity"])
        self.assertEqual(entry["total"], 2)

    def test_retry_then_give_up(self):
        t = self.closed_day()

        def boom(d):
            raise T.ActivityUnavailable("x")
        res = t.process_pending(boom)
        self.assertEqual(res[0]["activity"], "retry")
        self.assertIn("2026-12-16", t._temp)
        self.assertTrue(t.needs_processing())
        self.clock.set("2026-12-21T00:02:00")        # >3 dias
        res = t.process_pending(boom)
        gave = [r for r in res if r["activity"] == "gave_up"]
        self.assertTrue(gave)
        self.assertTrue(t.history()["days"]["2026-12-16"]["activity_missing"])

    def test_gap_days_filled_with_zero(self):
        t = self.closed_day()
        t.process_pending(lambda d: {})
        self.clock.set("2026-12-20T00:02:00")        # el bot no registro 17,18,19
        t.process_pending(lambda d: {"squad": 1})
        days = t.history()["days"]
        self.assertEqual(sorted(days), ["2026-12-16", "2026-12-17", "2026-12-18", "2026-12-19"])
        self.assertEqual(days["2026-12-18"]["bot"]["total"], 0)

    def test_no_history_no_gap_fill(self):
        t = self.make()
        self.assertEqual(t.process_pending(lambda d: None), [])
        self.assertFalse(t.needs_processing())


class Upstash(unittest.TestCase):
    def test_parse(self):
        flat = [{"result": ["squad", "2", "profile", "1", "extra", "9"]}, {"result": []}] + [{"result": []}] * 22
        with mock.patch("web_app.telemetry.requests.post") as post:
            post.return_value = mock.Mock(ok=True, status_code=200, json=lambda: flat)
            out = T.UpstashReader("https://x.upstash.io/", "tok").day("2026-12-16")
        self.assertEqual(out, {"squad": 2, "profile": 1, "calendar": 0, "articles": 0})
        body = post.call_args.kwargs["json"]
        self.assertEqual(len(body), 24)
        self.assertEqual(body[3], ["HGETALL", "t:2026-12-16T03"])

    def test_errors(self):
        r = T.UpstashReader("https://x", "t")
        with mock.patch("web_app.telemetry.requests.post") as post:
            post.return_value = mock.Mock(ok=False, status_code=401)
            with self.assertRaises(T.ActivityUnavailable):
                r.day("2026-12-16")
            post.return_value = mock.Mock(ok=True, status_code=200, json=lambda: [{"error": "NOPERM"}] * 24)
            with self.assertRaises(T.ActivityUnavailable):
                r.day("2026-12-16")
            post.side_effect = T.requests.ConnectionError()
            with self.assertRaises(T.ActivityUnavailable):
                r.day("2026-12-16")

    def test_not_configured(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(T.UpstashReader().configured)


class Weekly(Base):
    def fill(self, days):
        t = self.make()
        hist = {"version": 1, "last_processed": None, "days": {}}
        for i, day in enumerate(days):
            hist["days"][day] = T.make_entry(
                {"unique_guilds": 3 + i, "interactions": {"squad_cmd": 10 * (i + 1), "feed_menu": 5}},
                {"squad": 7 * (i + 1), "calendar": 2})
        T._atomic_write(self.dir / T.HISTORY_FILE, hist)
        return t

    def test_week_boundaries(self):
        s, e = R.last_completed_week(date(2026, 12, 16))   # miercoles
        self.assertEqual((s.isoformat(), e.isoformat()), ("2026-12-07", "2026-12-13"))
        self.assertEqual(R.week_label(s), "2026-W50")

    def test_build_and_files_idempotent(self):
        days = [f"2026-12-{d:02d}" for d in (7, 8, 9, 11, 12, 13)]   # falta el 10
        self.fill(days)
        rep = R.ensure_last_week(date(2026, 12, 16), self.dir)
        self.assertEqual(rep["days_with_data"], 6)
        self.assertTrue(rep["daily"][3]["missing"])
        self.assertEqual(rep["totals"]["all"], rep["totals"]["bot"] + rep["totals"]["activity"])
        self.assertEqual(rep["unique_guilds"]["max"], max(d["unique_guilds"] for d in rep["daily"]))
        png = self.dir / "weekly" / "2026-W50.png"
        self.assertTrue(png.exists() and png.read_bytes()[:4] == b"\x89PNG")
        self.assertTrue((self.dir / "weekly" / "2026-W50.json").exists())
        self.assertIsNone(R.ensure_last_week(date(2026, 12, 16), self.dir))

    def test_nothing_no_files(self):
        self.assertIsNone(R.ensure_last_week(date(2026, 12, 16), self.dir))
        self.assertFalse((self.dir / "weekly").exists())

    def test_chart_empty_and_no_activity(self):
        rep = R.build_week({"days": {"2026-12-07": T.make_entry({"unique_guilds": 0, "interactions": {}}, None)}},
                           date(2026, 12, 7))
        R.render_chart(rep, self.dir / "a.png")
        rep = R.build_week({"days": {}}, date(2026, 12, 7))
        R.render_chart(rep, self.dir / "b.png")
        self.assertTrue((self.dir / "b.png").exists())


if __name__ == "__main__":
    unittest.main()
