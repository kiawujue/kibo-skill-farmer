import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import pet_initializer
import select_pets


class PetIndexTests(unittest.TestCase):
    def test_scan_saves_unrecognized_cells_including_end_of_row(self):
        hwnd = 123
        size = (1920, 1080)
        regions = {f'pet_row_{row}': (0, row * 40, 500, row * 40 + 30)
                   for row in range(1, 7)}
        regions['pet_page_number'] = (600, 0, 700, 40)
        image = Image.new('RGB', size)

        def recognize_row(_image, _box, _engine, *, row_number, on_label, min_confidence):
            self.assertEqual(min_confidence, 0.72)
            if row_number == 1:
                return [select_pets.Pet('测试宠物', (50, 55), 95)], True
            return [], False

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(pet_initializer.calibration, 'foreground_window', return_value=hwnd),
            patch.object(pet_initializer.calibration, 'client_size', return_value=size),
            patch.object(pet_initializer.calibration, 'capture_visible_client', return_value=image),
            patch.object(pet_initializer, 'read_page_number', return_value=1),
            patch.object(select_pets, 'read_pet_line', side_effect=recognize_row),
            patch.object(select_pets, 'client_to_screen', side_effect=lambda _hwnd, point: point),
            patch.object(pet_initializer.pyinput, 'moveTo'),
            patch.object(pet_initializer.pyinput, 'position', return_value=(250, 55)),
            patch.object(pet_initializer.pyinput, 'scroll'),
        ):
            path = Path(directory) / 'pet_index.json'
            pet_initializer.initialize(hwnd, 'Test game', size, regions, object(), 0,
                                       index_path=path, emit=lambda _: None, min_confidence=0.72)
            index = pet_initializer.load_index(path)
        self.assertTrue(index['scan_includes_empty_slots'])
        self.assertEqual(len(index['records']), 30)
        self.assertEqual(index['records'][0]['name'], '测试宠物')
        self.assertEqual([(r['row'], r['column'], r['name']) for r in index['records'][-2:]],
                         [(6, 4, ''), (6, 5, '')])

    def load_saved_records(self, locations):
        records = [
            {'name': '测试宠物', 'page': 1, 'scan_order': order,
             'viewport': viewport, 'row': row, 'column': column}
            for order, (viewport, row, column) in enumerate(locations)
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'pet_index.json'
            pet_initializer.save_index(path, 'Test game', (1920, 1080), records)
            return pet_initializer.load_index(path)['records']

    def test_loads_global_rows_and_normalizes_legacy_bottom_rows(self):
        records = self.load_saved_records([
            ('top', 1, 1), ('top', 4, 5), ('bottom', 5, 1), ('bottom', 6, 5),
            ('bottom', 1, 4), ('bottom', 2, 3),
        ])
        self.assertEqual([(record['row'], record['column']) for record in records],
                         [(1, 1), (4, 5), (5, 1), (6, 5), (5, 4), (6, 3)])

    def test_rejects_out_of_range_rows_and_columns(self):
        for location in (('top', 5, 1), ('bottom', 4, 1), ('bottom', 7, 1),
                         ('bottom', 6, 0), ('bottom', 6, 6)):
            with self.subTest(location=location), self.assertRaisesRegex(ValueError, '超出有效范围'):
                self.load_saved_records([location])


class PetInitializerFlowTests(unittest.TestCase):
    def test_name_row_uses_detection_and_requires_minimum_confidence(self):
        image = Image.new('RGB', (500, 30), 'white')
        labels = []

        class FakeEngine:
            def __init__(self):
                self.results = iter([
                    [{'text': '模糊宠物', 'score': 0.79}],
                    [{'text': '模糊宠物', 'score': 0.79}, {'text': '水岩卫', 'score': 0.80}],
                    [], [], [],
                ])

            def ocr(self, _image):
                return next(self.results)

        engine = FakeEngine()
        pets, chinese_seen = select_pets.read_pet_line(
            image, (0, 0, 500, 30), engine, row_number=6, min_confidence=0.80,
            on_label=lambda _crop, result: labels.append(result),
        )
        self.assertTrue(chinese_seen)
        self.assertEqual([(pet.name, pet.row, pet.column) for pet in pets], [('水岩卫', 6, 2)])
        self.assertFalse(labels[0]['has_chinese'])
        self.assertIsNone(labels[0]['accepted_name'])
        self.assertEqual(labels[0]['rejection_reason'], 'below_confidence_threshold')
        self.assertEqual(len(labels), 5)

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

    def test_page_number_uses_digits_even_when_chinese_is_present_or_changed(self):
        for recognized_text in ('奇波小屋 12 号', '用户自定义中文 7', '１２号奇波小屋'):
            with self.subTest(recognized_text=recognized_text), patch.object(
                    select_pets, 'ocr_text', return_value={'text': recognized_text}):
                self.assertEqual(
                    pet_initializer.read_page_number(self.image, (0, 0, 100, 40), object()),
                    int(''.join(ch for ch in recognized_text if ch.isdigit())),
                )

    def test_page_number_debug_saves_raw_contrast_and_ocr_input_images(self):
        with tempfile.TemporaryDirectory() as directory:
            debug_dir = Path(directory)
            with patch.object(select_pets, 'ocr_text', return_value={'text': '12'}):
                result = pet_initializer.read_page_number(
                    self.image, (10, 20, 110, 60), object(), debug_dir=debug_dir)

            self.assertEqual(result, 12)
            for name in ('page_number_raw.png', 'page_number_autocontrast.png',
                         'page_number_ocr_input.png'):
                with self.subTest(name=name):
                    self.assertTrue((debug_dir / name).is_file())
                    with Image.open(debug_dir / name) as saved:
                        self.assertGreater(saved.width, 0)
                        self.assertGreater(saved.height, 0)

    def test_read_pets_stops_on_chinese_not_arbitrary_ocr_text(self):
        box = (0, 0, 500, 400)
        with patch.object(select_pets, 'ocr_cell', return_value={'text': 'English label', 'score': 0.9}):
            _pets, chinese_seen = select_pets.read_pets(self.image, box, object(), rows=4)
        self.assertFalse(chinese_seen)

        results = iter([{'text': 'English label', 'score': 0.9}] * 19 +
                       [{'text': '中文宠物', 'score': 0.9}])
        with patch.object(select_pets, 'ocr_cell', side_effect=lambda *_: next(results)):
            _pets, chinese_seen = select_pets.read_pets(self.image, box, object(), rows=4)
        self.assertTrue(chinese_seen)

    def test_ocr_cell_uses_detection_and_prefers_lower_nameplate_text(self):
        class FakeEngine:
            def ocr(self, _image):
                return [
                    {'text': '宠物图案', 'score': 0.99,
                     'position': [[10, 10], [80, 10], [80, 30], [10, 30]]},
                    {'text': '蓝羽西格尼', 'score': 0.91,
                     'position': [[30, 240], [240, 240], [240, 294], [30, 294]]},
                ]

        result = select_pets.ocr_cell(Image.new('RGB', (100, 100), 'white'), FakeEngine())
        self.assertEqual(result, {'text': '蓝羽西格尼', 'score': 0.91})

    def test_ocr_cell_accepts_numpy_array_position(self):
        import numpy as np

        class FakeEngine:
            def ocr(self, _image):
                return [{
                    'text': '蓝羽西格尼', 'score': 0.91,
                    'position': np.array([[30, 240], [240, 240], [240, 294], [30, 294]]),
                }]

        result = select_pets.ocr_cell(Image.new('RGB', (100, 100), 'white'), FakeEngine())
        self.assertEqual(result, {'text': '蓝羽西格尼', 'score': 0.91})

    def test_bottom_viewport_ocr_receives_each_full_grid_cell(self):
        image = Image.new('RGB', (500, 400), 'white')
        boxes = []

        def record_crop(box):
            boxes.append(box)
            return Image.new('RGB', (max(1, box[2] - box[0]), max(1, box[3] - box[1])))

        with (
            patch.object(image, 'crop', side_effect=record_crop),
            patch.object(select_pets, 'ocr_cell', return_value={'text': '', 'score': 0.0}),
        ):
            select_pets.read_pets(image, (0, 0, 500, 400), object(), rows=2)

        self.assertEqual(len(boxes), 10)
        self.assertEqual(boxes[0], (0, 0, 100, 200))
        self.assertEqual(boxes[5], (0, 200, 100, 400))

    def test_top_viewport_ocr_receives_each_full_grid_cell(self):
        image = Image.new('RGB', (500, 400), 'white')
        boxes = []

        def record_crop(box):
            boxes.append(box)
            return Image.new('RGB', (max(1, box[2] - box[0]), max(1, box[3] - box[1])))

        with (
            patch.object(image, 'crop', side_effect=record_crop),
            patch.object(select_pets, 'ocr_cell', return_value={'text': '', 'score': 0.0}),
        ):
            select_pets.read_pets(image, (0, 0, 500, 400), object(), rows=4)

        self.assertEqual(len(boxes), 20)
        self.assertEqual(boxes[0], (0, 0, 100, 100))
        self.assertEqual(boxes[15], (0, 300, 100, 400))

    def test_top_grid_slices_cover_four_full_rows_from_configured_region(self):
        image = Image.new('RGB', (1920, 1080), 'white')
        boxes = []

        with patch.object(select_pets, 'ocr_cell', return_value={'text': '', 'score': 0.0}):
            select_pets.read_pets(
                image, (79, 251, 790, 831), object(), rows=4,
                on_label=lambda _crop, result: boxes.append(result['box']),
            )

        self.assertEqual(len(boxes), 20)
        self.assertEqual(boxes[0], (79, 251, 221, 396))
        self.assertEqual(boxes[15], (79, 686, 221, 831))

    def run_scan(self, page_numbers, read_results):
        page_reader = iter(page_numbers)
        pet_reader = iter(read_results)
        scroll_calls, click_calls, move_calls = [], [], []
        waits_before_ocr = []
        waits = []
        cursor = {'position': (0, 0)}
        captures = {'page': 0}

        def capture_image(_hwnd):
            image = self.image.copy()
            if captures['page']:
                from PIL import ImageDraw
                ImageDraw.Draw(image).rectangle((380, 190, 500, 240), fill='black')
            captures['page'] += 1
            return image

        def read_region(*args, **kwargs):
            waits_before_ocr.append(len(waits))
            return next(pet_reader)
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(pet_initializer.calibration, 'validate_resolution', side_effect=lambda size: size),
                patch.object(pet_initializer.calibration, 'foreground_window', return_value=self.hwnd),
                patch.object(pet_initializer.calibration, 'client_size', return_value=self.size),
                patch.object(pet_initializer.calibration, 'capture_visible_client', side_effect=capture_image),
                patch.object(pet_initializer, 'LOG_PATH', Path(directory) / 'initialization.log'),
                patch.object(pet_initializer, 'read_page_number', side_effect=lambda *_: next(page_reader)),
                patch.object(select_pets, 'read_pets', side_effect=read_region),
                patch.object(select_pets, 'client_to_screen', side_effect=lambda _hwnd, point: point),
                patch.object(pet_initializer.pyinput, 'moveTo', side_effect=lambda *a, **kw: (move_calls.append((a, kw)), cursor.update(position=a))),
                patch.object(pet_initializer.pyinput, 'position', side_effect=lambda: cursor['position']),
                patch.object(pet_initializer.pyinput, 'scroll', side_effect=scroll_calls.append),
                patch.object(pet_initializer.pyinput, 'click', side_effect=lambda *point, **kw: click_calls.append((point, kw))),
                patch.object(select_pets, 'load_progress', return_value={}),
                patch.object(select_pets, 'save_progress') as save_progress,
                patch.object(pet_initializer, 'save_index') as save_index,
            ):
                records = pet_initializer.initialize(
                    self.hwnd, 'Test game', self.size, self.regions, object(), 0.2,
                    index_path=Path(directory) / 'pet_index.json', emit=lambda _message: None,
                    sleep=waits.append, page_turn_interval=0.3,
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
        self.assertEqual([(r['row'], r['column']) for r in records], [(1, 1), (1, 1)])
        self.assertTrue(all('x' not in record and 'y' not in record for record in records))
        self.assertEqual(scrolls, [-10])
        self.assertEqual(scrolls.count(-10), 1)
        self.assertEqual(waits_before_ocr, [1, 2, 4])
        self.assertEqual(clicks, [(select_pets.center(self.regions['pet_page_arrow']),
                                    {'_pause': False})])
        move_points = [point for point, _kwargs in moves]
        self.assertEqual(move_points.count(select_pets.center(self.regions['pet_list'])), 1)
        self.assertEqual(move_points, [select_pets.center(self.regions['pet_list'])])
        self.assertTrue(all('duration' not in kwargs for _point, kwargs in moves), '鼠标移动必须立即执行，不传 duration')

    def test_stops_when_page_marker_does_not_change_after_arrow_click(self):
        top_one = select_pets.Pet('一号上方宠物', (100, 300), 95)
        bottom_one = select_pets.Pet('一号下方宠物', (100, 700), 90)
        top_two = select_pets.Pet('二号上方宠物', (100, 300), 95)
        records, scrolls, clicks, _moves, _waits = self.run_scan(
            (1,),
            (((top_one,), True), ((bottom_one,), True), ((top_two,), True), ([], False)),
        )

        self.assertEqual([record['page'] for record in records], [1, 1])
        self.assertEqual(len(clicks), 1)
        self.assertEqual(scrolls, [-10])

    def test_stops_at_bottom_without_clicking_next_page_when_no_chinese(self):
        top = select_pets.Pet('上方宠物', (100, 300), 95)
        records, scrolls, clicks, _moves, waits_before_ocr = self.run_scan(
            (1,), (((top,), True), ([], False)),
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['viewport'], 'top')
        self.assertEqual(scrolls, [-10])
        self.assertEqual(clicks, [])
        self.assertEqual(waits_before_ocr, [1, 2])

    def test_stops_before_scroll_when_top_region_has_no_chinese(self):
        records, scrolls, clicks, _moves, _waits = self.run_scan((1,), (([], False),))

        self.assertEqual(records, [])
        self.assertEqual(scrolls, [])
        self.assertEqual(clicks, [])

    def test_stops_before_scroll_when_top_has_chinese_but_no_valid_pets(self):
        records, scrolls, clicks, _moves, _waits = self.run_scan((1,), (([], True),))

        self.assertEqual(records, [])
        self.assertEqual(scrolls, [])
        self.assertEqual(clicks, [])

    def test_stops_before_next_page_when_bottom_has_chinese_but_no_valid_pets(self):
        top = select_pets.Pet('上方宠物', (100, 300), 95)
        records, scrolls, clicks, _moves, _waits = self.run_scan(
            (1,), (((top,), True), ([], True)),
        )

        self.assertEqual([record['name'] for record in records], ['上方宠物'])
        self.assertEqual(scrolls, [-10])
        self.assertEqual(clicks, [])

    def test_only_valid_named_pets_are_written_to_index(self):
        pet = select_pets.Pet('有效宠物', (100, 300), 95, row=2, column=3)
        records, *_ = self.run_scan((1,), (((pet,), True), ([], False)))

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['name'], '有效宠物')
        self.assertEqual((records[0]['row'], records[0]['column']), (2, 3))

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
            patch.object(pet_initializer.pyinput, 'moveTo'),
            patch.object(pet_initializer.pyinput, 'position', side_effect=lambda: cursor['position']),
            patch.object(pet_initializer.pyinput, 'scroll') as scroll,
            patch.object(pet_initializer.pyinput, 'click') as click,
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
                patch.object(pet_initializer.pyinput, 'moveTo', side_effect=lambda *args, **kwargs: cursor.update(position=args)),
                patch.object(pet_initializer.pyinput, 'position', side_effect=lambda: cursor['position']),
                patch.object(pet_initializer.pyinput, 'scroll'),
                patch.object(pet_initializer.pyinput, 'click'),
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