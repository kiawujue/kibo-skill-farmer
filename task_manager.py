"""Desktop task manager for pet skill-count tasks."""

from __future__ import annotations

import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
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
        self.root.geometry(f'700x{max(520, height)}')
        self.root.minsize(600, 520)
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.progress: dict[str, int] = {}
        self.editing_name: str | None = None
        self._suspend_editor_events = False
        self._editor_save_after = None
        self.loaded_ok = False
        self.processes: list[tuple[int, str]] = []
        self.process: subprocess.Popen | None = None
        self._stop_hotkey_was_pressed = False
        self._stop_requested = False
        self._forced_stop_requested = False
        self.messages: queue.Queue = queue.Queue()
        self.name_var = tk.StringVar()
        self.count_var = tk.StringVar(value='0')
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

        create_frame = ttk.LabelFrame(outer, text='创建 / 修改任务', padding=10)
        create_frame.grid(row=1, column=0, sticky='ew', pady=(0, 10))
        ttk.Label(create_frame, text='宠物名称').grid(row=0, column=0, sticky='w', padx=(0, 8), pady=4)
        name_entry = ttk.Entry(create_frame, textvariable=self.name_var)
        name_entry.grid(row=0, column=1, sticky='ew', pady=4)
        ttk.Label(create_frame, text='任务进度').grid(row=1, column=0, sticky='w', padx=(0, 8), pady=4)
        count_entry = ttk.Entry(create_frame, textvariable=self.count_var, width=8)
        count_entry.grid(row=1, column=1, sticky='w', pady=4)
        ttk.Label(create_frame, text='次').grid(row=1, column=1, sticky='w', padx=(76, 0), pady=4)
        self.new_task_button = ttk.Button(
            create_frame, text='新建', command=self.create_task, state='disabled')
        self.new_task_button.grid(row=0, column=2, rowspan=2, padx=(12, 0), sticky='ns')
        self.apply_edit_button = ttk.Button(
            create_frame, text='应用修改', command=self.apply_task_edit, state='disabled')
        self.apply_edit_button.grid(row=0, column=3, rowspan=2, padx=(6, 0), sticky='ns')
        name_entry.bind('<Return>', lambda _event: self.create_task())
        count_entry.bind('<Return>', lambda _event: self.create_task())
        self.name_var.trace_add('write', self.on_editor_changed)
        self.count_var.trace_add('write', self.on_editor_changed)

        controls = ttk.Frame(outer)
        controls.grid(row=2, column=0, sticky='ew', pady=(0, 6))
        controls.columnconfigure(1, weight=1)
        ttk.Label(controls, text='搜索').grid(row=0, column=0, padx=(0, 6))
        search = ttk.Entry(controls, textvariable=self.search_var, width=16)
        search.grid(row=0, column=1, sticky='ew', padx=(0, 6))
        self.search_var.trace_add('write', lambda *_args: self.refresh_tasks())
        ttk.Label(controls, text='排序').grid(row=0, column=2, padx=(0, 6))
        sort_combo = ttk.Combobox(controls, textvariable=self.sort_var, state='readonly',
                                  values=('初始化顺序', '宠物名称', '任务进度'), width=10)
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
        ttk.Label(list_frame, text='按照列表执行任务').grid(row=0, column=0, sticky='w', pady=(0, 6))
        list_toolbar = ttk.Frame(list_frame)
        list_toolbar.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(0, 6))
        self.delete_tasks_button = ttk.Button(
            list_toolbar, text='删除所选宠物', command=self.delete_selected_tasks)
        self.delete_tasks_button.pack(side='right')
        self.tree = ttk.Treeview(list_frame, columns=('name', 'count'), show='headings',
                                 selectmode='extended', height=12)
        self.tree.heading('name', text='宠物名称', command=lambda: self.set_sort('宠物名称'))
        self.tree.heading('count', text='任务进度', command=lambda: self.set_sort('任务进度'))
        self.tree.column('name', anchor='w', width=400)
        self.tree.column('count', anchor='center', width=150)
        scrollbar = ttk.Scrollbar(list_frame, orient='vertical', command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.grid(row=2, column=0, sticky='nsew')
        scrollbar.grid(row=2, column=1, sticky='ns')
        self.tree.bind('<<TreeviewSelect>>', self.on_task_selected)
        self.tree.bind('<MouseWheel>', self.on_mousewheel)
        self.tree.bind('<Button-4>', lambda _event: self.tree.yview_scroll(-1, 'units'))
        self.tree.bind('<Button-5>', lambda _event: self.tree.yview_scroll(1, 'units'))

        actions = ttk.Frame(outer)
        actions.grid(row=4, column=0, sticky='ew', pady=(0, 8))
        actions.columnconfigure(3, weight=1)
        self.initialize_button = ttk.Button(actions, text='初始化', command=self.initialize)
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
            'page_switch_delay': 1.2,
            'scroll_delay': pet_initializer.DEFAULT_SCROLL_DELAY,
            'initial_delay': pet_initializer.DEFAULT_INITIAL_DELAY,
            'page_turn_interval': select_pets.DEFAULT_PAGE_TURN_INTERVAL,
            'init_page_turn_interval': select_pets.DEFAULT_PAGE_TURN_INTERVAL,
            'activation_retry_interval': pet_initializer.DEFAULT_ACTIVATION_RETRY_INTERVAL,
            'activation_timeout': pet_initializer.DEFAULT_ACTIVATION_TIMEOUT,
            'capture_settle_delay': calibration.DEFAULT_CAPTURE_SETTLE_DELAY,
            **select_pets.DEFAULT_CHALLENGE_DELAYS,
            'esc_retry_count': select_pets.DEFAULT_ESC_RETRY_COUNT,
            'debug': False,
            'stop_hotkey': DEFAULT_STOP_HOTKEY,
        }
        if not path.exists():
            return defaults
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
            if isinstance(data, dict) and 'page_turn_interval' in data:
                data.setdefault('init_page_turn_interval', data['page_turn_interval'])
            delays = {
                key: float(data.get(key, defaults[key]))
                for key in defaults if key not in ('stop_hotkey', 'debug', 'esc_retry_count')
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
                **delays, 'esc_retry_count': esc_retry_count,
                'debug': debug, 'stop_hotkey': stop_hotkey,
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
        dialog = tk.Toplevel(self.root)
        dialog.title('设置')
        dialog.transient(self.root)
        width = min(1580, dialog.winfo_screenwidth() - 40)
        height = min(960, dialog.winfo_screenheight() - 90)
        dialog.geometry(f'{width}x{height}')
        dialog.minsize(min(1180, width), min(600, height))
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill='both', expand=True)
        frame.columnconfigure(3, weight=1)
        frame.rowconfigure(3, weight=1)
        region_dialog = tk.Toplevel(self.root)
        region_dialog.title('编辑识别区')
        region_dialog.transient(self.root)
        region_dialog.geometry('1080x720')
        region_dialog.minsize(900, 600)
        region_dialog.withdraw()
        initialization_fields = (
            ('window_activation_delay', '窗口激活等待', '请求置前后等待，初始化、挑战和截图共用'),
            ('activation_retry_interval', '激活重试间隔', '初始化置前失败后再次尝试的间隔'),
            ('activation_timeout', '激活超时', '初始化等待游戏置前的时限'),
            ('capture_settle_delay', '截图前等待', '设置页截取区域时，游戏置前后额外等待'),
            ('init_page_turn_interval', '翻页检查间隔', '点击翻页后检查新栏号的间隔'),
            ('initial_delay', '首次扫描等待', '确认 1 号栏后，首次识别上半区前等待'),
            ('page_switch_delay', '切页延迟', '确认后续栏号后，识别上半区前等待'),
            ('scroll_delay', '滚轮延迟', '滚动后，识别下半区前等待'),
        )
        selection_fields = (
            ('page_turn_interval', '翻页等待', '每次点击箭头后，合计等待此值的两倍'),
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
                ttk.Label(fields_frame, text=label).grid(row=row, column=0, sticky='w', padx=(0, 10), pady=2)
                ttk.Entry(fields_frame, textvariable=delay_vars[key], width=8).grid(row=row, column=1, sticky='w')
                ttk.Label(fields_frame, text=hint, wraplength=175).grid(row=row, column=2, sticky='w', padx=(8, 0))
        hotkey_frame = ttk.Frame(frame)
        hotkey_frame.grid(row=1, column=0, columnspan=4, sticky='w', pady=(4, 10))
        ttk.Label(hotkey_frame, text='强制停止快捷键').pack(side='left', padx=(0, 8))
        hotkey_var = tk.StringVar(value=self.settings['stop_hotkey'])
        ttk.Entry(hotkey_frame, textvariable=hotkey_var, width=18).pack(side='left')
        debug_var = tk.BooleanVar(value=self.settings['debug'])
        ttk.Checkbutton(hotkey_frame, text='debug（生成 OCR 日志和裁剪图片）',
                        variable=debug_var).pack(side='left', padx=(14, 0))

        self._build_ocr_model_picker(frame, dialog)

        ttk.Button(
            frame, text='编辑识别区…', command=lambda: (region_dialog.deiconify(), region_dialog.lift()),
        ).grid(row=3, column=0, columnspan=4, sticky='w', pady=(8, 10))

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
        screenshot_image = {'photo': None, 'image': None, 'scale': 1.0, 'start': None}
        operation_frame = ttk.Frame(screenshot_frame)
        operation_frame.grid(row=0, column=1, sticky='ns', padx=8)
        active_edit = {'key': None, 'original': None, 'rect': None}
        operation_buttons = {}
        for i, caption in enumerate(('保存', '取消', '撤回')):
            operation_buttons[caption] = ttk.Button(operation_frame, text=caption, state='disabled')
            operation_buttons[caption].grid(row=i, column=0, sticky='ew', pady=2)
        rows = []
        try:
            _title, _size, current_regions = select_pets.load_config(
                calibration.CONFIG_PATH, target_size=calibration.REFERENCE_SIZE,
            )
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            current_regions = {}

        def region_label(name, rect):
            normalized = _rect_dict(rect)
            x, y, width, height = (normalized[key] for key in ('left', 'top', 'width', 'height'))
            return f'{name} [{x},{y},{width},{height}]'

        region_definitions = calibration.REGIONS + calibration.BOTTOM_ROWS + calibration.CHALLENGE_REGIONS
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
            screenshot_image.update(image=image, title=title, size=image.size)
            draw_preview()
            refresh_region_rows()

        def draw_preview():
            image = screenshot_image['image']
            if image is None: return
            preview = image.copy()
            from PIL import ImageDraw
            from PIL import ImageFont
            painter = ImageDraw.Draw(preview)

            try:
                font = ImageFont.truetype('C:/Windows/Fonts/msyh.ttc', 42)
            except OSError:
                font = ImageFont.load_default(size=42)

            def draw_region_label(rect, name, color):
                left, top, right, bottom = rect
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
            for name, rect in current_regions.items():
                try:
                    left, top, right, bottom = _scale_rect(
                        rect, calibration.REFERENCE_SIZE, image.size,
                    )
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                left = max(0, min(image.width - 1, left))
                top = max(0, min(image.height - 1, top))
                right = max(left + 1, min(image.width - 1, right))
                bottom = max(top + 1, min(image.height - 1, bottom))
                painter.rectangle((left, top, right, bottom), outline='#00e676', width=5)
                draw_region_label((left, top, right, bottom), name, '#00e676')
            key, rect = active_edit['key'], active_edit['rect']
            if key and rect:
                try:
                    x, y, right, bottom = _preview_rect_edges(rect)
                    x = max(0, min(image.width - 1, x))
                    y = max(0, min(image.height - 1, y))
                    right = max(x + 1, min(image.width - 1, right))
                    bottom = max(y + 1, min(image.height - 1, bottom))
                    painter.rectangle((x, y, right, bottom), outline='#ff3030', width=7)
                    draw_region_label((x, y, right, bottom), key, '#ff3030')
                except (KeyError, TypeError, ValueError, OverflowError):
                    pass
            # Fit the complete capture inside the editor preview viewport.
            screenshot.update_idletasks()
            viewport_width = max(1, screenshot.winfo_width() - 4)
            viewport_height = max(1, screenshot.winfo_height() - 4)
            scale = min(viewport_width / preview.width, viewport_height / preview.height)
            screenshot_image['scale'] = scale
            if scale < 1:
                preview = preview.resize((round(preview.width*scale), round(preview.height*scale)), calibration.Image.Resampling.LANCZOS)
            screenshot_image['photo'] = calibration.ImageTk.PhotoImage(preview)
            screenshot.delete('all')
            screenshot.create_image(0, 0, anchor='nw', image=screenshot_image['photo'])
            screenshot.configure(scrollregion=(0, 0, preview.width, preview.height))

        def preview_down(event):
            if active_edit['key'] is None or screenshot_image['image'] is None: return
            scale = screenshot_image['scale']
            px, py = screenshot.canvasx(event.x), screenshot.canvasy(event.y)
            screenshot_image['start'] = (max(0, round(px/scale)), max(0, round(py/scale)))
            active_edit['rect'] = None

        def preview_drag(event):
            start = screenshot_image['start']
            if start is None: return
            scale = screenshot_image['scale']
            image = screenshot_image['image']
            x = max(0, min(image.width, round(screenshot.canvasx(event.x)/scale)))
            y = max(0, min(image.height, round(screenshot.canvasy(event.y)/scale)))
            left, right = sorted((start[0], x)); top, bottom = sorted((start[1], y))
            if right-left >= 5 and bottom-top >= 5:
                active_edit['rect'] = {'left':left, 'top':top, 'width':right-left, 'height':bottom-top}
            draw_preview()

        screenshot.bind('<ButtonPress-1>', preview_down)
        screenshot.bind('<B1-Motion>', preview_drag)
        screenshot.bind('<ButtonRelease-1>', lambda _event: screenshot_image.update(start=None))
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
                pet_initializer.INDEX_PATH.unlink(missing_ok=True)
                self.check_initialized()
                self.status_var.set(f'已更新截图区域：{region_display_names[key]}；请重新初始化宠物位置。')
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
                report.setdefault('ocr', {}).pop(key, None)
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
            except ValueError as error:
                messagebox.showwarning('设置无效', str(error), parent=dialog)
                return
            self.settings.update(delays)
            self.settings['stop_hotkey'] = stop_hotkey
            self.settings['debug'] = debug_var.get()
            (calibration.ROOT / 'settings.json').write_text(
                json.dumps(self.settings, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            dialog.destroy()

        ttk.Button(frame, text='保存', command=save).grid(row=4, column=3, sticky='e')

    def _build_ocr_model_picker(self, frame, dialog):
        model_frame = ttk.Frame(frame)
        model_frame.grid(row=2, column=0, columnspan=4, sticky='ew', pady=(0, 10))
        ttk.Label(model_frame, text='CnOCR 识别模型').grid(row=0, column=0, padx=(0, 10))
        combo = ttk.Combobox(model_frame, state='disabled', width=30)
        combo.grid(row=0, column=1, sticky='w')
        status = ttk.Label(model_frame)
        status.grid(row=0, column=2, sticky='w', padx=(10, 0))

        try:
            options = ocr_config.load_cnocr_config()
            current_model = options['rec_model_name']
            combo.set(str(current_model))
            models = ocr_config.available_pet_recognition_models(options['rec_model_backend'])
        except (ImportError, OSError, TypeError, ValueError) as error:
            status.configure(text=f'无法读取 OCR 模型选项：{error}')
            return
        if not models:
            status.configure(text='当前 CnOCR 和识别后端没有可选的宠物识别模型。')
            return
        if options.get('rec_model_fp') or options.get('rec_vocab_fp'):
            status.configure(text='配置指定了自定义识别权重或词表，请在 YAML 中切换模型。')
            return

        hint = '选择后立即保存，下次初始化或开始任务时生效。'
        combo.configure(values=models, state='readonly')
        status.configure(text=hint if current_model in models else '当前模型不在可选列表中，请选择支持的模型。')

        def save_model(_event):
            nonlocal current_model
            selected = combo.get()
            if selected == current_model:
                return
            try:
                ocr_config.save_cnocr_recognition_model(selected)
            except (ImportError, OSError, TypeError, ValueError) as error:
                combo.set(str(current_model))
                messagebox.showerror('无法保存 OCR 模型', str(error), parent=dialog)
                return
            current_model = selected
            status.configure(text='已保存。下次初始化或开始任务时生效。')

        combo.bind('<<ComboboxSelected>>', save_model)

    def initialize(self):
        selected = self.selected_window()
        if selected is None:
            messagebox.showwarning('未选择游戏', '请先选择游戏窗口。', parent=self.root)
            return
        try:
            title, size, _regions = select_pets.load_config(calibration.CONFIG_PATH)
            if title != selected[1]:
                raise ValueError(f'区域标定窗口「{title}」与当前选择「{selected[1]}」不一致。')
            if messagebox.askyesno(
                    '删除本机任务进度',
                    '是否删除本机奇波任务进度数据？\n\n'
                    '首次启动建议选择“是”。删除后，现有奇波名称和进度将被清空，'
                    '初始化导入的新数据会从 0 开始。',
                    parent=self.root):
                try:
                    select_pets.save_progress(PROGRESS_PATH, {})
                except (OSError, ValueError, TypeError) as error:
                    messagebox.showerror('删除任务进度失败', str(error), parent=self.root)
                    return
                self.progress = {}
                self.loaded_ok = True
                self.refresh_tasks()
                self.status_var.set('已清空本机奇波任务进度，准备初始化…')
            self.messages = queue.Queue()
            if self.settings['debug']:
                INITIALIZATION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
                with INITIALIZATION_LOG_PATH.open('a', encoding='utf-8') as log:
                    log.write(f'\n===== GUI 启动初始化 {__import__("datetime").datetime.now().isoformat()} =====\n')
                    log.write(f'window={selected[1]!r} size={size!r} python={sys.executable!r}\n')
                    log.flush()
            command = [sys.executable, str(pet_initializer.__file__), '--regions', str(calibration.CONFIG_PATH),
                       '--page-switch-delay', str(self.settings['page_switch_delay']),
                       '--page-turn-interval', str(self.settings['init_page_turn_interval']),
                       '--scroll-delay', str(self.settings['scroll_delay']),
                       '--window-activation-delay', str(self.settings['window_activation_delay']),
                       '--activation-retry-interval', str(self.settings['activation_retry_interval']),
                       '--activation-timeout', str(self.settings['activation_timeout']),
                       '--initial-delay', str(self.settings['initial_delay']), '--window-title', selected[1]]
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

    def save_tasks(self, *, parent=None):
        if self.process is not None:
            self.status_var.set('脚本运行期间无法编辑任务进度。')
            return False
        if not self.loaded_ok:
            messagebox.showerror('无法保存', '任务文件未能成功读取，避免覆盖现有数据，本次不保存。',
                                 parent=parent or self.root)
            return False
        try:
            select_pets.save_progress(PROGRESS_PATH, self.progress)
        except OSError as error:
            messagebox.showerror('保存任务失败', str(error), parent=parent or self.root)
            return False
        return True

    def delete_selected_tasks(self):
        """Delete selected tasks and their scanned positions without a confirmation dialog."""
        names = tuple(name for name in self.tree.selection() if name in self.progress)
        if not names and self.loaded_ok:
            self.status_var.set('请先在宠物列表中选中要删除的项目。')
            return
        self._delete_tasks(names)

    def _delete_tasks(self, names, *, parent=None):
        if not self.loaded_ok:
            messagebox.showerror('无法删除', '任务文件未能成功读取，为避免覆盖数据，本次不删除。',
                                 parent=parent or self.root)
            return False

        original_progress = self.progress.copy()
        for name in names:
            self.progress.pop(name, None)
        if not self.save_tasks(parent=parent):
            self.progress = original_progress
            self.refresh_tasks()
            return False

        try:
            removed_positions = pet_initializer.delete_index_tasks(names)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            self.progress = original_progress
            try:
                select_pets.save_progress(PROGRESS_PATH, self.progress)
            except (OSError, ValueError, TypeError) as rollback_error:
                error = RuntimeError(f'{error}；恢复任务文件也失败：{rollback_error}')
            self.refresh_tasks()
            messagebox.showerror('删除失败', str(error), parent=parent or self.root)
            return False

        if self.editing_name in names:
            if self._editor_save_after is not None:
                self.root.after_cancel(self._editor_save_after)
                self._editor_save_after = None
            self.editing_name = None
            self._set_editor_values('', '0')
            self._update_new_task_button()
        self.tree.selection_remove(self.tree.selection())
        self.refresh_tasks()
        self.check_initialized()
        self.status_var.set(
            f'已删除 {len(names)} 个宠物任务及 {removed_positions} 条位置记录。')
        return True

    def _review_similar_names(self):
        try:
            index = pet_initializer.load_index()
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.status_var.set(f'无法检查相似名称：{error}')
            return
        names = pet_initializer.find_similar_names(index['records'])
        if not names:
            self._commit_initialized_tasks(index['records'])
            return

        dialog = tk.Toplevel(self.root)
        dialog.title('出现相似名称')
        dialog.transient(self.root)
        dialog.attributes('-topmost', True)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill='both', expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        hide_existing_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(frame, text='隐藏已有', variable=hide_existing_var,
                        command=lambda: refresh_names()).grid(row=0, column=0, sticky='w', pady=(0, 8))
        ttk.Label(frame, text='勾选后隐藏任务进度数据库中已有的名称。单击选择一个，按住 Shift 多选连续项目，按住 Ctrl 添加或取消选择；导入会登记列表中所有未删除的名称。',
                  wraplength=360).grid(row=1, column=0, columnspan=2, sticky='w', pady=(0, 8))
        name_list = tk.Listbox(frame, selectmode='extended', exportselection=False,
                               width=36, height=min(len(names), 14))
        name_list.grid(row=2, column=0, sticky='nsew')
        scrollbar = ttk.Scrollbar(frame, orient='vertical', command=name_list.yview)
        scrollbar.grid(row=2, column=1, sticky='ns')
        name_list.configure(yscrollcommand=scrollbar.set)
        name_list.insert('end', *names)

        def refresh_names():
            try:
                current_index = pet_initializer.load_index()
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.status_var.set(f'无法刷新待审核的宠物索引：{error}')
                return
            current_names = pet_initializer.find_similar_names(current_index['records'])
            visible = _visible_similar_names(
                current_names, self.progress, hide_existing_var.get())
            name_list.delete(0, 'end')
            name_list.insert('end', *visible)
            delete_button.configure(state='disabled')

        def delete_selected():
            selected = tuple(name_list.get(i) for i in name_list.curselection())
            if selected and self._delete_tasks(selected, parent=dialog):
                refresh_names()

        def import_all():
            try:
                current_index = pet_initializer.load_index()
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.status_var.set(f'无法读取待导入的宠物索引：{error}')
                return
            if self._commit_initialized_tasks(current_index['records']):
                dialog.destroy()

        buttons = ttk.Frame(frame)
        buttons.grid(row=3, column=0, columnspan=2, sticky='e', pady=(10, 0))
        delete_button = ttk.Button(buttons, text='删除所选名称', command=delete_selected, state='disabled')
        delete_button.pack(side='left', padx=(0, 8))
        ttk.Button(buttons, text='导入', command=import_all).pack(side='left')
        name_list.bind('<<ListboxSelect>>', lambda _event: delete_button.configure(
            state='normal' if name_list.curselection() else 'disabled'))
        dialog.bind('<Escape>', lambda _event: dialog.destroy())
        dialog.protocol('WM_DELETE_WINDOW', dialog.destroy)
        dialog.wait_visibility()
        dialog.grab_set()
        name_list.focus_set()
        dialog.wait_window()

    def _commit_initialized_tasks(self, records):
        """Register newly scanned tasks only after similar-name review completes."""
        try:
            progress = select_pets.load_progress(PROGRESS_PATH)
        except (OSError, ValueError, json.JSONDecodeError) as error:
            self.status_var.set(f'无法读取现有任务，未登记初始化任务：{error}')
            return False
        for record in records:
            name = select_pets.normalize(record['name'])
            progress.setdefault(name, 0)
        if progress == self.progress:
            return True
        try:
            select_pets.save_progress(PROGRESS_PATH, progress)
        except (OSError, ValueError, TypeError) as error:
            self.status_var.set(f'登记初始化任务失败：{error}')
            return False
        self.progress = progress
        self.refresh_tasks()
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
        raw_name = self.name_var.get().strip()
        name = select_pets.normalize(raw_name)
        raw_count = self.count_var.get().strip()
        if not name:
            messagebox.showwarning('名称无效', '请输入宠物名称。', parent=self.root)
            return
        try:
            count = int(raw_count)
        except ValueError:
            messagebox.showwarning('进度无效', '任务进度必须是 0 到 50 的整数。', parent=self.root)
            return
        if not 0 <= count <= select_pets.GOAL:
            messagebox.showwarning('进度无效', '任务进度必须是 0 到 50 的整数。', parent=self.root)
            return
        if self.editing_name is not None:
            return
        if name in self.progress:
            self._update_new_task_button()
            return
        if not self.loaded_ok:
            return
        self.progress[name] = count
        if not self.save_tasks():
            self.progress.pop(name, None)
            return
        self._update_new_task_button()
        self._set_editor_values('', '0')
        self.tree.selection_remove(self.tree.selection())
        self.refresh_tasks()
        self.status_var.set(f'已保存任务：{name}，{count}/{select_pets.GOAL}')

    def apply_task_edit(self):
        old_name = self.editing_name
        if old_name is None or not self.loaded_ok or self.process is not None:
            return
        new_name = select_pets.normalize(self.name_var.get().strip())
        if not new_name:
            messagebox.showwarning('名称无效', '请输入宠物名称。', parent=self.root)
            return
        if new_name != old_name and new_name in self.progress:
            messagebox.showwarning('名称重复', '该宠物名称已存在。', parent=self.root)
            return
        if new_name == old_name:
            return
        if self._editor_save_after is not None:
            self.root.after_cancel(self._editor_save_after)
            self._editor_save_after = None
        old_progress = self.progress.copy()
        self.progress[new_name] = self.progress.pop(old_name)
        if not self.save_tasks():
            self.progress = old_progress
            return
        try:
            pet_initializer.rename_index_task(old_name, new_name)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            self.progress = old_progress
            try:
                select_pets.save_progress(PROGRESS_PATH, self.progress)
            except (OSError, ValueError, TypeError):
                pass
            messagebox.showerror('修改名称失败', str(error), parent=self.root)
            return
        self.editing_name = new_name
        self.tree.selection_remove(self.tree.selection())
        self._set_editor_values('', '0')
        self.editing_name = None
        self._update_new_task_button()
        self.refresh_tasks()
        self.status_var.set(f'已将任务名称修改为：{new_name}')

    def save_editor_for_test(self):
        """Compatibility alias for creating a new task."""
        self.create_task()

    def clear_task_editor(self):
        self.editing_name = None
        self._set_editor_values('', '0')
        self.tree.selection_remove(self.tree.selection())
        self._update_new_task_button()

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
        entered_name = select_pets.normalize(self.name_var.get().strip())
        self._update_new_task_button()

        if self._editor_save_after is not None:
            self.root.after_cancel(self._editor_save_after)
            self._editor_save_after = None
        if self.editing_name is not None and entered_name == self.editing_name:
            self._editor_save_after = self.root.after(350, self._autosave_selected_task)

    def _update_new_task_button(self):
        name = select_pets.normalize(self.name_var.get().strip())
        can_create = self.loaded_ok and self.editing_name is None and bool(name) and name not in self.progress
        self.new_task_button.configure(state='normal' if can_create else 'disabled')
        can_apply = (self.loaded_ok and self.editing_name is not None and bool(name)
                     and (name == self.editing_name or name not in self.progress))
        self.apply_edit_button.configure(state='normal' if can_apply else 'disabled')

    def _autosave_selected_task(self):
        self._editor_save_after = None
        name = self.editing_name
        if name is None or select_pets.normalize(self.name_var.get().strip()) != name:
            return
        raw_count = self.count_var.get().strip()
        try:
            count = int(raw_count)
        except ValueError:
            return
        if not 0 <= count <= select_pets.GOAL or self.progress.get(name) == count:
            return
        old_count = self.progress[name]
        self.progress[name] = count
        if not self.save_tasks():
            self.progress[name] = old_count
            self._set_editor_values(name, str(old_count))
            return
        item = self.tree.item(name)
        self.tree.item(name, values=(name, f'{count}/{select_pets.GOAL}'))
        self.status_var.set(f'已自动保存：{name}，{count}/{select_pets.GOAL}')

    def refresh_tasks(self):
        query = select_pets.normalize(self.search_var.get())
        index_order = {}
        try:
            index_order = {select_pets.normalize(record['name']): record['scan_order']
                           for record in pet_initializer.load_index()['records']}
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass
        tasks = [(name, count) for name, count in self.progress.items()
                 if (not query or query in select_pets.normalize(name))
                 and not (self.hide_completed_var.get() and count >= select_pets.GOAL)]
        if self.sort_var.get() == '任务进度':
            tasks.sort(key=lambda item: (item[1], item[0]), reverse=self.descending_var.get())
        elif self.sort_var.get() == '宠物名称':
            tasks.sort(key=lambda item: item[0], reverse=self.descending_var.get())
        else:
            tasks.sort(key=lambda item: (index_order.get(select_pets.normalize(item[0]), float('inf')),
                                         item[0]), reverse=self.descending_var.get())
        for item in self.tree.get_children():
            self.tree.delete(item)
        for name, count in tasks:
            self.tree.insert('', 'end', iid=name, values=(name, f'{count}/{select_pets.GOAL}'))

    def set_sort(self, field):
        self.sort_var.set(field)
        if field == '初始化顺序':
            self.descending_var.set(False)
            self.descending_check.configure(state='disabled')
        else:
            self.descending_check.configure(state='normal')
        self.refresh_tasks()

    def on_task_selected(self, _event=None):
        selection = self.tree.selection()
        if len(selection) == 1:
            name = selection[0]
            self.editing_name = name
            if self._editor_save_after is not None:
                self.root.after_cancel(self._editor_save_after)
                self._editor_save_after = None
            self._set_editor_values(name, str(self.progress[name]))
            self._update_new_task_button()
            self.apply_edit_button.configure(state='disabled')
        elif len(selection) > 1:
            self.editing_name = None
            self._set_editor_values('', '0')
            self._update_new_task_button()
        else:
            self.editing_name = None
            self._set_editor_values('', '0')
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
            messagebox.showwarning('任务不足', '当前列表中没有未达成的宠物任务。', parent=self.root)
            return
        command = [sys.executable, str(RUNNER_PATH), '--regions', str(config_path),
                   '--progress', str(PROGRESS_PATH), '--window-title', selected[1],
                   '--page-turn-interval', str(self.settings['page_turn_interval'])]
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
        try:
            for line in process.stdout:
                line = line.rstrip()
                if log_path:
                    with log_path.open('a', encoding='utf-8') as log:
                        log.write(f'[child] {line}\n')
                self.messages.put(('log', line))
        except Exception as error:
            self.messages.put(('log', f'读取子进程输出失败：{error!r}'))
        finally:
            code = process.wait()
            try:
                if log_path:
                    with log_path.open('a', encoding='utf-8') as log:
                        log.write(f'===== 子进程退出码：{code} =====\n')
                elif self._stop_requested:
                    select_pets.release_forward_key()
            finally:
                self.messages.put(('finished', code))

    def poll_messages(self):
        try:
            while True:
                kind, value = self.messages.get_nowait()
                if kind == 'log' and value:
                    self.status_var.set(value[:180])
                elif kind == 'finished':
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
                                      '任务已结束' if value == 0 else f'任务停止（退出码 {value}）')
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
                            self._review_similar_names()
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

