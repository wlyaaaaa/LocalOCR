import threading, time, unittest
from types import SimpleNamespace
from unittest.mock import patch
from localocr.memory_budget import host_memory_bytes
from localocr.runtime import ExecutionError, InferenceRuntime
class MemoryBudgetTests(unittest.TestCase):
    def test_wsl_host_fields_are_kib_and_bridge_is_bounded(self):
        with patch("localocr.memory_budget.sys.platform", "linux"), patch("localocr.memory_budget.platform.release", return_value="microsoft-standard-WSL2"), patch("localocr.memory_budget._probe_host_memory", return_value=(64000000 * 1024, 8000000 * 1024)) as probe:
            self.assertEqual(host_memory_bytes(), (64000000 * 1024, 8000000 * 1024))
            probe.assert_called_once_with(60)
    def test_host_check_rejects_before_model_and_preserves_cancel_deadline(self):
        gib = 1024**3
        for sample, configured, code, starts in (
            (OSError("host unavailable"), 30 * gib, "memory_status_unavailable", 0),
            ((20 * gib, 2 * gib), 30 * gib, "memory_pressure", 0),
            ((20 * gib, 5 * gib), 30 * gib, "test_stop", 1),
            ((20 * gib, 5 * gib), 3 * gib, "test_stop", 1),
            ("cancel", 30 * gib, "execution_cancelled", 0),
            ("timeout", 30 * gib, "execution_timeout", 0),
        ):
            with self.subTest(sample=sample, configured=configured):
                runtime = InferenceRuntime(memory_limit_bytes=configured)
                cancel = threading.Event()
                provider = {"side_effect": sample} if isinstance(sample, Exception) else {"return_value": sample}
                if sample == "cancel": provider = {"side_effect": lambda **_: cancel.set() or (20 * gib, 5 * gib)}
                if sample == "timeout": provider = {"side_effect": lambda **_: time.sleep(0.06) or (20 * gib, 5 * gib)}
                with patch("localocr.runtime.host_memory_bytes", **provider) as probe, patch.object(runtime, "_memory_bytes", return_value=gib), patch.object(runtime, "_start", side_effect=ExecutionError("test_stop", "")) as start, patch.object(runtime, "close") as close:
                    with self.assertRaises(ExecutionError) as raised:
                        runtime.predict({"profile_id": "fake"}, deadline=time.monotonic() + (0.05 if sample == "timeout" else 10), cancel=cancel, check_lease=lambda: None, progress=lambda _: None)
                    self.assertEqual(raised.exception.code, code)
                    if code == "memory_pressure":
                        self.assertEqual(raised.exception.http_status, 503)
                        for field in ("stage=before_start", f"available={2 * gib} B",
                                      f"reserved={2 * gib} B", "shortfall=0 B"):
                            self.assertIn(field, str(raised.exception))
                    self.assertEqual(start.call_count, starts)
                    close.assert_called_once()
                    probe.assert_called_once()

    def test_running_probe_reports_shortfall_below_minimum_reserve(self):
        gib = 1024**3
        runtime = InferenceRuntime()
        samples = [(8 * gib, gib + 1), (8 * gib, 3 * gib // 4)]

        def fake_start(*_):
            runtime._process = SimpleNamespace(pid=123)
            runtime._connection = SimpleNamespace(send=lambda _: None)

        with (patch("localocr.runtime.host_memory_bytes", side_effect=samples) as probe,
              patch("localocr.runtime.time.monotonic", return_value=0) as clock,
              patch.object(runtime, "_start", side_effect=fake_start),
              patch.object(runtime, "_memory_bytes", return_value=gib),
              patch.object(runtime, "close") as close):
            def advance_clock(_):
                clock.return_value = 3

            with self.assertRaises(ExecutionError) as raised:
                runtime.predict({"profile_id": "fake", "device": "cpu"}, deadline=10,
                                cancel=threading.Event(), check_lease=lambda: None, progress=advance_clock)
            self.assertEqual(probe.call_count, 2)
            close.assert_called_once()
        self.assertEqual(raised.exception.code, "memory_pressure")
        self.assertEqual(raised.exception.http_status, 503)
        for field in ("stage=running", f"available={3 * gib // 4} B",
                      f"reserved={gib} B", f"shortfall={gib // 4} B"):
            self.assertIn(field, str(raised.exception))
