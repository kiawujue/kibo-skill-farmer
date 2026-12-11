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

import pydirectinput as pyinput
from PIL import Image, ImageOps

import ocr_region_check as calibration
from ocr_config import DEFAULT_PET_NAME_CONFIDENCE, load_pet_name_confidence
import select_pets


INDEX_PATH = calibration.OUT_DIR / 'pet_index.json'
LOG_PATH = calibration.ROOT / 'ocr_debug' / 'initialization.log'
LOGGER = logging.getLogger('pet_initializer')
PAGE_LIMIT = 200
DEFAULT_RECOGNITION_DELAY = 0.8
DEFAULT_WINDOW_ACTIVATION_DELAY = 1.0


def read_page_number(image: Image.Image, box, ocr_engine, debug_dir: Path | None = None) -> int:
    x, y, right, bottom = box
    crop = image.crop((x, y, right, bottom)).convert('L')
    if debug_dir is not None:
        debug_dir.mkdir(parents=True, exist_ok=True)
        crop.save(debug_dir / 'page_number_raw.png')
        ImageOps.autocontrast(crop).save(debug_dir / 'page_number_autocontrast.png')
        enlarged = ImageOps.autocontrast(crop).resize(
            (max(1, crop.width * 4), max(1, crop.height * 4)), Image.Resampling.LANCZOS)
        ImageOps.expand(enlarged, border=8, fill=255).convert('RGB').save(
            debug_dir / 'page_number_ocr_input.png')
        LOGGER.info('宠物栏编号截图已保存：%s', debug_dir.resolve())
    results = []
    for candidate in (crop, ImageOps.autocontrast(crop)):
        result = select_pets.ocr_text(candidate, ocr_engine)
        text = re.sub(r'[^0-9０-９]', '', result.get('text', ''))
        results.append(text)
        digits = re.search(r'\d+', text)
        if not digits:
            digits = re.search(r'[０-９]+', text)
        if digits:
            page = int(digits.group().translate(str.maketrans('０１２３４５６７８９', '0123456789')))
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
        'scan_includes_empty_slots': True,
        'records': records,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)


