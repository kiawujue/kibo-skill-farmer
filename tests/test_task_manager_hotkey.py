import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import task_manager


class TaskManagerHotkeyTests(unittest.TestCase):
    def test_task_position_text_shows_unset_when_location_missing(self):
        self.assertIsNone(task_manager._record_location(None))
        self.assertEqual(task_manager._location_text(None), '未设定')
        self.assertEqual(task_manager._location_text((2, 5, 3)), '2号5行3列')

    def test_settings_keep_all_existing_groups_and_initialization_delays(self):
        manager = object.__new__(task_manager.TaskManager)
        with patch.object(task_manager.calibration, 'ROOT', Path('.')):
            with patch('pathlib.Path.exists', return_value=False):
                settings = manager.load_settings()

        for key in (
            'window_activation_delay', 'init_page_turn_interval', 'recognition_delay',
            'page_turn_interval', 'selection_delay', 'entry_delay', 'stop_hotkey',
        ):
            self.assertIn(key, settings)

    def test_parses_default_hotkey(self):
        self.assertEqual(
            task_manager._parse_hotkey('Ctrl+Alt+F12'),
            (('ctrl', 'alt'), 0x7B),
        )

    def test_rejects_hotkey_without_modifier_or_with_duplicate_modifier(self):
        for shortcut in ('F12', 'Ctrl++F12', 'Ctrl+Ctrl+F12'):
            with self.subTest(shortcut=shortcut), self.assertRaises(ValueError):
                task_manager._parse_hotkey(shortcut)

    def test_detects_chord_only_when_all_keys_are_down(self):
        pressed = {0x11, 0x12, 0x7B}
        key_state = lambda key: 0x8000 if key in pressed else 0
        self.assertTrue(task_manager._hotkey_is_pressed('Ctrl+Alt+F12', key_state))
        pressed.remove(0x12)
        self.assertFalse(task_manager._hotkey_is_pressed('Ctrl+Alt+F12', key_state))

    def test_force_stop_terminates_child_without_closing_manager(self):
        calls = []
        manager = object.__new__(task_manager.TaskManager)
        manager.process = SimpleNamespace(poll=lambda: None, terminate=lambda: calls.append('stop'))
        manager.status_var = SimpleNamespace(set=lambda status: calls.append(status))
        manager._stop_requested = False
        manager._forced_stop_requested = False

        self.assertTrue(manager.force_stop_task())
        self.assertEqual(calls[0], 'stop')
        self.assertIn('强制停止', calls[1])
        self.assertTrue(manager._forced_stop_requested)

    def test_initialize_confirmation_can_clear_local_progress(self):
        manager = object.__new__(task_manager.TaskManager)
        manager.root = object()
        manager.selected_window = lambda: (123, 'Test game')
        manager.settings = {
            'debug': False,
            'init_page_turn_interval': 1,
            'window_activation_delay': 1,
            'recognition_delay': 1,
        }
        manager.progress = {'旧奇波': 50}
        manager.loaded_ok = True
        manager.refresh_tasks = lambda: None
        manager.status_var = SimpleNamespace(set=lambda _status: None)
        manager._set_running = lambda *_args: None

        with (
            patch.object(task_manager.select_pets, 'load_config', return_value=('Test game', (1920, 1080), {})),
            patch.object(task_manager.messagebox, 'askyesno', return_value=True),
            patch.object(task_manager.select_pets, 'save_progress') as save_progress,
            patch.object(task_manager.subprocess, 'Popen'),
            patch.object(task_manager.threading, 'Thread'),
        ):
            manager.messages = None
            manager.initialize()

        self.assertEqual(manager.progress, {})
        save_progress.assert_called_once_with(task_manager.PROGRESS_PATH, {})

    def test_initialize_confirmation_can_keep_local_progress(self):
        manager = object.__new__(task_manager.TaskManager)
        manager.root = object()
        manager.selected_window = lambda: (123, 'Test game')
        manager.settings = {
            'debug': False,
            'init_page_turn_interval': 1,
            'window_activation_delay': 1,
            'recognition_delay': 1,
        }
        manager.progress = {'旧奇波': 50}
        manager.loaded_ok = True
        manager.refresh_tasks = lambda: None
        manager.status_var = SimpleNamespace(set=lambda _status: None)
        manager._set_running = lambda *_args: None

        with (
            patch.object(task_manager.select_pets, 'load_config', return_value=('Test game', (1920, 1080), {})),
            patch.object(task_manager.messagebox, 'askyesno', return_value=False),
            patch.object(task_manager.select_pets, 'save_progress') as save_progress,
            patch.object(task_manager.subprocess, 'Popen'),
            patch.object(task_manager.threading, 'Thread'),
        ):
            manager.initialize()

        self.assertEqual(manager.progress, {'旧奇波': 50})
        save_progress.assert_not_called()

    def test_initialize_keeps_progress_when_clearing_file_fails(self):
        manager = object.__new__(task_manager.TaskManager)
        manager.root = object()
        manager.selected_window = lambda: (123, 'Test game')
        manager.settings = {'debug': False}
        manager.progress = {'旧奇波': 50}
        manager.refresh_tasks = lambda: None

        with (
            patch.object(task_manager.select_pets, 'load_config', return_value=('Test game', (1920, 1080), {})),
            patch.object(task_manager.messagebox, 'askyesno', return_value=True),
            patch.object(task_manager.select_pets, 'save_progress', side_effect=OSError('磁盘只读')),
            patch.object(task_manager.messagebox, 'showerror') as showerror,
        ):
            manager.initialize()

        self.assertEqual(manager.progress, {'旧奇波': 50})
        showerror.assert_called_once()


if __name__ == '__main__':
    unittest.main()