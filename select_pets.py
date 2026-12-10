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

import pyautogui as pag
import pydirectinput as pyinput
import numpy as np
from PIL import Image, ImageOps

import ocr_region_check as calibration
from ocr_config import create_cnocr_engine


GOAL = 50
DEFAULT_PAGE_TURN_INTERVAL = 0.1
DEFAULT_CHALLENGE_DELAYS = {
    'entry_delay': 0.2,
    'forward_duration': 1.0,
    'slot_switch_delay': 0.5,
    'q_press_duration': 0.2,
}
CHALLENGE_WAIT_TIMEOUT = 60
CHALLENGE_BUTTON_DELAY = 0.2
CHALLENGE_RESULT_DELAY = 0.25
MOUSE_CLICK_HOLD = 0.08
SHIFT_FIRST_TAP_DELAY = 0.08
SHIFT_SECOND_TAP_INTERVAL = 0.25
COLUMNS = 5
SCROLL_NOTCHES = 50
SCROLL_EVENT_DELAY = 0.03
CHINESE = re.compile(r'[\u3400-\u9fff]')
NAME = re.compile(r'[\u3400-\u9fff·・]+')
PREFIXES = re.compile(r'^(?:(?:异色|星彩))+')
PROGRESS_PATH = calibration.ROOT / 'pet_progress.json'
_OCR_ENGINE = None
DEBUG_LOG_PATH = calibration.OUT_DIR / 'challenge.log'


def normalize(text):
    return PREFIXES.sub('', ''.join(text.split()).replace('・', '·'))


@dataclass(frozen=True)
class Pet:
    name: str
    point: tuple[int, int]
    confidence: float


def get_ocr_engine():
    """Load the configured CnOCR engine once per process."""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        _OCR_ENGINE = create_cnocr_engine()
    return _OCR_ENGINE


def read_pets(image, box, ocr_engine=None, rows=4, *, on_label=None):
    """Read the 4x5 or 2x5 grid and optionally report each crop and raw OCR result."""
    if rows not in (2, 4):
        raise ValueError('宠物栏 OCR 网格行数只能是 2 或 4。')
    x, y, right, bottom = box
    pets = []
    chinese_seen = False
    cell_width = right - x
    cell_height = bottom - y
    # The calibrated bottom viewport starts slightly higher within each row.
    label_top_percent, label_bottom_percent = (73, 89) if rows == 2 else (66, 84)
    for row in range(rows):
        cell_top = y + cell_height * row // rows
        cell_bottom = y + cell_height * (row + 1) // rows
        for column in range(COLUMNS):
            cell_left = x + cell_width * column // COLUMNS
            cell_right = x + cell_width * (column + 1) // COLUMNS
            cell_w = cell_right - cell_left
            cell_h = cell_bottom - cell_top

            # The pet name is the small plaque below the sprite. Exclude the
            # sprite, level/crown badges and neighboring cells from OCR.
            label_left = cell_left + cell_w * 3 // 100
            label_top = cell_top + cell_h * label_top_percent // 100
            label_right = cell_right - cell_w * 3 // 100
            label_bottom = cell_top + cell_h * label_bottom_percent // 100
            label_box = (label_left, label_top, label_right, label_bottom)
            label = image.crop(label_box)
            result = ocr_text(label, ocr_engine)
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
            point = ((label_left + label_right) // 2, (label_top + label_bottom) // 2)
            pets.append(Pet(name, point, float(result.get('score', 0.0)) * 100))
    return sorted(pets, key=lambda pet: (pet.point[1], pet.point[0])), chinese_seen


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
        ) or (name.startswith('pet_list') and w < COLUMNS):
            raise ValueError(f'选区 {name} 超出客户区或尺寸无效。')
        regions[name] = (x, y, x + w, y + h)
    if target_size is not None:
        target_size = calibration.validate_resolution(tuple(target_size))
        regions = calibration.scale_regions(regions, (width, height), target_size)
        if any(name.startswith('pet_list') and rect[2] - rect[0] < COLUMNS
               for name, rect in regions.items()):
            raise ValueError('选区缩放后宠物列表宽度不足，无法执行 OCR。')
        width, height = target_size
    return window['title'], (width, height), regions


def load_progress(path):
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(raw, dict):
        raise ValueError('进度文件应为宠物名称到已释放次数的 JSON 对象。')
    progress = {}
    for name, count in raw.items():
        if type(count) is not int or count < 0 or not normalize(name):
            raise ValueError(f'进度记录无效：{name}')
        key = normalize(name)
        progress[key] = max(progress.get(key, 0), count)
    return progress


