"""Interactive screenshot-region and OCR checker for the game UI.

Run: python ocr_region_check.py
Select a window, mark six regions, then capture the bottom pet rows separately.
Press Escape to cancel. No game input/clicks are sent.
"""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
import ctypes.wintypes
import json
import tkinter as tk
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageGrab, ImageTk

from ocr_config import create_cnocr_engine


_OCR_ENGINE = None


ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "ocr_debug"
CONFIG_PATH = OUT_DIR / "regions.json"
REGIONS = [
    ("pet_page_left_arrow", "框选：宠物栏左切换箭头"),
    ("pet_page_arrow", "框选：宠物栏切换箭头（通常框右箭头即可）"),
    ("pet_page_number", "框选：宠物栏编号（例如 1号、13号）"),
    ("pet_row_1", "框选：宠物栏第 1 行（左到右完整覆盖 5 个名字）"),
    ("pet_row_2", "框选：宠物栏第 2 行（左到右完整覆盖 5 个名字）"),
    ("pet_row_3", "框选：宠物栏第 3 行（左到右完整覆盖 5 个名字）"),
    ("pet_row_4", "框选：宠物栏第 4 行（左到右完整覆盖 5 个名字）"),
    ("pet_row_5", "框选：宠物栏第 5 行（左到右完整覆盖 5 个名字）"),
    ("pet_row_6", "框选：宠物栏第 6 行（左到右完整覆盖 5 个名字）"),
    ("slot_1", "框选：1号角色旁的宠物槽位"),
    ("slot_2", "框选：2号角色旁的宠物槽位"),
    ("slot_3", "框选：3号角色旁的宠物槽位"),
    ("start_challenge", "框选：开始挑战按钮"),
]
BOTTOM_ROWS = []
CHALLENGE_REGIONS = [
    ('challenge_dismiss', '点击任意处关闭'),
    ('challenge_retry', '重新挑战本间'),
    ('challenge_edit_team', '编队调整'),
    ('challenge_confirm_team', '编队调整确认'),
]
REFERENCE_SIZE = (1920, 1080)


def validate_resolution(size: tuple[int, int]) -> tuple[int, int]:
    """Accept only positive 16:9 client resolutions matching the calibration."""
    if (not isinstance(size, (tuple, list)) or len(size) != 2
            or any(type(dimension) is not int or dimension <= 0 for dimension in size)):
        raise ValueError(f"无效的游戏客户区分辨率：{size!r}。")
    width, height = size
    if width * REFERENCE_SIZE[1] != height * REFERENCE_SIZE[0]:
        raise ValueError(
            f"游戏客户区为 {width}×{height}，暂不支持非 16:9 分辨率；"
            "请选择与 1920×1080 标定画面等比例的窗口。"
        )
    return width, height


def scale_coordinate(value: int, source_length: int, target_length: int) -> int:
    """Scale a nonnegative pixel coordinate to another resolution."""
    if value < 0 or source_length <= 0 or target_length <= 0:
        raise ValueError("坐标和分辨率必须为非负数，分辨率必须大于零。")
    return (value * target_length * 2 + source_length) // (source_length * 2)


def scale_point(point, source_size: tuple[int, int], target_size: tuple[int, int]):
    """Scale a client-space (x, y) point while preserving the 16:9 layout."""
    source_width, source_height = validate_resolution(tuple(source_size))
    target_width, target_height = validate_resolution(tuple(target_size))
    return (
        scale_coordinate(point[0], source_width, target_width),
        scale_coordinate(point[1], source_height, target_height),
    )


def scale_regions(regions, source_size: tuple[int, int], target_size: tuple[int, int]):
    """Scale client-space (left, top, right, bottom) regions between 16:9 sizes."""
    source_width, source_height = validate_resolution(tuple(source_size))
    target_width, target_height = validate_resolution(tuple(target_size))
    scaled = {}
    for name, rect in regions.items():
        left, top, right, bottom = rect
        result = (
            scale_coordinate(left, source_width, target_width),
            scale_coordinate(top, source_height, target_height),
            scale_coordinate(right, source_width, target_width),
            scale_coordinate(bottom, source_height, target_height),
        )
        if (result[0] >= result[2] or result[1] >= result[3]
                or result[2] > target_width or result[3] > target_height):
            raise ValueError(f"区域 {name} 缩放后超出客户区或尺寸无效。")
        scaled[name] = result
    return scaled


