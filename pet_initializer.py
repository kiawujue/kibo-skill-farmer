"""Ordered OCR initialization of pet names, client coordinates, and page numbers."""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
import time
import traceback
import uuid
from itertools import combinations
from pathlib import Path

import pyautogui as pag
from PIL import Image, ImageOps

import ocr_region_check as calibration
import select_pets


INDEX_PATH = calibration.OUT_DIR / 'pet_index.json'
LOG_PATH = calibration.ROOT / 'ocr_debug' / 'initialization.log'
LOGGER = logging.getLogger('pet_initializer')
NUMBER_RE = re.compile(r'\D*(\d+)\s*(?:号|號|#)?\D*')
PAGE_LIMIT = 200
PAGE_CHANGE_POLL_ATTEMPTS = 6
PAGE_CHANGE_CLICK_RETRIES = 2
DEFAULT_SCROLL_DELAY = 0.8
DEFAULT_INITIAL_DELAY = 0.8


def read_page_number(image: Image.Image, box, ocr_engine) -> int:
    x, y, right, bottom = box
    crop = image.crop((x, y, right, bottom)).convert('L')
    results = []
    for candidate in (crop, ImageOps.autocontrast(crop)):
        result = select_pets.ocr_text(candidate, ocr_engine)
        text = result.get('text', '')
        results.append(text)
        digits = re.search(r'\d+', text)
        if digits:
            page = int(digits.group())
            if 1 <= page <= PAGE_LIMIT:
                return page
    raise RuntimeError(
        f'无法识别宠物栏编号，OCR结果={results!r}；请检查 {LOG_PATH}'
    )


def detect_empty(image: Image.Image, box, ocr_engine, rows=4) -> bool:
    x, y, right, bottom = box
    names, text_seen = select_pets.read_pets(image, box, ocr_engine, rows=rows)
    return not names or not text_seen


def save_index(path: Path, title: str, size, records):
    payload = {
        'schema_version': 1,
        'initialized': True,
        'window': {'title': title, 'client_width': size[0], 'client_height': size[1]},
        'scan_order': True,
        'records': records,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)