def initialize(hwnd, title, size, regions, ocr_engine, recognition_delay=DEFAULT_RECOGNITION_DELAY,
               index_path=INDEX_PATH, emit=print, sleep=time.sleep,
               region_size=calibration.REFERENCE_SIZE, *,
               page_turn_interval=select_pets.DEFAULT_PAGE_TURN_INTERVAL, debug=False,
               pet_scroll_duration=select_pets.DEFAULT_PET_SCROLL_DURATION,
               min_confidence=DEFAULT_PET_NAME_CONFIDENCE):
    """Scan pages in UI order; stop when either visible upper/list or bottom is empty."""
    slice_dirs = ({'top': LOG_PATH.parent / 'top', 'bottom': LOG_PATH.parent / 'bottom'}
                  if debug else {})
    if debug:
        for directory in slice_dirs.values():
            directory.mkdir(parents=True, exist_ok=True)
            for old_slice in directory.glob('page_*_attempt_*_r*_c*.png'):
                old_slice.unlink()
    size = calibration.validate_resolution(tuple(size))
    regions = calibration.scale_regions(regions, region_size, size)
    missing_rows = [f'pet_row_{row}' for row in range(1, 7)
                    if f'pet_row_{row}' not in regions]
    if missing_rows:
        raise ValueError('缺少 6 个宠物行选区，请重新标定：' + '、'.join(missing_rows))
    if not math.isfinite(recognition_delay) or recognition_delay < 0:
        raise ValueError('识别延迟必须为非负的有限秒数。')
    if not math.isfinite(page_turn_interval) or page_turn_interval < 0:
        raise ValueError('翻页间隔必须为非负的有限秒数。')
    if not math.isfinite(pet_scroll_duration) or not 0 <= pet_scroll_duration <= 10:
        raise ValueError('滚轮时间必须在 0 到 10 秒之间。')
    LOGGER.info('初始化翻页间隔（秒）=%s；统一识别延迟（秒）=%s',
                page_turn_interval, recognition_delay)
    LOGGER.info('宠物名称最低置信度=%s', min_confidence)

    def ensure_game():
        if calibration.foreground_window() != hwnd:
            raise RuntimeError('游戏窗口离开前台，初始化已停止。')
        if calibration.client_size(hwnd) != size:
            raise RuntimeError('游戏客户区尺寸改变，初始化已停止。')

    page_marker = None

    def click(region):
        nonlocal page_marker
        ensure_game()
        if region in ('pet_page_arrow', 'pet_page_left_arrow'):
            before = capture()
            page_box = regions['pet_page_number']
            page_marker = before.crop(page_box).convert('L').tobytes()
        client_point = select_pets.center(regions[region])
        screen_point = select_pets.client_to_screen(hwnd, client_point)
        pyinput.click(*screen_point, _pause=False)
        LOGGER.info('left click sent region=%s client=%s screen=%s', region, client_point, screen_point)

    def capture():
        ensure_game()
        image = calibration.capture_visible_client(hwnd)
        if image.size != size:
            raise RuntimeError(
                f'游戏截图尺寸 {image.width}×{image.height} 改变；'
                f'预期 {size[0]}×{size[1]}，初始化已停止。'
            )
        return image

    def scan_pet_rows(page, first_row, last_row, viewport):
        """Capture a viewport and recognize each separately calibrated name row."""
        sleep(recognition_delay)
        image = capture()
        all_pets, chinese_seen = [], False
        for row_number in range(first_row, last_row + 1):
            region = f'pet_row_{row_number}'
            box = regions[region]
            on_label = None
            if debug:
                slice_dir = slice_dirs[viewport]
                LOGGER.info('page %s region=%s OCR start box=%s slices=%s',
                            page, region, box, slice_dir)

                def save_label(label, result, row=row_number, directory=slice_dir):
                    filename = f'page_{page:03d}_attempt_01_r{row:02d}_c{result["column"]:02d}.png'
                    label.save(directory / filename)
                    LOGGER.info('page %s region=%s row=%s column=%s raw_text=%r score=%.4f '
                                'accepted_name=%r rejection_reason=%s slice=%s',
                                page, region, row, result['column'], result['raw_text'],
                                result['score'], result['accepted_name'],
                                result['rejection_reason'], filename)
                on_label = save_label
            pets, row_seen = select_pets.read_pet_line(
                image, box, ocr_engine, on_label=on_label, row_number=row_number,
                min_confidence=min_confidence)
            all_pets.extend(pets)
            chinese_seen |= row_seen
        return all_pets, chinese_seen

    def scroll_pet_list():
        """Scroll the pet list directly to its lower region."""
        ensure_game()
        point = select_pets.client_to_screen(hwnd, select_pets.center(regions['pet_row_1']))
        pyinput.moveTo(*point, _pause=False)
        actual = tuple(pyinput.position())
        LOGGER.info('mouse move for scroll requested=%s actual=%s', point, actual)
        if max(abs(actual[i] - point[i]) for i in range(2)) > 5:
            raise RuntimeError(
                f'鼠标未移动到宠物列表中心：要求屏幕坐标 {point}，实际光标位置 {actual}。'
            )
        ensure_game()
        select_pets.scroll_pet_list(pyinput.scroll, pet_scroll_duration, sleep=sleep)

    def wait_for_page_change(page, arrow_region='pet_page_arrow'):
        """Allow the game animation to finish before retrying an unconfirmed click."""
        nonlocal page_marker
        if page_turn_interval:
            sleep(page_turn_interval)
        image = capture()
        page_box = regions['pet_page_number']
        current_marker = image.crop(page_box).convert('L').tobytes()
        if page_marker is None or current_marker != page_marker:
            emit(f'已确认切换离开 {page} 号宠物栏，继续扫描。')
            page_marker = current_marker
            return page + (-1 if arrow_region == 'pet_page_left_arrow' else 1)
        LOGGER.warning('page %s did not change after click on %s', page, arrow_region)
        return page

    emit('等待识别延迟后读取当前宠物栏编号…')
    # Read first: do not click left when already on page 1 (wrapping may jump to last).
    sleep(recognition_delay)
    image = capture()
    page = read_page_number(
        image, regions['pet_page_number'], ocr_engine,
        debug_dir=LOG_PATH.parent if debug else None,
    )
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

    def append_grid_records(page_number, pets, first_row, last_row, viewport):
        names = {(pet.row, pet.column): pet.name for pet in pets}
        for row in range(first_row, last_row + 1):
            for column in range(1, select_pets.COLUMNS + 1):
                records.append({
                    'id': uuid.uuid4().hex,
                    'name': names.get((row, column), ''),
                    'page': page_number,
                    'row': row,
                    'column': column,
                    'viewport': viewport,
                    'scan_order': len(records),
                })

    for scan_index in range(PAGE_LIMIT):
        seen_pages.add(page)
        emit(f'{page}号栏编号已确认，等待列表刷新后识别 1 至 4 行…')
        pets, text_seen = scan_pet_rows(page, 1, 4, 'top')
        if not pets:
            emit(f'{page}号栏上半区未识别到有效宠物（OCR中文={text_seen}），扫描结束。')
            break
        append_grid_records(page, pets, 1, 4, 'top')
        emit(f'{page}号栏上半区：识别 {len(pets)} 个宠物：' +
             '、'.join(pet.name for pet in pets))

        # Scroll down for rows 5-6. Changing pages resets the list to its top.
        LOGGER.info('page %s rows 1-4 OCR complete chinese=%s pets=%s; scrolling down next',
                    page, text_seen, len(pets))
        scroll_pet_list()
        emit(f'{page}号栏已发出向下滚动，等待列表稳定后识别第 5 至 6 行…')
        bottom_pets, bottom_text_seen = scan_pet_rows(page, 5, 6, 'bottom')
        append_grid_records(page, bottom_pets, 5, 6, 'bottom')
        if not bottom_pets:
            emit(f'{page}号栏下半区未识别到有效宠物（OCR中文={bottom_text_seen}），扫描结束。')
            break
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

    if not any(record['name'] for record in records):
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
    allowed_rows = {'top': range(1, 5), 'bottom': range(5, 7)}
    for order, record in enumerate(records):
        if record.get('scan_order') != order or not isinstance(record.get('name'), str):
            raise ValueError('宠物索引扫描顺序或名称无效。')
        if type(record.get('page')) is not int or record['page'] < 1:
            raise ValueError('宠物栏号无效。')
        if 'row' not in record and 'column' not in record and type(record.get('x')) is int and type(record.get('y')) is int:
            continue  # Read existing coordinate-based indices until a fresh initialization.
        if any(type(record.get(field)) is not int for field in ('row', 'column')):
            raise ValueError('宠物行号或列号无效。')
        viewport = record.get('viewport', 'top')
        row = record['row']
        # Older indexes stored bottom rows relative to the scrolled viewport.
        if viewport == 'bottom' and row in (1, 2):
            row += 4
        if (not isinstance(viewport, str) or row not in allowed_rows.get(viewport, ())
                or not 1 <= record['column'] <= select_pets.COLUMNS):
            raise ValueError('宠物行号或列号超出有效范围。')
        record['row'] = row
    return data


