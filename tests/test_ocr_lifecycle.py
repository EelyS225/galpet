import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from galpet.ocr_capture import _watch
from galpet.ocr_process import OCRProcessManager


class CollectorOwnerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.config = SimpleNamespace(
            data_dir=root, project_dir=root, path=root / 'config.toml',
            game=SimpleNamespace(id='zzz', title='Test', ocr_profile='zzz', process='Test.exe'),
            memory=SimpleNamespace(raw_event_limit=2000, max_recent_lines=40,
                                   raw_text_char_limit=2000000),
        )
        self.store = Mock()
        self.store.cursor.return_value = (0, 0)

    def test_dead_desktop_owner_stops_before_capture(self):
        with patch('galpet.ocr_capture.process_alive', return_value=False) as alive, \
                patch('galpet.ocr_capture.find_window') as window, \
                patch('galpet.ocr_capture.build_engine') as engine:
            self.assertEqual(_watch(self.config, self.store, owner_pid=12345), 0)
        alive.assert_called_once_with(12345)
        window.assert_not_called()
        engine.assert_not_called()
        self.store.add_event.assert_not_called()

    def test_live_desktop_owner_allows_normal_capture_loop(self):
        with patch('galpet.ocr_capture.process_alive', return_value=True) as alive, \
                patch('galpet.ocr_capture.find_window', side_effect=KeyboardInterrupt) as window:
            self.assertEqual(_watch(self.config, self.store, owner_pid=12345), 0)
        alive.assert_called_once_with(12345)
        window.assert_called_once()

    def test_standalone_capture_does_not_require_owner(self):
        with patch('galpet.ocr_capture.process_alive') as alive, \
                patch('galpet.ocr_capture.find_window', side_effect=KeyboardInterrupt):
            self.assertEqual(_watch(self.config, self.store), 0)
        alive.assert_not_called()

    def test_manager_passes_desktop_pid_through_venv_launcher(self):
        proc = Mock(pid=45678)
        proc.poll.return_value = 0
        manager = OCRProcessManager(self.config)
        self.addCleanup(manager.close)
        with patch('galpet.ocr_process.subprocess.Popen', return_value=proc) as launch:
            manager._launch(manager.collector)
        command = launch.call_args.args[0]
        index = command.index('--owner-pid')
        self.assertEqual(command[index + 1], str(os.getpid()))
        self.assertIn('galpet.ocr_capture', command)


if __name__ == '__main__':
    unittest.main()