def initialize(hwnd, title, size, regions, ocr_engine, delay, index_path=INDEX_PATH,
               emit=print, sleep=time.sleep, region_size=calibration.REFERENCE_SIZE, *,
               scroll_delay=DEFAULT_SCROLL_DELAY, initial_delay=DEFAULT_INITIAL_DELAY,
               page_turn_interval=select_pets.DEFAULT_PAGE_TURN_INTERVAL, debug=False):
    """Scan pages in UI order; stop when either visible upper/list or bottom is empty."""
    slice_dirs = ({
        'pet_list': LOG_PATH.parent / 'top',
        'pet_list_bottom_rows': LOG_PATH.parent / 'bottom',
    } if debug else {})
    if debug:
        for directory in slice_dirs.values():
            directory.mkdir(parents=True, exist_ok=True)
            for old_slice in directory.glob('page_*_attempt_*_r*_c*.png'):
                old_slice.unlink()
    size = calibration.validate_resolution(tuple(size))
    regions = calibration.scale_regions(regions, region_size, size)
    if any(not math.isfinite(seconds) or seconds < 0 for seconds in (delay, scroll_delay, initial_delay)):
        raise ValueError('切页延迟、滚轮延迟和初次延迟必须是非负的有限秒数。')
    if not math.isfinite(page_turn_interval) or page_turn_interval <= 0:
        raise ValueError('翻页时间必须为大于 0 的有限秒数。')
    LOGGER.info('翻页时间（秒）=%s', page_turn_interval)
    LOGGER.info('初始化延迟（秒） initial=%s page_switch=%s scroll=%s', initial_delay, delay, scroll_delay)

    def ensure_game():
        if calibration.foreground_window() != hwnd:
            raise RuntimeError('游戏窗口离开前台，初始化已停止。')
        if calibration.client_size(hwnd) != size:
            raise RuntimeError('游戏客户区尺寸改变，初始化已停止。')

    def click(region):
        ensure_game()
        client_point = select_pets.center(regions[region])
        screen_point = select_pets.client_to_screen(hwnd, client_point)
        before = tuple(pag.position())
        LOGGER.info('mouse move before click region=%s client=%s screen=%s cursor_before=%s screen_size=%s',
                    region, client_point, screen_point, before, tuple(pag.size()))
        # Use an instantaneous move: some games recapture/recenter the cursor
        # during PyAutoGUI's interpolated movement, leaving it at its old point.
        pag.moveTo(*screen_point, _pause=False)
        actual = tuple(pag.position())
        LOGGER.info('mouse move complete region=%s requested=%s actual=%s',
                    region, screen_point, actual)
        if max(abs(actual[i] - screen_point[i]) for i in range(2)) > 5:
            raise RuntimeError(
                f'鼠标未移动到 {region} 的目标位置：要求屏幕坐标 {screen_point}，'
                f'实际光标位置 {actual}。请检查 Windows 缩放或游戏窗口坐标。'
            )
        ensure_game()
        pag.click(button='left', _pause=False)
        LOGGER.info('left click sent region=%s cursor=%s foreground=%s',
                    region, tuple(pag.position()), calibration.foreground_window())

    def capture():
        ensure_game()
        image = calibration.capture_visible_client(hwnd)
        if image.size != size:
            raise RuntimeError(
                f'游戏截图尺寸 {image.width}×{image.height} 改变；'
                f'预期 {size[0]}×{size[1]}，初始化已停止。'
            )
        return image

    def scan_pet_region(page, region, rows, wait):
        """Capture once after the configured wait and OCR the whole region."""
        box = regions[region]
        sleep(wait)
        image = capture()
        on_label = None
        if debug:
            slice_dir = slice_dirs[region]
            LOGGER.info('page %s region=%s OCR start grid=%sx%s box=%s slices=%s',
                        page, region, rows, select_pets.COLUMNS, box, slice_dir)

            def save_label(label, result):
                filename = f'page_{page:03d}_attempt_01_r{result["row"]:02d}_c{result["column"]:02d}.png'
                label.save(slice_dir / filename)
                LOGGER.info(
                    'page %s region=%s row=%s column=%s box=%s '
                    'raw_text=%r score=%.4f chinese=%s accepted_name=%r rejection_reason=%s slice=%s',
                    page, region, result['row'], result['column'], result['box'],
                    result['raw_text'], result['score'], result['has_chinese'],
                    result['accepted_name'], result['rejection_reason'], filename,
                )
            on_label = save_label

        pets, chinese_seen = select_pets.read_pets(image, box, ocr_engine, rows=rows, on_label=on_label)
        if debug:
            LOGGER.info('page %s region=%s OCR result chinese=%s pets=%s', page, region, chinese_seen, len(pets))
        return pets, chinese_seen

    def scroll_pet_list():
        """Scroll the pet list directly to its lower region."""
        ensure_game()
        point = select_pets.client_to_screen(hwnd, select_pets.center(regions['pet_list']))
        before = tuple(pag.position())
        # Avoid interpolated movement because fullscreen/raw-input games can
        # recenter the pointer before the animation reaches the requested point.
        pag.moveTo(*point)
        actual = tuple(pag.position())
        LOGGER.info('mouse move for scroll before=%s requested=%s actual=%s screen_size=%s',
                    before, point, actual, tuple(pag.size()))
        if max(abs(actual[i] - point[i]) for i in range(2)) > 5:
            raise RuntimeError(
                f'鼠标未移动到宠物列表中心：要求屏幕坐标 {point}，实际光标位置 {actual}。'
            )
        sleep(0.2)
        ensure_game()
        pag.scroll(-800)

    def wait_for_page_change(page, arrow_region='pet_page_arrow'):
        """Allow the game animation to finish before retrying an unconfirmed click."""
        for attempt in range(PAGE_CHANGE_CLICK_RETRIES + 1):
            for _ in range(PAGE_CHANGE_POLL_ATTEMPTS):
                sleep(page_turn_interval)
                image = capture()
                try:
                    next_page = read_page_number(image, regions['pet_page_number'], ocr_engine)
                except RuntimeError:
                    LOGGER.debug('page OCR was unavailable during transition from %s', page)
                    continue
                LOGGER.debug('page transition poll: %s -> %s', page, next_page)
                if next_page != page:
                    emit(f'已切换到 {next_page} 号宠物栏，继续扫描。')
                    return next_page
            if attempt < PAGE_CHANGE_CLICK_RETRIES:
                direction = '左' if arrow_region == 'pet_page_left_arrow' else '右'
                emit(f'{page}号栏切换尚未确认，再点击{direction}箭头重试（{attempt + 2}/3）…')
                click(arrow_region)
        LOGGER.warning('page %s did not change after %s clicks on %s and %s OCR checks',
                       page, PAGE_CHANGE_CLICK_RETRIES + 1, arrow_region,
                       PAGE_CHANGE_POLL_ATTEMPTS * (PAGE_CHANGE_CLICK_RETRIES + 1))
        return page

    emit('正在读取当前宠物栏编号…')
    # Read first: do not click left when already on page 1 (wrapping may jump to last).
    image = capture()
    page = read_page_number(image, regions['pet_page_number'], ocr_engine)
    emit(f'当前宠物栏：{page}号；准备回到 1 号栏。')
    for _ in range(PAGE_LIMIT):
        if page == 1:
            break
        click('pet_page_left_arrow')
        updated = wait_for_page_change(page, arrow_region='pet_page_left_arrow')
        if updated >= page:
            raise RuntimeError(f'点击左箭头后页码没有减小（{page} → {updated}）。')
        page = updated
    else:
        raise RuntimeError('返回 1 号宠物栏时达到最大切换次数。')

    records = []
    seen_pages = set()
    for scan_index in range(PAGE_LIMIT):
        seen_pages.add(page)
        emit(f'{page}号栏编号已确认，等待列表刷新后识别上半区 pet_list…')
        upper_delay = initial_delay if scan_index == 0 else delay
        pets, text_seen = scan_pet_region(page, 'pet_list', rows=4, wait=upper_delay)
        if not text_seen:
            emit(f'{page}号栏上半区 pet_list 未识别到中文，扫描结束。')
            break
        for pet in pets:
            records.append({
                'id': uuid.uuid4().hex,
                'name': pet.name,
                'page': page,
                'x': pet.point[0],
                'y': pet.point[1],
                'viewport': 'top',
                'scan_order': len(records),
            })
        emit(f'{page}号栏上半区：识别 {len(pets)} 个宠物：' +
             '、'.join(pet.name for pet in pets))

        # Scroll down to the bottom for the final rows. Changing pages resets
        # the list to its top automatically, so no explicit scroll-up is needed.
        LOGGER.info('page %s region=pet_list OCR complete chinese=%s pets=%s; scrolling down next',
                    page, text_seen, len(pets))
        scroll_pet_list()
        emit(f'{page}号栏已发出向下滚动，等待列表稳定后识别下半区 pet_list_bottom_rows…')
        bottom_pets, bottom_text_seen = scan_pet_region(page, 'pet_list_bottom_rows', rows=2, wait=scroll_delay)
        if not bottom_text_seen:
            emit(f'{page}号栏下半区 pet_list_bottom_rows 未识别到中文，扫描结束。')
            break
        for pet in bottom_pets:
            records.append({
                'id': uuid.uuid4().hex,
                'name': pet.name,
                'page': page,
                'x': pet.point[0],
                'y': pet.point[1],
                'viewport': 'bottom',
                'scan_order': len(records),
            })
        emit(f'{page}号栏下方两行：识别 {len(bottom_pets)} 个宠物：' +
             '、'.join(pet.name for pet in bottom_pets))

        click('pet_page_arrow')
        next_page = wait_for_page_change(page)
        if next_page == page:
            # A non-changing page number is a safe endpoint; do not OCR the old page as new data.
            emit(f'点击右箭头后仍为 {page}号栏，已到最后一栏。')
            break
        if next_page in seen_pages:
            raise RuntimeError(f'右箭头将宠物栏切换到已扫描的 {next_page} 号栏。')
        page = next_page
    else:
        raise RuntimeError(f'扫描达到上限 {PAGE_LIMIT} 页。')

    if not records:
        raise RuntimeError('没有扫描到任何宠物记录；未保存初始化状态。')
    save_index(index_path, title, size, records)
    emit(f'初始化扫描完成：暂存 {len(records)} 条宠物位置记录，等待名称确认后登记任务。')
    return records