user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
WindowCallback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class BitmapInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG),
        ("planes", wintypes.WORD), ("bits", wintypes.WORD),
        ("compression", wintypes.DWORD), ("image_size", wintypes.DWORD),
        ("x_pixels_per_meter", wintypes.LONG), ("y_pixels_per_meter", wintypes.LONG),
        ("colors_used", wintypes.DWORD), ("colors_important", wintypes.DWORD),
        ("color_table", wintypes.DWORD * 3),
    ]


def bind_api(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


def enable_dpi_awareness() -> None:
    """Use physical pixels consistently for HWND client sizes and captures."""
    try:
        aware = user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        aware = False
    if not aware:
        try:
            user32.SetProcessDPIAware()
        except AttributeError:
            pass


enumerate_windows = bind_api(user32, "EnumWindows", wintypes.BOOL, WindowCallback, wintypes.LPARAM)
window_visible = bind_api(user32, "IsWindowVisible", wintypes.BOOL, wintypes.HWND)
get_console_window = bind_api(kernel32, "GetConsoleWindow", wintypes.HWND)
show_window = bind_api(user32, "ShowWindow", wintypes.BOOL, wintypes.HWND, ctypes.c_int)
set_foreground_window = bind_api(user32, "SetForegroundWindow", wintypes.BOOL, wintypes.HWND)
get_ancestor = bind_api(user32, "GetAncestor", wintypes.HWND, wintypes.HWND, wintypes.UINT)
window_minimized = bind_api(user32, "IsIconic", wintypes.BOOL, wintypes.HWND)
window_title_length = bind_api(user32, "GetWindowTextLengthW", ctypes.c_int, wintypes.HWND)
window_title = bind_api(user32, "GetWindowTextW", ctypes.c_int, wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
client_rect = bind_api(user32, "GetClientRect", wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.RECT))
client_to_screen = bind_api(user32, "ClientToScreen", wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.POINT))
foreground_window = bind_api(user32, "GetForegroundWindow", wintypes.HWND)
bring_window_to_top = bind_api(user32, "BringWindowToTop", wintypes.BOOL, wintypes.HWND)
set_thread_dpi_context = bind_api(user32, "SetThreadDpiAwarenessContext", ctypes.c_void_p, ctypes.c_void_p)
show_window = bind_api(user32, "ShowWindow", wintypes.BOOL, wintypes.HWND, ctypes.c_int)
print_window = bind_api(user32, "PrintWindow", wintypes.BOOL, wintypes.HWND, wintypes.HDC, wintypes.UINT)
get_dc = bind_api(user32, "GetDC", wintypes.HDC, wintypes.HWND)
release_dc = bind_api(user32, "ReleaseDC", ctypes.c_int, wintypes.HWND, wintypes.HDC)
make_dc = bind_api(gdi32, "CreateCompatibleDC", wintypes.HDC, wintypes.HDC)
delete_dc = bind_api(gdi32, "DeleteDC", wintypes.BOOL, wintypes.HDC)
bit_blt = bind_api(gdi32, "BitBlt", wintypes.BOOL, wintypes.HDC, ctypes.c_int, ctypes.c_int,
                   ctypes.c_int, ctypes.c_int, wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD)
make_bitmap = bind_api(gdi32, "CreateDIBSection", wintypes.HBITMAP, wintypes.HDC,
                       ctypes.POINTER(BitmapInfo), wintypes.UINT, ctypes.POINTER(ctypes.c_void_p),
                       wintypes.HANDLE, wintypes.DWORD)
select_object = bind_api(gdi32, "SelectObject", wintypes.HGDIOBJ, wintypes.HDC, wintypes.HGDIOBJ)
delete_object = bind_api(gdi32, "DeleteObject", wintypes.BOOL, wintypes.HGDIOBJ)
flush_gdi = bind_api(gdi32, "GdiFlush", wintypes.BOOL)


def list_windows(excluded_window: int | None = None) -> list[tuple[int, str]]:
    windows = []

    @WindowCallback
    def collect(hwnd, _):
        if hwnd != excluded_window and window_visible(hwnd):
            title = ctypes.create_unicode_buffer(window_title_length(hwnd) + 1)
            if window_title(hwnd, title, len(title)):
                windows.append((hwnd, title.value))
        return True

    enumerate_windows(collect, 0)
    return windows


