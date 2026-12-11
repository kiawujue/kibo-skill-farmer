"""Desktop task manager for pet skill-count tasks."""

from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
import uuid
from pathlib import Path
from tkinter import messagebox, ttk

import select_pets
import ocr_config
import ocr_region_check as calibration
import pet_initializer


PROGRESS_PATH = select_pets.PROGRESS_PATH
RUNNER_PATH = Path(__file__).resolve().with_name('select_pets.py')
INITIALIZATION_LOG_PATH = calibration.ROOT / 'ocr_debug' / 'initialization.log'
DEFAULT_STOP_HOTKEY = 'Ctrl+Alt+F12'
EMPTY_NAME = '(空)'
MAX_HOUSE = 20
GRID_ROWS = 6
GRID_COLUMNS = 5


def _record_location(record):
    if record is None:
        return None
    row = record.get('row')
    if row is None:
        return None
    return record.get('page'), row, record.get('column')


def _location_text(location):
    if location is None:
        return '未设定'
    return f'{location[0]}号{location[1]}行{location[2]}列'


def _format_location_input(location):
    return ','.join(str(value) for value in location)


def _preview_records(data):
    records = [dict(record) for record in data['records']]
    if data.get('scan_includes_empty_slots'):
        return records
    positions = _position_map(records)
    for house in sorted({location[0] for location in positions}):
        for row in range(1, GRID_ROWS + 1):
            for column in range(1, GRID_COLUMNS + 1):
                if (house, row, column) in positions:
                    continue
                records.append({'id': uuid.uuid4().hex, 'name': '', 'page': house,
                                'row': row, 'column': column,
                                'viewport': 'top' if row <= 4 else 'bottom',
                                'scan_order': len(records)})
    return records


def _first_named_records(records):
    seen_names = set()
    unique = []
    for record in records:
        name = select_pets.normalize(record['name'])
        if name and name in seen_names:
            continue
        if name:
            seen_names.add(name)
        unique.append(dict(record, name=name))
    return unique


def _position_map(records):
    return {_record_location(record): record for record in records if _record_location(record)}
_HOTKEY_MODIFIERS = {
    'ctrl': (0x11,),
    'alt': (0x12,),
    'shift': (0x10,),
    'win': (0x5B, 0x5C),
}
_HOTKEY_KEYS = {
    'escape': 0x1B, 'esc': 0x1B, 'space': 0x20, 'tab': 0x09,
    'enter': 0x0D, 'backspace': 0x08, 'delete': 0x2E, 'insert': 0x2D,
    'home': 0x24, 'end': 0x23, 'pageup': 0x21, 'pagedown': 0x22,
    'up': 0x26, 'down': 0x28, 'left': 0x25, 'right': 0x27,
}


def _parse_hotkey(shortcut):
    """Parse a global shortcut such as Ctrl+Alt+F12 into modifiers and a VK."""
    if not isinstance(shortcut, str):
        raise ValueError('快捷键必须是 Ctrl+Alt+F12 这样的组合键。')
    parts = [part.strip().casefold() for part in shortcut.split('+')]
    if len(parts) < 2 or any(not part for part in parts):
        raise ValueError('快捷键必须包含至少一个修饰键和一个主键，例如 Ctrl+Alt+F12。')
    aliases = {'control': 'ctrl', 'windows': 'win', 'cmd': 'win'}
    parts = [aliases.get(part, part) for part in parts]
    modifiers = parts[:-1]
    if any(modifier not in _HOTKEY_MODIFIERS for modifier in modifiers):
        raise ValueError('修饰键仅支持 Ctrl、Alt、Shift 和 Win。')
    if len(set(modifiers)) != len(modifiers):
        raise ValueError('快捷键中不能重复填写修饰键。')

    key = parts[-1]
    if len(key) == 1 and key.isascii() and key.isalnum():
        key_code = ord(key.upper())
    elif key.startswith('f') and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        key_code = 0x6F + int(key[1:])
    else:
        key_code = _HOTKEY_KEYS.get(key)
    if key_code is None:
        raise ValueError('主键请使用字母、数字、F1-F24、Esc、Space、方向键等常用按键。')
    return tuple(modifiers), key_code


def _hotkey_is_pressed(shortcut, key_state):
    """Return whether all modifiers and the main key are currently held."""
    modifiers, key_code = _parse_hotkey(shortcut)
    for modifier in modifiers:
        codes = _HOTKEY_MODIFIERS[modifier]
        if not any(key_state(code) & 0x8000 for code in codes):
            return False
    return bool(key_state(key_code) & 0x8000)


def _preview_rect_edges(rect):
    """Return integer (left, top, right, bottom) from supported config formats."""
    if isinstance(rect, dict):
        left, top = rect['left'], rect['top']
        if 'width' in rect and 'height' in rect:
            right = float(left) + float(rect['width'])
            bottom = float(top) + float(rect['height'])
        else:
            right, bottom = rect['right'], rect['bottom']
        values = (left, top, right, bottom)
    elif isinstance(rect, (tuple, list)) and len(rect) == 4:
        values = rect
    else:
        raise ValueError('区域坐标不是有效的四边矩形')
    edges = tuple(int(round(float(value))) for value in values)
    left, top, right, bottom = edges
    if right <= left or bottom <= top:
        raise ValueError('区域宽高必须大于零')
    return edges


def _scale_rect(rect, source_size, target_size):
    """Scale a preview-format or client-space rectangle between 16:9 sizes."""
    edges = _preview_rect_edges(rect)
    return calibration.scale_regions({'region': edges}, source_size, target_size)['region']


def _rect_dict(edges):
    left, top, right, bottom = _preview_rect_edges(edges)
    return {'left': left, 'top': top, 'width': right - left, 'height': bottom - top}


def _visible_similar_names(names, existing_names, hide_existing):
    """Filter names already present in the task-progress database when requested."""
    if not hide_existing:
        return list(names)
    existing = {select_pets.normalize(name) for name in existing_names}
    return [name for name in names if select_pets.normalize(name) not in existing]