def load_index(path=INDEX_PATH):
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if data.get('schema_version') != 1 or data.get('initialized') is not True:
        raise ValueError('宠物索引格式无效或尚未初始化。')
    records = data.get('records')
    if not isinstance(records, list) or not records:
        raise ValueError('宠物索引没有扫描记录。')
    for order, record in enumerate(records):
        if record.get('scan_order') != order or not record.get('name'):
            raise ValueError('宠物索引扫描顺序或名称无效。')
        if any(type(record.get(field)) is not int for field in ('page', 'x', 'y')):
            raise ValueError('宠物栏号或屏幕坐标无效。')
    return data


def find_similar_names(records):
    """Keep related names together, starting with the closest pairs."""
    names = dict.fromkeys(select_pets.normalize(record['name']) for record in records)
    matches = []
    for first, second in combinations(names, 2):
        distance = _similar_name_distance(first, second)
        if distance is not None:
            matches.append((distance, first, second))
    matches.sort(key=lambda match: match[0])

    neighbors = {}
    for _, first, second in matches:
        neighbors.setdefault(first, []).append(second)
        neighbors.setdefault(second, []).append(first)

    ordered = []
    seen = set()
    for first in neighbors:
        pending = [first]
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            ordered.append(name)
            pending.extend(reversed(neighbors[name]))
    return ordered


