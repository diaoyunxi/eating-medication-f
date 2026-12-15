"""本轮审查新增的回归测试：本地时区、优雅关闭、连通性探测、离线队列竞态。"""
import datetime
import json
import os
import signal
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import m10


class TestLocalClock(unittest.TestCase):
    def test_default_timezone_is_utc_plus_8(self):
        # 面向国内用户，默认 Asia/Shanghai；若显式配置了其它时区则跳过此断言
        if os.environ.get("MEDICATION_TIMEZONE"):
            self.skipTest("MEDICATION_TIMEZONE 已显式覆盖")
        offset = m10.LOCAL_TZ.utcoffset(datetime.datetime(2026, 8, 4, 1, 0))
        self.assertEqual(offset, datetime.timedelta(hours=8))

    def test_fixed_reminder_fires_at_beijing_0900(self):
        """北京时间 09:00 == UTC 01:00：修复前用 UTC 比较，不会触发。"""
        local = datetime.datetime(2026, 8, 4, 9, 0, tzinfo=m10.LOCAL_TZ)
        m10.state["triggered_fixed_times"] = set()
        m10.state["current_date"] = None
        with patch.object(m10, "local_now", return_value=local), \
             patch.object(m10, "trigger_alert") as mock_trigger, \
             patch.object(m10, "log", lambda *a, **k: None):
            m10.check_fixed_reminders()
        self.assertEqual(mock_trigger.call_count, 1)
        self.assertEqual(mock_trigger.call_args[0][0]["id"], "fixed_09:00")

    def test_weekday_filter_uses_local_date(self):
        """本地周二 07:00 == UTC 周一 23:00：修复前 days=[2] 会被过滤掉。"""
        local = datetime.datetime(2026, 8, 4, 7, 0, tzinfo=m10.LOCAL_TZ)
        self.assertEqual(local.weekday() + 1, 2)
        m10.state["reminders"] = [{"id": "r_local", "times": ["07:00"], "days": [2]}]
        m10.state["active_alerts"] = {}
        with patch.object(m10, "local_now", return_value=local), \
             patch.object(m10, "trigger_alert") as mock_trigger, \
             patch.object(m10, "log", lambda *a, **k: None):
            m10.check_reminders()
        mock_trigger.assert_called_once()


class TestGracefulShutdown(unittest.TestCase):
    def test_shutdown_saves_config_with_argument(self):
        """原实现 save_config() 无参调用，TypeError 被 except:pass 吞掉。"""
        saved = []
        with patch.object(m10, "save_config", side_effect=lambda cfg: saved.append(cfg)), \
             patch.object(m10, "flush_local_logs", lambda: None), \
             patch("signal.signal", MagicMock()), \
             patch("builtins.print", lambda *a, **k: None):
            with self.assertRaises(SystemExit):
                m10._graceful_shutdown(signal.SIGTERM, None)
        self.assertEqual(len(saved), 1)
        self.assertIsInstance(saved[0], dict)
        self.assertIn("medicines", saved[0])
        self.assertIn("reminders", saved[0])


class TestNetworkProbe(unittest.TestCase):
    def test_probe_target_is_business_host_not_google(self):
        probe = m10._probe_url()
        self.assertNotIn("google.com", probe)
        self.assertIn("my-website.ccwu.cc", probe)

    def test_http_error_from_server_still_means_online(self):
        resp = MagicMock()
        resp.__enter__ = MagicMock(return_value=resp)
        resp.__exit__ = MagicMock(return_value=False)
        with patch.object(m10.urllib.request, "urlopen", return_value=resp) as mock_open:
            self.assertTrue(m10.check_network())
            self.assertNotIn("google.com", mock_open.call_args[0][0])

        err = m10.urllib.error.HTTPError("https://x/", 404, "Not Found", {}, None)
        with patch.object(m10.urllib.request, "urlopen", side_effect=err):
            self.assertTrue(m10.check_network())

    def test_unreachable_host_means_offline(self):
        with patch.object(m10.urllib.request, "urlopen", side_effect=OSError("unreachable")):
            self.assertFalse(m10.check_network())


class TestOfflineQueue(unittest.TestCase):
    def test_flush_does_not_drop_logs_appended_during_upload(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = (m10.QUEUE_FILE, m10.LOG_FILE)
        m10.QUEUE_FILE = os.path.join(tmp.name, "queue.json")
        m10.LOG_FILE = os.path.join(tmp.name, "local.log")
        self.addCleanup(lambda: setattr(m10, "QUEUE_FILE", old[0]))
        self.addCleanup(lambda: setattr(m10, "LOG_FILE", old[1]))

        with open(m10.QUEUE_FILE, "w", encoding="utf-8") as f:
            json.dump([{"event": "old"}], f, ensure_ascii=False)

        started = threading.Event()
        release = threading.Event()

        def slow_upload(url, payload=None, timeout=15):
            started.set()
            release.wait(timeout=5)
            return {"code": 0}

        with patch.object(m10, "http_request", side_effect=slow_upload), \
             patch.object(m10, "log", lambda *a, **k: None):
            t = threading.Thread(target=m10.flush_local_logs, daemon=True)
            t.start()
            self.assertTrue(started.wait(timeout=3))
            # 模拟上传期间业务线程又写了一条服药记录
            m10.queue_local_log({"event": "new"})
            release.set()
            t.join(timeout=5)

        with open(m10.QUEUE_FILE, "r", encoding="utf-8") as f:
            remaining = json.load(f)
        events = [p.get("event") for p in remaining]
        self.assertIn("new", events)
        self.assertNotIn("old", events)


if __name__ == "__main__":
    unittest.main()