class TaskManager:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title('自动刷图鉴奇波特技')
        height = min(860, self.root.winfo_screenheight() - 90)
        self.root.geometry(f'880x{max(650, height)}')
        self.root.minsize(760, 600)
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.progress: dict[str, int] = {}
        self.editing_name: str | None = None
        self.editing_names: list[str] = []
        self.editing_location = None
        self.editing_slot = False
        self._suspend_editor_events = False
        self.loaded_ok = False
        self.processes: list[tuple[int, str]] = []
        self.process: subprocess.Popen | None = None
        self._stop_hotkey_was_pressed = False
        self._stop_requested = False
        self._forced_stop_requested = False
        self.messages: queue.Queue = queue.Queue()
        self.name_var = tk.StringVar()
        self.count_var = tk.StringVar(value='0')
        self.house_var = tk.StringVar(value='')
        self.row_var = tk.StringVar(value='')
        self.column_var = tk.StringVar(value='')
        self.search_var = tk.StringVar()
        self.sort_var = tk.StringVar(value='初始化顺序')
        self.descending_var = tk.BooleanVar(value=False)
        self.hide_completed_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value='就绪')
        self.smart_match_var = tk.BooleanVar(value=False)
        self.settings = self.load_settings()
        self.index_valid = False
        self._build_ui()
        self._load_tasks()
        self.refresh_processes()
        self.root.after(300, self.poll_messages)
        self.root.after(50, self.poll_stop_hotkey)

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill='both', expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(3, weight=1)

        game_frame = ttk.LabelFrame(outer, text='游戏进程 / 窗口', padding=10)
        game_frame.grid(row=0, column=0, sticky='ew', pady=(0, 10))
        game_frame.columnconfigure(0, weight=1)
        self.window_combo = ttk.Combobox(game_frame, state='readonly')
        self.window_combo.grid(row=0, column=0, sticky='ew', padx=(0, 8))
        self.window_combo.bind('<<ComboboxSelected>>', lambda _event: self.check_initialized())
        ttk.Button(game_frame, text='刷新', command=self.refresh_processes).grid(row=0, column=1)

        create_frame = ttk.LabelFrame(outer, text='创建任务', padding=10)
        self.create_frame = create_frame
        create_frame.grid(row=1, column=0, sticky='ew', pady=(0, 10))
        ttk.Label(create_frame, text='宠物名称').grid(row=0, column=0, sticky='w', padx=(0, 8), pady=4)
        name_entry = ttk.Entry(create_frame, textvariable=self.name_var)
        self.name_entry = name_entry
        name_entry.grid(row=0, column=1, sticky='ew', pady=4)
        ttk.Label(create_frame, text='任务进度').grid(row=1, column=0, sticky='w', padx=(0, 8), pady=4)
        count_entry = ttk.Entry(create_frame, textvariable=self.count_var, width=8)
        self.count_entry = count_entry
        count_entry.grid(row=1, column=1, sticky='w', pady=4)
        self.count_suffix_label = ttk.Label(create_frame, text='次')
        self.count_suffix_label.grid(row=1, column=1, sticky='w', padx=(76, 0), pady=4)
        self.multi_edit_hint = ttk.Label(create_frame, text='')
        self.multi_edit_hint.grid(row=1, column=1, sticky='w', padx=(104, 0), pady=4)
        ttk.Label(create_frame, text='位置').grid(row=2, column=0, sticky='w', padx=(0, 8), pady=4)
        self.position_controls = ttk.Frame(create_frame)
        self.position_controls.grid(row=2, column=1, sticky='w', pady=4)
        self.house_combo = ttk.Combobox(self.position_controls, textvariable=self.house_var,
                                        values=('无', *range(1, MAX_HOUSE + 1)), width=4)
        self.house_combo.pack(side='left')
        ttk.Label(self.position_controls, text='号').pack(side='left')
        self.row_combo = ttk.Combobox(self.position_controls, textvariable=self.row_var,
                                      values=('无', *range(1, GRID_ROWS + 1)), width=3)
        self.row_combo.pack(side='left')
        ttk.Label(self.position_controls, text='行').pack(side='left')
        self.column_combo = ttk.Combobox(self.position_controls, textvariable=self.column_var,
                                         values=('无', *range(1, GRID_COLUMNS + 1)), width=3)
        self.column_combo.pack(side='left')
        ttk.Label(self.position_controls, text='列').pack(side='left')
        self.new_task_button = ttk.Button(
            create_frame, text='新建', command=self.create_task, state='disabled', width=9)
        self.new_task_button.grid(row=0, column=2, rowspan=3, padx=(12, 0), sticky='ns')
        name_entry.bind('<Return>', lambda _event: self.create_task())
        count_entry.bind('<Return>', lambda _event: self.create_task())
        self.name_var.trace_add('write', self.on_editor_changed)
        self.count_var.trace_add('write', self.on_editor_changed)
        for variable in (self.house_var, self.row_var, self.column_var):
            variable.trace_add('write', lambda *_args: self._update_new_task_button())

        controls = ttk.Frame(outer)
        controls.grid(row=2, column=0, sticky='ew', pady=(0, 6))
        controls.columnconfigure(1, weight=1)
        ttk.Label(controls, text='搜索').grid(row=0, column=0, padx=(0, 6))
        search = ttk.Entry(controls, textvariable=self.search_var, width=16)
        search.grid(row=0, column=1, sticky='ew', padx=(0, 6))
        self.search_var.trace_add('write', lambda *_args: self.refresh_tasks())
        ttk.Label(controls, text='排序').grid(row=0, column=2, padx=(0, 6))
        sort_combo = ttk.Combobox(controls, textvariable=self.sort_var, state='readonly',
                                  values=('初始化顺序', '宠物名称', '任务进度', '位置'), width=10)
        sort_combo.grid(row=0, column=3, padx=(0, 4))
        sort_combo.bind('<<ComboboxSelected>>', lambda _event: self.set_sort(self.sort_var.get()))
        self.hide_completed_check = ttk.Checkbutton(
            controls, text='隐藏完成', variable=self.hide_completed_var,
            command=self.refresh_tasks)
        self.hide_completed_check.grid(row=0, column=4, padx=(0, 4))
        self.descending_check = ttk.Checkbutton(controls, text='降序', variable=self.descending_var,
                                                command=self.refresh_tasks)
        self.descending_check.grid(row=0, column=5)

        list_frame = ttk.LabelFrame(outer, text='宠物任务', padding=8)
        list_frame.grid(row=3, column=0, sticky='nsew', pady=(0, 10))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(2, weight=1)
        self.count_suffix_label = ttk.Label(create_frame, text='次')
        self.count_suffix_label.grid(row=1, column=1, sticky='w', padx=(76, 0), pady=4)
        self.multi_edit_hint = ttk.Label(create_frame, text='')
        list_toolbar = ttk.Frame(list_frame)
        list_toolbar.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(0, 6))
        self.delete_tasks_button = ttk.Button(
            list_toolbar, text='删除所选宠物', command=self.delete_selected_tasks)
        self.delete_tasks_button.pack(side='right')
        self.tree = ttk.Treeview(list_frame, columns=('name', 'position', 'count'), show='headings',
                                 selectmode='extended', height=12)
        self.tree.heading('name', text='宠物名称', command=lambda: self.set_sort('宠物名称'))
        self.tree.heading('position', text='位置', command=lambda: self.set_sort('位置'))
        self.tree.heading('count', text='任务进度', command=lambda: self.set_sort('任务进度'))
        self.tree.column('name', anchor='w', width=250)
        self.tree.column('position', anchor='center', width=140)
        self.tree.column('count', anchor='center', width=100)
        scrollbar = ttk.Scrollbar(list_frame, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.grid(row=2, column=0, sticky='nsew')
        scrollbar.grid(row=2, column=1, sticky='ns')
        self.tree.bind('<<TreeviewSelect>>', self.on_task_selected)
        self.tree.bind('<Button-1>', self.on_tree_click, add='+')
        self.root.bind_all('<Button-1>', self.on_global_click, add='+')
        self.tree.bind('<MouseWheel>', self.on_mousewheel)
        self.tree.bind('<Button-4>', lambda _event: self.tree.yview_scroll(-1, 'units'))
        self.tree.bind('<Button-5>', lambda _event: self.tree.yview_scroll(1, 'units'))

        actions = ttk.Frame(outer)
        actions.grid(row=4, column=0, sticky='ew', pady=(0, 8))
        actions.columnconfigure(3, weight=1)
        self.initialize_button = ttk.Button(actions, text='初始化 ▾', command=self.open_initialization_menu)
        self.initialize_button.grid(row=0, column=0, padx=(0, 6))
        self.smart_button = ttk.Checkbutton(actions, text='智能匹配', variable=self.smart_match_var)
        self.smart_button.grid(row=0, column=1, padx=6)
        ttk.Button(actions, text='设置', command=self.open_settings).grid(row=0, column=2, padx=6)
        self.init_status_var = tk.StringVar(value='未初始化')
        ttk.Label(actions, textvariable=self.init_status_var).grid(row=0, column=3, sticky='e')

        bottom = ttk.Frame(outer)
        bottom.grid(row=5, column=0, sticky='ew')
        bottom.columnconfigure(0, weight=1)
        ttk.Label(bottom, textvariable=self.status_var).grid(row=0, column=0, sticky='w')
        self.start_button = ttk.Button(bottom, text='开始任务', command=self.start_task)
        self.start_button.grid(row=0, column=1, padx=(8, 0))
        self.start_button.configure(state='disabled')
        self.exit_button = ttk.Button(bottom, text='退出任务', command=self.stop_task, state='disabled')
        self.exit_button.grid(row=0, column=2, padx=(8, 0))
        self.set_sort(self.sort_var.get())
        self.check_initialized()

    def load_settings(self):
        path = calibration.ROOT / 'settings.json'
        defaults = {
            'recognition_delay': pet_initializer.DEFAULT_RECOGNITION_DELAY,
            'init_page_turn_interval': select_pets.DEFAULT_PAGE_TURN_INTERVAL,
            'page_turn_interval': select_pets.DEFAULT_PAGE_TURN_INTERVAL,
            'window_activation_delay': pet_initializer.DEFAULT_WINDOW_ACTIVATION_DELAY,
            'capture_settle_delay': calibration.DEFAULT_CAPTURE_SETTLE_DELAY,
            **select_pets.DEFAULT_CHALLENGE_DELAYS,
            'esc_retry_count': select_pets.DEFAULT_ESC_RETRY_COUNT,
            'image_match_confidence': select_pets.DEFAULT_IMAGE_MATCH_CONFIDENCE,
            'debug': False,
            'stop_hotkey': DEFAULT_STOP_HOTKEY,
        }
        if not path.exists():
            return defaults
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
            if not isinstance(data, dict):
                raise ValueError
            data.setdefault('init_page_turn_interval', data.get(
                'page_turn_interval', defaults['init_page_turn_interval']))
            if 'recognition_delay' not in data:
                legacy_recognition_delays = [
                    data[key] for key in ('initial_delay', 'page_switch_delay', 'scroll_delay')
                    if key in data
                ]
                data['recognition_delay'] = max(legacy_recognition_delays, default=defaults['recognition_delay'])
            image_match_confidence = float(data.get(
                'image_match_confidence', defaults['image_match_confidence']))
            if (not math.isfinite(image_match_confidence)
                    or not 0 <= image_match_confidence <= 1):
                raise ValueError
            delays = {
                key: float(data.get(key, defaults[key]))
                for key in defaults if key not in (
                    'stop_hotkey', 'debug', 'esc_retry_count', 'image_match_confidence')
            }
            if any(not select_pets.valid_delay(key, delay) for key, delay in delays.items()):
                raise ValueError
            esc_retry_count = data.get('esc_retry_count', defaults['esc_retry_count'])
            if type(esc_retry_count) is not int or esc_retry_count < 1:
                raise ValueError
            stop_hotkey = data.get('stop_hotkey', defaults['stop_hotkey'])
            _parse_hotkey(stop_hotkey)
            debug = data.get('debug', defaults['debug'])
            if not isinstance(debug, bool):
                raise ValueError
            return {
                **defaults, **delays, 'esc_retry_count': esc_retry_count,
                'debug': debug, 'stop_hotkey': stop_hotkey,
                'image_match_confidence': image_match_confidence,
            }
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return defaults

    def check_initialized(self):
        try:
            data = pet_initializer.load_index()
            selected = self.selected_window()
            self.index_valid = selected is not None and data['window']['title'] == selected[1]
            self.init_status_var.set(f"已初始化：{len(data['records'])} 条" if self.index_valid else '未初始化（当前窗口与索引不匹配）')
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            self.index_valid = False
            self.init_status_var.set('未初始化')
        self.start_button.configure(state='normal' if self.index_valid and not (self.process and self.process.poll() is None) else 'disabled')

    def open_settings(self):
        defaults = self.load_settings()
        for key, value in defaults.items():
            self.settings.setdefault(key, value)
        dialog = tk.Toplevel(self.root)
        dialog.title('设置')
        dialog.transient(self.root)
        width = min(1580, dialog.winfo_screenwidth() - 40)
        height = min(960, dialog.winfo_screenheight() - 90)
        dialog.geometry(f'{width}x{height}')
        dialog.minsize(min(900, width), min(600, height))
        shell = ttk.Frame(dialog)
        shell.pack(fill='both', expand=True)
        shell.rowconfigure(0, weight=1)
        shell.columnconfigure(0, weight=1)
        canvas = tk.Canvas(shell, highlightthickness=0)
        scrollbar = ttk.Scrollbar(shell, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.grid(row=0, column=0, sticky='nsew')
        scrollbar.grid(row=0, column=1, sticky='ns')
        footer = ttk.Frame(shell, padding=(16, 8))
        footer.grid(row=1, column=0, columnspan=2, sticky='ew')
        footer.columnconfigure(0, weight=1)
        frame = ttk.Frame(canvas, padding=16)
        frame.columnconfigure(3, weight=1)
        frame.rowconfigure(3, weight=1)
        frame_id = canvas.create_window((0, 0), window=frame, anchor='nw')
        frame.bind('<Configure>', lambda _event: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda event: canvas.itemconfigure(frame_id, width=event.width))
        region_dialog = tk.Toplevel(self.root)
        region_dialog.title('编辑识别区')
        region_dialog.transient(self.root)
        region_dialog.geometry('1080x720')
        region_dialog.minsize(900, 600)
        region_dialog.withdraw()
        initialization_fields = (
            ('window_activation_delay', '窗口激活等待', '请求置前后等待，初始化、挑战和截图共用'),
            ('init_page_turn_interval', '翻页间隔', '初始化时点击翻页箭头后等待此时间'),
            ('recognition_delay', '识别延迟', '每次识别前等待；上半区、滚动后的下半区共用'),
        )
        selection_fields = (
            ('page_turn_interval', '翻页等待', '任务选宠切换栏位时每次点击箭头后的等待'),
            ('pet_scroll_duration', '滚轮时间', '将 -10 的滚动量分散到此时长内完成，初始化和选宠共用'),
            ('selection_delay', '到页刷新等待', '确认目标小屋栏后，滚动或点击奇波前等待'),
            ('pet_scroll_down_delay', '下滚刷新等待', '滚到下半区后，点击奇波前等待'),
        )
        challenge_fields = (
            ('entry_delay', '入场等待', '关闭提示消失并按下 W 后，首次按 Shift 前等待'),
            ('forward_duration', '前进时长', '按住 W 的目标时长'),
            ('shift_tap_interval', 'Shift 双按间隔', '两次按 Shift 之间的等待'),
            ('slot_switch_delay', '切换等待', '开始连按 Q 后，以及按 2 和 3 后各等待一次'),
            ('q_repeat_interval', 'Q 连按间隔', '每次点按 Q 后，到下一次点按的等待'),
            ('interface_load_delay', '界面加载延迟', '按 Esc 或点击编队调整后，操作下一界面前等待'),
            ('esc_retry_interval', 'Esc 重试间隔', '每次按 Esc 后，等待并识别“重新挑战本间”前的间隔'),
            ('esc_retry_count', 'Esc 最大尝试次数', '确认识别到“重新挑战本间”前，最多发送 Esc 的次数'),
            ('ocr_poll_interval', '画面检查间隔', '检查挑战按钮出现或消失，以及检查槽位头像的间隔'),
            ('ocr_wait_timeout', '画面等待超时', '等待挑战按钮首次出现或槽位头像变化的时限'),
        )
        timing_frame = ttk.Frame(frame)
        timing_frame.grid(row=0, column=0, columnspan=4, sticky='ew')
        delay_vars = {}
        for column, (title, fields) in enumerate((
            ('初始化相关延迟', initialization_fields),
            ('选择奇波相关延迟', selection_fields),
            ('游戏中延迟', challenge_fields),
        )):
            timing_frame.columnconfigure(column, weight=1, uniform='timing')
            fields_frame = ttk.LabelFrame(timing_frame, text=f'{title}（秒）', padding=8)
            fields_frame.grid(row=0, column=column, sticky='nsew', padx=4)
            for row, (key, label, hint) in enumerate(fields):
                delay_vars[key] = tk.StringVar(value=str(self.settings[key]))
                ttk.Label(fields_frame, text=label).grid(row=row, column=0, sticky='w', padx=(0, 8), pady=3)
                ttk.Entry(fields_frame, textvariable=delay_vars[key], width=7).grid(row=row, column=1, sticky='w')
        hotkey_frame = ttk.Frame(frame)
        image_confidence_frame = ttk.Frame(frame)
        image_confidence_frame.grid(row=1, column=0, columnspan=4, sticky='w', pady=(4, 4))
        ttk.Label(image_confidence_frame, text='界面图片匹配置信度（0～1）').pack(side='left', padx=(0, 8))
        image_confidence_var = tk.StringVar(value=str(self.settings['image_match_confidence']))
        ttk.Entry(image_confidence_frame, textvariable=image_confidence_var, width=8).pack(side='left')

        hotkey_frame.grid(row=2, column=0, columnspan=4, sticky='w', pady=(4, 10))
        ttk.Label(hotkey_frame, text='强制停止快捷键').pack(side='left', padx=(0, 8))
        hotkey_var = tk.StringVar(value=self.settings['stop_hotkey'])
        ttk.Entry(hotkey_frame, textvariable=hotkey_var, width=18).pack(side='left')
        debug_var = tk.BooleanVar(value=self.settings['debug'])
        ttk.Checkbutton(hotkey_frame, text='debug（生成 OCR 日志和裁剪图片）',
                        variable=debug_var).pack(side='left', padx=(14, 0))

        confidence_var = self._build_ocr_model_picker(frame, dialog)

        ttk.Button(frame, text='编辑识别区…', command=lambda: (region_dialog.deiconify(), region_dialog.lift()),
        ).grid(row=4, column=0, columnspan=4, sticky='w', pady=(4, 6))

        editor_shell = ttk.Frame(region_dialog)
        editor_shell.pack(fill='both', expand=True)
        editor_scroll = ttk.Scrollbar(editor_shell, orient='vertical')
        editor_scroll.pack(side='right', fill='y')
        editor_canvas = tk.Canvas(editor_shell, highlightthickness=0, yscrollcommand=editor_scroll.set)
        editor_canvas.pack(side='left', fill='both', expand=True)
        editor_scroll.configure(command=editor_canvas.yview)
        editor_content = ttk.Frame(editor_canvas, padding=10)
        editor_content_id = editor_canvas.create_window((0, 0), window=editor_content, anchor='nw')
        editor_content.bind(
            '<Configure>',
            lambda _event: editor_canvas.configure(scrollregion=editor_canvas.bbox('all')),
        )
        editor_canvas.bind(
            '<Configure>',
            lambda event: editor_canvas.itemconfigure(
                editor_content_id, width=event.width,
                height=max(event.height, editor_content.winfo_reqheight()),
            ),
        )
        region_frame = ttk.LabelFrame(editor_content, text='游戏截图区域', padding=8)
        region_frame.grid(row=0, column=0, sticky='nsew')
        editor_content.columnconfigure(0, weight=1)
        editor_content.rowconfigure(0, weight=1)
        region_frame.columnconfigure(0, weight=0)
        region_frame.columnconfigure(1, weight=1)
        region_frame.rowconfigure(0, weight=1)
        region_frame.columnconfigure(0, weight=0)
        region_frame.columnconfigure(1, weight=1)
        region_frame.rowconfigure(0, weight=1)
        left_frame = ttk.Frame(region_frame)
        left_frame.grid(row=0, column=0, sticky='nsew')
        left_frame.columnconfigure(0, weight=1)
        screenshot_frame = ttk.Frame(region_frame)
        screenshot_frame.grid(row=0, column=1, sticky='nsew')
        screenshot_frame.columnconfigure(0, weight=1)
        screenshot_frame.rowconfigure(0, weight=1)
        screenshot = tk.Canvas(screenshot_frame, background='#55585e', highlightthickness=0,
                               width=620, height=480)
        screenshot.grid(row=0, column=0, sticky='nsew')
        preview_prompt = ttk.Label(
            screenshot_frame,
            text='点击“截取区域”后显示游戏截图及全部选框',
            anchor='w',
        )
        preview_prompt.grid(row=1, column=0, columnspan=3, sticky='ew', pady=(6, 0))
        preview_scroll = ttk.Scrollbar(screenshot_frame, orient='vertical', command=screenshot.yview)
        preview_scroll.grid(row=0, column=2, sticky='ns')
        screenshot.configure(yscrollcommand=preview_scroll.set)
        screenshot_image = {'photo': None, 'image': None, 'zoom': 1.0,
                            'display_size': (1, 1), 'start': None}
        operation_frame = ttk.Frame(screenshot_frame)
        operation_frame.grid(row=0, column=1, sticky='ns', padx=8)
        active_edit = {'key': None, 'original': None, 'rect': None}
        operation_buttons = {}
        for i, caption in enumerate(('保存', '取消', '撤回')):
            operation_buttons[caption] = ttk.Button(operation_frame, text=caption, state='disabled')
            operation_buttons[caption].grid(row=i, column=0, sticky='ew', pady=2)
        obsolete_region_names = ('pet_list', 'pet_list_bottom_rows')
        idle_preview_prompt = '点击左侧区域对应的“截取”开始框选。滚轮缩放，中键拖动。'
        rows = []
        try:
            _title, _size, current_regions = select_pets.load_config(
                calibration.CONFIG_PATH, target_size=calibration.REFERENCE_SIZE,
            )
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            current_regions = {}
        for name in obsolete_region_names:
            current_regions.pop(name, None)

        def region_label(name, rect):
            normalized = _rect_dict(rect)
            x, y, width, height = (normalized[key] for key in ('left', 'top', 'width', 'height'))
            return f'{name} [{x},{y},{width},{height}]'

        region_definitions = calibration.REGIONS + calibration.CHALLENGE_REGIONS
        region_display_names = {
            name: label.removeprefix('框选：').strip()
            for name, label in region_definitions
        }

        def refresh_region_rows():
            for child in left_frame.winfo_children():
                child.destroy()
            rows.clear()
            try:
                _title, _size, latest = select_pets.load_config(
                    calibration.CONFIG_PATH, target_size=calibration.REFERENCE_SIZE,
                )
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                latest = {}
            ttk.Button(left_frame, text='截取区域', command=capture_game).grid(
                row=0, column=0, columnspan=2, sticky='ew', pady=6)
            for row, (name, label) in enumerate(region_definitions, start=1):
                rect = latest.get(name)
                display = region_display_names[name]
                text = region_label(display, rect) if rect else f'{display}（未截取）'
                ttk.Label(left_frame, text=text).grid(row=row, column=0, sticky='w', padx=(0, 12), pady=3)
                button = ttk.Button(left_frame, text='截取', state='normal' if screenshot_image['image'] else 'disabled',
                                    command=lambda key=name, display=region_display_names[name]: recapture(key, display))
                button.grid(row=row, column=1, sticky='e', pady=3)
                rows.append((name, rect))

        def recapture(key, display):
            if screenshot_image['image'] is None:
                capture_game()
                return
            if active_edit['key'] is not None:
                messagebox.showinfo('编辑中', '请先保存或取消当前区域编辑。', parent=region_dialog)
                return
            original = _rect_dict(current_regions[key]) if key in current_regions else None
            initial_rect = None
            if original is not None:
                initial_rect = _rect_dict(_scale_rect(
                    original, calibration.REFERENCE_SIZE, screenshot_image['image'].size,
                ))
            active_edit.update(key=key, original=original, rect=initial_rect)
            for button in operation_buttons.values(): button.configure(state='normal')
            prompt = f'正在编辑：{display}。在截图上拖动框选，之后使用右侧操作按钮。'
            if original is None:
                prompt = f'正在新建：{display}。在截图上拖动框选区域。'
            preview_prompt.configure(text=prompt)
            draw_preview()

        def capture_game():
            selected = self.selected_window()
            if selected is None:
                messagebox.showwarning('未选择游戏', '请先在主窗口选择游戏窗口。', parent=dialog)
                return
            hwnd, title = selected
            try:
                image = calibration.capture_for_region_picker(
                    hwnd, region_dialog, activation_delay=self.settings['window_activation_delay'],
                    settle_delay=self.settings['capture_settle_delay'],
                )
            except (OSError, RuntimeError, ValueError) as error:
                messagebox.showerror('截图失败', str(error), parent=region_dialog)
                return
            calibration.OUT_DIR.mkdir(parents=True, exist_ok=True)
            image.save(calibration.OUT_DIR / 'region_capture_latest.png')
            screenshot_image.update(image=image, title=title, size=image.size, zoom=1.0, start=None)
            if active_edit['key'] is None:
                preview_prompt.configure(text=idle_preview_prompt)
            draw_preview()
            screenshot.xview_moveto(0)
            screenshot.yview_moveto(0)
            refresh_region_rows()

        def draw_preview():
            image = screenshot_image['image']
            if image is None: return
            preview = image.copy()
            from PIL import ImageDraw
            painter = ImageDraw.Draw(preview)

            def draw_region_label(rect, name, color):
                from PIL import ImageFont

                try:
                    font = ImageFont.truetype('C:/Windows/Fonts/msyh.ttc', 42)
                except OSError:
                    font = ImageFont.load_default(size=42)
                left, top, _, _ = rect
                label = region_display_names.get(name, name)
                text_box = painter.textbbox((0, 0), label, font=font, stroke_width=2)
                text_width = text_box[2] - text_box[0]
                text_height = text_box[3] - text_box[1]
                label_x = max(0, min(left, image.width - text_width - 12))
                label_y = max(0, top - text_height - 12)
                painter.rectangle(
                    (label_x, label_y, label_x + text_width + 12, label_y + text_height + 10),
                    fill='#101820', outline=color, width=2,
                )
                painter.text(
                    (label_x + 6, label_y + 3), label, font=font, fill='#ffff00',
                    stroke_width=2, stroke_fill='#000000',
                )
            key, rect = active_edit['key'], active_edit['rect']
            for name, saved_rect in current_regions.items():
                if name == key:
                    continue
                try:
                    left, top, right, bottom = _scale_rect(
                        saved_rect, calibration.REFERENCE_SIZE, image.size,
                    )
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                left = max(0, min(image.width - 1, left))
                top = max(0, min(image.height - 1, top))
                right = max(left + 1, min(image.width - 1, right))
                bottom = max(top + 1, min(image.height - 1, bottom))
                painter.rectangle((left, top, right, bottom), outline='#00e676', width=2)
            if key and rect:
                try:
                    x, y, right, bottom = _preview_rect_edges(rect)
                    x = max(0, min(image.width - 1, x))
                    y = max(0, min(image.height - 1, y))
                    right = max(x + 1, min(image.width - 1, right))
                    bottom = max(y + 1, min(image.height - 1, bottom))
                    painter.rectangle((x, y, right, bottom), outline='#ff3030', width=3)
                    draw_region_label((x, y, right, bottom), key, '#ff3030')
                except (KeyError, TypeError, ValueError, OverflowError):
                    pass
            viewport_width = max(1, screenshot.winfo_width() - 4)
            viewport_height = max(1, screenshot.winfo_height() - 4)
            fit = min(viewport_width / preview.width, viewport_height / preview.height)
            scale = fit * screenshot_image['zoom']
            display_size = (max(1, round(preview.width * scale)), max(1, round(preview.height * scale)))
            screenshot_image['display_size'] = display_size
            if display_size != preview.size:
                preview = preview.resize(display_size, calibration.Image.Resampling.LANCZOS)
            screenshot_image['photo'] = calibration.ImageTk.PhotoImage(preview)
            screenshot.delete('all')
            screenshot.create_image(0, 0, anchor='nw', image=screenshot_image['photo'])
            screenshot.configure(scrollregion=(0, 0, preview.width, preview.height))

        def zoom_preview(event):
            if screenshot_image['image'] is None or screenshot_image['start'] is not None or not event.delta:
                return 'break'
            old_zoom = screenshot_image['zoom']
            zoom = min(4.0, max(0.5, old_zoom * 1.2 ** (event.delta / 120)))
            if zoom == old_zoom:
                return 'break'
            old_width, old_height = screenshot_image['display_size']
            anchor_x = screenshot.canvasx(event.x) / old_width
            anchor_y = screenshot.canvasy(event.y) / old_height
            screenshot_image['zoom'] = zoom
            draw_preview()
            width, height = screenshot_image['display_size']
            screenshot.xview_moveto(anchor_x - event.x / width)
            screenshot.yview_moveto(anchor_y - event.y / height)
            return 'break'

        def preview_source_point(event):
            image = screenshot_image['image']
            width, height = screenshot_image['display_size']
            x = round(screenshot.canvasx(event.x) * image.width / width)
            y = round(screenshot.canvasy(event.y) * image.height / height)
            return max(0, min(image.width, x)), max(0, min(image.height, y))

        def preview_down(event):
            if active_edit['key'] is None or screenshot_image['image'] is None: return
            screenshot_image['start'] = preview_source_point(event)
            active_edit['rect'] = None

        def preview_drag(event):
            start = screenshot_image['start']
            if start is None: return
            x, y = preview_source_point(event)
            left, right = sorted((start[0], x)); top, bottom = sorted((start[1], y))
            if right-left >= 5 and bottom-top >= 5:
                active_edit['rect'] = {'left':left, 'top':top, 'width':right-left, 'height':bottom-top}
            draw_preview()

        screenshot.bind('<ButtonPress-1>', preview_down)
        screenshot.bind('<B1-Motion>', preview_drag)
        screenshot.bind('<ButtonRelease-1>', lambda _event: screenshot_image.update(start=None))
        screenshot.bind('<MouseWheel>', zoom_preview)
        screenshot.bind('<ButtonPress-2>', lambda event: screenshot.scan_mark(event.x, event.y))
        screenshot.bind('<B2-Motion>', lambda event: screenshot.scan_dragto(event.x, event.y, gain=1))
        screenshot.bind(
            '<Configure>',
            lambda _event: screenshot.after_idle(draw_preview)
            if screenshot_image['image'] is not None else None,
        )

        def finish_region_edit():
            key = active_edit['key']
            original = active_edit['original']
            if key is not None:
                if original is None:
                    current_regions.pop(key, None)
                else:
                    current_regions[key] = dict(original)
            active_edit.update(key=None, original=None, rect=None)
            preview_prompt.configure(text=idle_preview_prompt)
            for button in operation_buttons.values(): button.configure(state='disabled')
            refresh_region_rows()
            draw_preview()

        def save_edit():
            key = active_edit['key']
            rect = active_edit['rect']
            if key is None or rect is None:
                messagebox.showwarning('没有选区', '请先在截图上拖动框选区域。', parent=region_dialog)
                return
            try:
                saved_rect = save_region_config(
                    screenshot_image['title'], screenshot_image['size'], key, rect,
                )
                current_regions[key] = saved_rect
                self.check_initialized()
                self.status_var.set(f'已更新截图区域：{region_display_names[key]}。')
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
                messagebox.showerror('保存区域失败', str(error), parent=region_dialog)
                return
            active_edit['original'] = dict(saved_rect)
            finish_region_edit()

        def cancel_edit():
            finish_region_edit()

        def undo_edit():
            key = active_edit['key']
            if key is None: return
            previous = active_edit['original']
            if previous is None:
                current_regions.pop(key, None)
                active_edit['rect'] = None
            else:
                current_regions[key] = dict(previous)
                active_edit['rect'] = _rect_dict(_scale_rect(
                    previous, calibration.REFERENCE_SIZE, screenshot_image['image'].size,
                ))
            draw_preview()
            refresh_region_rows()

        operation_buttons['保存'].configure(command=save_edit)
        operation_buttons['取消'].configure(command=cancel_edit)
        operation_buttons['撤回'].configure(command=undo_edit)

        def save_region_config(title, size, key, rect):
            try:
                report = json.loads(calibration.CONFIG_PATH.read_text(encoding='utf-8-sig'))
                matching_window = report.get('window', {}).get('title') == title
                if not matching_window:
                    report = {'window': {'title': title, 'client_width': size[0], 'client_height': size[1]},
                              'coordinate_space': 'window_client_pixels', 'regions': {}, 'ocr': {}}
                capture_size = calibration.validate_resolution(tuple(size))
                if matching_window:
                    source_size = (
                        report['window']['client_width'], report['window']['client_height'],
                    )
                    saved_regions = select_pets.load_config(calibration.CONFIG_PATH)[2]
                    for name in obsolete_region_names:
                        saved_regions.pop(name, None)
                    normalized_regions = calibration.scale_regions(
                        saved_regions, source_size, calibration.REFERENCE_SIZE,
                    )
                else:
                    normalized_regions = {}
                normalized_edges = _scale_rect(
                    rect, capture_size, calibration.REFERENCE_SIZE,
                )
                report['window'] = {
                    'title': title,
                    'client_width': calibration.REFERENCE_SIZE[0],
                    'client_height': calibration.REFERENCE_SIZE[1],
                }
                report['coordinate_space'] = 'window_client_pixels'
                report['reference_size'] = {
                    'width': calibration.REFERENCE_SIZE[0],
                    'height': calibration.REFERENCE_SIZE[1],
                }
                report['regions'] = {
                    name: _rect_dict(edges) for name, edges in normalized_regions.items()
                }
                report['regions'][key] = _rect_dict(normalized_edges)
                ocr_results = report.setdefault('ocr', {})
                for name in (*obsolete_region_names, key):
                    ocr_results.pop(name, None)
            except FileNotFoundError:
                normalized_edges = _scale_rect(rect, size, calibration.REFERENCE_SIZE)
                report = {
                    'window': {
                        'title': title,
                        'client_width': calibration.REFERENCE_SIZE[0],
                        'client_height': calibration.REFERENCE_SIZE[1],
                    },
                    'coordinate_space': 'window_client_pixels',
                    'reference_size': {
                        'width': calibration.REFERENCE_SIZE[0],
                        'height': calibration.REFERENCE_SIZE[1],
                    },
                    'regions': {key: _rect_dict(normalized_edges)},
                    'ocr': {},
                }
            calibration.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            temp = calibration.CONFIG_PATH.with_name(calibration.CONFIG_PATH.name + '.tmp')
            temp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            temp.replace(calibration.CONFIG_PATH)
            return _rect_dict(normalized_edges)

        refresh_region_rows()

        def save():
            try:
                delays = {
                    key: int(var.get()) if key == 'esc_retry_count' else float(var.get())
                    for key, var in delay_vars.items()
                }
                if any(
                    (not select_pets.valid_delay(key, delay) if key != 'esc_retry_count'
                     else delay < 1)
                    for key, delay in delays.items()
                ):
                    raise ValueError
            except ValueError:
                messagebox.showwarning(
                    '设置无效', select_pets.DELAY_VALIDATION_MESSAGE,
                    parent=dialog)
                return
            try:
                stop_hotkey = hotkey_var.get().strip()
                _parse_hotkey(stop_hotkey)
                threshold = ocr_config.validate_pet_name_confidence(confidence_var.get())
                image_match_confidence = float(image_confidence_var.get())
                if not math.isfinite(image_match_confidence) or not 0 <= image_match_confidence <= 1:
                    raise ValueError('界面图片匹配置信度必须在 0 到 1 之间。')
            except ValueError as error:
                messagebox.showwarning('设置无效', str(error), parent=dialog)
                return
            try:
                ocr_config.save_pet_name_confidence(threshold)
            except (OSError, ValueError) as error:
                messagebox.showerror('无法保存 OCR 设置', str(error), parent=dialog)
                return
            self.settings.update(delays)
            self.settings['stop_hotkey'] = stop_hotkey
            self.settings['debug'] = debug_var.get()
            self.settings['image_match_confidence'] = image_match_confidence
            try:
                existing_settings = json.loads(
                    (calibration.ROOT / 'settings.json').read_text(encoding='utf-8-sig'))
                if isinstance(existing_settings, dict):
                    existing_settings.update(self.settings)
                    self.settings = existing_settings
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass
            (calibration.ROOT / 'settings.json').write_text(
                json.dumps(self.settings, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            dialog.destroy()

        ttk.Button(footer, text='取消', command=dialog.destroy).grid(row=0, column=1, padx=(0, 8))
        ttk.Button(footer, text='保存设置', command=save).grid(row=0, column=2)

    def _build_ocr_model_picker(self, frame, dialog):
        model_frame = ttk.Frame(frame)
        model_frame.grid(row=3, column=0, columnspan=4, sticky='ew', pady=(0, 10))
        ttk.Label(model_frame, text='CnOCR 识别模型').grid(row=0, column=0, padx=(0, 10), sticky='w')
        rec_combo = ttk.Combobox(model_frame, state='disabled', width=34)
        rec_combo.grid(row=0, column=1, sticky='w')
        ttk.Label(model_frame, text='CnOCR 检测模型').grid(row=1, column=0, padx=(0, 10), sticky='w')
        det_combo = ttk.Combobox(model_frame, state='disabled', width=34)
        det_combo.grid(row=1, column=1, sticky='w')
        ttk.Label(model_frame, text='宠物名称最低置信度（0～1）').grid(row=2, column=0, padx=(0, 10), sticky='w')
        confidence_var = tk.StringVar(value=str(ocr_config.DEFAULT_PET_NAME_CONFIDENCE))
        ttk.Entry(model_frame, textvariable=confidence_var, width=8).grid(row=2, column=1, sticky='w')
        status = ttk.Label(model_frame, wraplength=650)
        status.grid(row=3, column=0, columnspan=3, sticky='w', padx=(0, 0), pady=(4, 0))

        try:
            options = ocr_config.load_cnocr_config()
            current_rec_model = options['rec_model_name']
            current_det_model = options['det_model_name']
            rec_combo.set(str(current_rec_model))
            det_combo.set(str(current_det_model))
            confidence_var.set(str(ocr_config.load_pet_name_confidence()))
            rec_models = ocr_config.available_pet_recognition_models(options['rec_model_backend'])
            det_models = ocr_config.available_detection_models(options['det_model_backend'])
        except (ImportError, OSError, TypeError, ValueError) as error:
            status.configure(text=f'无法读取 OCR 模型选项：{error}')
            return confidence_var
        rec_custom = bool(options.get('rec_model_fp') or options.get('rec_vocab_fp'))
        det_custom = bool(options.get('det_model_fp'))
        if rec_models and not rec_custom:
            rec_combo.configure(values=rec_models, state='readonly')
        if det_models and not det_custom:
            det_combo.configure(values=det_models, state='readonly')
        notes = ['选择后立即保存；模型文件缺失时，CnOCR/CnSTD 会在首次使用时自动下载。']
        notes.append('仅使用 GPU 推理；当前环境缺少 CUDAExecutionProvider 时 OCR 初始化会报错，不会切回 CPU。')
        if rec_custom:
            notes.append('识别器使用自定义权重，不能在此切换。')
        if det_custom:
            notes.append('检测器使用自定义权重，不能在此切换。')
        elif current_det_model not in det_models:
            notes.append('当前检测模型不在已安装版本的选项中。')
        if current_rec_model not in rec_models and not rec_custom:
            notes.append('当前识别模型不在已安装版本的免费选项中。')
        notes.append('纯数字模型仅适用于纯数字内容。')
        notes.append('宠物名称使用检测和识别模型。低于阈值的结果按空位处理。')
        status.configure(text=' '.join(notes))

        def save_model(combo, current_model, save_function, setting_name):
            selected = combo.get()
            if selected == current_model:
                return current_model
            try:
                save_function(selected)
            except (ImportError, OSError, TypeError, ValueError) as error:
                combo.set(str(current_model))
                messagebox.showerror('无法保存 OCR 模型', str(error), parent=dialog)
                return current_model
            status.configure(text=f'{setting_name}已保存。下次初始化或开始任务时生效。')
            return selected

        rec_combo.bind('<<ComboboxSelected>>',
                       lambda _event: update_current_model(
                           'rec', rec_combo, ocr_config.save_cnocr_recognition_model, '识别模型'))
        det_combo.bind('<<ComboboxSelected>>',
                       lambda _event: update_current_model(
                           'det', det_combo, ocr_config.save_cnocr_detection_model, '检测模型'))
        current_models = {'rec': current_rec_model, 'det': current_det_model}

        def update_current_model(key, combo, save_function, setting_name):
            current_models[key] = save_model(
                combo, current_models[key], save_function, setting_name)
        return confidence_var

    def initialize(self):
        selected = self.selected_window()
        if selected is None:
            messagebox.showwarning('未选择游戏', '请先选择游戏窗口。', parent=self.root)
            return
        try:
            title, size, _regions = select_pets.load_config(calibration.CONFIG_PATH)
            if title != selected[1]:
                raise ValueError(f'区域标定窗口「{title}」与当前选择「{selected[1]}」不一致。')
            self.messages = queue.Queue()
            if self.settings['debug']:
                INITIALIZATION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
                with INITIALIZATION_LOG_PATH.open('a', encoding='utf-8') as log:
                    log.write(f'\n===== GUI 启动初始化 {__import__("datetime").datetime.now().isoformat()} =====\n')
                    log.write(f'window={selected[1]!r} size={size!r} python={sys.executable!r}\n')
                    log.flush()
            command = [sys.executable, str(pet_initializer.__file__), '--regions', str(calibration.CONFIG_PATH),
                       '--page-turn-interval', str(self.settings['init_page_turn_interval']),
                       '--pet-scroll-duration', str(self.settings['pet_scroll_duration']),
                       '--recognition-delay', str(self.settings['recognition_delay']),
                       '--window-activation-delay', str(self.settings['window_activation_delay']),
                       '--window-title', selected[1]]
            if self.settings['debug']:
                command.append('--debug')
            self.process = subprocess.Popen(
                command,
                cwd=str(RUNNER_PATH.parent), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'},
                text=True, encoding='utf-8', errors='replace', bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            messagebox.showerror('初始化无法启动', str(error), parent=self.root)
            return
        self.initialization_log_path = INITIALIZATION_LOG_PATH if self.settings['debug'] else None
        self.is_initializing = True
        self._stop_requested = False
        self._forced_stop_requested = False
        self._set_running(True, '初始化运行中…')
        self.status_var.set(f'初始化运行中… 日志：{INITIALIZATION_LOG_PATH.name}')
        threading.Thread(target=self.read_output, args=(self.process,), daemon=True).start()

    def open_initialization_menu(self):
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label='开始初始化', command=self.initialize)
        menu.add_command(label='导入预览…', command=self.open_import_preview)
        menu.tk_popup(self.initialize_button.winfo_rootx(),
                      self.initialize_button.winfo_rooty() + self.initialize_button.winfo_height())

    def _set_running(self, running, status):
        self.status_var.set(status)
        self.start_button.configure(state='disabled' if running or not self.index_valid else 'normal')
        self.initialize_button.configure(state='disabled' if running else 'normal')
        self.exit_button.configure(state='normal' if running else 'disabled')

    def stop_task(self):
        if not self.process or self.process.poll() is not None:
            self.exit_button.configure(state='disabled')
            return
        if messagebox.askyesno('退出任务', '确定停止当前操作吗？', parent=self.root):
            self.process.terminate()
            self.status_var.set('正在停止…')

    def _load_tasks(self):
        try:
            self.progress = select_pets.load_progress(PROGRESS_PATH)
        except (OSError, ValueError, json.JSONDecodeError) as error:
            messagebox.showerror('读取任务失败', str(error), parent=self.root)
            self.progress = {}
            self.loaded_ok = False
        else:
            self.loaded_ok = True
        self.refresh_tasks()

    def save_tasks(self, *, parent=None, data=None):
        if self.process is not None:
            self.status_var.set('脚本运行期间无法编辑任务进度。')
            return False
        if not self.loaded_ok:
            messagebox.showerror('无法保存', '任务文件未能成功读取，避免覆盖现有数据，本次不保存。',
                                 parent=parent or self.root)
            return False
        try:
            if data is None:
                select_pets.save_progress(PROGRESS_PATH, self.progress)
            else:
                data['progress'] = self.progress
                select_pets.save_pet_data(PROGRESS_PATH, data)
        except (OSError, ValueError, TypeError) as error:
            messagebox.showerror('保存任务失败', str(error), parent=parent or self.root)
            return False
        return True

    def delete_selected_tasks(self):
        """Delete selected tasks and their scanned positions without a confirmation dialog."""
        names = tuple(self._slot_names.get(item, item) for item in self.tree.selection()
                      if self._slot_names.get(item, item) in self.progress)
        if not names and self.loaded_ok:
            self.status_var.set('请先在宠物列表中选中要删除的项目。')
            return
        self._delete_tasks(names)

    def _delete_tasks(self, names, *, parent=None):
        if self.process is not None:
            self.status_var.set('脚本运行期间无法删除任务。')
            return False
        if not self.loaded_ok:
            messagebox.showerror('无法删除', '任务文件未能成功读取，为避免覆盖数据，本次不删除。',
                                 parent=parent or self.root)
            return False

        progress = self.progress.copy()
        for name in names:
            progress.pop(name, None)

        try:
            removed_positions = pet_initializer.delete_index_tasks(names, PROGRESS_PATH, progress=progress)
        except (OSError, ValueError, KeyError, TypeError) as error:
            messagebox.showerror('删除失败', str(error), parent=parent or self.root)
            return False
        self.progress = progress
        if self.editing_name in names:
            self.editing_name = None
            self._set_editor_values('', '0')
            self._clear_position_vars()
            self._update_new_task_button()
        self.tree.selection_remove(self.tree.selection())
        self.refresh_tasks()
        self.check_initialized()
        self.status_var.set(
            f'已删除 {len(names)} 个宠物任务及 {removed_positions} 条位置记录。')
        return True

    def open_import_preview(self):
        """Preview and edit a complete staged index before committing task names."""
        try:
            data = pet_initializer.load_index()
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            messagebox.showerror('无法打开导入预览', str(error), parent=self.root)
            return
        original = _first_named_records(_preview_records(data))
        if not original:
            messagebox.showinfo('没有扫描记录', '初始化索引中没有可预览的位置记录。', parent=self.root)
            return
        draft = [dict(record) for record in original]
        original_named_locations = {
            _record_location(record) for record in original
            if _record_location(record) and select_pets.normalize(record.get('name', ''))
        }
        dialog = tk.Toplevel(self.root)
        dialog.title('导入预览')
        dialog.transient(self.root)
        dialog.geometry('760x620')
        dialog.minsize(620, 420)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill='both', expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        filter_row = ttk.Frame(frame)
        filter_row.grid(row=0, column=0, sticky='ew', pady=(0, 8))
        similar_var = tk.BooleanVar(value=False)
        hide_empty_var = tk.BooleanVar(value=False)
        hide_existing_var = tk.BooleanVar(value=False)
        descending_var = tk.BooleanVar(value=False)
        sort_var = tk.StringVar(value='位置')
        ttk.Checkbutton(filter_row, text='疑似相似', variable=similar_var,
                        command=lambda: refresh_preview(recompute_similarity=True)).pack(side='left', padx=(0, 8))
        ttk.Checkbutton(filter_row, text='隐藏(空)', variable=hide_empty_var,
                        command=lambda: refresh_preview()).pack(side='left', padx=8)
        ttk.Checkbutton(filter_row, text='隐藏已有', variable=hide_existing_var,
                        command=lambda: refresh_preview()).pack(side='left', padx=8)
        ttk.Label(filter_row, text='排序').pack(side='left', padx=(12, 4))
        sort_combo = ttk.Combobox(filter_row, textvariable=sort_var, state='readonly',
                                  values=('位置', '宠物名称'), width=9)
        sort_combo.pack(side='left')
        descending_button = ttk.Checkbutton(filter_row, text='降序', variable=descending_var,
                                            command=lambda: refresh_preview())
        descending_button.pack(side='left', padx=8)
        ttk.Label(frame, text='单击列表项选择，再编辑名称并点击保存；位置由初始化扫描确定。').grid(
            row=1, column=0, sticky='w', pady=(0, 6))
        tree = ttk.Treeview(frame, columns=('name', 'position'), show='headings', selectmode='browse')
        tree.heading('name', text='宠物名称')
        tree.heading('position', text='位置')
        tree.column('name', anchor='w', width=240)
        tree.column('position', anchor='center', width=140)
        tree.grid(row=2, column=0, sticky='nsew')
        tree.tag_configure('empty', background='#ff4d4d')
        scroll = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        scroll.grid(row=2, column=1, sticky='ns')
        tree.configure(yscrollcommand=scroll.set)
        editor = ttk.Frame(frame)
        editor.grid(row=3, column=0, sticky='ew', pady=(8, 0))
        ttk.Label(editor, text='宠物名称').pack(side='left', padx=(0, 8))
        edit_name_var = tk.StringVar()
        ttk.Entry(editor, textvariable=edit_name_var, width=28).pack(side='left')
        button_row = ttk.Frame(frame)
        button_row.grid(row=4, column=0, sticky='e', pady=(10, 0))
        draft_selection = {'id': None, 'name': '', 'dirty': False}
        similar_ranks = None

        def find_record(record_id):
            return next(record for record in draft if record['id'] == record_id)

        def refresh_preview(*, recompute_similarity=False):
            nonlocal similar_ranks
            selected_id = next(iter(tree.selection()), None)
            unique_records = _first_named_records(draft)
            similar = None
            if similar_var.get():
                if recompute_similarity or similar_ranks is None:
                    similar_ranks = {name: rank for rank, name in enumerate(
                        pet_initializer.find_similar_names(unique_records))}
                similar = similar_ranks
                sort_combo.configure(state='disabled')
                sort_combo.set('相似度')
                descending_button.configure(state='disabled')
            else:
                sort_combo.configure(state='readonly')
                if sort_var.get() == '相似度':
                    sort_var.set('位置')
                descending_button.configure(state='normal')
            visible = []
            for record in unique_records:
                location = _record_location(record)
                if location is None:
                    continue
                name = select_pets.normalize(record.get('name', ''))
                is_empty = not name
                if is_empty and hide_empty_var.get():
                    continue
                if similar is not None and name and name not in similar:
                    continue
                if hide_existing_var.get() and location in original_named_locations:
                    continue
                visible.append(record)
            if similar is not None:
                visible.sort(key=lambda record: (
                    similar.get(select_pets.normalize(record['name']), len(similar)), _record_location(record)))
            elif sort_var.get() == '宠物名称':
                visible.sort(key=lambda record: (
                    not bool(select_pets.normalize(record.get('name', ''))),
                    select_pets.normalize(record.get('name', '')) or '', _record_location(record)))
            else:
                visible.sort(key=lambda record: _record_location(record))
            if similar is None and descending_var.get():
                visible.reverse()
            tree.delete(*tree.get_children())
            for record in visible:
                location = _record_location(record)
                name = select_pets.normalize(record.get('name', '')) or EMPTY_NAME
                tree.insert('', 'end', iid=record['id'], values=(name, _location_text(location)),
                            tags=('empty',) if name == EMPTY_NAME else ())
            if selected_id is not None and tree.exists(selected_id):
                tree.selection_set(selected_id)

        def select_preview(_event=None):
            selection = tree.selection()
            if not selection:
                draft_selection.update(id=None, name='', dirty=False)
                edit_name_var.set('')
                return
            record = find_record(selection[0])
            current_name = select_pets.normalize(record.get('name', ''))
            draft_selection.update(id=record['id'], name=current_name, dirty=False)
            edit_name_var.set(current_name)

        def save_preview_edit():
            record_id = draft_selection['id']
            if not record_id:
                return
            new_name = select_pets.normalize(edit_name_var.get().strip())
            if not set_preview_name(record_id, new_name):
                return
            draft_selection.update(name=new_name, dirty=False)
            refresh_preview(recompute_similarity=True)
            if tree.exists(record_id):
                tree.selection_set(record_id)

        def set_preview_name(record_id, name):
            conflict = next((record for record in draft
                             if name and record['id'] != record_id and record['name'] == name), None)
            if conflict is not None:
                position = _location_text(_record_location(conflict))
                if not messagebox.askyesno('确认覆盖宠物名称', f'「{name}」已在{position}。是否移除那条记录并保留当前选中的位置？',
                                           parent=dialog):
                    return False
                draft.remove(conflict)
            find_record(record_id)['name'] = name
            return True

        def reset_preview_edit():
            record_id = draft_selection['id']
            if not record_id:
                return
            baseline = next((record for record in original if record['id'] == record_id), None)
            if baseline and set_preview_name(record_id, baseline.get('name', '')):
                select_preview()
                refresh_preview(recompute_similarity=True)

        def delete_preview_selected():
            selection = tree.selection()
            if len(selection) != 1:
                return
            draft.remove(find_record(selection[0]))
            draft_selection.update(id=None, name='', dirty=False)
            edit_name_var.set('')
            refresh_preview()

        def cancel_preview():
            if messagebox.askyesno('取消导入', '取消本次导入预览？未导入的修改将丢弃。', parent=dialog):
                dialog.destroy()

        def import_preview():
            records = _first_named_records(draft)
            # Keep all existing progress; newly imported names begin at zero.
            new_progress = dict(self.progress)
            for record in records:
                if record['name']:
                    new_progress.setdefault(record['name'], 0)
            if not self._commit_preview_index(records, new_progress):
                return
            self.progress = new_progress
            self.loaded_ok = True
            self.refresh_tasks()
            dialog.destroy()

        ttk.Button(button_row, text='保存', command=save_preview_edit).pack(side='left', padx=4)
        ttk.Button(button_row, text='重置', command=reset_preview_edit).pack(side='left', padx=4)
        ttk.Button(button_row, text='删除所选', command=delete_preview_selected).pack(side='left', padx=4)
        ttk.Button(button_row, text='导入', command=import_preview).pack(side='left', padx=4)
        ttk.Button(button_row, text='取消', command=cancel_preview).pack(side='left', padx=4)
        tree.bind('<<TreeviewSelect>>', select_preview)
        sort_combo.bind('<<ComboboxSelected>>', lambda _event: refresh_preview())
        dialog.protocol('WM_DELETE_WINDOW', cancel_preview)
        refresh_preview()

    def _commit_preview_index(self, draft, progress):
        """Atomically commit preview edits, sparse-position gaps and task progress."""
        if self.process is not None:
            self.status_var.set('脚本运行期间无法导入任务。')
            return False
        try:
            data = pet_initializer.load_index()
            data['scan_includes_empty_slots'] = True
            data['records'] = draft
            data['initialized'] = bool(draft)
            data['progress'] = progress
            for order, record in enumerate(draft):
                record['scan_order'] = order
            select_pets.save_pet_data(PROGRESS_PATH, data)
        except (OSError, ValueError, KeyError, TypeError) as error:
            messagebox.showerror('导入失败', str(error), parent=self.root)
            return False
        return True

    def refresh_processes(self):
        previous = self.selected_window()
        # Do not offer this manager (including its settings dialogs) as a game window.
        self.processes = [(hwnd, title) for hwnd, title in calibration.list_windows()
                          if self._pid_for(hwnd) != os.getpid()]
        self.window_combo['values'] = [f'{title}  [PID {self._pid_for(hwnd)}]' for hwnd, title in self.processes]
        if self.processes:
            index = next((i for i, item in enumerate(self.processes) if item == previous), None)
            if index is None:
                index = next((i for i, (_, title) in enumerate(self.processes)
                              if 'azurpromilia' in title.lower()), 0)
            self.window_combo.current(index)
        else:
            self.window_combo.set('')
        self.status_var.set(f'找到 {len(self.processes)} 个可见窗口')
        self.check_initialized()

    @staticmethod
    def _pid_for(hwnd):
        process_id = calibration.wintypes.DWORD()
        calibration.user32.GetWindowThreadProcessId(hwnd, calibration.ctypes.byref(process_id))
        return process_id.value

    def selected_window(self):
        index = self.window_combo.current()
        return self.processes[index] if 0 <= index < len(self.processes) else None

    def create_task(self):
        if len(getattr(self, 'editing_names', [])) > 1:
            self._save_bulk_progress()
            return
        if self.editing_slot:
            count = self._read_editor_count()
            if count is not None:
                self._save_slot_edit(select_pets.normalize(self.name_var.get().strip()), count)
            return
        name = select_pets.normalize(self.name_var.get().strip())
        count = self._read_editor_count()
        if count is None:
            return
        if not self.loaded_ok or self.process is not None:
            return
        if not self.editing_slot and not name:
            messagebox.showwarning('宠物名称无效', '新建任务时名称不能为空。', parent=self.root)
            return
        self._save_slot_edit(name, count)

    def _read_editor_count(self):
        try:
            count = int(self.count_var.get().strip())
        except ValueError:
            messagebox.showwarning('任务进度无效', f'请输入 0 到 {select_pets.GOAL} 之间的整数。', parent=self.root)
            return None
        if not 0 <= count <= select_pets.GOAL:
            messagebox.showwarning('任务进度无效', f'请输入 0 到 {select_pets.GOAL} 之间的整数。', parent=self.root)
            return None
        return count

    def _save_bulk_progress(self):
        names = list(self.editing_names)
        count = self._read_editor_count()
        if count is None:
            return
        old_progress = self.progress.copy()
        for name in names:
            self.progress[name] = count
        if not self.save_tasks():
            self.progress = old_progress
            return
        self.editing_names = list(names)
        self.refresh_tasks()
        selected = [iid for iid, name in self._slot_names.items() if name in names]
        self.tree.selection_set(selected)
        self.status_var.set(f'已保存 {len(names)} 个任务的进度：{count}/{select_pets.GOAL}。')
        if len(selected) > 1:
            self.on_task_selected()

    def _read_editor_location(self):
        values = tuple(var.get().strip() for var in (self.house_var, self.row_var, self.column_var))
        unset = [value in ('', '无') for value in values]
        if all(unset):
            return None
        if any(unset):
            raise ValueError('位置请全部留空或选择“无”，也可以填写完整的栏、行、列。')
        try:
            house, row, column = map(int, values)
        except ValueError:
            raise ValueError('位置只能填写整数栏号、行号和列号。') from None
        if not (1 <= house <= MAX_HOUSE and 1 <= row <= GRID_ROWS and 1 <= column <= GRID_COLUMNS):
            raise ValueError(f'位置范围为栏号 1～{MAX_HOUSE}、行号 1～{GRID_ROWS}、列号 1～{GRID_COLUMNS}。')
        return house, row, column

    def _save_slot_edit(self, name, count):
        """Save a new or edited task after confirming any conflicts."""
        if self.process is not None or not self.loaded_ok:
            return
        old_name = self.editing_name if self.editing_slot else None
        old_location = self.editing_location if self.editing_slot else None
        try:
            location = self._read_editor_location()
        except ValueError as error:
            messagebox.showwarning('位置无效', str(error), parent=self.root)
            return
        old_progress = self.progress.copy()
        try:
            data = select_pets.load_pet_data(PROGRESS_PATH)
            if data.get('initialized') or location is not None or old_location is not None:
                data = pet_initializer.load_index(PROGRESS_PATH)
            records = data['records']
            positions = _position_map(records)
            previous = positions.get(old_location)
            target = positions.get(location)
            same_name = [record for record in records if name and name != old_name
                         and select_pets.normalize(record['name']) == name]
            conflicts = []
            if same_name or (name and name != old_name and name in self.progress):
                conflicts.append(f'名称「{name}」已存在，将使用本次输入的位置和进度。')
            if target is not None and target is not previous:
                occupant = select_pets.normalize(target['name'])
                if occupant and occupant != name:
                    conflicts.append(f'{_location_text(location)}已有「{occupant}」，覆盖后会保留该任务的进度并清除其位置。')
            if conflicts and not messagebox.askyesno(
                    '确认覆盖任务', '\n'.join(conflicts) + '\n\n是否继续覆盖？', parent=self.root):
                return
            if previous is not None or location is not None or same_name:
                if previous is not None and previous is not target:
                    previous['name'] = ''
                for record in same_name:
                    if record is not target:
                        record['name'] = ''
                if location is not None:
                    if target is None:
                        house, row, column = location
                        target = {'id': uuid.uuid4().hex, 'page': house, 'row': row, 'column': column,
                                  'viewport': 'bottom' if row > 4 else 'top'}
                        records.append(target)
                    target['name'] = name
                for order, record in enumerate(records):
                    record['scan_order'] = order
            if old_name and name and old_name != name:
                self.progress.pop(old_name, None)
            if name or old_name:
                self.progress[name or old_name] = count
            if not self.save_tasks(data=data):
                self.progress = old_progress
                return
        except (OSError, ValueError, KeyError, TypeError) as error:
            messagebox.showerror('保存任务失败', str(error), parent=self.root)
            return
        self.clear_task_editor()
        self.refresh_tasks()
        self.status_var.set(f'已保存任务，位置为{_location_text(location)}。')

    def apply_task_edit(self):
        self.create_task()

    def clear_task_editor(self):
        self.editing_slot = False
        self.editing_name = None
        self.editing_names = []
        self.editing_location = None
        self._set_editor_values('', '0')
        self._clear_position_vars()
        self.tree.selection_remove(self.tree.selection())
        self._update_new_task_button()

    def _set_position_vars(self, location):
        self.house_var.set(str(location[0])); self.row_var.set(str(location[1])); self.column_var.set(str(location[2]))

    def _clear_position_vars(self):
        self.house_var.set(''); self.row_var.set(''); self.column_var.set('')

    def _set_position_state(self, state):
        for widget in (self.house_combo, self.row_combo, self.column_combo): widget.configure(state=state)

    def _set_editor_values(self, name, count):
        self._suspend_editor_events = True
        try:
            self.name_var.set(name)
            self.count_var.set(count)
        finally:
            self._suspend_editor_events = False

    def on_editor_changed(self, *_args):
        if self._suspend_editor_events:
            return
        self._update_new_task_button()

    def _update_new_task_button(self):
        name = select_pets.normalize(self.name_var.get().strip())
        bulk_edit = len(getattr(self, 'editing_names', [])) > 1
        can_create = self.loaded_ok and (bulk_edit or self.editing_slot or bool(name))
        editing = self.editing_slot or bulk_edit
        self.new_task_button.configure(text='保存' if editing else '新建')
        self.new_task_button.configure(state='normal' if can_create else 'disabled')
        self.name_entry.configure(state='disabled' if bulk_edit else 'normal')
        if bulk_edit:
            self._set_position_state('disabled')
            self.count_entry.configure(state='normal')
            self.multi_edit_hint.configure(text='正在编辑多个任务进度')
        else:
            self.count_suffix_label.configure(state='normal')
            self.multi_edit_hint.configure(text='')

    def refresh_tasks(self):
        selected_names = set(getattr(self, 'editing_names', []))
        indexed = {}
        indexed_by_name = {}
        try:
            for record in pet_initializer.load_index()['records']:
                record_name = select_pets.normalize(record.get('name', ''))
                if record_name:
                    indexed_by_name[record_name] = record
                location = _record_location(record)
                if location:
                    indexed[location] = record
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass
        names = [name for name in self.progress if select_pets.normalize(name)]
        search = select_pets.normalize(self.search_var.get().strip())
        if search:
            names = [name for name in names if search in select_pets.normalize(name)]
        if self.hide_completed_var.get():
            names = [name for name in names if self.progress.get(name, 0) < select_pets.GOAL]
        if self.sort_var.get() == '宠物名称':
            names.sort(reverse=self.descending_var.get())
        elif self.sort_var.get() == '任务进度':
            names.sort(key=lambda name: (self.progress.get(name, 0), name),
                       reverse=self.descending_var.get())
        elif self.sort_var.get() == '位置':
            names.sort(key=lambda name: (
                _record_location(next((record for record in indexed.values()
                                       if select_pets.normalize(record.get('name', '')) == name), None))
                or (MAX_HOUSE + 1, GRID_ROWS + 1, GRID_COLUMNS + 1), name,
            ), reverse=self.descending_var.get())
        elif self.sort_var.get() == '初始化顺序':
            names.sort(key=lambda name: indexed_by_name.get(name, {}).get('scan_order', 10**9))
        self.tree.delete(*self.tree.get_children())
        self._slot_names = {}
        self._slot_records = {}
        for index, name in enumerate(names):
            iid = f'task-{index}'
            self._slot_names[iid] = name
            self._slot_records[iid] = next((record for record in indexed.values()
                                            if select_pets.normalize(record.get('name', '')) == name), None)
            self.tree.insert('', 'end', iid=iid,
                             values=(
                                 name,
                                 _location_text(_record_location(self._slot_records[iid])),
                                 f'{self.progress.get(name, 0)}/{select_pets.GOAL}',
                             ))
        selected = [iid for iid, name in self._slot_names.items() if name in selected_names]
        if selected:
            self.tree.selection_set(selected)
            self.root.after_idle(self.on_task_selected)

    def set_sort(self, field):
        self.sort_var.set(field)
        if field == '初始化顺序':
            self.descending_var.set(False)
            self.descending_check.configure(state='disabled')
        else:
            self.descending_check.configure(state='normal')
        self.refresh_tasks()

    def on_tree_click(self, event):
        row = self.tree.identify_row(event.y)
        if row and row in self.tree.selection():
            self.tree.selection_remove(row)
            self.root.after_idle(self.on_task_selected)
            return 'break'
        return None

    def on_global_click(self, event):
        widget = event.widget
        if widget is self.tree or str(widget).startswith(str(self.tree)):
            return
        # Keep the selected task active while interacting with its editor or other UI.
        # Clearing selection here fires <<TreeviewSelect>> and resets the editor to create mode.

    def on_task_selected(self, _event=None):
        selection = self.tree.selection()
        self.editing_names = [self._slot_names.get(iid, '') for iid in selection
                              if self._slot_names.get(iid)]
        if len(selection) > 1:
            self.editing_name = None
            self.editing_location = None
            self.editing_slot = False
            self.create_frame.configure(text='编辑任务')
            self._set_editor_values('*', '*')
            self.name_entry.configure(state='disabled')
            self._set_position_state('disabled')
            self.count_entry.configure(state='normal')
            self.multi_edit_hint.configure(text='正在编辑多个任务进度')
            self.new_task_button.configure(text='保存')
            self._update_new_task_button()
            return
        if len(selection) == 1:
            iid = selection[0]
            name = getattr(self, '_slot_names', {}).get(iid, '')
            indexed_record = self._slot_records.get(iid)
            location = _record_location(indexed_record) if indexed_record else None
            self.editing_name = name or None
            self.editing_location = location
            self.editing_slot = True
            self.create_frame.configure(text='编辑任务')
            self._set_editor_values(name, str(self.progress.get(name, 0)))
            self.name_entry.configure(state='normal')
            self.count_entry.configure(state='normal')
            self.count_suffix_label.configure(state='normal')
            self.multi_edit_hint.configure(text='')
            if location is None:
                self._clear_position_vars()
            else:
                self._set_position_vars(location)
            self._set_position_state('normal')
            self.new_task_button.configure(text='保存')
            self._update_new_task_button()
        else:
            self.editing_name = None
            self.editing_names = []
            self.editing_slot = False
            self.create_frame.configure(text='创建任务')
            self._set_position_state('normal')
            self._set_editor_values('', '0')
            self.name_entry.configure(state='normal')
            self.count_entry.configure(state='normal')
            self.count_suffix_label.configure(state='normal')
            self.multi_edit_hint.configure(text='')
            self._clear_position_vars()
            self._set_position_state('normal')
            self.new_task_button.configure(text='新建')
            self._update_new_task_button()

    def on_mousewheel(self, event):
        self.tree.yview_scroll(-1 if event.delta > 0 else 1, 'units')
        return 'break'

    def start_task(self):
        if self.process and self.process.poll() is None:
            return
        selected = self.selected_window()
        if selected is None:
            messagebox.showwarning('未选择游戏', '请先选择游戏窗口并刷新窗口列表。', parent=self.root)
            return
        config_path = calibration.CONFIG_PATH
        if not config_path.exists():
            messagebox.showerror('缺少区域标定', f'找不到区域配置：\n{config_path}\n\n请先运行 ocr_region_check.py 完成游戏窗口截图标定。', parent=self.root)
            return
        try:
            title, _, regions = select_pets.load_config(config_path)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            messagebox.showerror('区域配置无效', str(error), parent=self.root)
            return
        if title != selected[1]:
            messagebox.showerror('窗口不匹配', f'选中的游戏窗口是「{selected[1]}」，但区域标定保存的是「{title}」。', parent=self.root)
            return
        missing = [label for name, label in calibration.CHALLENGE_REGIONS if name not in regions]
        if missing:
            messagebox.showwarning('缺少挑战区域', '请在设置中标定以下区域：\n' + '\n'.join(missing), parent=self.root)
            return
        try:
            index = pet_initializer.load_index()
            if index['window']['title'] != title:
                raise ValueError('宠物位置索引与当前游戏窗口不匹配。')
            visible_order = [self.tree.item(iid, 'values')[0] for iid in self.tree.get_children()]
            indexed_names = {select_pets.normalize(record['name']) for record in index['records']}
            targets = [select_pets.normalize(name) for name in visible_order
                       if select_pets.normalize(name) in indexed_names
                       and self.progress.get(select_pets.normalize(name), 0) < select_pets.GOAL]
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            messagebox.showerror('初始化数据无效', str(error), parent=self.root)
            self.check_initialized()
            return
        if not targets:
            messagebox.showwarning('任务不足', '当前显示的列表中没有同时具备位置且进度未满的宠物任务。', parent=self.root)
            return
        command = [sys.executable, str(RUNNER_PATH), '--regions', str(config_path),
                   '--pet-data', str(PROGRESS_PATH), '--window-title', selected[1],
                   '--page-turn-interval', str(self.settings['page_turn_interval']),
                   '--image-match-confidence', str(self.settings['image_match_confidence'])]
        for key in select_pets.DEFAULT_CHALLENGE_DELAYS:
            command.extend(('--' + key.replace('_', '-'), str(self.settings[key])))
        command.extend(('--esc-retry-count', str(self.settings['esc_retry_count'])))
        if self.smart_match_var.get():
            command.append('--smart-match')
        for name in targets:
            command.extend(('--target', name))
        if self.settings['debug']:
            command.append('--debug')
        try:
            self.process = subprocess.Popen(command, cwd=str(RUNNER_PATH.parent),
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                            text=True, encoding='utf-8', errors='replace',
                                            bufsize=1,
                                            env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'},
                                            creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as error:
            messagebox.showerror('启动失败', str(error), parent=self.root)
            self.process = None
            return
        self._stop_requested = False
        self._forced_stop_requested = False
        self._set_running(True, '任务运行中…')
        threading.Thread(target=self.read_output, args=(self.process,), daemon=True).start()

    def read_output(self, process):
        log_path = getattr(self, 'initialization_log_path', None)
        assert process.stdout is not None
        last_line = ''
        try:
            for line in process.stdout:
                line = line.rstrip()
                if line:
                    last_line = line
                if log_path:
                    with log_path.open('a', encoding='utf-8') as log:
                        log.write(f'[child] {line}\n')
                self.messages.put(('log', line))
        except Exception as error:
            last_line = f'读取子进程输出失败：{error!r}'
            self.messages.put(('log', last_line))
        finally:
            code = process.wait()
            try:
                if log_path:
                    with log_path.open('a', encoding='utf-8') as log:
                        log.write(f'===== 子进程退出码：{code} =====\n')
                elif self._stop_requested:
                    select_pets.release_forward_key()
            finally:
                self.messages.put(('finished', (code, last_line)))

    def poll_messages(self):
        try:
            while True:
                kind, value = self.messages.get_nowait()
                if kind == 'log' and value:
                    self.status_var.set(value[:180])
                elif kind == 'finished':
                    value, last_line = value
                    self.process = None
                    is_initializing = bool(getattr(self, 'is_initializing', False))
                    review_names = (is_initializing and value == 0
                                    and not self._stop_requested and not self._forced_stop_requested)
                    if is_initializing:
                        self.initialization_log_path = None
                        self.is_initializing = False
                        end_status = ('脚本已强制停止（管理器仍在运行）' if self._forced_stop_requested else
                                      '初始化已停止' if self._stop_requested else
                                      '初始化完成' if value == 0 else
                                      f'初始化失败（退出码 {value}），日志：ocr_debug\\initialization.log')
                    else:
                        end_status = ('脚本已强制停止（管理器仍在运行）' if self._forced_stop_requested else
                                      '任务已停止' if self._stop_requested else
                                       '任务已结束' if value == 0 else
                                       last_line[:180] or f'任务停止（退出码 {value}）')
                    self._stop_requested = False
                    self._forced_stop_requested = False
                    self._set_running(False, end_status)
                    self.check_initialized()
                    try:
                        self.progress = select_pets.load_progress(PROGRESS_PATH)
                        self.refresh_tasks()
                    except (OSError, ValueError, json.JSONDecodeError) as error:
                        self.status_var.set(f'重新读取任务进度失败：{error}')
                    else:
                        self.loaded_ok = True
                        if review_names:
                            self.open_import_preview()
        except queue.Empty:
            pass
        self.root.after(300, self.poll_messages)

    def stop_task(self):
        if not self.process or self.process.poll() is not None:
            self.exit_button.configure(state='disabled')
            return
        if messagebox.askyesno('退出任务', '确定停止当前自动操作吗？', parent=self.root):
            self._terminate_current_script(forced=False)

    def _terminate_current_script(self, forced):
        """Terminate only the current script child; leave the manager window alive."""
        process = self.process
        if process is None or process.poll() is not None:
            return False
        self._stop_requested = True
        self._forced_stop_requested = forced
        process.terminate()
        self.status_var.set(
            '快捷键已触发，正在强制停止脚本…' if forced else '正在停止任务…')
        return True

    def force_stop_task(self):
        """Stop the running child process immediately without closing the manager."""
        if self._terminate_current_script(forced=True):
            return True
        return False

    def poll_stop_hotkey(self):
        """Poll the configured global chord so it works while the game is focused."""
        try:
            is_pressed = _hotkey_is_pressed(
                self.settings['stop_hotkey'], ctypes.windll.user32.GetAsyncKeyState,
            )
        except (AttributeError, OSError, ValueError):
            is_pressed = False
        if is_pressed and not self._stop_hotkey_was_pressed:
            self.force_stop_task()
        self._stop_hotkey_was_pressed = is_pressed
        self.root.after(50, self.poll_stop_hotkey)

    def close(self):
        if self.process and self.process.poll() is None:
            messagebox.showwarning('任务运行中', '请先点击「退出任务」停止运行，再关闭窗口。', parent=self.root)
            return
        self.root.destroy()