def _similar_name_distance(first, second):
    if len(first) == len(second):
        if (len(first) == 3 and first[0] == second[0]
                and first[1] == first[2] and second[1] == second[2]
                and first[1] != second[1]
                and all(select_pets.CHINESE.fullmatch(char) for char in (first[0], first[1], second[1]))):
            return 2
        differences = [(a, b) for a, b in zip(first, second) if a != b]
        if len(differences) == 1 and all(select_pets.CHINESE.fullmatch(char) for char in differences[0]):
            return 1
        return None

    shorter, longer = sorted((first, second), key=len)
    if len(longer) == len(shorter) + 1 and any(
        select_pets.CHINESE.fullmatch(char) and longer[:index] + longer[index + 1:] == shorter
        for index, char in enumerate(longer)
    ):
        return 1
    return None


def rename_index_task(old_name: str, new_name: str, path=INDEX_PATH):
    """Rename task labels in the scan index while leaving IDs, page and coordinates intact."""
    data = load_index(path)
    old_key = select_pets.normalize(old_name)
    new_key = select_pets.normalize(new_name)
    for record in data['records']:
        if select_pets.normalize(record['name']) == old_key:
            record['name'] = new_key
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)


def delete_index_tasks(names, path=INDEX_PATH):
    """Remove selected pet names from the scan index and renumber its records."""
    if not path.exists():
        return 0
    deleted_names = {select_pets.normalize(name) for name in names}
    data = load_index(path)
    records = [record for record in data['records']
               if select_pets.normalize(record['name']) not in deleted_names]
    removed = len(data['records']) - len(records)
    if not removed:
        return 0
    if not records:
        path.unlink()
        return removed
    for order, record in enumerate(records):
        record['scan_order'] = order
    data['records'] = records
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)
    return removed


