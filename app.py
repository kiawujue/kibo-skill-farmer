"""Main desktop application entry point.

Start from this folder with: python app.py
"""

import tkinter as tk
from pathlib import Path

import ocr_region_check as calibration
from task_manager import TaskManager

APP_BUILD = '分辨率自适应版 2026-12-09'


def main() -> None:
    calibration.enable_dpi_awareness()
    root = tk.Tk()
    TaskManager(root)
    # Makes it immediately apparent that the current source entry point was started.
    root.title('自动刷奇波特技')
    print(f'启动入口: {Path(__file__).resolve()} | 构建: {APP_BUILD}', flush=True)
    root.mainloop()


if __name__ == '__main__':
    main()