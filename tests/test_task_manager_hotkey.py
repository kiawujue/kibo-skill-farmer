import unittest
from types import SimpleNamespace

import task_manager


class TaskManagerHotkeyTests(unittest.TestCase):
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


if __name__ == '__main__':
    unittest.main()