def main():
    calibration.enable_dpi_awareness()
    parser = argparse.ArgumentParser()
    parser.add_argument('--regions', type=Path, default=calibration.CONFIG_PATH)
    parser.add_argument('--page-switch-delay', '--delay', dest='page_switch_delay', type=float, default=1.2)
    parser.add_argument('--scroll-delay', type=float, default=DEFAULT_SCROLL_DELAY)
    parser.add_argument('--page-turn-interval', type=float, default=select_pets.DEFAULT_PAGE_TURN_INTERVAL)
    parser.add_argument('--initial-delay', type=float, default=DEFAULT_INITIAL_DELAY)
    parser.add_argument('--window-title')
    parser.add_argument('--debug', action='store_true')
    args = parser.parse_args()
    if args.debug:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            filename=LOG_PATH, filemode='a', level=logging.INFO,
            format='%(asctime)s %(levelname)s %(message)s', encoding='utf-8',
        )
    logger = LOGGER
    logger.info('========== 初始化开始 =========')
    logger.info('python=%s args=%s', sys.executable, vars(args))

    def emit(message):
        logger.info('%s', message)
        print(message, flush=True)

    try:
        title, calibration_size, raw_regions = select_pets.load_config(args.regions)
        logger.info('regions=%s calibration_size=%s', args.regions, calibration_size)
        target_title = args.window_title or title
        selected = next(((handle, window_title) for handle, window_title in calibration.list_windows()
                         if window_title == target_title), None)
        if selected is None or target_title != title:
            raise RuntimeError(f'找不到与区域标定「{title}」匹配的游戏窗口。')
        hwnd = selected[0]
        regions = dict(raw_regions)
        logger.info('selected hwnd=%s title=%s', hwnd, target_title)
        emit('正在尝试激活游戏窗口；若失败，请点击游戏窗口。等待最多 60 秒…')
        deadline = time.monotonic() + 60
        while calibration.foreground_window() != hwnd and time.monotonic() < deadline:
            calibration.activate_window(hwnd)
            if calibration.foreground_window() != hwnd:
                time.sleep(1)
        if calibration.foreground_window() != hwnd:
            raise RuntimeError('60 秒内无法激活游戏窗口。请检查窗口是否最小化、被系统/UAC阻止或被独占全屏占用。')
        emit('游戏窗口已激活，正在检查分辨率与 OCR 环境…')
        ocr_engine = select_pets.get_ocr_engine()
        logger.info('ocr_engine=CnOCR')
        logger.info('initialized index currently exists=%s', INDEX_PATH.exists())
        size = calibration.validate_resolution(calibration.client_size(hwnd))
        logger.info(
            'game client resolution=%s; scaling calibration regions from %s',
            size, calibration_size,
        )
        emit(
            f'检测到游戏客户区分辨率 {size[0]}×{size[1]}，'
            f'正在按 {calibration_size[0]}×{calibration_size[1]} 标定尺寸比例调整扫描区域…'
        )
        index = initialize(
            hwnd, title, size, raw_regions, ocr_engine, args.page_switch_delay,
            emit=emit, region_size=calibration_size,
            scroll_delay=args.scroll_delay, initial_delay=args.initial_delay,
            page_turn_interval=args.page_turn_interval,
            debug=args.debug,
        )
        emit(f'已扫描 {len(index)} 个宠物实例。')
        logger.info('初始化成功 records=%s', len(index))
        return 0
    except (OSError, RuntimeError, ValueError, KeyError, TypeError,
            select_pets.subprocess.SubprocessError, pag.FailSafeException,
            KeyboardInterrupt) as error:
        logger.exception('初始化失败')
        print(f'初始化失败：{error or "用户中断"}', file=sys.stderr, flush=True)
        return 1
    except Exception:
        logger.exception('初始化遇到未处理异常')
        traceback_text = traceback.format_exc()
        print(f'初始化发生未处理异常：\n{traceback_text}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())