def client_size(hwnd: int) -> tuple[int, int]:
    bounds = wintypes.RECT()
    if not client_rect(hwnd, ctypes.byref(bounds)) or not window_visible(hwnd):
        raise RuntimeError("所选窗口已关闭或隐藏，请重新选择。")
    if window_minimized(hwnd):
        raise RuntimeError("请先还原所选窗口，再点击截图。")

    width, height = bounds.right - bounds.left, bounds.bottom - bounds.top
    if width <= 0 or height <= 0:
        raise RuntimeError("所选窗口的客户区没有可截取的内容。")
    return width, height


@contextmanager
def physical_pixel_coordinates():
    """Make Win32 window coordinates match ImageGrab's physical desktop pixels."""
    try:
        previous = set_thread_dpi_context(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except (AttributeError, OSError):
        previous = None
    try:
        yield
    finally:
        if previous:
            set_thread_dpi_context(previous)


def capture_visible_client(hwnd: int) -> Image.Image:
    width, height = validate_resolution(client_size(hwnd))
    if foreground_window() != hwnd:
        raise RuntimeError("游戏窗口未处于前台。请重试，并在 4 秒内切回游戏。")
    origin = wintypes.POINT()
    if not client_to_screen(hwnd, ctypes.byref(origin)):
        raise RuntimeError("无法定位游戏客户区。")
    left, top = origin.x, origin.y
    image = ImageGrab.grab(bbox=(left, top, left + width, top + height), all_screens=True)
    if all(low == high for low, high in image.getextrema()):
        raise RuntimeError("可见区截图返回纯色画面，请用截图工具截取游戏客户区后导入。")
    return image


DEFAULT_WINDOW_ACTIVATION_DELAY = 0.25
DEFAULT_CAPTURE_SETTLE_DELAY = 0.35


def activate_window(hwnd: int, *, delay=DEFAULT_WINDOW_ACTIVATION_DELAY) -> bool:
    """Restore and request foreground using the Alt-key workaround used by RF4."""
    if not window_visible(hwnd):
        return False
    if foreground_window() == hwnd and not window_minimized(hwnd):
        return True
    if window_minimized(hwnd):
        show_window(hwnd, 9)  # SW_RESTORE
    # Windows restricts SetForegroundWindow; an Alt key event often grants the
    # calling process permission to activate the requested game window.
    try:
        import pyautogui
        pyautogui.press('alt')
    except Exception:
        pass
    bring_window_to_top(hwnd)
    set_foreground_window(hwnd)
    time.sleep(delay)
    return foreground_window() == hwnd


def capture_window(hwnd: int) -> Image.Image:
    """Capture only the target HWND's client surface; never grab desktop pixels.

    PrintWindow asks the target process to render into our bitmap. If unsupported,
    BitBlt copies from that HWND's client DC. Neither path can include an overlapping
    Python/Tk window or desktop UI.
    """
    width, height = validate_resolution(client_size(hwnd))

    info = BitmapInfo()
    info.size = BitmapInfo.color_table.offset
    info.width, info.height = width, -height  # Top-down bitmap.
    info.planes, info.bits = 1, 32
    bits = ctypes.c_void_p()
    dc = make_dc(None)
    if not dc:
        raise RuntimeError("无法创建窗口截图缓冲区。")
    bitmap = previous = None
    source_dc = None
    try:
        bitmap = make_bitmap(dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
        if not bitmap or not bits.value:
            raise RuntimeError("无法创建窗口截图位图。")
        previous = select_object(dc, bitmap)
        if not previous:
            raise RuntimeError("无法初始化窗口截图位图。")
        # PW_CLIENTONLY: render the client area into a bitmap whose dimensions are
        # exactly GetClientRect's dimensions (not the decorated top-level window).
        captured = bool(print_window(hwnd, dc, 0x01))
        flush_gdi()
        pixels = ctypes.string_at(bits, width * height * 4)
        image = Image.frombytes("RGB", (width, height), pixels, "raw", "BGRX")
        if not captured or all(low == high for low, high in image.getextrema()):
            source_dc = get_dc(hwnd)
            if not source_dc or not bit_blt(dc, 0, 0, width, height, source_dc, 0, 0, 0x00CC0020):
                raise RuntimeError("游戏窗口不支持后台客户区采集；为避免截入遮挡窗口，已停止屏幕截图回退。")
            flush_gdi()
            pixels = ctypes.string_at(bits, width * height * 4)
            image = Image.frombytes("RGB", (width, height), pixels, "raw", "BGRX")
            if all(low == high for low, high in image.getextrema()):
                raise RuntimeError("游戏窗口返回空白客户区图像；未使用屏幕截图回退，以避免截入其他窗口。")
        return image
    finally:
        if source_dc:
            release_dc(hwnd, source_dc)
        if previous:
            select_object(dc, previous)
        if bitmap:
            delete_object(bitmap)
        delete_dc(dc)


def capture_for_region_picker(hwnd: int, dialog: tk.Toplevel, *,
                              activation_delay=DEFAULT_WINDOW_ACTIVATION_DELAY,
                              settle_delay=DEFAULT_CAPTURE_SETTLE_DELAY) -> Image.Image:
    """Capture the visible game client, temporarily removing app windows from the screen."""
    owner = dialog.master
    owner_was_visible = bool(owner.winfo_viewable())
    dialog_was_visible = bool(dialog.winfo_viewable())
    console = get_console_window()
    console_was_visible = bool(console and console != hwnd and window_visible(console))
    dialog.withdraw()
    if owner_was_visible:
        owner.withdraw()
    if console_was_visible:
        show_window(console, 0)  # SW_HIDE: do not capture the Python console over the game.
    try:
        dialog.update_idletasks()
        owner.update_idletasks()
        # A real desktop grab is required for GPU-rendered games; PrintWindow may
        # report success while returning a stale/black frame for these windows.
        show_window(hwnd, 9)  # SW_RESTORE
        activate_window(hwnd, delay=activation_delay)
        time.sleep(settle_delay)
        if foreground_window() != hwnd:
            raise RuntimeError("无法将游戏窗口置于前台。请关闭覆盖层或手动切到游戏后重试。")
        # Win32 client coordinates and ImageGrab must use physical pixels alike.
        # Otherwise a DPI-virtualized (e.g. 1280x720) box is applied to the
        # physical desktop, producing a wrong crop that is then stretched.
        with physical_pixel_coordinates():
            width, height = client_size(hwnd)
            origin = wintypes.POINT()
            if not client_to_screen(hwnd, ctypes.byref(origin)):
                raise RuntimeError("无法定位游戏客户区。")
            validate_resolution((width, height))
            image = ImageGrab.grab(
                bbox=(origin.x, origin.y, origin.x + width, origin.y + height),
                all_screens=True,
            ).convert("RGB")
            if image.size != (width, height):
                raise RuntimeError(
                    f"截图尺寸异常：获得 {image.width}×{image.height}，"
                    f"要求 {width}×{height}。"
                )
        return image
    finally:
        if console_was_visible:
            show_window(console, 8)  # SW_SHOWNA
        if owner_was_visible:
            owner.deiconify()
            owner.lift()
        if dialog_was_visible:
            dialog.deiconify()
            dialog.lift()
        dialog.update_idletasks()


def choose_capture(root, target=None, expected_size=None):
    root.title("选择截图窗口" if target is None else "截取底部两行")
    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)
    result = None
    candidates = []

    if target is None:
        ttk.Label(frame, text="选择游戏窗口。请先把宠物列表滚到顶部。").pack(anchor="w")
        choices = ttk.Combobox(frame, width=62, state="readonly")
        choices.pack(fill="x", pady=10)

        def refresh():
            candidates[:] = list_windows(get_ancestor(root.winfo_id(), 2))  # GA_ROOT
            choices["values"] = [f"{title}  [0x{hwnd:X}]" for hwnd, title in candidates]
            if candidates:
                index = next((i for i, (_, title) in enumerate(candidates)
                              if "azurpromilia" in title.lower()), 0)
                choices.current(index)
            else:
                choices.set("")

        refresh()
    else:
        ttk.Label(frame, text="请切回游戏，把左侧宠物栏滚动到底部。\n回到此窗口后选择截图方式，再框选新露出的两行。").pack(anchor="w")

    def selected_window():
        if target is not None:
            return target
        index = choices.current()
        if index < 0:
            messagebox.showwarning("选择窗口", "请先选择一个窗口。", parent=root)
            return None
        return candidates[index]

    def accept(selected, image):
        nonlocal result
        if expected_size is not None and image.size != expected_size:
            raise RuntimeError("游戏客户区尺寸已变化。请恢复首次截图时的窗口大小，或重新标定。")
        result = selected, image
        root.quit()

    def capture():
        selected = selected_window()
        if selected is None:
            return
        try:
            console = get_console_window()
            restore_console = console and console != selected[0] and window_visible(console)
            if restore_console:
                show_window(console, 0)  # SW_HIDE
            try:
                image = capture_window(selected[0])
            finally:
                if restore_console:
                    show_window(console, 8)  # SW_SHOWNA
            accept(selected, image)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("窗口直采失败", f"{error}\n可尝试「4 秒后截可见区」或「导入截图」。", parent=root)

    def capture_visible():
        selected = selected_window()
        if selected is None:
            return
        console = get_console_window()
        restore_console = console and console != selected[0] and window_visible(console)
        if restore_console:
            show_window(console, 0)  # SW_HIDE
        root.withdraw()

        def take_screenshot():
            error_message = None
            try:
                accept(selected, capture_visible_client(selected[0]))
            except (OSError, RuntimeError, ValueError) as error:
                error_message = str(error)
            finally:
                if restore_console:
                    show_window(console, 8)  # SW_SHOWNA
            if error_message is not None:
                root.deiconify()
                messagebox.showerror("可见区截图失败", error_message, parent=root)

        root.after(4000, take_screenshot)

    def import_capture():
        selected = selected_window()
        if selected is None:
            return
        try:
            width, height = validate_resolution(client_size(selected[0]))
            filename = filedialog.askopenfilename(
                parent=root, title=f"导入 {width}×{height} 的游戏客户区截图（不含标题栏和边框）",
                filetypes=[("图片", "*.png *.jpg *.jpeg *.bmp"), ("所有文件", "*.*")],
            )
            if not filename:
                return
            with Image.open(filename) as source:
                if source.size != (width, height):
                    raise RuntimeError(f"截图尺寸为 {source.width}×{source.height}，需要 {width}×{height}。请按客户区边缘重新截取，保留原始像素。")
                accept(selected, source.convert("RGB"))
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
            messagebox.showerror("导入失败", str(error), parent=root)

    ttk.Label(frame, text="可见区模式需在 4 秒内切回游戏，并确保游戏画面完整露出。\n导入模式请使用截图工具截取完整客户区，省去标题栏和边框。").pack(anchor="w", pady=(8, 0))
    buttons = ttk.Frame(frame)
    buttons.pack(fill="x", pady=(10, 0))
    if target is None:
        ttk.Button(buttons, text="刷新窗口", command=refresh).pack(side="left")
    ttk.Button(buttons, text="导入截图", command=import_capture).pack(side="right", padx=(4, 0))
    ttk.Button(buttons, text="4 秒后截可见区", command=capture_visible).pack(side="right", padx=(4, 0))
    ttk.Button(buttons, text="窗口直采", command=capture).pack(side="right", padx=(4, 0))
    root.deiconify()
    root.lift()
    root.mainloop()
    root.withdraw()
    frame.destroy()
    return result


class RegionPicker:
    def __init__(self, root, image: Image.Image, definitions, *, allow_cancel=False):
        self.image = image
        self.definitions = definitions
        self.regions: dict[str, dict[str, int]] = {}
        self.index = 0
        self.start: tuple[int, int] | None = None
        self.rect_id: int | None = None
        self.allow_cancel = allow_cancel
        self.action = None
        self.handles = []
        scale = min(1.0, 1600 / image.width, 900 / image.height,
                    (root.winfo_screenwidth() - 32) / image.width,
                    (root.winfo_screenheight() - 140) / image.height)
        preview = image.resize((round(image.width * scale), round(image.height * scale)),
                               Image.Resampling.LANCZOS)
        self.preview_size = preview.size
        self.root = root
        self.root.title("游戏 OCR 区域选择 — 拖动框选，Esc 取消")
        self.photo = ImageTk.PhotoImage(preview)
        self.frame = ttk.Frame(root)
        self.frame.pack()
        self.canvas = tk.Canvas(self.frame, width=preview.width, height=preview.height,
                                cursor="crosshair", highlightthickness=0)
        self.canvas.pack()
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self.canvas.tag_lower("all")
        self.label = tk.Label(self.frame, font=("Microsoft YaHei UI", 12), pady=8)
        self.label.pack()
        buttons = ttk.Frame(self.frame)
        buttons.pack(fill="x", pady=(0, 8))
        ttk.Button(buttons, text="保存", command=self.save_current).pack(side="right", padx=4)
        ttk.Button(buttons, text="撤回", command=self.undo).pack(side="right", padx=4)
        if allow_cancel:
            ttk.Button(buttons, text="取消", command=self.cancel).pack(side="right", padx=4)
        self.canvas.bind("<ButtonPress-1>", self.on_down)
        self.canvas.bind("<B1-Motion>", self.on_move)
        self.canvas.bind("<ButtonRelease-1>", self.on_up)
        self.prompt()

    def pick(self):
        self.root.deiconify()
        self.root.lift()
        self.root.mainloop()
        self.root.withdraw()
        self.frame.destroy()
        return self.regions if self.action == "save" else None

    def prompt(self):
        if self.index < len(self.definitions):
            self.label.config(text=f"{self.index + 1}/{len(self.definitions)}　{self.definitions[self.index][1]}\n拖动框选；保存前可拖动边框调整大小，撤回可重新框选。")
        else:
            self.action = "save"
            self.root.quit()

    def cancel(self):
        self.action = "cancel"
        self.root.quit()

    def undo(self):
        if self.rect_id:
            self.canvas.delete(self.rect_id)
        for handle in self.handles:
            self.canvas.delete(handle)
        self.handles.clear()
        self.rect_id = None
        self.start = None
        self.label.config(text="已撤回当前选框，请重新拖动框选。")

    def save_current(self):
        if not self.rect_id:
            self.label.config(text="请先框选区域，再点击保存。")
            return
        coords = self.canvas.coords(self.rect_id)
        x1, y1, x2, y2 = coords
        if abs(x2 - x1) < 5 or abs(y2 - y1) < 5:
            self.label.config(text="选区太小，请重新框选。")
            return
        preview_width, preview_height = self.preview_size
        left, right = (round(x * self.image.width / preview_width) for x in sorted((x1, x2)))
        top, bottom = (round(y * self.image.height / preview_height) for y in sorted((y1, y2)))
        key, _ = self.definitions[self.index]
        self.regions[key] = {"left": left, "top": top, "width": right-left, "height": bottom-top}
        self.index += 1
        self.rect_id = None
        for handle in self.handles:
            self.canvas.delete(handle)
        self.handles.clear()
        self.prompt()

    def on_down(self, event):
        if self.rect_id:
            x1, y1, x2, y2 = self.canvas.coords(self.rect_id)
            near = [(abs(event.x - x), abs(event.y - y)) for x, y in ((x1,y1),(x2,y1),(x1,y2),(x2,y2))]
            distances = [max(dx,dy) for dx,dy in near]
            closest = min(range(4), key=distances.__getitem__)
            if distances[closest] <= 12:
                self.start = (event.x, event.y)
                self.resize_corner = closest
                return
            if min(abs(event.x-x1),abs(event.x-x2)) <= 10 and min(y1,y2) <= event.y <= max(y1,y2):
                self.resize_corner = 4 if abs(event.x-x1) <= abs(event.x-x2) else 5
                self.start = (event.x,event.y)
                return
            if min(abs(event.y-y1),abs(event.y-y2)) <= 10 and min(x1,x2) <= event.x <= max(x1,x2):
                self.resize_corner = 6 if abs(event.y-y1) <= abs(event.y-y2) else 7
                self.start = (event.x,event.y)
                return
            self.label.config(text="拖动红框边缘调整大小；点击撤回后可重新框选。")
            return
        self.start = (event.x, event.y)
        self.rect_id = self.canvas.create_rectangle(event.x, event.y, event.x, event.y,
                                                     outline="#ff3030", width=3)

    def on_move(self, event):
        if self.start and self.rect_id:
            if hasattr(self, "resize_corner"):
                x1,y1,x2,y2 = self.canvas.coords(self.rect_id)
                c=self.resize_corner
                if c in (0,2,4): x1=event.x
                if c in (1,3,5): x2=event.x
                if c in (0,1,6): y1=event.y
                if c in (2,3,7): y2=event.y
                self.canvas.coords(self.rect_id,x1,y1,x2,y2)
            else:
                self.canvas.coords(self.rect_id, *self.start, event.x, event.y)

    def on_up(self, event):
        if not self.start:
            return
        x1, y1 = self.start
        x2, y2 = event.x, event.y
        self.start = None
        if hasattr(self, "resize_corner"):
            del self.resize_corner
            return
        preview_width, preview_height = self.preview_size
        x1, x2 = (max(0, min(x, preview_width)) for x in (x1, x2))
        y1, y2 = (max(0, min(y, preview_height)) for y in (y1, y2))
        left, right = (round(x * self.image.width / preview_width) for x in sorted((x1, x2)))
        top, bottom = (round(y * self.image.height / preview_height) for y in sorted((y1, y2)))
        if right - left < 5 or bottom - top < 5:
            self.label.config(text="选区太小，请重新拖动。")
            return
        self.label.config(text="已完成初始框选。拖动红框边缘微调，满意后点击保存；撤回可重选。")


def run_ocr(image_path: Path) -> tuple[str, str]:
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        try:
            _OCR_ENGINE = create_cnocr_engine()
        except RuntimeError as error:
            return f'{error}；请确认已在本程序使用的环境中安装 CnOCR。', ''
    result = _OCR_ENGINE.ocr_for_single_line(str(image_path))
    if isinstance(result, list):
        result = result[0] if result else {}
    text = result.get('text', '').strip() if isinstance(result, dict) else ''
    return 'CnOCR', text


def main():
    # Set DPI awareness before Tk creates any Windows handles.
    enable_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    root.resizable(False, False)
    root.protocol("WM_DELETE_WINDOW", root.quit)
    root.bind("<Escape>", lambda _event: root.quit())
    try:
        first_capture = choose_capture(root)
        if first_capture is None:
            return
        target, image = first_capture
        bottom_definitions = REGIONS[7:9]
        first_definitions = REGIONS[:7] + REGIONS[9:]
        regions = RegionPicker(root, image, first_definitions).pick()
        if regions is None:
            return
        bottom_capture = choose_capture(root, target, image.size)
        if bottom_capture is None:
            return
        _, bottom_image = bottom_capture
        bottom_regions = RegionPicker(root, bottom_image, bottom_definitions).pick()
        if bottom_regions is None:
            return
        save_report(root, target[1], image, bottom_image, regions | bottom_regions)
    finally:
        root.destroy()


def save_report(root, title, image, bottom_image, regions):
    OUT_DIR.mkdir(exist_ok=True)
    if CONFIG_PATH.exists():
        CONFIG_PATH.unlink()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report = {
        "captured_at": timestamp,
        "window": {"title": title, "client_width": image.width, "client_height": image.height},
        "coordinate_space": "window_client_pixels",
        "reference_size": {"width": image.width, "height": image.height},
        "regions": regions,
        "ocr": {},
    }
    for name, rect in regions.items():
        source = bottom_image if name in {'pet_row_5', 'pet_row_6'} else image
        left, top, width, height = (rect[key] for key in ("left", "top", "width", "height"))
        crop = source.crop((left, top, left + width, top + height))
        path = OUT_DIR / f"{timestamp}_{name}.png"
        crop.save(path)
        mode, text = run_ocr(path)
        report["ocr"][name] = {"image": path.name, "mode": mode, "text": text}
        print(f"\n[{name}] {path}\nOCR模式：{mode}\n识别结果：\n{text or '（无文字识别结果）'}")

    CONFIG_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n区域坐标和 OCR 报告：{CONFIG_PATH}")
    messagebox.showinfo("区域截取完成", f"已保存 {len(regions)} 个区域截图及 OCR 报告。\n\n{OUT_DIR}\n\n请检查截图文件名和 regions.json 中的坐标/识别文字。", parent=root)


if __name__ == "__main__":
    main()