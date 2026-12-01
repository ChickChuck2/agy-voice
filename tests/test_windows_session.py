import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parent.parent
SERVICE_DIR = ROOT_DIR / "service"
for p in (str(ROOT_DIR), str(SERVICE_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from service import windows_session
from service.main import AntigravityVoiceOrchestrator


class TestWindowsSessionConfig(unittest.TestCase):
    def test_get_and_set_autolock_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "autolock_config.json"
            default_cfg = windows_session.get_auto_lock_config(config_file=cfg_path)
            self.assertEqual(default_cfg["mode"], "smart")

            windows_session.set_auto_lock_mode("always", config_file=cfg_path)
            self.assertEqual(windows_session.get_auto_lock_config(config_file=cfg_path)["mode"], "always")

            windows_session.set_auto_lock_mode("off", config_file=cfg_path)
            self.assertEqual(windows_session.get_auto_lock_config(config_file=cfg_path)["mode"], "off")

            with self.assertRaises(ValueError):
                windows_session.set_auto_lock_mode("invalid_mode", config_file=cfg_path)


class TestBootAutoLockLogic(unittest.TestCase):
    def test_smart_mode_locks_when_idle_once_per_boot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "boot_marker.flag"
            lock_mock = MagicMock(return_value=True)
            cfg = {"mode": "smart", "delay_sec": 0, "idle_threshold_sec": 5.0, "max_boot_uptime_sec": 240}

            res1 = windows_session.run_boot_auto_lock_if_needed(
                sleep_fn=lambda _: None,
                uptime_fn=lambda: 30.0,
                idle_fn=lambda: 7.5,
                lock_fn=lock_mock,
                config_override=cfg,
                marker_path_override=marker,
            )
            self.assertEqual(res1, "locked")
            lock_mock.assert_called_once()
            self.assertTrue(marker.exists())

            # Segunda chamada no mesmo boot (ex: reinício de serviço) NÃO deve travar novamente
            res2 = windows_session.run_boot_auto_lock_if_needed(
                sleep_fn=lambda _: None,
                uptime_fn=lambda: 90.0,
                idle_fn=lambda: 20.0,
                lock_fn=lock_mock,
                config_override=cfg,
                marker_path_override=marker,
            )
            self.assertEqual(res2, "already_handled")
            lock_mock.assert_called_once()

    def test_smart_mode_skips_when_user_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "boot_marker.flag"
            lock_mock = MagicMock(return_value=True)
            cfg = {"mode": "smart", "delay_sec": 0, "idle_threshold_sec": 5.0, "max_boot_uptime_sec": 240}

            res = windows_session.run_boot_auto_lock_if_needed(
                sleep_fn=lambda _: None,
                uptime_fn=lambda: 25.0,
                idle_fn=lambda: 1.2,
                lock_fn=lock_mock,
                config_override=cfg,
                marker_path_override=marker,
            )
            self.assertEqual(res, "skipped_active_user")
            lock_mock.assert_not_called()

    def test_always_mode_locks_even_if_user_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "boot_marker.flag"
            lock_mock = MagicMock(return_value=True)
            cfg = {"mode": "always", "delay_sec": 0, "idle_threshold_sec": 5.0, "max_boot_uptime_sec": 240}

            res = windows_session.run_boot_auto_lock_if_needed(
                sleep_fn=lambda _: None,
                uptime_fn=lambda: 25.0,
                idle_fn=lambda: 0.4,
                lock_fn=lock_mock,
                config_override=cfg,
                marker_path_override=marker,
            )
            self.assertEqual(res, "locked")
            lock_mock.assert_called_once()

    def test_off_and_not_fresh_boot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "boot_marker.flag"
            lock_mock = MagicMock(return_value=True)

            res_off = windows_session.run_boot_auto_lock_if_needed(
                sleep_fn=lambda _: None,
                uptime_fn=lambda: 20.0,
                idle_fn=lambda: 10.0,
                lock_fn=lock_mock,
                config_override={"mode": "off"},
                marker_path_override=marker,
            )
            self.assertEqual(res_off, "disabled")

            res_old = windows_session.run_boot_auto_lock_if_needed(
                sleep_fn=lambda _: None,
                uptime_fn=lambda: 600.0,
                idle_fn=lambda: 10.0,
                lock_fn=lock_mock,
                config_override={"mode": "smart", "delay_sec": 0, "max_boot_uptime_sec": 240},
                marker_path_override=marker,
            )
            self.assertEqual(res_old, "not_fresh_boot")
            lock_mock.assert_not_called()


class TestOrchestratorRemoteSessionCommands(unittest.TestCase):
    def _make_orch(self) -> AntigravityVoiceOrchestrator:
        orch = AntigravityVoiceOrchestrator.__new__(AntigravityVoiceOrchestrator)
        orch.remote_sync = MagicMock()
        return orch

    def test_remote_lock_pc_and_set_autolock(self) -> None:
        orch = self._make_orch()
        with patch.object(windows_session, "lock_workstation", return_value=True) as m_lock:
            res = orch.handle_remote_command({"action": "lock_pc"})
        self.assertTrue(res["executed"])
        m_lock.assert_called_once()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "autolock.json"
            with patch.object(windows_session, "AUTOLOCK_CONFIG_FILE", tmp_cfg):
                res2 = orch.handle_remote_command({"action": "set_autolock_mode", "text": "always"})
                self.assertTrue(res2["executed"])
                self.assertEqual(res2["autolock_mode"], "always")
                self.assertEqual(windows_session.get_auto_lock_config(config_file=tmp_cfg)["mode"], "always")


if __name__ == "__main__":
    unittest.main()
