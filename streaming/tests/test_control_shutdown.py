"""Supervisor shutdown regression tests; all board interfaces are mocked."""
import importlib.util
from pathlib import Path
import signal
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("control_shutdown_test", ROOT / "control.py")
control = importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)


class ControlShutdownTests(unittest.TestCase):
    def run_supervisor(self, returncode, interruption=None):
        csr, monitor = mock.Mock(), mock.Mock()
        process = mock.Mock(returncode=returncode)
        process.poll.return_value = returncode
        if interruption is not None:
            process.poll.side_effect = [interruption, None]
        health_parent, health_child = mock.Mock(), mock.Mock()
        health_child.fileno.return_value = 123
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sender = root / "sender"
            sender.touch()
            argv = ["control.py", "--config", "unused", "--bitstream", "unused",
                    "--dtbo", "unused", "--manifest", str(root / "capture.json"),
                    "--sender", str(sender), "--connect", "127.0.0.1:1"]
            with mock.patch("sys.argv", argv), \
                 mock.patch.object(control, "open", create=True), \
                 mock.patch.object(control.fcntl, "flock"), \
                 mock.patch.object(control, "prepare", return_value=(mock.Mock(), csr, monitor, {})), \
                 mock.patch.object(control.socket, "socketpair", return_value=(health_parent, health_child)), \
                 mock.patch.object(control.subprocess, "Popen", return_value=process):
                if interruption is not None:
                    with self.assertRaises(type(interruption)):
                        control.main()
                elif returncode:
                    with self.assertRaisesRegex(RuntimeError, "Sender failed with status 1"):
                        control.main()
                else:
                    control.main()
        monitor.close.assert_called_once()
        health_parent.close.assert_called_once()
        self.assertGreaterEqual(health_child.close.call_count, 1)
        return csr, process

    def test_failed_sender_already_exited_still_invalidates_source(self):
        csr, process = self.run_supervisor(1)
        csr.write.assert_called_once_with(0x40, 1)
        process.send_signal.assert_not_called()

    def test_interrupted_sender_is_invalidated_then_terminated(self):
        for interruption in (KeyboardInterrupt(), SystemExit(143)):
            with self.subTest(interruption=type(interruption).__name__):
                csr, process = self.run_supervisor(None, interruption)
                csr.write.assert_called_once_with(0x40, 1)
                process.send_signal.assert_called_once_with(signal.SIGTERM)
                process.wait.assert_called_once_with(timeout=3)

    def test_clean_completed_sender_is_not_invalidated(self):
        csr, process = self.run_supervisor(0)
        csr.write.assert_not_called()
        process.send_signal.assert_not_called()


if __name__ == "__main__":
    unittest.main()
