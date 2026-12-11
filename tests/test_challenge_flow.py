import unittest
from unittest.mock import Mock, call, patch

from PIL import Image

import select_pets
from select_pets import q_skill_loop, run_challenges, scroll_pet_list, select_initialized_team
from select_pets import Game


class ChallengeFlowTests(unittest.TestCase):
    def setUp(self):
        self.records = [
            {'name': '甲甲甲', 'page': 1, 'viewport': 'top', 'row': 1, 'column': 1},
            {'name': '乙乙乙', 'page': 2, 'viewport': 'bottom', 'row': 1, 'column': 1},
        ]
        self.game = Mock()
        self.game.progress_path = 'progress.json'
        self.game.progress = {'甲甲甲': 49, '乙乙乙': 48}

    def test_scroll_pet_list_spreads_total_minus_ten_over_duration(self):
        scroll = Mock()
        sleep = Mock()

        scroll_pet_list(scroll, 0.5, sleep=sleep)

        self.assertEqual(scroll.call_args_list, [call(-1)] * 10)
        self.assertEqual(sleep.call_args_list, [call(0.05)] * 9)

    def test_scroll_pet_list_zero_duration_sends_one_event(self):
        scroll = Mock()
        sleep = Mock()

        scroll_pet_list(scroll, 0, sleep=sleep)

        scroll.assert_called_once_with(-10)
        sleep.assert_not_called()

    def test_scroll_pet_list_rejects_invalid_duration(self):
        for duration in (-0.1, 10.1, float('nan')):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                scroll_pet_list(Mock(), duration)

    @patch('select_pets.time.sleep')
    def test_selects_slot_before_page_switch_then_clicks_pet(self, sleep):
        game = Mock()
        game.center.side_effect = lambda region: region
        game.size = (1280, 720)
        game.regions = {'pet_list': (100, 100, 600, 500)}
        records = [{'name': '甲甲甲', 'page': 4, 'row': 3, 'column': 5, 'viewport': 'top'}]

        select_initialized_team(game, records, {'甲甲甲': 0}, ['甲甲甲'], 0.25, 0.4, (1920, 1080))

        game.switch_to_page.assert_called_once_with(4, 0.25)
        self.assertEqual(sleep.call_args_list, [call(0.4), call(0.4)])
        game.assert_has_calls([
            call.slot_portrait('slot_1'),
            call.click((550, 350)),
            call.wait_for_slot_change('slot_1', game.slot_portrait.return_value),
            call.click_challenge_button('start_challenge', '开始挑战'),
        ])
        self.assertLess(
            game.mock_calls.index(call.click('slot_1')),
            game.mock_calls.index(call.switch_to_page(4, 0.25)),
        )
        self.assertLess(
            game.mock_calls.index(call.switch_to_page(4, 0.25)),
            game.mock_calls.index(call.click((550, 350))),
        )

    def test_unconfirmed_pet_click_does_not_advance_to_next_slot(self):
        game = Mock()
        game.center.side_effect = lambda region: region
        game.regions = {'pet_list': (0, 0, 500, 400)}
        game.wait_for_slot_change.side_effect = RuntimeError('点击后未检测到槽位头像变化。')
        with self.assertRaisesRegex(RuntimeError, '1 号槽选择「甲甲甲」失败'):
            select_initialized_team(game, self.records, {}, ['甲甲甲', '乙乙乙'], 0.25, 0)
        self.assertEqual(game.click.call_args_list, [call('slot_1'), call((50, 50))])
        game.click_challenge_button.assert_not_called()

    @patch('select_pets.time.sleep')
    @patch('select_pets.calibration.capture_visible_client')
    def test_slot_confirmation_waits_for_portrait_change(self, capture, sleep):
        game = object.__new__(Game)
        game.ensure_ready = Mock()
        game.hwnd = 123
        game.regions = {'slot_1': (0, 0, 40, 40)}
        empty = Image.new('RGB', (40, 40))
        border = Image.new('RGB', (40, 40), 'white')
        border.paste(empty.crop((8, 8, 32, 32)), (8, 8))
        capture.side_effect = [empty, border, Image.new('RGB', (40, 40), 'white')]
        previous = game.slot_portrait('slot_1')
        game.wait_for_slot_change('slot_1', previous)
        sleep.assert_called_once_with(game.ocr_poll_interval)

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

    @patch('select_pets.time.sleep')
    def test_escape_retries_until_retry_button_image_matches(self, sleep):
        game = object.__new__(Game)
        game.press = Mock()
        game.wait_for_image = Mock(side_effect=[select_pets.ImageMatchTimeoutError('匹配超时'), object()])

        game.confirm_escape_menu(retry_count=5, retry_interval=0.15)

        self.assertEqual(game.press.call_args_list, [call('esc'), call('esc')])
        self.assertEqual(game.wait_for_image.call_args_list, [
            call('challenge_retry', '重新挑战本间.png', timeout=0.15),
            call('challenge_retry', '重新挑战本间.png', timeout=0.15),
        ])
        self.assertEqual(sleep.call_args_list, [call(0.15), call(0.15)])

    @patch('select_pets.time.sleep')
    def test_escape_stops_without_progress_after_retries_are_exhausted(self, sleep):
        game = object.__new__(Game)
        game.press = Mock()
        game.wait_for_image = Mock(side_effect=select_pets.ImageMatchTimeoutError('等待图片匹配超时'))
        game.debug = False

        with patch('builtins.print'), self.assertRaisesRegex(RuntimeError, '未匹配到.*图片'):
            game.confirm_escape_menu(retry_count=3, retry_interval=0.1)

        self.assertEqual(game.press.call_args_list, [call('esc')] * 3)
        self.assertEqual(game.wait_for_image.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(0.1)] * 3)

    @patch('select_pets.time.sleep')
    @patch('select_pets.save_progress')
    @patch('select_pets.q_skill_loop', side_effect=lambda _game, stop, _interval: stop.wait())
    @patch('select_pets.select_initialized_team')
    def test_failed_escape_confirmation_does_not_save_challenge_progress(
            self, _select_team, _q_loop, save, _sleep):
        self.records = self.records[:1]
        self.game.progress = {'甲甲甲': 12}
        self.game.confirm_escape_menu.side_effect = RuntimeError('Esc 确认失败')

        with patch('select_pets.print'), self.assertRaisesRegex(RuntimeError, 'Esc 确认失败'):
            run_challenges(
                self.game, self.records, ['甲甲甲'], {'甲甲甲'}, False, 0.1,
                None, entry_delay=0, forward_duration=0.8, selection_delay=0.2,
                slot_switch_delay=0,
            )

        save.assert_not_called()

    def test_selection_screen_waits_for_start_challenge_image(self):
        game = object.__new__(Game)
        game.wait_for_image = Mock()
        game.wait_for_selection_screen()
        game.wait_for_image.assert_called_once_with('start_challenge', '开始挑战.png')

    @patch('select_pets.pag.locate', return_value=(1, 2, 3, 4))
    @patch('select_pets.calibration.capture_visible_client')
    @patch('select_pets.Image.open')
    def test_wait_for_image_uses_region_and_configured_confidence(
            self, open_image, capture, locate):
        game = object.__new__(Game)
        game.ensure_ready = Mock()
        game.hwnd = 123
        game.size = (40, 30)
        game.regions = {'challenge_retry': (5, 6, 25, 20)}
        game.image_match_confidence = 0.73
        game.ocr_poll_interval = 0.1
        screenshot = Image.new('RGB', game.size)
        template = Image.new('RGB', (5, 4))
        capture.return_value = screenshot
        open_image.return_value = template
        match = game.wait_for_image('challenge_retry', '重新挑战本间.png')

        self.assertEqual(match, (1, 2, 3, 4))
        open_image.assert_called_once_with(select_pets.IMAGE_ASSET_DIR / '重新挑战本间.png')
        locate.assert_called_once_with(template, screenshot.crop((5, 6, 25, 20)), confidence=0.73)

    @patch('select_pets.time.sleep')
    @patch('select_pets.time.monotonic', side_effect=(0, 0, 2))
    @patch('select_pets.pag.locate', return_value=None)
    @patch('select_pets.calibration.capture_visible_client')
    @patch('select_pets.Image.open')
    def test_wait_for_image_raises_typed_timeout(self, open_image, capture, _locate, _clock, _sleep):
        game = object.__new__(Game)
        game.ensure_ready = Mock()
        game.hwnd = 123
        game.size = (20, 10)
        game.regions = {'challenge_retry': (0, 0, 20, 10)}
        game.image_match_confidence = 0.8
        game.ocr_poll_interval = 0.1
        capture.return_value = Image.new('RGB', game.size)
        open_image.return_value = Image.new('RGB', (5, 2))

        with self.assertRaises(select_pets.ImageMatchTimeoutError):
            game.wait_for_image('challenge_retry', '重新挑战本间.png', timeout=1)

    @patch('select_pets.time.sleep')
    @patch('select_pets.pyinput.click')
    def test_challenge_button_retries_until_two_consecutive_reads_without_label(self, click, sleep):
        game = object.__new__(Game)
        trace = Mock()
        game.wait_for_text = trace.wait_for_text
        trace.attach_mock(click, 'click')
        trace.attach_mock(sleep, 'sleep')
        game.read_region_text = trace.read_region_text
        game.read_region_text.side_effect = ['', '重新挑战本间', '重新挑战本间', '其他文字', '']
        game.center = Mock(return_value=(20, 30))
        game.position = Mock(return_value=(450, 350))

        with patch('builtins.print'):
            game.click_challenge_button('challenge_retry', '重新挑战本间')

        self.assertEqual(trace.mock_calls, [
            call.wait_for_text('challenge_retry', '重新挑战本间'),
            call.click(450, 350, _pause=False),
            call.sleep(game.ocr_poll_interval), call.read_region_text('challenge_retry'),
            call.sleep(game.ocr_poll_interval), call.read_region_text('challenge_retry'),
            call.click(450, 350, _pause=False),
            call.sleep(game.ocr_poll_interval), call.read_region_text('challenge_retry'),
            call.click(450, 350, _pause=False),
            call.sleep(game.ocr_poll_interval), call.read_region_text('challenge_retry'),
            call.sleep(game.ocr_poll_interval), call.read_region_text('challenge_retry'),
        ])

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

    @patch('select_pets.pyinput')
    def test_q_loop_presses_q_once_per_interval_until_stopped(self, keyboard):
        game = object.__new__(Game)
        game.ensure_ready = Mock()
        stop = Mock()
        stop.is_set.return_value = True
        q_skill_loop(game, stop, 0.04)
        self.assertEqual(keyboard.mock_calls, [])

        stop.is_set.side_effect = (False, False, True)
        trace = Mock()
        trace.attach_mock(keyboard, 'keyboard')
        trace.attach_mock(stop.wait, 'wait')
        q_skill_loop(game, stop, 0.04)
        self.assertEqual(trace.mock_calls, [
            call.keyboard.press('q', _pause=False), call.wait(0.04),
            call.keyboard.press('q', _pause=False), call.wait(0.04),
        ])

    @patch('select_pets.time.sleep')
    @patch('select_pets.save_progress')
    @patch('select_pets.q_skill_loop', side_effect=lambda _game, stop, _interval: stop.wait())
    @patch('select_pets.select_initialized_team')
    def test_dismisses_overlay_before_w_then_runs_skill_and_switches_slots(
            self, select_team, q_loop, save, sleep):
        self.records = self.records[:1]
        self.game.progress = {'甲甲甲': 49}
        trace = Mock()
        trace.attach_mock(self.game, 'game')
        trace.attach_mock(sleep, 'sleep')
        with patch('select_pets.print'):
            run_challenges(
                self.game, self.records, ['甲甲甲'], {'甲甲甲'}, False, 0.1,
                None, entry_delay=0.31, forward_duration=0.8, selection_delay=0.2, slot_switch_delay=0.4,
                q_repeat_interval=0.04,
            )
        trace.assert_has_calls([
            call.game.click_challenge_button('challenge_dismiss', '点击任意处关闭'),
            call.game.walk_forward(0.31, 0.8),
            call.game.press('q'),
            call.sleep(0.4), call.game.press('2'),
            call.sleep(0.4), call.game.press('3'),
            call.sleep(0.4),
            call.game.confirm_escape_menu(5, 0.2),
        ])

    @patch('select_pets.time.sleep')
    @patch('select_pets.pyinput')
    def test_scrolls_down_only_for_bottom_pet_and_waits_before_clicking(self, mouse, sleep):
        game = object.__new__(Game)
        game.ensure_ready = Mock()
        game.center = Mock(side_effect=lambda region: region)
        positions = {'pet_list': (450, 350), 'slot_1': (50, 60), 'slot_2': (50, 80),
                     (30, 40): (130, 140), (10, 20): (110, 120)}
        game.position = Mock(side_effect=positions.__getitem__)
        game.switch_to_page = Mock()
        game.slot_portrait = Mock()
        game.wait_for_slot_change = Mock()
        game.click_challenge_button = Mock()
        game.pet_scroll_down_delay = 0.65
        mouse.position.return_value = (450, 350)
        trace = Mock()
        trace.attach_mock(mouse, 'mouse')
        trace.attach_mock(sleep, 'sleep')
        trace.attach_mock(game.switch_to_page, 'switch_to_page')
        with patch('builtins.print'):
            select_initialized_team(game, self.records, {}, ['乙乙乙', '甲甲甲'], 0.25, 0.3)
        self.assertEqual(trace.mock_calls, [
            call.mouse.click(50, 60, _pause=False),
            call.sleep(0.3),
            call.switch_to_page(2, 0.25),
            call.sleep(0.3),
            call.mouse.moveTo(450, 350, _pause=False),
            call.mouse.position(),
            call.mouse.scroll(-10),
            call.sleep(0.65),
            call.mouse.click(130, 140, _pause=False),
            call.mouse.click(50, 80, _pause=False),
            call.sleep(0.3),
            call.switch_to_page(1, 0.25),
            call.sleep(0.3),
            call.mouse.click(110, 120, _pause=False),
        ])

    @patch('select_pets.time.sleep')
    @patch('select_pets.save_progress')
    @patch('select_pets.q_skill_loop', side_effect=lambda _game, stop, _interval: stop.wait())
    @patch('select_pets.select_initialized_team')
    def test_progress_caps_at_50_and_keeps_team_until_everyone_finishes(self, select_team, q_loop, save, sleep):
        trace = Mock()
        trace.attach_mock(self.game.press, 'press')
        trace.attach_mock(self.game.click_challenge_button, 'challenge_button')
        trace.attach_mock(self.game.confirm_escape_menu, 'confirm_escape_menu')
        trace.attach_mock(sleep, 'sleep')
        trace.attach_mock(self.game.wait_for_selection_screen, 'wait_for_selection_screen')
        with patch('select_pets.print'):
            run_challenges(
                self.game, self.records, ['甲甲甲', '乙乙乙'], {'甲甲甲', '乙乙乙'}, False, 0.1,
                None, entry_delay=0, forward_duration=0.8, selection_delay=0.2,
                slot_switch_delay=0, interface_load_delay=0.6,
            )
        self.assertEqual(save.call_args_list, [
            call('progress.json', {'甲甲甲': 50, '乙乙乙': 49}),
            call('progress.json', {'甲甲甲': 50, '乙乙乙': 50}),
        ])
        self.assertEqual(select_team.call_count, 1)
        self.assertEqual(select_team.call_args_list[0].args[3], ['甲甲甲', '乙乙乙'])
        self.assertEqual(self.game.press.call_args_list.count(call('2')), 2)
        self.assertEqual(self.game.press.call_args_list.count(call('3')), 2)
        self.assertEqual(self.game.wait_for_selection_screen.call_count, 2)
        self.assertEqual([event for event in trace.mock_calls if event not in (
            call.sleep(0), call.press('q'), call.press('2'), call.press('3'),
        )], [
            call.wait_for_selection_screen(),
            call.challenge_button('challenge_dismiss', '点击任意处关闭'),
            call.confirm_escape_menu(5, 0.2), call.sleep(0.6),
            call.challenge_button('challenge_retry', '重新挑战本间'),
            call.challenge_button('challenge_dismiss', '点击任意处关闭'),
            call.confirm_escape_menu(5, 0.2), call.sleep(0.6),
            call.challenge_button('challenge_edit_team', '编队调整'),
            call.sleep(0.6), call.challenge_button('challenge_confirm_team', '确认'),
            call.wait_for_selection_screen(),
        ])
        self.assertEqual(sleep.call_args_list.count(call(0.2)), 0)

    @patch('select_pets.time.sleep')
    @patch('select_pets.save_progress')
    @patch('select_pets.q_skill_loop', side_effect=lambda _game, stop, _interval: stop.wait())
    @patch('select_pets.select_initialized_team')
    def test_one_available_task_can_finish_without_overfilling_team(self, select_team, q_loop, save, sleep):
        self.records = self.records[:1]
        self.game.progress = {'甲甲甲': 49}
        with patch('select_pets.print'):
            run_challenges(
                self.game, self.records, ['甲甲甲'], {'甲甲甲'}, False, 0.1,
                None, entry_delay=0, forward_duration=0.8, selection_delay=0.2,
                slot_switch_delay=0,
            )
        self.assertEqual(save.call_args, call('progress.json', {'甲甲甲': 50}))
        self.game.press.assert_has_calls([call('2'), call('3')])
        self.game.confirm_escape_menu.assert_called_once_with(5, 0.2)
        self.assertEqual(select_team.call_count, 1)
        self.assertEqual(self.game.wait_for_selection_screen.call_count, 2)

    @patch('select_pets.time.sleep')
    @patch('select_pets.save_progress')
    def test_reselects_from_slot_one_after_team_confirmation(self, save, sleep):
        self.game.progress = {record['name']: 49 for record in self.records}
        self.game.center.side_effect = lambda region: region

        run_challenges(
            self.game, self.records, ['甲甲甲'], set(self.game.progress), False, 0.1,
            None, entry_delay=0, forward_duration=0.8, selection_delay=0,
            slot_switch_delay=0, interface_load_delay=0,
        )

        self.game.assert_has_calls([
            call.click_challenge_button('challenge_edit_team', '编队调整'),
            call.click_challenge_button('challenge_confirm_team', '确认'),
            call.wait_for_selection_screen(),
            call.center('slot_1'),
            call.click('slot_1'),
            call.switch_to_page(2, 0.1),
            call.scroll_down(),
            call.slot_portrait('slot_1'),
            call.click((30, 40)),
            call.wait_for_slot_change('slot_1', self.game.slot_portrait.return_value),
            call.click_challenge_button('start_challenge', '开始挑战'),
            call.click_challenge_button('challenge_dismiss', '点击任意处关闭'),
        ])
        self.assertEqual(self.game.progress, {'甲甲甲': 50, '乙乙乙': 50})


if __name__ == '__main__':
    unittest.main()