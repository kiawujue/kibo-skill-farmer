import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import pet_initializer
import select_pets


class PetInitializerFlowTests(unittest.TestCase):
    def setUp(self):
        self.hwnd = 123
        self.size = (1920, 1080)
        self.regions = {
            'pet_page_left_arrow': (300, 190, 360, 250),
            'pet_page_arrow': (520, 190, 580, 250),
            'pet_page_number': (380, 190, 500, 240),
            'pet_list': (60, 240, 830, 840),
            'pet_list_bottom_rows': (60, 590, 820, 880),
        }
        self.image = Image.new('RGB', self.size, 'white')

    def test_read_pets_stops_on_chinese_not_arbitrary_ocr_text(self):
        box = (0, 0, 500, 400)
        with patch.object(select_pets, 'ocr_text', return_value={'text': 'English label', 'score': 0.9}):
            _pets, chinese_seen = select_pets.read_pets(self.image, box, object(), rows=4)
        self.assertFalse(chinese_seen)

        results = iter([{'text': 'English label', 'score': 0.9}] * 19 +
                       [{'text': '中文宠物', 'score': 0.9}])
        with patch.object(select_pets, 'ocr_text', side_effect=lambda *_: next(results)):
            _pets, chinese_seen = select_pets.read_pets(self.image, box, object(), rows=4)
        self.assertTrue(chinese_seen)

    def run_scan(self, page_numbers, read_results):
        page_reader = iter(page_numbers)
        pet_reader = iter(read_results)
        scroll_calls, click_calls, move_calls = [], [], []
        waits_before_ocr = []
        waits = []
        cursor = {'position': (0, 0)}

        def read_region(*args, **kwargs):
            waits_before_ocr.append(waits[-1])
            return next(pet_reader)
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(pet_initializer.calibration, 'validate_resolution', side_effect=lambda size: size),
                patch.object(pet_initializer.calibration, 'foreground_window', return_value=self.hwnd),
                patch.object(pet_initializer.calibration, 'client_size', return_value=self.size),
                patch.object(pet_initializer.calibration, 'capture_visible_client', return_value=self.image),
                patch.object(pet_initializer, 'LOG_PATH', Path(directory) / 'initialization.log'),
                patch.object(pet_initializer, 'read_page_number', side_effect=lambda *_: next(page_reader)),
                patch.object(select_pets, 'read_pets', side_effect=read_region),
                patch.object(select_pets, 'client_to_screen', side_effect=lambda _hwnd, point: point),
                patch.object(pet_initializer.pag, 'moveTo', side_effect=lambda *a, **kw: (move_calls.append((a, kw)), cursor.update(position=a))),
                patch.object(pet_initializer.pag, 'position', side_effect=lambda: cursor['position']),
                patch.object(pet_initializer.pag, 'size', return_value=self.size),
                patch.object(pet_initializer.pag, 'scroll', side_effect=lambda value: scroll_calls.append(value)),
                patch.object(pet_initializer.pag, 'click', side_effect=lambda **kw: click_calls.append((cursor['position'], kw))),
                patch.object(select_pets, 'load_progress', return_value={}),
                patch.object(select_pets, 'save_progress') as save_progress,
                patch.object(pet_initializer, 'save_index') as save_index,
            ):
                records = pet_initializer.initialize(
                    self.hwnd, 'Test game', self.size, self.regions, object(), 0.2,
                    index_path=Path(directory) / 'pet_index.json', emit=lambda _message: None,
                    sleep=waits.append, initial_delay=1.1, scroll_delay=1.7,
                )
                save_progress.assert_not_called()
                if len(records) and records[0]['name'] == '待确认宠物':
                    save_index.assert_called_once()
        return records, scroll_calls, click_calls, move_calls, waits_before_ocr

    def test_scans_top_bottom_then_clicks_next_page_until_top_has_no_chinese(self):
        top = select_pets.Pet('上方宠物', (100, 300), 95)
        bottom = select_pets.Pet('下方宠物', (100, 700), 90)
        records, scrolls, clicks, moves, waits_before_ocr = self.run_scan(
            (1, 2), (((top,), True), ((bottom,), True), ([], False)),
        )

        self.assertEqual([(r['page'], r['viewport'], r['name']) for r in records], [
            (1, 'top', '上方宠物'), (1, 'bottom', '下方宠物'),
        ])
        self.assertEqual(scrolls, [-800])
        self.assertEqual(waits_before_ocr, [1.1, 1.7, 0.2])
        self.assertEqual(clicks, [(select_pets.center(self.regions['pet_page_arrow']),
                                   {'button': 'left', '_pause': False})])
        move_points = [point for point, _kwargs in moves]
        self.assertEqual(move_points.count(select_pets.center(self.regions['pet_list'])), 1)
        self.assertEqual(move_points.count(select_pets.center(self.regions['pet_page_arrow'])), 1)
        self.assertTrue(all('duration' not in kwargs for _point, kwargs in moves), '鼠标移动必须立即执行，不传 duration')

    def test_retries_right_arrow_when_page_number_remains_stale(self):
        top_one = select_pets.Pet('一号上方宠物', (100, 300), 95)
        bottom_one = select_pets.Pet('一号下方宠物', (100, 700), 90)
        top_two = select_pets.Pet('二号上方宠物', (100, 300), 95)
        records, scrolls, clicks, _moves, _waits = self.run_scan(
            (1, *([1] * pet_initializer.PAGE_CHANGE_POLL_ATTEMPTS), 2),
            (((top_one,), True), ((bottom_one,), True), ((top_two,), True), ([], False)),
        )

        self.assertEqual([record['page'] for record in records], [1, 1, 2])
        self.assertEqual(len(clicks), 2)
        self.assertEqual(clicks, [(select_pets.center(self.regions['pet_page_arrow']),
                                   {'button': 'left', '_pause': False})] * 2)
        self.assertEqual(scrolls, [-800, -800])

    def test_stops_at_bottom_without_clicking_next_page_when_no_chinese(self):
        top = select_pets.Pet('上方宠物', (100, 300), 95)
        records, scrolls, clicks, _moves, waits_before_ocr = self.run_scan(
            (1,), (((top,), True), ([], False)),
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['viewport'], 'top')
        self.assertEqual(scrolls, [-800])
        self.assertEqual(clicks, [])
        self.assertEqual(waits_before_ocr, [1.1, 1.7])

    def test_stops_before_scroll_when_move_to_does_not_reach_pet_list(self):
        cursor = {'position': (0, 0)}
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(pet_initializer.calibration, 'validate_resolution', side_effect=lambda size: size),
            patch.object(pet_initializer.calibration, 'foreground_window', return_value=self.hwnd),
            patch.object(pet_initializer.calibration, 'client_size', return_value=self.size),
            patch.object(pet_initializer.calibration, 'capture_visible_client', return_value=self.image),
            patch.object(pet_initializer, 'LOG_PATH', Path(directory) / 'initialization.log'),
            patch.object(pet_initializer, 'read_page_number', return_value=1),
            patch.object(select_pets, 'read_pets', return_value=([], True)),
            patch.object(select_pets, 'client_to_screen', side_effect=lambda _hwnd, point: point),
            patch.object(pet_initializer.pag, 'moveTo'),
            patch.object(pet_initializer.pag, 'position', side_effect=lambda: cursor['position']),
            patch.object(pet_initializer.pag, 'size', return_value=self.size),
            patch.object(pet_initializer.pag, 'scroll') as scroll,
            patch.object(pet_initializer.pag, 'click') as click,
        ):
            with self.assertRaisesRegex(RuntimeError, '鼠标未移动到宠物列表中心'):
                pet_initializer.initialize(
                    self.hwnd, 'Test game', self.size, self.regions, object(), 0.2,
                    index_path=Path(directory) / 'pet_index.json',
                    emit=lambda _message: None, sleep=lambda _seconds: None,
                )

        scroll.assert_not_called()
        click.assert_not_called()

    def test_scan_does_not_register_tasks_before_name_review(self):
        top = select_pets.Pet('待确认宠物', (100, 300), 95)
        records, *_ = self.run_scan((1,), (((top,), True), ([], False)))
        self.assertEqual(records[0]['name'], '待确认宠物')

    def test_debug_disabled_does_not_create_crop_directories(self):
        top = select_pets.Pet('普通宠物', (100, 300), 95)
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / 'ocr_debug' / 'initialization.log'
            cursor = {'position': (0, 0)}
            with (
                patch.object(pet_initializer.calibration, 'validate_resolution', side_effect=lambda size: size),
                patch.object(pet_initializer.calibration, 'foreground_window', return_value=self.hwnd),
                patch.object(pet_initializer.calibration, 'client_size', return_value=self.size),
                patch.object(pet_initializer.calibration, 'capture_visible_client', return_value=self.image),
                patch.object(pet_initializer, 'LOG_PATH', log_path),
                patch.object(pet_initializer, 'read_page_number', return_value=1),
                patch.object(select_pets, 'read_pets', side_effect=[((top,), True), ([], False)]) as read_pets,
                patch.object(select_pets, 'client_to_screen', side_effect=lambda _hwnd, point: point),
                patch.object(pet_initializer.pag, 'moveTo', side_effect=lambda *args, **kwargs: cursor.update(position=args)),
                patch.object(pet_initializer.pag, 'position', side_effect=lambda: cursor['position']),
                patch.object(pet_initializer.pag, 'size', return_value=self.size),
                patch.object(pet_initializer.pag, 'scroll'),
                patch.object(pet_initializer.pag, 'click'),
                patch.object(select_pets, 'load_progress', return_value={}),
                patch.object(select_pets, 'save_progress'),
                patch.object(pet_initializer, 'save_index'),
            ):
                pet_initializer.initialize(
                    self.hwnd, 'Test game', self.size, self.regions, object(), 0.2,
                    index_path=Path(directory) / 'pet_index.json', emit=lambda _message: None,
                    sleep=lambda _seconds: None,
                )
            self.assertFalse(log_path.parent.exists())
            self.assertEqual([entry.kwargs['on_label'] for entry in read_pets.call_args_list], [None, None])


if __name__ == '__main__':
    unittest.main()