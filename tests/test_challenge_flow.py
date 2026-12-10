import unittest
from unittest.mock import Mock, call, patch

from select_pets import q_skill_loop, run_challenges, select_initialized_team
from select_pets import Game


class ChallengeFlowTests(unittest.TestCase):
    def setUp(self):
        self.records = [
            {'name': '甲甲甲', 'page': 1, 'viewport': 'top', 'x': 10, 'y': 20},
            {'name': '乙乙乙', 'page': 2, 'viewport': 'bottom', 'x': 30, 'y': 40},
        ]
        self.game = Mock()
        self.game.progress_path = 'progress.json'
        self.game.progress = {'甲甲甲': 49, '乙乙乙': 48}

    @patch('select_pets.time.sleep')
<<<<<<< HEAD
    def test_selects_slot_before_page_switch_then_clicks_pet(self, sleep):
=======
    def test_selection_delay_waits_after_page_switch_before_clicking_slot(self, sleep):
>>>>>>> 2df27061d7a68024a7afcbfb61355d2050ae47a2
        game = Mock()
        game.center.side_effect = lambda region: region
        game.size = (1920, 1080)
        records = [{'name': '甲甲甲', 'page': 4, 'x': 10, 'y': 20, 'viewport': 'top'}]

        select_initialized_team(game, records, {'甲甲甲': 0}, ['甲甲甲'], 0.25, 0.4)

        game.switch_to_page.assert_called_once_with(4, 0.25)
        self.assertEqual(sleep.call_args_list, [call(0.4)])
        game.click.assert_has_calls([call('slot_1'), call((10, 20)), call('start_challenge')])
        self.assertLess(
<<<<<<< HEAD
            game.mock_calls.index(call.click('slot_1')),
            game.mock_calls.index(call.switch_to_page(4, 0.25)),
=======
            game.mock_calls.index(call.switch_to_page(4, 0.25)),
            game.mock_calls.index(call.click('slot_1')),
>>>>>>> 2df27061d7a68024a7afcbfb61355d2050ae47a2
        )

    @patch('select_pets.time.sleep')
    @patch('select_pets.time.monotonic', side_effect=[0, 1])
    @patch('select_pets.pyinput.keyDown')
    @patch('select_pets.pyinput.keyUp')
    @patch('select_pets.pyinput.press')
    def test_w_then_taps_shift_twice_with_015_second_interval(
            self, press, key_up, key_down, monotonic, sleep):
        game = object.__new__(Game)
        game.ensure_ready = Mock()
        game.walk_forward(0.31, 0.2)
        key_down.assert_called_once_with('w', _pause=False)
        key_up.assert_called_once_with('w', _pause=False)
        self.assertEqual(press.call_args_list, [
            call('shift', _pause=False),
            call('shift', _pause=False),
        ])
        self.assertEqual(sleep.call_args_list, [call(0.31), call(0.15)])

    @patch('select_pets.time.sleep')
    @patch('select_pets.time.monotonic', side_effect=[0, 0.2])
    @patch('select_pets.pyinput.keyUp')
    @patch('select_pets.pyinput.keyDown')
    @patch('select_pets.pyinput.press')
    def test_w_is_held_for_configured_duration(self, press, key_down, key_up, monotonic, sleep):
        game = object.__new__(Game)
        game.ensure_ready = Mock()

        game.walk_forward(0, 0.8)

        self.assertEqual(sleep.call_args_list[0], call(0.15))
        self.assertAlmostEqual(sleep.call_args_list[1].args[0], 0.6)
        key_up.assert_called_once_with('w', _pause=False)

    @patch('select_pets.pyinput.press')
    def test_discrete_keys_use_directinput(self, press):
        game = object.__new__(Game)
        game.ensure_ready = Mock()
        game.press('q')
        press.assert_called_once_with('q', _pause=False)

    def test_selection_screen_waits_for_start_challenge_button_text(self):
        game = object.__new__(Game)
        game.wait_for_text = Mock()
        game.wait_for_selection_screen()
        game.wait_for_text.assert_called_once_with('start_challenge', '开始挑战')

    @patch('select_pets.time.sleep')
    @patch('select_pets.ocr_text', return_value={'text': '点击任意处关闭'})
    @patch('select_pets.calibration.capture_visible_client')
    def test_debug_wait_does_not_write_challenge_crop_images(self, capture, _ocr, sleep):
        game = object.__new__(Game)
        game.hwnd = 123
        game.regions = {'challenge_dismiss': (0, 0, 20, 10)}
        game.ocr_engine = object()
        game.debug = True
        game.ensure_ready = Mock()
        capture.return_value = __import__('PIL.Image', fromlist=['Image']).new('RGB', (20, 10))

        with patch('select_pets.save_debug_crop', create=True) as save_crop:
            game.wait_for_text('challenge_dismiss', '点击任意处关闭')

        save_crop.assert_not_called()
        sleep.assert_not_called()

    @patch('select_pets.pyinput.keyUp')
    @patch('select_pets.pyinput.keyDown')
    def test_q_loop_taps_repeatedly_and_releases_q_when_stopped(self, key_down, key_up):
        game = Mock()
        stop = __import__('threading').Event()
        stop.set()
        q_skill_loop(game, stop, 0.2)
        key_down.assert_not_called()
        key_up.assert_not_called()

        stop.clear()
        stop.wait = Mock(side_effect=lambda _duration: stop.set())
        q_skill_loop(game, stop, 0.2)
        key_down.assert_called_once_with('q', _pause=False)
        key_up.assert_called_once_with('q', _pause=False)

    @patch('select_pets.time.sleep')
    @patch('select_pets.time.monotonic', side_effect=[0, 0.5])
    @patch('select_pets.save_progress')
    @patch('select_pets.q_skill_loop', side_effect=lambda _game, stop, _duration: stop.wait())
    @patch('select_pets.select_initialized_team')
    def test_waits_after_forward_key_release_before_first_skill(
            self, select_team, q_loop, save, monotonic, sleep):
        self.records = self.records[:1]
        self.game.progress = {'甲甲甲': 49}
        self.game.wait_for_text.return_value = None
        self.game.center.side_effect = lambda region: region
        with patch('select_pets.print'):
            run_challenges(
                self.game, self.records, ['甲甲甲'], {'甲甲甲'}, False, 0.1,
                None, entry_delay=0.31, forward_duration=0.8, selection_delay=0.2, slot_switch_delay=0,
                q_press_duration=0.2,
            )
        self.game.walk_forward.assert_called_once_with(0.31, 0.8)
        self.assertEqual(
            self.game.click.call_args_list.count(call('challenge_dismiss')),
            1,
        )
        self.game.press.assert_has_calls([call('2'), call('3'), call('esc')])
        q_loop.assert_called_once()

    @patch('select_pets.time.sleep')
    @patch('select_pets.calibration.foreground_window', return_value=123)
    @patch('select_pets.pag.mouseUp')
    @patch('select_pets.pag.mouseDown')
    @patch('select_pets.pag.position', return_value=(450, 350))
    @patch('select_pets.pag.moveTo')
    def test_mouse_click_holds_button_then_releases(self, move, position, mouse_down,
                                                   mouse_up, foreground, sleep):
        game = object.__new__(Game)
        game.hwnd = 123
        game.ensure_ready = Mock()
        game.position = Mock(return_value=(450, 350))
        with patch('builtins.print'):
            game.click((20, 30))
        mouse_down.assert_called_once_with(button='left', _pause=False)
        mouse_up.assert_called_once_with(button='left', _pause=False)
        self.assertIn(call(0.08), sleep.call_args_list)

    @patch('select_pets.time.sleep')
    @patch('select_pets.save_progress')
    @patch('select_pets.q_skill_loop', side_effect=lambda _game, stop, _duration: stop.wait())
    @patch('select_pets.select_initialized_team')
    def test_progress_caps_at_50_and_keeps_team_until_everyone_finishes(self, select_team, q_loop, save, sleep):
        self.game.wait_for_text.return_value = None
        self.game.wait_for_selection_screen.return_value = None
        self.game.click.side_effect = [None, None, None, None, None, None, None]
        self.game.center.side_effect = lambda region: region
        with patch('select_pets.print'):
            run_challenges(
                self.game, self.records, ['甲甲甲', '乙乙乙'], {'甲甲甲', '乙乙乙'}, False, 0.1,
                None, entry_delay=0, forward_duration=0.8, selection_delay=0.2,
                slot_switch_delay=0, q_press_duration=0.2,
            )
        self.assertEqual(save.call_args_list, [
            call('progress.json', {'甲甲甲': 50, '乙乙乙': 49}),
            call('progress.json', {'甲甲甲': 50, '乙乙乙': 50}),
        ])
        self.assertEqual(select_team.call_count, 1)
        self.assertEqual(select_team.call_args_list[0].args[3], ['甲甲甲', '乙乙乙'])
        self.assertEqual(self.game.press.call_args_list.count(call('2')), 2)
        self.assertEqual(self.game.press.call_args_list.count(call('3')), 2)
        self.assertEqual(self.game.wait_for_text.call_args_list,
                         [call('challenge_dismiss', '点击任意处关闭')] * 2)
        self.assertEqual(self.game.click.call_args_list.count(
            call(self.game.center('challenge_dismiss'))), 2)
        self.game.wait_for_selection_screen.assert_called_once_with()
        self.assertNotIn(call(self.game.center('slot_1')), self.game.click.call_args_list)
        self.assertEqual(sleep.call_args_list.count(call(0.2)), 2)
        self.assertEqual(sleep.call_args_list.count(call(0.25)), 2)

    @patch('select_pets.time.sleep')
    @patch('select_pets.save_progress')
    @patch('select_pets.q_skill_loop', side_effect=lambda _game, stop, _duration: stop.wait())
    @patch('select_pets.select_initialized_team')
    def test_one_available_task_can_finish_without_overfilling_team(self, select_team, q_loop, save, sleep):
        self.records = self.records[:1]
        self.game.progress = {'甲甲甲': 49}
        self.game.wait_for_text.return_value = None
        self.game.wait_for_selection_screen.return_value = None
        with patch('select_pets.print'):
            run_challenges(
                self.game, self.records, ['甲甲甲'], {'甲甲甲'}, False, 0.1,
                None, entry_delay=0, forward_duration=0.8, selection_delay=0.2,
                slot_switch_delay=0, q_press_duration=0.2,
            )
        self.assertEqual(save.call_args, call('progress.json', {'甲甲甲': 50}))
        self.game.press.assert_has_calls([call('2'), call('3'), call('esc')])
        self.assertEqual(select_team.call_count, 1)
        self.game.wait_for_selection_screen.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()