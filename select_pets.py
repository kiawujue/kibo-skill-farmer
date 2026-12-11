"""Select three unfinished pets using the calibrated game client regions."""

import argparse
import logging
import json
import math
import re
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import pydirectinput as pyinput
import pyautogui as pag
import numpy as np
from PIL import Image, ImageOps

import ocr_region_check as calibration
from ocr_config import DEFAULT_PET_NAME_CONFIDENCE, create_cnocr_engine


GOAL = 50
DEFAULT_PAGE_TURN_INTERVAL = 0.1
DEFAULT_PET_SCROLL_DURATION = 0.5
DEFAULT_IMAGE_MATCH_CONFIDENCE = 0.8
IMAGE_ASSET_DIR = calibration.ROOT / 'src'


class ImageMatchTimeoutError(RuntimeError):
    """Raised when a reference image is not found before the matching timeout."""


def image_search_crop(screenshot, region, template_size):
    """Expand a calibrated label crop around its center to fit a full button template."""
    left, top, right, bottom = region
    width = min(screenshot.width, max(right - left, template_size[0]))
    height = min(screenshot.height, max(bottom - top, template_size[1]))
    center_x, center_y = (left + right) // 2, (top + bottom) // 2
    x0 = max(0, min(screenshot.width - width, center_x - width // 2))
    y0 = max(0, min(screenshot.height - height, center_y - height // 2))
    return screenshot.crop((x0, y0, x0 + width, y0 + height))
DEFAULT_CHALLENGE_DELAYS = {
    'entry_delay': 0.2,
    'forward_duration': 1.0,
    'selection_delay': 0.2,
    'slot_switch_delay': 0.5,
    'interface_load_delay': 0.35,
    'esc_retry_interval': 0.2,
    'pet_scroll_down_delay': 0.5,
    'pet_scroll_duration': DEFAULT_PET_SCROLL_DURATION,
    'shift_tap_interval': 0.15,
    'q_repeat_interval': 0.01,
    'ocr_poll_interval': 0.2,
    'ocr_wait_timeout': 60.0,
    'window_activation_delay': calibration.DEFAULT_WINDOW_ACTIVATION_DELAY,
}
DEFAULT_ESC_RETRY_COUNT = 5
DELAY_VALIDATION_MESSAGE = '延迟须为 0 到 10 秒，超时须大于 0 且不超过 600 秒。翻页、画面检查和 Esc 重试间隔须大于 0。'


def valid_delay(key, seconds):
    upper_limit = 600 if key.endswith('_timeout') else 10
    requires_positive = key.endswith('_timeout') or key in (
        'page_turn_interval', 'init_page_turn_interval', 'ocr_poll_interval', 'esc_retry_interval',
    )
    return 0 <= seconds <= upper_limit and (not requires_positive or seconds > 0)


def scroll_pet_list(scroll_function, duration=DEFAULT_PET_SCROLL_DURATION, *, sleep=time.sleep):
    """Send a total -10 wheel movement spread over the requested duration."""
    if not math.isfinite(duration) or duration < 0 or duration > 10:
        raise ValueError('滚轮时间必须在 0 到 10 秒之间。')
    if duration == 0:
        scroll_function(-10)
        return
    steps = 10
    interval = duration / (steps - 1)
    for step in range(steps):
        scroll_function(-1)
        if step + 1 < steps:
            sleep(interval)


COLUMNS = 5
CHINESE = re.compile(r'[\u3400-\u9fff]')
NAME = re.compile(r'[\u3400-\u9fff·・]+')
PREFIXES = re.compile(r'^(?:(?:异色|星彩))+')
PROGRESS_PATH = calibration.ROOT / 'pet_data.json'
_OCR_ENGINE = None
DEBUG_LOG_PATH = calibration.OUT_DIR / 'challenge.log'

# Timing is controlled by the challenge and pet selection flows.
pyinput.PAUSE = None


def normalize(text):
    return PREFIXES.sub('', ''.join(text.split()).replace('・', '·'))


@dataclass(frozen=True)
class Pet:
    name: str
    point: tuple[int, int]
    confidence: float
    row: int = 1
    column: int = 1


def get_ocr_engine():
    """Load the configured CnOCR engine once per process."""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        _OCR_ENGINE = create_cnocr_engine()
    return _OCR_ENGINE


def read_pets(image, box, ocr_engine=None, rows=4, *, on_label=None):
    """Split the selected region evenly into a 4x5 or 2x5 grid and OCR every cell."""
    if rows not in (2, 4):
        raise ValueError('宠物栏 OCR 网格行数只能是 2 或 4。')
    x, y, right, bottom = box
    pets = []
    chinese_seen = False
    cells = []
    cell_width = right - x
    cell_height = bottom - y
    for row in range(rows):
        cell_top = y + cell_height * row // rows
        cell_bottom = y + cell_height * (row + 1) // rows
        for column in range(COLUMNS):
            cell_left = x + cell_width * column // COLUMNS
            cell_right = x + cell_width * (column + 1) // COLUMNS
            label_box = (cell_left, cell_top, cell_right, cell_bottom)
            label = image.crop(label_box)
            cells.append((row, column, label_box, label))

    engine = ocr_engine or get_ocr_engine()
    # Keep full-cell detection: nameplates are not at a consistent enough
    # vertical position to crop blindly. The detector filters text by position.
    results = [ocr_cell(label, engine) for _row, _column, _box, label in cells]

    for (row, column, label_box, label), result in zip(cells, results):
        raw_text = result.get('text') or ''
        has_chinese = bool(CHINESE.search(raw_text))
        chinese_seen |= has_chinese
        text = re.sub(r'[‐‑‒–—−-]', '·', raw_text.strip())
        name = normalize(text)
        if not text:
            rejection_reason = 'empty_text'
        elif not NAME.fullmatch(''.join(text.split())):
            rejection_reason = 'invalid_name_characters'
        elif len(CHINESE.findall(name)) < 2:
            rejection_reason = 'fewer_than_two_chinese_characters'
        else:
            rejection_reason = None
        if on_label is not None:
            on_label(label, {
                'row': row + 1,
                'column': column + 1,
                'box': label_box,
                'raw_text': raw_text,
                'score': float(result.get('score', 0.0)),
                'has_chinese': has_chinese,
                'accepted_name': name if rejection_reason is None else None,
                'rejection_reason': rejection_reason,
            })
        if rejection_reason is not None:
            continue
        cell_left, cell_top, cell_right, cell_bottom = label_box
        point = ((cell_left + cell_right) // 2, (cell_top + cell_bottom) // 2)
        pets.append(Pet(name, point, float(result.get('score', 0.0)) * 100,
                        row + 1, column + 1))
    return sorted(pets, key=lambda pet: (pet.point[1], pet.point[0])), chinese_seen


def read_pet_line(image, box, ocr_engine=None, *, on_label=None, row_number=1,
                  min_confidence=DEFAULT_PET_NAME_CONFIDENCE):
    """Detect and recognize text in each name cell of a calibrated row."""
    engine = ocr_engine or get_ocr_engine()
    x, y, right, bottom = box
    width = right - x
    pets = []
    chinese_seen = False
    for column in range(COLUMNS):
        left = x + width * column // COLUMNS
        cell_right = x + width * (column + 1) // COLUMNS
        cell_box = (left, y, cell_right, bottom)
        cell = image.crop(cell_box)
        result = ocr_cell(cell, engine, name_only=True, min_confidence=min_confidence)
        raw_text = result.get('text') or ''
        score = float(result.get('score', 0.0))
        meets_threshold = min_confidence <= score <= 1
        has_chinese = meets_threshold and bool(CHINESE.search(raw_text))
        chinese_seen |= has_chinese
        text = re.sub(r'[‐‑‒–—−-]', '·', raw_text.strip())
        name = normalize(text)
        if raw_text and not meets_threshold:
            reason = 'below_confidence_threshold'
        elif not NAME.fullmatch(''.join(text.split())) or len(CHINESE.findall(name)) < 2:
            reason = 'invalid_or_short_name'
        else:
            reason = None
        if on_label is not None:
            on_label(cell, {
                'row': row_number, 'column': column + 1, 'box': cell_box,
                'raw_text': raw_text, 'score': score,
                'has_chinese': has_chinese,
                'accepted_name': name if reason is None else None,
                'rejection_reason': reason or '',
            })
        if reason is None:
            point = ((cell_box[0] + cell_box[2]) // 2, (y + bottom) // 2)
            pets.append(Pet(name, point, score * 100, row_number, column + 1))
    return pets, chinese_seen


def ocr_cell(image, ocr_engine=None, *, name_only=False, min_confidence=0.0):
    """Detect and recognize text in a name crop or a full pet cell."""
    engine = ocr_engine or get_ocr_engine()
    gray = ImageOps.autocontrast(ImageOps.grayscale(image))
    enlarged = gray.resize((max(1, gray.width * 3), max(1, gray.height * 3)), Image.Resampling.LANCZOS)
    padded = ImageOps.expand(enlarged, border=8, fill=255).convert('RGB')
    result = engine.ocr(np.asarray(padded, dtype=np.uint8))
    if isinstance(result, dict):
        result = result.get('res', result.get('results', []))
    if not isinstance(result, list):
        return {}

    candidates = []
    nameplate_y = padded.height * 0.4
    for item in result:
        if not isinstance(item, dict):
            continue
        text = item.get('text') or ''
        score = float(item.get('score', 0.0))
        # CnOCR may return NumPy arrays for polygon coordinates; avoid boolean
        # evaluation of the array when selecting between alternate fields.
        box = item.get('position')
        if box is None:
            box = item.get('box')
        # CnOCR returns positions in the supplied (enlarged and padded) image
        # coordinate system. Nameplates are near the lower part of each cell.
        if not name_only and box is not None and len(box) > 0:
            try:
                center_y = sum(float(point[1]) for point in box) / len(box)
            except (TypeError, ValueError, IndexError):
                center_y = image.height / 2
            if center_y < nameplate_y:
                continue
        candidates.append((text, score))

    if not candidates:
        return {}
    text, score = max(candidates, key=lambda item: (
        min_confidence <= item[1] <= 1, len(CHINESE.findall(item[0])), item[1]))
    return {'text': text, 'score': score}


def ocr_text(image, ocr_engine=None):
    """Recognize one known single-line label with CnOCR and return text/score."""
    gray = ImageOps.autocontrast(ImageOps.grayscale(image))
    enlarged = gray.resize((max(1, gray.width * 4), max(1, gray.height * 4)), Image.Resampling.LANCZOS)
    padded = ImageOps.expand(enlarged, border=8, fill=255).convert('RGB')
    result = (ocr_engine or get_ocr_engine()).ocr_for_single_line(
        np.asarray(padded, dtype=np.uint8)
    )
    if isinstance(result, list):
        result = result[0] if result else {}
    return result if isinstance(result, dict) else {}


def center(rect):
    left, top, right, bottom = rect
    return (left + right) // 2, (top + bottom) // 2


def client_to_screen(hwnd, point):
    screen = wintypes.POINT(*point)
    if not calibration.client_to_screen(hwnd, calibration.ctypes.byref(screen)):
        raise RuntimeError('无法定位游戏客户区。')
    return screen.x, screen.y


def load_config(path, target_size=None):
    report = json.loads(path.read_text(encoding='utf-8-sig'))
    if report.get('coordinate_space') != 'window_client_pixels':
        raise ValueError('请用窗口版标定工具重新保存选区。')
    window = report['window']
    width, height = calibration.validate_resolution(
        (window['client_width'], window['client_height'])
    )
    regions = {}
    for name, rect in report.get('regions', {}).items():
        x, y, w, h = (rect[key] for key in ('left', 'top', 'width', 'height'))
        if not all(type(value) is int for value in (x, y, w, h)) or not (
            0 <= x < x + w <= width and 0 <= y < y + h <= height
        ) or (name.startswith('pet_row_') and w < COLUMNS):
            raise ValueError(f'选区 {name} 超出客户区或尺寸无效。')
        regions[name] = (x, y, x + w, y + h)
    if target_size is not None:
        target_size = calibration.validate_resolution(tuple(target_size))
        regions = calibration.scale_regions(regions, (width, height), target_size)
        if any(name.startswith('pet_row_') and rect[2] - rect[0] < COLUMNS
               for name, rect in regions.items()):
            raise ValueError('选区缩放后宠物列表宽度不足，无法执行 OCR。')
        width, height = target_size
    return window['title'], (width, height), regions


def _normalize_progress(raw):
    if not isinstance(raw, dict):
        raise ValueError('进度文件应为宠物名称到已释放次数的 JSON 对象。')
    progress = {}
    for name, count in raw.items():
        if type(count) is not int or count < 0 or not normalize(name):
            raise ValueError(f'进度记录无效：{name}')
        key = normalize(name)
        progress[key] = max(progress.get(key, 0), count)
    return progress


def load_pet_data(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        data = {'schema_version': 1, 'initialized': False, 'records': [], 'progress': {}}
        if path == PROGRESS_PATH:
            legacy_index = calibration.OUT_DIR / 'pet_index.json'
            legacy_progress = calibration.ROOT / 'pet_progress.json'
            if legacy_index.exists() or legacy_progress.exists():
                if legacy_index.exists():
                    data.update(load_pet_data(legacy_index))
                if legacy_progress.exists():
                    data['progress'] = json.loads(legacy_progress.read_text(encoding='utf-8-sig'))
                _normalize_progress(data['progress'])
                save_pet_data(path, data)
    if (not isinstance(data, dict) or data.get('schema_version') != 1
            or not isinstance(data.get('records'), list)):
        raise ValueError('宠物数据格式无效。')
    return data


def save_pet_data(path, data):
    """Replace the pet data file after writing the full document."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                prefix=path.name + '.', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_progress(path):
    return _normalize_progress(load_pet_data(path).get('progress', {}))


def save_progress(path, progress):
    data = load_pet_data(path)
    data['progress'] = progress
    save_pet_data(path, data)


class Game:
    pet_scroll_down_delay = DEFAULT_CHALLENGE_DELAYS['pet_scroll_down_delay']
    shift_tap_interval = DEFAULT_CHALLENGE_DELAYS['shift_tap_interval']
    ocr_poll_interval = DEFAULT_CHALLENGE_DELAYS['ocr_poll_interval']
    ocr_wait_timeout = DEFAULT_CHALLENGE_DELAYS['ocr_wait_timeout']
    image_match_confidence = DEFAULT_IMAGE_MATCH_CONFIDENCE

    def __init__(self, hwnd, size, regions, ocr_engine, progress_path, progress):
        self.hwnd = hwnd
        self.size = size
        self.regions = regions
        self.ocr_engine = ocr_engine
        self.progress_path = progress_path
        self.progress = progress
        self.debug = False

    def ensure_ready(self):
        pyinput._failSafeCheck()
        if calibration.foreground_window() != self.hwnd:
            raise RuntimeError('游戏已离开前台，停止操作。')
        if calibration.client_size(self.hwnd) != self.size:
            raise RuntimeError('游戏客户区尺寸与标定不一致，停止操作。')

    def position(self, point):
        self.ensure_ready()
        screen = wintypes.POINT(*point)
        if not calibration.client_to_screen(self.hwnd, calibration.ctypes.byref(screen)):
            raise RuntimeError('无法定位游戏客户区。')
        return screen.x, screen.y

    def center(self, region):
        left, top, right, bottom = self.regions[region]
        return (left + right) // 2, (top + bottom) // 2

    def read_region_text(self, region):
        self.ensure_ready()
        image = calibration.capture_visible_client(self.hwnd)
        label = image.crop(self.regions[region])
        text = ocr_text(label, self.ocr_engine).get('text') or ''
        if self.debug:
            logging.getLogger('select_pets').info('OCR region=%s text=%r', region, text)
        return ''.join(text.split())

    def wait_for_text(self, region, expected):
        deadline = time.monotonic() + self.ocr_wait_timeout
        last_text = ''
        while time.monotonic() < deadline:
            last_text = self.read_region_text(region)
            if expected in last_text:
                return
            time.sleep(self.ocr_poll_interval)
        raise RuntimeError(f'等待「{expected}」超时（区域 {region}，最后识别为 {last_text!r}）。')

    def wait_for_page(self, target_page):
        """Wait until the pet-hut page indicator shows the requested page."""
        from pet_initializer import read_page_number

        deadline = time.monotonic() + self.ocr_wait_timeout
        displayed_page = None
        while time.monotonic() < deadline:
            self.ensure_ready()
            image = calibration.capture_visible_client(self.hwnd)
            if image.size != self.size:
                raise RuntimeError('游戏客户区分辨率改变，请停止操作并重新运行。')
            try:
                displayed_page = read_page_number(
                    image, self.regions['pet_page_number'], self.ocr_engine,
                )
            except (RuntimeError, ValueError, TypeError):
                displayed_page = None
            if displayed_page == target_page:
                return
            time.sleep(self.ocr_poll_interval)
        raise RuntimeError(
            f'切换到 {target_page} 号小屋后，等待页面刷新超时'
            f'（最后识别为 {displayed_page!r}）。'
        )

    def wait_for_selection_screen(self):
        """Wait until the start-challenge reference image appears in its region."""
        print('正在等待「开始挑战」图片匹配…', flush=True)
        self.wait_for_image('start_challenge', '开始挑战.png')
        print('「开始挑战」图片已匹配，已确认选宠界面。', flush=True)

    def wait_for_image(self, region, filename, timeout=None):
        """Wait for a reference image to match inside a calibrated client region."""
        if not math.isfinite(self.image_match_confidence) or not 0 <= self.image_match_confidence <= 1:
            raise ValueError('图片匹配置信度必须在 0 到 1 之间。')
        template_path = IMAGE_ASSET_DIR / filename
        if not template_path.is_file():
            raise RuntimeError(f'找不到图片匹配素材：{template_path}')
        template = Image.open(template_path).convert('RGB')
        deadline = time.monotonic() + (self.ocr_wait_timeout if timeout is None else timeout)
        last_match = None
        while time.monotonic() < deadline:
            self.ensure_ready()
            screenshot = calibration.capture_visible_client(self.hwnd)
            if screenshot.size != self.size:
                raise RuntimeError('游戏客户区分辨率改变，请停止操作并重新运行。')
            crop = image_search_crop(screenshot, self.regions[region], template.size)
            try:
                last_match = pag.locate(
                    template, crop, confidence=self.image_match_confidence,
                )
            except pag.ImageNotFoundException:
                last_match = None
            if last_match is not None:
                if self.debug:
                    logging.getLogger('select_pets').info(
                        'image match region=%s file=%s confidence=%.3f match=%s',
                        region, filename, self.image_match_confidence, last_match,
                    )
                return last_match
            time.sleep(self.ocr_poll_interval)
        raise ImageMatchTimeoutError(
            f'等待图片「{filename}」在区域「{region}」匹配超时 '
            f'（置信度 {self.image_match_confidence:.2f}）。'
        )

    def click_region_center(self, region):
        """Click the calibrated center of a button after its image gate succeeds."""
        self.click(self.center(region))

    def press(self, key):
        self.ensure_ready()
        pyinput.press(key, _pause=False)

    def confirm_escape_menu(self, retry_count=DEFAULT_ESC_RETRY_COUNT,
                            retry_interval=DEFAULT_CHALLENGE_DELAYS['esc_retry_interval']):
        """Send Esc until the retry reference image appears, or fail safely."""
        if type(retry_count) is not int or retry_count < 1:
            raise ValueError('Esc 重试次数必须是大于 0 的整数。')
        if not math.isfinite(retry_interval) or retry_interval <= 0:
            raise ValueError('Esc 重试间隔必须是大于 0 的有限秒数。')
        for attempt in range(1, retry_count + 1):
            self.press('esc')
            time.sleep(retry_interval)
            try:
                self.wait_for_image('challenge_retry', '重新挑战本间.png', timeout=retry_interval)
            except ImageMatchTimeoutError:
                pass
            else:
                print(f'已确认 Esc 菜单（第 {attempt}/{retry_count} 次）。', flush=True)
                return
            if attempt < retry_count:
                print(f'第 {attempt}/{retry_count} 次 Esc 后图片未匹配到「重新挑战本间」，将重试。', flush=True)
        raise RuntimeError(
            f'连续发送 {retry_count} 次 Esc 后，仍未匹配到「重新挑战本间」图片；已停止，未更新本轮进度。'
        )

    def walk_forward(self, entry_delay, forward_duration):
        self.ensure_ready()
        pyinput.keyDown('w', _pause=False)
        try:
            deadline = time.monotonic() + forward_duration
            if entry_delay:
                time.sleep(entry_delay)
            self.ensure_ready()
            pyinput.press('shift', _pause=False)
            time.sleep(self.shift_tap_interval)
            self.ensure_ready()
            pyinput.press('shift', _pause=False)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
        finally:
            release_forward_key()

    def click(self, point, page_turn_interval=0.0):
        screen_point = self.position(point)
        pyinput.click(*screen_point, _pause=False)
        print(f'鼠标左键点击已发送：客户区={point}，屏幕={screen_point}', flush=True)
        if page_turn_interval:
            time.sleep(page_turn_interval)

    def click_challenge_button(self, region, expected_text):
        """Retry while the label is visible and confirm disappearance twice."""
        self.wait_for_text(region, expected_text)
        point = self.center(region)
        self.click(point)
        missing = False
        while True:
            time.sleep(self.ocr_poll_interval)
            if expected_text in self.read_region_text(region):
                missing = False
                self.click(point)
            elif missing:
                print(f'已确认「{expected_text}」消失。', flush=True)
                return
            else:
                missing = True

    def scroll_down(self):
        # The game only routes wheel input to the pet list while the pointer is over it.
        pet_list_center = self.position(self.center('pet_row_1'))
        pyinput.moveTo(*pet_list_center, _pause=False)
        actual = tuple(pyinput.position())
        if max(abs(actual[i] - pet_list_center[i]) for i in range(2)) > 5:
            raise RuntimeError(
                f'鼠标未移动到宠物列表中心：要求屏幕坐标 {pet_list_center}，'
                f'实际光标位置 {actual}。'
            )
        self.ensure_ready()
        scroll_pet_list(pyinput.scroll, self.pet_scroll_duration)
        time.sleep(self.pet_scroll_down_delay)

    def switch_to_page(self, target_page, delay, current_page=None):
        if current_page is None:
            raise ValueError('切换宠物栏必须提供槽位操作时识别到的当前栏号。')
        if current_page == target_page:
            return
        arrow = 'pet_page_left_arrow' if current_page > target_page else 'pet_page_arrow'
        point = self.center(arrow)
        direction = -1 if current_page > target_page else 1
        for _ in range(abs(target_page - current_page)):
            self.click(point, page_turn_interval=delay)
            if delay:
                time.sleep(delay)
            current_page += direction

    def slot_portrait(self, region):
        self.ensure_ready()
        left, top, right, bottom = self.regions[region]
        inset_x, inset_y = (right - left) // 5, (bottom - top) // 5
        image = calibration.capture_visible_client(self.hwnd)
        # Exclude the slot border, which can change when switching slots.
        box = (left + inset_x, top + inset_y, right - inset_x, bottom - inset_y)
        return np.asarray(image.crop(box).convert('RGB'), dtype=np.int16)

    def wait_for_slot_change(self, region, previous):
        deadline = time.monotonic() + self.ocr_wait_timeout
        while True:
            current = self.slot_portrait(region)
            difference = np.mean(np.abs(current - previous))
            if getattr(self, 'debug', False):
                logging.getLogger('select_pets').info(
                    'slot confirmation region=%s difference=%.2f threshold=12', region, difference,
                )
            if difference >= 12:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError('点击后未检测到槽位头像变化。')
            time.sleep(self.ocr_poll_interval)


def ordered_task_names(records, progress, targets):
    result = []
    seen = set()
    for record in records:
        name = normalize(record['name'])
        if name in seen or name not in targets or progress.get(name, 0) >= GOAL:
            continue
        seen.add(name)
        result.append(name)
    return result


def choose_team_records(records, progress, targets, smart):
    """Pick up to three distinct tasks in scan order or by proximity to slot 1."""
    names = ordered_task_names(records, progress, targets)
    if not names:
        raise RuntimeError('初始化扫描顺序中没有未达标的宠物任务。')
    if not smart:
        return names[:3]
    anchor_count = progress.get(names[0], 0)
    remaining = sorted(names[1:], key=lambda name: abs(progress.get(name, 0) - anchor_count))
    return [names[0], *remaining[:2]]


def select_initialized_team(game, records, progress, chosen_names, delay, selection_delay,
                            coordinate_size=None):
    for slot, name in enumerate(chosen_names, start=1):
        record = next(record for record in records if normalize(record['name']) == name)
        # Enter slot replacement mode before changing pages. The slot may
        # already contain a pet (including one whose task has just completed);
        # selecting the new pet should replace it directly.
        slot_region = f'slot_{slot}'
        if getattr(game, 'debug', False):
            logging.getLogger('select_pets').info(
                'selection slot=%s name=%s target_page=%s row=%s column=%s',
                slot, name, record['page'], record['row'], record['column'],
            )
        game.click(game.center(slot_region))
        if selection_delay:
            time.sleep(selection_delay)
        # The hut animation can lag behind the slot click, especially after
        # confirming a team change. Retry OCR instead of proceeding with an
        # empty/invalid page number and leaving the mouse idle.
        from pet_initializer import read_page_number
        deadline = time.monotonic() + game.ocr_wait_timeout
        current_page = None
        last_error = None
        while time.monotonic() < deadline:
            game.ensure_ready()
            image = calibration.capture_visible_client(game.hwnd)
            if image.size != game.size:
                raise RuntimeError('游戏客户区分辨率改变，请停止操作并重新运行。')
            try:
                current_page = read_page_number(image, game.regions['pet_page_number'], game.ocr_engine)
                if isinstance(current_page, int) and current_page >= 1:
                    break
            except (RuntimeError, ValueError, TypeError) as error:
                last_error = error
            current_page = None
            time.sleep(game.ocr_poll_interval)
        if current_page is None:
            detail = f'：{last_error}' if last_error else ''
            raise RuntimeError(f'点击 {slot} 号槽后，等待宠物小屋栏号识别超时{detail}。')
        if getattr(game, 'debug', False):
            logging.getLogger('select_pets').info('slot selection current page=%s', current_page)
        if getattr(game, 'debug', False):
            logging.getLogger('select_pets').info('selection slot=%s slot click sent', slot)
        if selection_delay:
            if getattr(game, 'debug', False):
                logging.getLogger('select_pets').info(
                    'selection slot=%s waiting %.3fs for pet hut to open', slot, selection_delay,
                )
            time.sleep(selection_delay)
        game.switch_to_page(record['page'], delay, current_page=current_page)
        # Do not assume that the page-turn interval means the new page has
        # finished rendering. Confirm the target page before starting the
        # configured post-page refresh delay (especially before bottom scroll).
        game.wait_for_page(record['page'])
        if getattr(game, 'debug', False):
            logging.getLogger('select_pets').info(
                'selection slot=%s target page reached; waiting %.3fs before pet click',
                slot, selection_delay,
            )
        if selection_delay:
            time.sleep(selection_delay)
        if record.get('viewport') == 'bottom':
            game.scroll_down()
        viewport = record.get('viewport', 'top')
        row, column = record.get('row'), record.get('column')
        if row is None or column is None:
            # Legacy schema-1 indices stored absolute client coordinates.
            point = (record['x'], record['y'])
            if coordinate_size is not None:
                point = calibration.scale_point(point, coordinate_size, game.size)
        else:
            region = f'pet_row_{row}'
            left, top, right, bottom = game.regions[region]
            if not (1 <= row <= 6 and 1 <= column <= COLUMNS):
                raise ValueError(f'宠物位置无效：{record}')
            point = (left + (2 * column - 1) * (right - left) // (2 * COLUMNS),
                     (top + bottom) // 2)
        try:
            previous = game.slot_portrait(slot_region)
            if getattr(game, 'debug', False):
                logging.getLogger('select_pets').info(
                    'selection slot=%s clicking pet client=%s coordinate_size=%s game_size=%s',
                    slot, point, coordinate_size, game.size,
                )
            game.click(point)
            game.wait_for_slot_change(slot_region, previous)
        except RuntimeError as error:
            raise RuntimeError(f'{slot} 号槽选择「{name}」失败（{record["page"]} 号小屋）：{error}') from error
        print(f'{slot} 号槽头像已变化，已点击「{name}」，任务进度 {progress.get(name, 0)}/{GOAL}', flush=True)
    game.click_challenge_button('start_challenge', '开始挑战')


def release_forward_key():
    pyinput.keyUp('w', _pause=False)


def q_skill_loop(game, stop_event, repeat_interval=DEFAULT_CHALLENGE_DELAYS['q_repeat_interval']):
    while not stop_event.is_set():
        game.press('q')
        stop_event.wait(repeat_interval)


def run_challenges(game, records, chosen, targets, smart, page_turn_interval, coordinate_size,
                   *, entry_delay, forward_duration, selection_delay, slot_switch_delay,
                   interface_load_delay=DEFAULT_CHALLENGE_DELAYS['interface_load_delay'],
                   q_repeat_interval=DEFAULT_CHALLENGE_DELAYS['q_repeat_interval'],
                   esc_retry_count=DEFAULT_ESC_RETRY_COUNT,
                   esc_retry_interval=DEFAULT_CHALLENGE_DELAYS['esc_retry_interval']):
    game.wait_for_selection_screen()
    while True:
        select_initialized_team(
            game, records, game.progress, chosen, page_turn_interval, selection_delay, coordinate_size,
        )
        while True:
            print('等待「点击任意处关闭」…', flush=True)
            game.click_challenge_button('challenge_dismiss', '点击任意处关闭')
            game.walk_forward(entry_delay, forward_duration)
            stop_q = threading.Event()
            q_errors = []

            def run_q_loop():
                try:
                    if not stop_q.wait(q_repeat_interval):
                        q_skill_loop(game, stop_q, q_repeat_interval)
                except BaseException as error:
                    q_errors.append(error)
                    stop_q.set()

            game.press('q')
            q_thread = threading.Thread(target=run_q_loop, name='q-skill-loop', daemon=True)
            q_thread.start()
            try:
                for slot in (2, 3):
                    time.sleep(slot_switch_delay)
                    game.press(str(slot))
                time.sleep(slot_switch_delay)
            finally:
                stop_q.set()
                q_thread.join()
            if q_errors:
                raise q_errors[0]
            game.confirm_escape_menu(esc_retry_count, esc_retry_interval)
            if interface_load_delay:
                time.sleep(interface_load_delay)

            updated = game.progress.copy()
            for name in chosen:
                updated[name] = min(GOAL, updated.get(name, 0) + 1)
            team_finished = all(updated[name] >= GOAL for name in chosen)
            save_progress(game.progress_path, updated)
            game.progress.update(updated)
            counts = '、'.join(f'{name} {updated[name]}/{GOAL}' for name in chosen)
            print(f'本轮进度已保存：{counts}', flush=True)
            if team_finished:
                break
            game.click_region_center('challenge_retry')

        game.click_region_center('challenge_edit_team')
        if interface_load_delay:
            time.sleep(interface_load_delay)
        game.wait_for_image('challenge_confirm_team', '确认.png')
        game.click_region_center('challenge_confirm_team')
        game.wait_for_selection_screen()
        if not ordered_task_names(records, game.progress, targets):
            print('所有可匹配的宠物任务已完成。', flush=True)
            return
        chosen = choose_team_records(records, game.progress, targets, smart)


def main():
    calibration.enable_dpi_awareness()
    import pet_initializer

    parser = argparse.ArgumentParser(description='按宠物网格位置选宠并循环挑战，直到任务进度达标。')
    parser.add_argument('--regions', type=Path, default=calibration.CONFIG_PATH)
    parser.add_argument('--pet-data', '--progress', dest='pet_data', type=Path, default=PROGRESS_PATH)
    parser.add_argument('--target', action='append', default=[], help='保留的任务筛选选项。')
    parser.add_argument('--max-pages', type=int, default=20)
    parser.add_argument('--window-title', help='由 GUI 选择的游戏窗口标题。')
    parser.add_argument('--smart-match', action='store_true')
    parser.add_argument('--debug', action='store_true', help='在 ocr_debug 保存运行日志和 OCR 裁剪图。')
    parser.add_argument('--page-turn-interval', '--delay', dest='page_turn_interval', type=float,
                        default=DEFAULT_PAGE_TURN_INTERVAL)
    parser.add_argument('--image-match-confidence', type=float,
                        default=DEFAULT_IMAGE_MATCH_CONFIDENCE)
    for key, default in DEFAULT_CHALLENGE_DELAYS.items():
        parser.add_argument('--' + key.replace('_', '-'), type=float, default=default)
    parser.add_argument('--esc-retry-count', type=int, default=DEFAULT_ESC_RETRY_COUNT)
    args = parser.parse_args()
    try:
        if args.debug:
            DEBUG_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            logging.basicConfig(
                filename=DEBUG_LOG_PATH, filemode='a', level=logging.INFO,
                format='%(asctime)s %(levelname)s %(message)s', encoding='utf-8',
            )
            logging.getLogger('select_pets').info('挑战脚本启动，参数=%s', vars(args))
        if args.max_pages < 1:
            raise ValueError('--max-pages 至少为 1。')
        if not math.isfinite(args.page_turn_interval) or args.page_turn_interval <= 0:
            raise ValueError('翻页时间必须为大于 0 的有限秒数。')
        challenge_delays = {key: getattr(args, key) for key in DEFAULT_CHALLENGE_DELAYS}
        if any(not valid_delay(key, seconds) for key, seconds in challenge_delays.items()):
            raise ValueError(DELAY_VALIDATION_MESSAGE)
        if args.esc_retry_count < 1:
            raise ValueError('--esc-retry-count 必须是大于 0 的整数。')
        if not math.isfinite(args.image_match_confidence) or not 0 <= args.image_match_confidence <= 1:
            raise ValueError('--image-match-confidence 必须在 0 到 1 之间。')
        title, _calibration_size, calibrated_regions = load_config(args.regions)
        missing = [label for name, label in calibration.CHALLENGE_REGIONS if name not in calibrated_regions]
        if missing:
            raise ValueError('请先在设置中标定挑战区域：' + '、'.join(missing))
        progress = load_progress(args.pet_data)
        print('正在加载 OCR 模型…', flush=True)
        ocr_engine = get_ocr_engine()
        index = pet_initializer.load_index(args.pet_data)
        if index['window']['title'] != title:
            raise ValueError('初始化索引与区域标定窗口不匹配，请重新初始化。')
        targets = {normalize(name) for name in args.target}
        valid_names = {normalize(record['name']) for record in index['records']}
        targets = targets.intersection(valid_names) if targets else valid_names
        target_order = {normalize(name): position for position, name in enumerate(args.target)}
        ordered_records = sorted(
            index['records'],
            key=lambda record: target_order.get(normalize(record['name']), len(target_order) + record['scan_order']),
        ) if target_order else index['records']
        chosen = choose_team_records(ordered_records, progress, targets, args.smart_match)
        selected_title = args.window_title or title
        selected = next(((candidate_hwnd, candidate_title)
                         for candidate_hwnd, candidate_title in calibration.list_windows()
                         if candidate_title == selected_title), None)
        if selected is None:
            raise RuntimeError(f'找不到所选游戏窗口「{selected_title}」。')
        hwnd = selected[0]
        if title != selected_title:
            raise RuntimeError(f'所选窗口「{selected_title}」与区域标定窗口「{title}」不一致。')
        print('正在将游戏窗口置于前台…', flush=True)
        if not calibration.activate_window(hwnd, delay=challenge_delays.pop('window_activation_delay')):
            raise RuntimeError('无法将游戏窗口置于前台；请检查窗口是否最小化、被覆盖或处于独占全屏。')
        try:
            size = calibration.validate_resolution(calibration.client_size(hwnd))
        except ValueError as error:
            raise RuntimeError(str(error)) from error
        if calibration.foreground_window() != hwnd:
            raise RuntimeError('游戏窗口置前后未能保持前台状态，已取消任务。')
        print('已确认游戏窗口在前台，正在读取客户区标定。', flush=True)
        _title, _size, regions = load_config(args.regions, target_size=size)
        index_size = calibration.validate_resolution((
            index['window']['client_width'], index['window']['client_height']
        ))
        game = Game(hwnd, size, regions, ocr_engine, args.pet_data, progress)
        game.debug = args.debug
        game.image_match_confidence = args.image_match_confidence
        game.pet_scroll_down_delay = challenge_delays.pop('pet_scroll_down_delay')
        game.pet_scroll_duration = challenge_delays.pop('pet_scroll_duration')
        game.shift_tap_interval = challenge_delays.pop('shift_tap_interval')
        game.ocr_poll_interval = challenge_delays.pop('ocr_poll_interval')
        game.ocr_wait_timeout = challenge_delays.pop('ocr_wait_timeout')
        run_challenges(
            game, ordered_records, chosen, targets, args.smart_match, args.page_turn_interval,
            index_size, esc_retry_count=args.esc_retry_count, **challenge_delays,
        )
        return 0
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
            pyinput.FailSafeException, KeyboardInterrupt) as error:
        print(f'已停止：{error or "用户中断"}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())