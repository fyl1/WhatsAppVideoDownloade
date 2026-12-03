import ctypes
import json
import time
from ctypes import wintypes

from .desktop import WHATSAPP_PROCESSES, attributes, matches, process_name


def store_window_hint(process, window_class, title):
    return (not process and window_class == "WinUIDesktopWin32WindowClass"
            and title.strip().casefold() == "whatsapp")


def save_report(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def native_windows():
    import win32gui
    import win32process

    processes = {}

    def executable(handle):
        _, pid = win32process.GetWindowThreadProcessId(handle)
        if pid not in processes:
            processes[pid] = process_name(pid)
        return processes[pid]

    candidates = []

    def inspect(handle, _):
        name = executable(handle)
        window_class = win32gui.GetClassName(handle)
        recognized = name in WHATSAPP_PROCESSES
        if window_class == "ApplicationFrameWindow" and name == "applicationframehost.exe":
            children = []

            def collect(child, _):
                children.append(executable(child))
                return True

            win32gui.EnumChildWindows(handle, collect, None)
            recognized = any(child in WHATSAPP_PROCESSES for child in children)
        title = win32gui.GetWindowText(handle)
        title_hint = "whatsapp" in title.casefold()
        if recognized or title_hint:
            candidates.append({
                "handle": handle, "process": name or None, "class_name": window_class,
                "visible": bool(win32gui.IsWindowVisible(handle)),
                "minimized": bool(win32gui.IsIconic(handle)),
                "verified_desktop": recognized, "whatsapp_title_hint": title_hint,
                "store_window_hint": store_window_hint(name, window_class, title),
            })
        return True

    def safe_inspect(handle, data):
        try:
            return inspect(handle, data)
        except win32gui.error:
            # A window can disappear during enumeration.
            return True

    win32gui.EnumWindows(safe_inspect, None)
    return candidates


def native_report():
    windows = native_windows()
    ready = [window for window in windows
             if window["verified_desktop"] and window["visible"] and not window["minimized"]
             and window["class_name"] != "#32770"]
    if ready:
        message = f"Windows бачить вікно WhatsApp Desktop ({len(ready)}). Далі перевірте профіль UIA."
    elif any(window["verified_desktop"] for window in windows):
        message = "Windows знайшла WhatsApp Desktop. Розгорніть головне вікно й відкрийте чат."
    elif any(window["store_window_hint"] for window in windows):
        message = ("Windows бачить вікно, схоже на WhatsApp із Microsoft Store, але назва процесу "
                   "недоступна. Перевірте, чи UIA бачить вміст вікна.")
    elif windows:
        message = "Є вікна з назвою WhatsApp, але Windows не підтвердила, що це WhatsApp Desktop."
    else:
        message = "Windows не бачить вікна WhatsApp Desktop. Відкрийте застосунок із меню «Пуск»."
    return {"message": message, "windows": windows}


def profile_report(desktop):
    selectors = desktop.selectors
    try:
        webview = desktop.webview
    except RuntimeError as exc:
        return {"message": str(exc), "webview_matches": None}
    scope = webview if webview is not None else desktop.window
    # Read each scope once. This inspection never invokes buttons or scrolls.
    visible = [node for node in scope.descendants() if node.is_visible()]

    def matching(nodes, key):
        selector = selectors.get(key)
        return [node for node in nodes if matches(node, selector)] if selector else []

    header = matching(visible, "chat_title") or matching(visible, "webview_chat_title")
    chat_info = matching(visible, "chat_info") or matching(visible, "webview_chat_title")
    media = matching(visible, "media_tab")
    panels = matching(visible, "panel")
    store_grid = not panels
    if store_grid:
        panels = matching(visible, "webview_media_panel")
    rows = None
    videos = None
    captions = None
    if len(panels) == 1:
        children = [node for node in panels[0].descendants() if node.is_visible()]
        rows = matching(children, "webview_media_row" if store_grid else "message")
        videos = 0
        for row in rows:
            children = [node for node in row.descendants() if node.is_visible()]
            if matching(children, "webview_video_duration" if store_grid else "video"):
                videos += 1
                captions = (captions or 0) + int(bool(matching(children, "caption")))
    counts = {"chat_title": len(header), "chat_info": len(chat_info), "media_tab": len(media),
              "panel": len(panels), "message": len(rows) if rows is not None else None,
              "video": videos, "caption": captions}
    if webview is None and visible and all(node.element_info.control_type == "TitleBar" for node in visible):
        message = ("UIA бачить лише рамку Windows. Розгорніть WhatsApp, відкрийте чат "
                   "й запустіть обидві програми зі звичайними правами одного користувача.")
    elif len(header) != 1:
        message = "Заголовок чату не визначено однозначно. Наведіть курсор на назву відкритого чату."
    elif len(panels) != 1:
        message = ("Чат розпізнано, але профіль не визначив список медіа однозначно. "
                   "Відкрийте інформацію про групу, далі її медіафайли, і повторіть перевірку.")
    elif not videos:
        message = "Список медіа знайдено. Покажіть відео та зніміть діагностику елемента під курсором."
    elif not captions:
        message = "Відео знайдено. Покажіть оригінальне повідомлення з підписом і перевірте його під курсором."
    else:
        message = "Чат, відео та підпис розпізнано. Перевірте запис одного відео."
    return {"message": message, "webview_matches": int(webview is not None), "matches": counts}


def cursor_element(desktop, checkpoint):
    import win32gui

    for _ in range(20):
        checkpoint()
        time.sleep(0.25)
    checkpoint()
    point = win32gui.GetCursorPos()
    handle = win32gui.WindowFromPoint(point)
    root = desktop.window.handle
    is_child = ctypes.WinDLL("user32").IsChild
    is_child.argtypes = (wintypes.HWND, wintypes.HWND)
    is_child.restype = wintypes.BOOL
    if handle != root and not is_child(root, handle):
        return {"message": "Курсор поза вікном WhatsApp Desktop. Повторіть перевірку над потрібним елементом.",
                "elements": []}

    node = desktop.ui.from_point(*point)
    elements = []
    for level in range(12):
        checkpoint()
        data = attributes(node)
        keys = [name for name, selector in desktop.selectors.items() if selector and matches(node, selector)]
        data["matched_selectors"] = keys
        if level:
            data.pop("name", None)
        elements.append(data)
        if node.handle == root:
            break
        parent = node.parent()
        if parent is None or parent.element_info.runtime_id == node.element_info.runtime_id:
            break
        node = parent
    return {"message": "Елемент WhatsApp під курсором записано. Звіт містить його доступну назву.",
            "elements": elements}