def save_progress(path, progress):
    """Atomically save normalized pet-name counts without changing any counts."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(
        json.dumps(progress, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
    )
    temporary.replace(path)


def ensure_pet_records(path, progress, pets):
    """Add newly observed base names with count zero; keep existing counts intact."""
    created = []
    for pet in pets:
        name = normalize(pet.name)
        if name and name not in progress:
            progress[name] = 0
            created.append(name)
    if created:
        save_progress(path, progress)
        print('已登记新宠物（技能次数为 0）：' + '、'.join(created), flush=True)
    return created


class Game:
    def __init__(self, hwnd, size, regions, ocr_engine, progress_path, progress, scroll_delay=0.2):
        self.hwnd = hwnd
        self.size = size
        self.regions = regions
        self.ocr_engine = ocr_engine
        self.progress_path = progress_path
        self.progress = progress
        self.scroll_delay = scroll_delay
        self.debug = False

    def ensure_ready(self):
        pag.failSafeCheck()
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

    def wait_for_text(self, region, expected):
        deadline = time.monotonic() + CHALLENGE_WAIT_TIMEOUT
        last_text = ''
        while time.monotonic() < deadline:
            self.ensure_ready()
            image = calibration.capture_visible_client(self.hwnd)
            label = image.crop(self.regions[region])
            last_text = ocr_text(label, self.ocr_engine).get('text') or ''
            if self.debug:
                save_debug_crop(label, f'challenge_{region}')
                logging.getLogger('select_pets').info('OCR wait region=%s text=%r', region, last_text)
            if expected in ''.join(last_text.split()):
                return
            time.sleep(0.2)
        raise RuntimeError(f'等待「{expected}」超时（区域 {region}，最后识别为 {last_text!r}）。')

    def wait_for_selection_screen(self):
        """Wait until CnOCR recognizes the start-challenge label in its button region."""
        self.wait_for_text('start_challenge', '开始挑战')

    def press(self, key):
        self.ensure_ready()
        pyinput.press(key, _pause=False)

    def walk_forward(self, duration):
        if duration == 0:
            return
        self.ensure_ready()
        pyinput.keyDown('w', _pause=False)
        deadline = time.monotonic() + duration
        shift_errors = []

        def tap_shift_twice():
            try:
                time.sleep(SHIFT_FIRST_TAP_DELAY)
                self.ensure_ready()
                pyinput.press('shift', _pause=False)
                time.sleep(SHIFT_SECOND_TAP_INTERVAL)
                self.ensure_ready()
                pyinput.press('shift', _pause=False)
            except BaseException as error:
                shift_errors.append(error)

        shift_thread = threading.Thread(target=tap_shift_twice, name='shift-taps', daemon=True)
        shift_thread.start()
        try:
            remaining = duration
            while remaining > 0:
                time.sleep(min(remaining, 0.1))
                self.ensure_ready()
                remaining = deadline - time.monotonic()
        finally:
            release_forward_key()
        shift_thread.join()
        if shift_errors:
            raise shift_errors[0]

    def click(self, point, *, page_turn_interval=None):
        screen_point = self.position(point)
        pause = page_turn_interval is None
        pag.moveTo(*screen_point, _pause=pause)
        actual = tuple(pag.position())
        if max(abs(actual[i] - screen_point[i]) for i in range(2)) > 5:
            raise RuntimeError(
                f'鼠标未移动到点击目标：要求屏幕坐标 {screen_point}，实际光标位置 {actual}。'
            )
        if calibration.foreground_window() != self.hwnd:
            raise RuntimeError('鼠标移动后游戏已离开前台，取消点击。')
        pag.mouseDown(button='left', _pause=False)
        try:
            time.sleep(MOUSE_CLICK_HOLD)
        finally:
            pag.mouseUp(button='left', _pause=False)
        print(f'鼠标左键点击已发送：客户区={point}，屏幕={screen_point}', flush=True)
        time.sleep(0.6 if pause else page_turn_interval)

    def scroll(self, direction):
        # The game only routes wheel input to the pet list while the pointer is over it.
        pet_list_center = self.position(self.center('pet_list'))
        pag.moveTo(*pet_list_center)
        actual = tuple(pag.position())
        if max(abs(actual[i] - pet_list_center[i]) for i in range(2)) > 5:
            raise RuntimeError(
                f'鼠标未移动到宠物列表中心：要求屏幕坐标 {pet_list_center}，'
                f'实际光标位置 {actual}。'
            )
        time.sleep(0.2)  # Let the game register hover before sending the wheel event.
        if calibration.foreground_window() != self.hwnd:
            raise RuntimeError('游戏已离开前台，取消宠物栏滚动。')
        pag.scroll(800 if direction > 0 else -800)
        time.sleep(0.5)

    def switch_to_page(self, target_page, delay):
        from pet_initializer import read_page_number

        for attempt in range(4):
            image = calibration.capture_visible_client(self.hwnd)
            if image.size != self.size:
                raise RuntimeError('游戏客户区分辨率改变，请停止任务并重新运行。')
            page = read_page_number(image, self.regions['pet_page_number'], self.ocr_engine)
            if page == target_page:
                return
            if attempt == 3:
                break
            arrow = 'pet_page_left_arrow' if page > target_page else 'pet_page_arrow'
            point = self.center(arrow)
            direction = -1 if page > target_page else 1
            for _ in range(abs(target_page - page)):
                self.click(point, page_turn_interval=delay)
                if delay:
                    time.sleep(delay)
                page += direction
                if page == target_page:
                    break
        raise RuntimeError(f'无法切换到初始化记录中的 {target_page} 号栏。')

    def scan(self, region):
        self.position(self.center(region))
        image = calibration.capture_visible_client(self.hwnd)
        if image.size != self.size:
            raise RuntimeError('截图尺寸与标定不一致。')
        rows = 2 if region == 'pet_list_bottom_rows' else 4
        pets, chinese_seen = read_pets(image, self.regions[region], self.ocr_engine, rows=rows)
        ensure_pet_records(self.progress_path, self.progress, pets)
        print(f'{region}：' + ('、'.join(f'{pet.name} ({pet.confidence:.0f})' for pet in pets) or '无可用名称'), flush=True)
        return pets, chinese_seen


def select_team(game, progress, targets, max_pages):
    selected = set()

    def match(pets):
        return next((pet for pet in pets if pet.confidence >= 60 and pet.name not in selected
                     and progress.get(pet.name, 0) < GOAL and (not targets or pet.name in targets)), None)

    for slot in range(1, 4):
        game.click(game.center(f'slot_{slot}'))
        game.scroll(1)
        for page in range(1, max_pages + 1):
            pets, chinese_seen = game.scan('pet_list')
            if not chinese_seen:
                raise RuntimeError(f'{slot} 号槽位扫描第 {page} 栏顶部时未读到中文名称，停止。')
            pet = match(pets)
            if pet is None:
                game.scroll(-1)
                bottom_pets, chinese_seen = game.scan('pet_list_bottom_rows')
                if not chinese_seen:
                    raise RuntimeError(f'{slot} 号槽位扫描第 {page} 栏底部两行时未读到中文名称，停止。')
                pet = match(bottom_pets)
            if pet is not None:
                game.click(pet.point)
                selected.add(pet.name)
                print(f'{slot} 号槽位已点击 {pet.name}（{progress.get(pet.name, 0)}/{GOAL}）', flush=True)
                break
            if page == max_pages:
                raise RuntimeError(f'{slot} 号槽位已达到 {max_pages} 页扫描上限，停止。')
            game.click(game.center('pet_page_arrow'))
            game.scroll(1)
    game.click(game.center('start_challenge'))
    print('已点击开始挑战。', flush=True)


def save_debug_crop(image, prefix):
    """Save a timestamped OCR crop when runtime debug mode is enabled."""
    DEBUG_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    filename = f'{prefix}_{time.strftime("%Y%m%d_%H%M%S")}_{time.time_ns() % 1_000_000_000:09d}.png'
    image.save(DEBUG_LOG_PATH.parent / filename)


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


def select_initialized_team(game, records, progress, chosen_names, delay, coordinate_size=None):
    for slot, name in enumerate(chosen_names, start=1):
        record = next(record for record in records if normalize(record['name']) == name)
        game.click(game.center(f'slot_{slot}'))
        game.switch_to_page(record['page'], delay)
        if record.get('viewport') == 'bottom':
            game.scroll(-1)
        point = (record['x'], record['y'])
        if coordinate_size is not None:
            point = calibration.scale_point(point, coordinate_size, game.size)
        game.click(point)
        print(f'{slot} 号槽选择 {normalize(record["name"])}，任务进度 {progress.get(normalize(record["name"]), 0)}/{GOAL}', flush=True)
    game.click(game.center('start_challenge'))
    print('已点击开始挑战。', flush=True)


def release_forward_key():
    pyinput.keyUp('w', _pause=False)


def q_skill_loop(game, stop_event, press_duration):
    """Repeatedly tap Q until stopped, always releasing it even on errors."""
    while not stop_event.is_set():
        game.ensure_ready()
        pyinput.keyDown('q', _pause=False)
        try:
            stop_event.wait(press_duration)
        finally:
            pyinput.keyUp('q', _pause=False)
        if not stop_event.is_set():
            stop_event.wait(0.01)


def run_challenges(game, records, chosen, targets, smart, page_turn_interval, coordinate_size,
                   *, entry_delay, forward_duration, slot_switch_delay, q_press_duration):
    while True:
        select_initialized_team(game, records, game.progress, chosen, page_turn_interval, coordinate_size)
        while True:
            print('等待「点击任意处关闭」…', flush=True)
            game.wait_for_text('challenge_dismiss', '点击任意处关闭')
            game.click(game.center('challenge_dismiss'))
            time.sleep(entry_delay)
            game.walk_forward(forward_duration)
            stop_q = threading.Event()
            q_errors = []

            def run_q_loop():
                try:
                    q_skill_loop(game, stop_q, q_press_duration)
                except BaseException as error:
                    q_errors.append(error)
                    stop_q.set()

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
            game.press('esc')
            time.sleep(CHALLENGE_RESULT_DELAY)

            updated = game.progress.copy()
            for name in chosen:
                updated[name] = min(GOAL, updated.get(name, 0) + 1)
            team_finished = all(updated[name] >= GOAL for name in chosen)
            region = 'challenge_edit_team' if team_finished else 'challenge_retry'
            save_progress(game.progress_path, updated)
            game.progress.update(updated)
            counts = '、'.join(f'{name} {updated[name]}/{GOAL}' for name in chosen)
            print(f'本轮进度已保存：{counts}', flush=True)
            if team_finished:
                break
            time.sleep(CHALLENGE_BUTTON_DELAY)
            game.click(game.center(region))

        game.click(game.center('challenge_edit_team'))
        time.sleep(CHALLENGE_BUTTON_DELAY)
        game.click(game.center('challenge_confirm_team'))
        game.wait_for_selection_screen()
        game.click(game.center('slot_1'))
        if not ordered_task_names(records, game.progress, targets):
            print('所有可匹配的宠物任务已完成。', flush=True)
            return
        chosen = choose_team_records(records, game.progress, targets, smart)


def main():
    calibration.enable_dpi_awareness()
    import pet_initializer

    parser = argparse.ArgumentParser(description='按标定坐标选宠并循环挑战，直到任务进度达标。')
    parser.add_argument('--regions', type=Path, default=calibration.CONFIG_PATH)
    parser.add_argument('--progress', type=Path, default=PROGRESS_PATH)
    parser.add_argument('--target', action='append', default=[], help='保留的任务筛选选项。')
    parser.add_argument('--max-pages', type=int, default=20)
    parser.add_argument('--window-title', help='由 GUI 选择的游戏窗口标题。')
    parser.add_argument('--smart-match', action='store_true')
    parser.add_argument('--debug', action='store_true', help='在 ocr_debug 保存运行日志和 OCR 裁剪图。')
    parser.add_argument('--page-turn-interval', '--delay', dest='page_turn_interval', type=float,
                        default=DEFAULT_PAGE_TURN_INTERVAL)
    for key, default in DEFAULT_CHALLENGE_DELAYS.items():
        parser.add_argument('--' + key.replace('_', '-'), type=float, default=default)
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
        if any(not math.isfinite(seconds) or not 0 <= seconds <= 10 for seconds in challenge_delays.values()):
            raise ValueError('入场等待、前进时长、切换等待和 Q 短按时间必须为 0 到 10 秒。')
        if challenge_delays['q_press_duration'] <= 0:
            raise ValueError('Q 短按时间必须大于 0 秒。')
        title, _calibration_size, calibrated_regions = load_config(args.regions)
        missing = [label for name, label in calibration.CHALLENGE_REGIONS if name not in calibrated_regions]
        if missing:
            raise ValueError('请先在设置中标定挑战区域：' + '、'.join(missing))
        progress = load_progress(args.progress)
        ocr_engine = get_ocr_engine()
        index = pet_initializer.load_index()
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
        if not calibration.activate_window(hwnd):
            raise RuntimeError('无法将游戏窗口置于前台；请检查窗口是否最小化、被覆盖或处于独占全屏。')
        try:
            size = calibration.validate_resolution(calibration.client_size(hwnd))
        except ValueError as error:
            raise RuntimeError(str(error)) from error
        if calibration.foreground_window() != hwnd:
            raise RuntimeError('游戏窗口置前后未能保持前台状态，已取消任务。')
        _title, _size, regions = load_config(args.regions, target_size=size)
        index_size = calibration.validate_resolution((
            index['window']['client_width'], index['window']['client_height']
        ))
        game = Game(hwnd, size, regions, ocr_engine, args.progress, progress)
        game.debug = args.debug
        run_challenges(
            game, ordered_records, chosen, targets, args.smart_match, args.page_turn_interval,
            index_size, **challenge_delays,
        )
        return 0
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
            pag.FailSafeException, KeyboardInterrupt) as error:
        print(f'已停止：{error or "用户中断"}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())