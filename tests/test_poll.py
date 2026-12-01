import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "termux"))
import poll  # noqa: E402


class MockQueryService:
    def __init__(self, now: datetime):
        self.now = now
        self.today = now.strftime("%Y-%m-%d")
        self.hrs = [
            {"timestamp": f"{self.today}T03:00:00+08:00", "bpm": 58, "sample_type": "passive"},
            {"timestamp": (now - timedelta(minutes=10)).isoformat(), "bpm": 70, "sample_type": "passive"},
        ]
        self.spo2s = [{"timestamp": (now - timedelta(minutes=15)).isoformat(), "spo2_pct": 98}]
        self.stress = [{"timestamp": (now - timedelta(minutes=15)).isoformat(), "stress_score": 32, "level": "medium"}]
        self.sleeps = [
            {
                "sleep_id": "main-1",
                "start_at": f"{self.today}T01:00:00+08:00",
                "end_at": f"{self.today}T08:30:00+08:00",
                "duration_minutes": 450,
                "time_asleep_minutes": 445,
                "time_awake_minutes": 5,
                "sleep_score": 84,
                "is_nap": False,
                "stages": [{"stage": "deep", "minutes": 110}, {"stage": "light", "minutes": 240}, {"stage": "rem", "minutes": 95}],
            }
        ]
        self.daily = [{"date": self.today, "steps": 1200, "distance_m": 800.0, "active_kcal": 110.0}]
        self.workouts = []
        self.abnormals = []
        self.body = []

    def get_heart_rate_samples(self, a, b):
        return self.hrs

    def get_spo2_samples(self, a, b):
        return self.spo2s

    def get_stress_samples(self, a, b):
        return self.stress

    def get_sleep_sessions(self, a, b, include_naps=True):
        return self.sleeps if include_naps else [s for s in self.sleeps if not s.get("is_nap")]

    def get_daily_summaries(self, a, b):
        return self.daily

    def get_workouts(self, a, b):
        return self.workouts

    def get_abnormal_heart_beat_events(self, a, b):
        return self.abnormals

    def get_body_measurements(self, a, b):
        return self.body