def find_similar_names(records):
    """Keep related names together, starting with the closest pairs."""
    names = dict.fromkeys(
        name for record in records
        if (name := select_pets.normalize(record.get('name', '')))
    )
    matches = []
    for first, second in combinations(names, 2):
        distance = _similar_name_distance(first, second)
        if distance is not None:
            matches.append((distance, first, second))
    matches.sort(key=lambda match: match[0])

    return list(dict.fromkeys(name for _, first, second in matches for name in (first, second)))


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
    parser.add_argument('--page-turn-interval', type=float, default=select_pets.DEFAULT_PAGE_TURN_INTERVAL)
    parser.add_argument('--pet-scroll-duration', type=float,
                        default=select_pets.DEFAULT_PET_SCROLL_DURATION)
    parser.add_argument('--recognition-delay', type=float, default=DEFAULT_RECOGNITION_DELAY)
    parser.add_argument('--window-activation-delay', type=float, default=DEFAULT_WINDOW_ACTIVATION_DELAY)
    parser.add_argument('--window-title')
    parser.add_argument('--debug', action='store_true')
    args = parser.parse_args()
    if args.debug:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            filename=LOG_PATH, filemode='w', level=logging.INFO,
            format='%(asctime)s %(levelname)s %(message)s', encoding='utf-8',
            force=True,
        )
    logger = LOGGER
    logger.info('========== 初始化开始 =========')
    logger.info('python=%s args=%s', sys.executable, vars(args))

    def emit(message):
        logger.info('%s', message)
        print(message, flush=True)

    try:
        if any(not math.isfinite(value) or value < 0 for value in (
            args.window_activation_delay, args.page_turn_interval, args.recognition_delay,
        )):
            raise ValueError(select_pets.DELAY_VALIDATION_MESSAGE)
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
        emit('正在激活游戏窗口…')
        calibration.activate_window(hwnd)
        if args.window_activation_delay:
            time.sleep(args.window_activation_delay)
        if calibration.foreground_window() != hwnd:
            raise RuntimeError('游戏窗口激活失败，请确认窗口未最小化且可置前。')
        emit('游戏窗口已激活，正在检查分辨率与 OCR 环境…')
        min_confidence = load_pet_name_confidence()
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
            hwnd, title, size, raw_regions, ocr_engine,
            emit=emit, region_size=calibration_size,
            recognition_delay=args.recognition_delay,
            min_confidence=min_confidence,
            page_turn_interval=args.page_turn_interval,
            pet_scroll_duration=args.pet_scroll_duration,
            debug=args.debug,
        )
        emit(f'已识别 {sum(bool(record["name"]) for record in index)} 个宠物，共扫描 {len(index)} 格。')
        logger.info('初始化成功 records=%s', len(index))
        return 0
    except (OSError, RuntimeError, ValueError, KeyError, TypeError,
            select_pets.subprocess.SubprocessError, pyinput.FailSafeException,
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