class PollUnitTest(unittest.TestCase):
    def test_poll_interval_guard_and_quiet_hours(self):
        self.assertEqual(poll.get_poll_interval_seconds({"poll_interval_minutes": 1}), 5 * 60)
        self.assertEqual(poll.get_poll_interval_seconds({"poll_interval_minutes": 20}), 20 * 60)
        cfg = {"quiet_hours": {"start": "23:00", "end": "07:30"}}
        self.assertTrue(poll.is_quiet_hours(datetime(2026, 11, 29, 23, 30, tzinfo=poll.TZ), cfg))
        self.assertTrue(poll.is_quiet_hours(datetime(2026, 11, 29, 6, 0, tzinfo=poll.TZ), cfg))
        self.assertFalse(poll.is_quiet_hours(datetime(2026, 11, 29, 14, 0, tzinfo=poll.TZ), cfg))

    def test_baseline_and_events_lifecycle(self):
        now = datetime(2026, 11, 29, 15, 0, tzinfo=poll.TZ)
        q = MockQueryService(now)
        q.sleeps.append({
            "sleep_id": "nap-0",
            "start_at": f"{q.today}T13:00:00+08:00",
            "end_at": f"{q.today}T13:30:00+08:00",
            "duration_minutes": 30,
            "time_asleep_minutes": 30,
            "is_nap": True,
        })
        bl = poll.compute_baseline(q, now)
        self.assertEqual(bl["resting_hr_mean"], 58.0)
        self.assertEqual(bl["steps_daily_median"], 1200)
        self.assertEqual(bl["wake_typical"], "08:30")

        cfg = {"user_name": "测试用户", "state_dir": "/tmp/bsb-test", "weather": {"enabled": True, "temp_drop_alert_c": 6.0}}
        cursor = {}
        w1 = {"city": "Beijing", "condition": "晴", "is_rainy": False, "temp_c": 16.0, "feels_like_c": 15.0, "today_min_c": 8.0, "today_max_c": 17.0}
        st1 = poll.build_state(q, now, ["heart_rate"], [], bl, None, cursor, w1)
        self.assertEqual(poll.evaluate_events(q, now, st1, bl, cursor, cfg), [])

        # Round 2: trigger multiple state transitions
        q.daily[0]["steps"] = 5100
        q.workouts.append({
            "workout_id": "w1",
            "activity_type": "walking",
            "start_at": (now - timedelta(minutes=35)).isoformat(),
            "end_at": (now - timedelta(minutes=5)).isoformat(),
            "duration_minutes": 30,
            "distance_m": 2200,
            "avg_heart_rate_bpm": 108,
        })
        q.stress.append({"timestamp": (now - timedelta(minutes=5)).isoformat(), "stress_score": 70, "level": "high"})
        q.abnormals.append({"event_id": "ab1", "start_at": (now - timedelta(minutes=5)).isoformat(), "duration_seconds": 15})
        w2 = {"city": "Beijing", "condition": "小雨", "is_rainy": True, "temp_c": 9.5, "feels_like_c": 8.0, "today_min_c": 6.0, "today_max_c": 16.0}
        st2 = poll.build_state(q, now, ["heart_rate"], [], bl, {"summary": {"phase": "luteal"}}, cursor, w2)
        evs = poll.evaluate_events(q, now, st2, bl, cursor, cfg)
        reasons = {e["reason"] for e in evs}
        self.assertTrue({"workout_done", "activity_active", "stress_high", "abnormal_hr", "steps_milestone", "menstruation_update", "weather_alert"} <= reasons, reasons)

        # Disabled flag stops event
        cfg_disabled = dict(cfg, events_enabled={"stress_high": False})
        q.stress.append({"timestamp": (now + timedelta(minutes=10)).isoformat(), "stress_score": 88, "level": "high"})
        evs_disabled = poll.evaluate_events(q, now + timedelta(hours=5), st2, bl, cursor, cfg_disabled)
        self.assertFalse(any(e["reason"] == "stress_high" for e in evs_disabled))

    def test_intent_builders_and_webhook_sink(self):
        cfg_op = {
            "wake_mode": "operit_intent",
            "state_dir": "/tmp/bsb-test",
            "operit": {"package": "com.ai.assistance.operit", "group": "BodyState", "show_floating": False, "timeout_ms": 45000},
        }
        args = poll._build_am_intent_args(cfg_op, "hello", [{"reason": "wake_up"}], Path("/tmp/s.json"), Path("/tmp/a.json"))
        self.assertIn(poll.OPERIT_EXTERNAL_CHAT_ACTION, args)
        self.assertIn("BodyState", args)

        cfg_custom = {
            "wake_mode": "android_intent",
            "android_intent": {
                "action": "com.example.AI_EVENT",
                "package": "com.example.ai",
                "extras": {"text": "{message}", "event": "{reason}", "path": "{state_file}"},
            },
        }
        cargs = poll._build_am_intent_args(cfg_custom, "hi", [{"reason": "workout_done"}], Path("/tmp/s.json"), Path("/tmp/a.json"))
        self.assertIn("com.example.AI_EVENT", cargs)
        self.assertIn("workout_done", cargs)
        self.assertIn(str(Path("/tmp/s.json")), cargs)

        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.headers.get("X-Test-Token"), body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            cfg_wh = {
                "wake_mode": "webhook",
                "state_dir": "/tmp/bsb-test",
                "webhook": {"url": f"http://127.0.0.1:{port}/hook", "headers": {"X-Test-Token": "abc"}, "include_state": True},
            }
            ok = poll.push_to_frontend([{"reason": "wake_up", "quiet": False, "message": "早上好"}], {"heart_rate": {"bpm": 62}}, cfg_wh)
            self.assertTrue(ok)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0][0], "abc")
            self.assertEqual(received[0][1]["events"][0]["reason"], "wake_up")
            self.assertIn("state", received[0][1])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_doctor_and_status_offline(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_p = td_path / "config.json"
            state_dir = td_path / "shared"
            cfg_p.write_text(json.dumps({"state_dir": str(state_dir), "wake_mode": "file_only"}), "utf-8")
            with patch.object(poll, "CONFIG_FILE", cfg_p), patch.object(poll, "KEYRING_FILE", td_path / "keyring.json"):
                self.assertEqual(poll.cmd_doctor(), 0)
                self.assertEqual(poll.cmd_status(), 1)
                state_dir.mkdir(parents=True, exist_ok=True)
                (state_dir / "state.json").write_text(json.dumps({"updated_at": "2026-11-29T12:00:00+08:00"}), "utf-8")
                self.assertEqual(poll.cmd_status(), 0)

    def test_random_checkin_and_notify_server(self):
        import httpx

        cfg_rc = {
            "user_name": "测试者",
            "state_dir": "/tmp/bsb-test",
            "quiet_hours": {"start": "23:00", "end": "07:30"},
            "random_checkin": {"enabled": True, "daily_count": 2, "window_start": "10:00", "window_end": "22:00", "min_gap_hours": 3},
        }
        cursor = {}
        day = datetime(2026, 12, 1, 10, 5, tzinfo=poll.TZ)
        times = poll._ensure_daily_checkin_plan(cursor, "2026-12-01", cfg_rc["random_checkin"])
        self.assertEqual(len(times), 2)
        t0_h, t0_m = map(int, times[0].split(":"))
        hit_now = datetime(2026, 12, 1, t0_h, t0_m, tzinfo=poll.TZ) + timedelta(minutes=5)
        ev = poll.evaluate_random_checkin(hit_now, {}, cursor, cfg_rc)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["reason"], "random_checkin")
        # Same slot does not fire twice
        self.assertIsNone(poll.evaluate_random_checkin(hit_now + timedelta(minutes=10), {}, cursor, cfg_rc))
        prompt = poll.build_wake_prompt([ev], {}, cfg_rc)
        self.assertIn("[SILENT]", prompt)

        # Test notify_server HTTP auth + quiet hours guard + ping execution
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            cfg_srv = {
                "notify_title": "测试轻敲",
                "state_dir": str(td_path / "shared"),
                "quiet_hours": {"start": "23:00", "end": "07:30"},
                "notify_server": {"enabled": True, "host": "127.0.0.1", "port": 0, "token": "secret123"},
            }
            cfg_p = td_path / "config.json"
            cfg_p.write_text(json.dumps(cfg_srv), "utf-8")
            notified = []
            with patch.object(poll, "CONFIG_FILE", cfg_p), \
                 patch.object(poll, "CURSOR_FILE", td_path / "cursor.json"), \
                 patch.object(poll, "notify", side_effect=lambda t, m, high=False: notified.append((t, m, high))):
                srv = poll.start_notify_server(cfg_srv)
                self.assertIsNotNone(srv)
                port = srv.server_address[1]
                try:
                    r_unauth = httpx.post(f"http://127.0.0.1:{port}/ping", json={"message": "hi"})
                    self.assertEqual(r_unauth.status_code, 401)

                    day_dt = datetime(2026, 12, 1, 14, 0, tzinfo=poll.TZ)
                    with patch.object(poll, "local_now", return_value=day_dt):
                        r_ok = httpx.post(
                            f"http://127.0.0.1:{port}/ping",
                            headers={"X-Bridge-Token": "secret123"},
                            json={"message": "突然想你啦"},
                        )
                    self.assertEqual(r_ok.status_code, 200)
                    self.assertTrue(r_ok.json()["ok"])
                    self.assertEqual(len(notified), 1)
                    self.assertEqual(notified[0][1], "突然想你啦")

                    night_dt = datetime(2026, 12, 1, 2, 0, tzinfo=poll.TZ)
                    with patch.object(poll, "local_now", return_value=night_dt):
                        r_def = httpx.post(
                            f"http://127.0.0.1:{port}/ping",
                            headers={"Authorization": "Bearer secret123"},
                            json={"message": "半夜消息"},
                        )
                        self.assertTrue(r_def.json().get("deferred"))
                        r_force = httpx.post(
                            f"http://127.0.0.1:{port}/ping",
                            headers={"Authorization": "Bearer secret123"},
                            json={"message": "紧急", "force": True},
                        )
                        self.assertTrue(r_force.json().get("ok"))
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_presence_interaction_gap_and_sleep_process(self):
        import httpx

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            shared_dir = td_path / "shared"
            cfg = {
                "state_dir": str(shared_dir),
                "wake_mode": "file_only",
                "notify_server": {"enabled": True, "host": "127.0.0.1", "port": 0, "token": "tok9"},
            }
            cfg_p = td_path / "config.json"
            cfg_p.write_text(json.dumps(cfg), "utf-8")

            # 1. Presence file + recent_presence
            pres_path, chat_path = poll.get_extra_state_paths(cfg)
            poll.ensure_presence_file(pres_path)
            self.assertTrue(pres_path.exists())
            t_night = datetime(2026, 12, 1, 3, 20, tzinfo=poll.TZ)
            poll.append_presence_note("凌晨三点看了一眼，血氧91又爬回96了", path=pres_path, now=t_night)
            self.assertEqual(len(poll._read_recent_presence(pres_path)), 1)

            # 2. Sleep process curve (timeline, stage code inference, spo2 dips, hr segments)
            now_wake = datetime(2026, 12, 1, 9, 45, tzinfo=poll.TZ)
            fake_q = MockQueryService(now_wake)
            fake_q.hrs = [
                {"timestamp": "2026-12-01T05:15:00+08:00", "bpm": 46, "sample_type": "passive"},
                {"timestamp": "2026-12-01T05:25:00+08:00", "bpm": 70, "sample_type": "passive"},
                {"timestamp": "2026-12-01T06:00:00+08:00", "bpm": 52, "sample_type": "passive"},
            ]
            fake_q.spo2s = [
                {"timestamp": "2026-12-01T04:21:00+08:00", "spo2_pct": 95},
                {"timestamp": "2026-12-01T04:30:00+08:00", "spo2_pct": 91},
                {"timestamp": "2026-12-01T04:40:00+08:00", "spo2_pct": 95},
            ]
            fake_q.sleeps = [
                {
                    "sleep_id": "s_proc_1",
                    "is_nap": False,
                    "start_at": "2026-12-01T05:13:00+08:00",
                    "end_at": "2026-12-01T06:53:00+08:00",
                    "duration_minutes": 100,
                    "time_asleep_minutes": 100,
                    "time_awake_minutes": 0,
                    "sleep_score": 68,
                    "stages": [{"stage": "deep", "minutes": 30}, {"stage": "light", "minutes": 50}, {"stage": "rem", "minutes": 20}],
                }
            ]
            base_ts = int(datetime(2026, 12, 1, 5, 13, tzinfo=poll.TZ).timestamp())
            raw_detail = {
                "items": [
                    {"start_time": base_ts, "end_time": base_ts + 50 * 60, "state": 3},
                    {"start_time": base_ts + 50 * 60, "end_time": base_ts + 80 * 60, "state": 2},
                    {"start_time": base_ts + 80 * 60, "end_time": base_ts + 100 * 60, "state": 4},
                ],
                "awake_count": 1,
                "sleep_efficiency": 96,
                "avg_breath": 14,
                "avg_hrv": 74,
                "hrv_median": 72,
                "min_hrv": 53,
                "max_hrv": 103,
            }
            cursor = {"last_vocal_wake_at": (now_wake - timedelta(hours=3, minutes=15)).isoformat()}
            poll.record_last_chat_timestamp(path=chat_path, now=now_wake - timedelta(hours=13, minutes=8))
            st = poll.build_state(fake_q, now_wake, ["sleep"], [], {}, None, cursor, cfg=cfg, sleep_raw_detail=raw_detail)

            proc = st["sleep_last_night"]["process"]
            self.assertEqual([x["stage"] for x in proc["timeline"]], ["light", "deep", "rem"])
            self.assertEqual(proc["awake_count"], 1)
            self.assertEqual(proc["hrv"]["avg"], 74)
            self.assertTrue(any("04:30 降到 91%" in d and "04:40 回升 95%" in d for d in proc["spo2_dips"]))
            self.assertGreaterEqual(len(proc["hr_segments"]), 1)
            self.assertIn("夜间 HRV 均值 74", proc["narrative"])

            # 3. Wake prompt checks interaction gap, sleep curve narrative, and presence prompt
            prompt_wake = poll.build_wake_prompt([{"reason": "wake_up", "quiet": False, "message": "醒啦"}], st, cfg)
            self.assertIn("距上次真实对话已过 13 小时 8 分", prompt_wake)
            self.assertIn("夜间过程：", prompt_wake)
            self.assertIn("上次留痕：", prompt_wake)

            prompt_quiet = poll.build_wake_prompt([{"reason": "sleep_onset", "quiet": True, "message": "睡着了"}], st, cfg)
            self.assertIn("presence.md", prompt_quiet)
            self.assertIn("[SILENT]", prompt_quiet)

            # mark_wake_timestamps updates cursor after push
            with patch.object(poll, "CONFIG_FILE", cfg_p):
                poll.record_and_push_events(now_wake, [{"reason": "wake_up", "quiet": False, "message": "醒啦"}], st, cfg, cursor=cursor)
            self.assertEqual(cursor["last_vocal_wake_at"], now_wake.isoformat())

            # 4. /presence and /heartbeat HTTP endpoints
            with patch.object(poll, "CONFIG_FILE", cfg_p):
                srv = poll.start_notify_server(cfg)
                port = srv.server_address[1]
                try:
                    rp = httpx.post(f"http://127.0.0.1:{port}/presence", headers={"X-Bridge-Token": "tok9"}, json={"note": "HTTP 留痕一句"})
                    self.assertEqual(rp.status_code, 200)
                    self.assertTrue(rp.json()["ok"])
                    rh = httpx.post(f"http://127.0.0.1:{port}/heartbeat", headers={"X-Bridge-Token": "tok9"}, json={"source": "test"})
                    self.assertEqual(rh.status_code, 200)
                    self.assertTrue(rh.json()["ok"])
                finally:
                    srv.shutdown()
                    srv.server_close()


if __name__ == "__main__":
    unittest.main()
