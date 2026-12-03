import ctypes
import json
import logging
import ntpath
import os
import re
import time
import unicodedata
from collections import deque
from statistics import median
from ctypes import wintypes
from datetime import date, datetime, timedelta
from functools import cached_property
from pathlib import Path

from .archive import Message, VIDEO_EXTENSIONS

LOG = logging.getLogger("wavd")
WHATSAPP_PROCESSES = {"whatsapp.exe", "whatsapp.root.exe"}
WEBVIEW_CLASS = "Microsoft.UI.Xaml.Controls.WebView2"
UIA_CONTROL_TYPES = {"Button", "DataItem", "Document", "Edit", "Group", "Pane", "Text", "Window"}


def attributes(control):
    info = control.element_info
    return {"name": info.name, "automation_id": info.automation_id,
            "control_type": info.control_type, "class_name": info.class_name}


def matches(control, selector):
    info = control.element_info
    return all(re.fullmatch(pattern, getattr(info, field) or "", re.IGNORECASE)
               for field, pattern in selector.items())


class ViewerOpenTimeout(RuntimeError):
    pass


def visible_pointer_points(rectangles, *, multiple=False):
    left = max(rect[0] for rect in rectangles)
    top = max(rect[1] for rect in rectangles)
    right = min(rect[2] for rect in rectangles)
    bottom = min(rect[3] for rect in rectangles)
    if right <= left or bottom <= top:
        return []
    fractions = [(2, 2), (1, 1), (3, 1), (1, 3), (3, 3)] if multiple else [(2, 2)]
    return [(left + (right - left) * x // 4, top + (bottom - top) * y // 4) for x, y in fractions]


def history_moved(before, after, direction):
    positions = {(key, kind): top for key, kind, top, _ in before if key}
    shifts = [top - positions[(key, kind)] for key, kind, top, _ in after
              if (key, kind) in positions]
    if shifts:
        change = median(shifts)
        return change >= 4 if direction == "up" else change <= -4
    return bool(positions and any(key for key, _, _, _ in after))


def native_save_dialog_handles(root, app_pids, selector):
    import win32gui
    import win32process

    name_pattern = selector.get("name")
    class_pattern = selector.get("class_name")
    if not name_pattern or not class_pattern:
        return []
    handles = []

    def is_app_window(handle):
        if handle == root:
            return True
        return win32process.GetWindowThreadProcessId(handle)[1] in app_pids

    def inspect(handle, _):
        try:
            if (not win32gui.IsWindowVisible(handle)
                    or not re.fullmatch(class_pattern, win32gui.GetClassName(handle), re.IGNORECASE)
                    or not re.fullmatch(name_pattern, win32gui.GetWindowText(handle), re.IGNORECASE)):
                return True
            owner = handle
            for _ in range(8):
                if not owner:
                    break
                if is_app_window(owner):
                    handles.append(handle)
                    break
                owner = win32gui.GetWindow(owner, 4)  # GW_OWNER
        except win32gui.error:
            pass  # A top-level window can disappear during enumeration.
        return True

    win32gui.EnumWindows(inspect, None)
    return handles


def descendants_with_id(parent, automation_id, criteria):
    from pywinauto.uia_defines import IUIA

    uia = IUIA()
    dll = uia.UIA_dll
    condition = uia.iuia.CreatePropertyConditionEx(
        dll.UIA_AutomationIdPropertyId, automation_id, dll.PropertyConditionFlags_IgnoreCase
    )
    if criteria:
        condition = uia.iuia.CreateAndCondition(condition, uia.build_condition(**criteria))
    # pywinauto 0.6.9's public descendants() omits filtering by AutomationId.
    elements = parent.element_info._get_elements(uia.tree_scope["descendants"], condition)
    return [parent.backend.generic_wrapper_class(info) for info in elements]


def process_image_path(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD,
                                                 wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(buffer))
        if kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
            return buffer.value
        return ""
    finally:
        kernel.CloseHandle(handle)


def process_name(pid):
    return ntpath.basename(process_image_path(pid)).casefold()


def process_version(pid):
    import win32api
    from pywintypes import error as Win32Error

    path = process_image_path(pid)
    if not path:
        return None
    try:
        info = win32api.GetFileVersionInfo(path, "\\")
    except (OSError, Win32Error):
        return None
    high, low = info["FileVersionMS"], info["FileVersionLS"]
    return f"{high >> 16}.{high & 65535}.{low >> 16}.{low & 65535}" if high or low else None


UIA_FIXTURE_TITLE = "Тестова бесіда Windows UI Automation"
UIA_FIXTURE_TEXT = "Виліт 2 — вигадане повідомлення симулятора"
UIA_FIXTURE_SAVE = "Зберегти тестовий запис"
UIA_FIXTURE_DONE = "Тестову кнопку натиснуто через Windows"
NEUTRAL_TEXT_SAMPLES = ("Виліт 2 — тест симулятора", UIA_FIXTURE_TEXT)


def inspect_uia_fixture(handle, checkpoint):
    from pywinauto import Desktop as WindowsDesktop
    from win32process import GetWindowThreadProcessId

    if GetWindowThreadProcessId(handle)[1] != os.getpid():
        raise RuntimeError("Windows не підтвердила локальне тестове вікно програми.")
    window = WindowsDesktop(backend="uia").window(handle=handle).wrapper_object()
    for name in (UIA_FIXTURE_TITLE, UIA_FIXTURE_TEXT, UIA_FIXTURE_SAVE):
        checkpoint()
        found = window.descendants(title=name)
        if len(found) != 1:
            raise RuntimeError(f"Windows не розпізнала тестовий елемент «{name}».")
    found[0].invoke()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        checkpoint()
        if window.descendants(title=UIA_FIXTURE_DONE):
            return "Заголовок · Готово\nТестовий текст · Готово\nКнопка збереження · Готово"
        time.sleep(0.05)
    raise RuntimeError("Windows знайшла кнопку, але її дію не вдалося підтвердити.")


def find_whatsapp_window(windows, selector, lookup=process_name):
    names = {}

    def executable(pid):
        if pid not in names:
            names[pid] = lookup(pid).casefold()
        return names[pid]

    candidates = {}
    for window in windows:
        if not window.handle or not window.is_visible():
            continue
        info = window.element_info
        if info.class_name == "#32770":
            continue
        pid = info.process_id
        if executable(pid) in WHATSAPP_PROCESSES:
            candidates[window.handle] = (window, {pid})
        elif info.class_name == "ApplicationFrameWindow" and executable(pid) == "applicationframehost.exe":
            app_pids = {child.element_info.process_id for child in window.children()
                        if executable(child.element_info.process_id) in WHATSAPP_PROCESSES}
            if app_pids:
                candidates[window.handle] = (window, app_pids)

    if not candidates:
        raise RuntimeError("Вікно WhatsApp Desktop не знайдено. Розгорніть його з панелі завдань "
                           "і відкрийте потрібний чат.")
    if selector:
        preferred = [item for item in candidates.values() if matches(item[0], selector)]
        if len(preferred) == 1:
            return preferred[0]
    if len(candidates) == 1:
        return next(iter(candidates.values()))
    raise RuntimeError("Знайдено кілька вікон WhatsApp Desktop. Залиште відкритим лише вікно з потрібним чатом.")


def parse_timestamp(value, formats):
    for pattern in formats:
        try:
            return datetime.strptime(value.strip(), pattern).isoformat()
        except ValueError:
            continue
    return None


def can_read_exclusively(path):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        return False
    kernel.CloseHandle(handle)
    return True


class Desktop:
    def __init__(self, profile, checkpoint, *, activity=None):
        from pywinauto import Desktop as UIADesktop
        from pywinauto import ElementNotFoundError

        from .diagnostics import native_windows

        self.ui = UIADesktop(backend="uia")
        self.profile = profile
        self.checkpoint = checkpoint
        self.activity = activity
        self.selectors = profile["selectors"]
        self.timeout = float(profile.get("timeout", 15))
        self.file_write_timeout = float(profile.get("file_write_timeout", 60))
        self.navigation_timeout = float(profile.get("navigation_timeout", 6))
        LOG.info("Перевіряємо вікна й процеси WhatsApp Desktop")
        native = [item for item in native_windows()
                  if item["visible"] and not item["minimized"]
                  and item["class_name"] not in ("#32770", "ApplicationFrameWindow")]
        verified = [item for item in native if item["verified_desktop"]]
        store_hints = [item for item in native if item["store_window_hint"]]
        LOG.info("Вікна Windows: підтверджених %d, схожих на версію зі Store %d", len(verified), len(store_hints))
        windows = []
        direct = verified if verified else store_hints
        if len(direct) == 1:
            try:
                LOG.info("Підключаємося до знайденого вікна за його дескриптором")
                window = self.ui.window(handle=direct[0]["handle"]).wrapper_object()
                if not verified:
                    self.window = window
                    self.app_pids = {window.element_info.process_id}
                    LOG.info("Назва процесу недоступна. Підключилися за ознаками вікна WhatsApp із Store")
                    return
                windows = [window]
            except (ElementNotFoundError, OSError):
                LOG.info("UIA не відкрила підтверджене вікно за його дескриптором")
        if not windows:
            LOG.info("Шукаємо вікно в переліку UI Automation")
        self.window, self.app_pids = find_whatsapp_window(
            windows or self.ui.windows(visible_only=True), self.selectors.get("window", {}))
        LOG.info("Вікно WhatsApp Desktop знайдено: %s", self.window.element_info.class_name)

    def controls(self, parent, name, *, visible_only=True):
        selector = self.selectors.get(name)
        if not selector:
            return []
        kind = selector.get("control_type")
        criteria = {"control_type": kind} if kind in UIA_CONTROL_TYPES else {}
        automation_id = selector.get("automation_id", "")
        if (re.fullmatch(r"[A-Za-z0-9_-]+", automation_id)
                and hasattr(type(parent.element_info), "_get_elements")):
            candidates = descendants_with_id(parent, automation_id, criteria)
        else:
            candidates = parent.descendants(**criteria)
        return [control for control in candidates
                if matches(control, selector) and (not visible_only or control.is_visible())]

    def one(self, parent, name, required=True):
        found = self.controls(parent, name)
        if len(found) > 1 or (required and not found):
            raise RuntimeError(f"Селектор {name}: знайдено елементів {len(found)}")
        return found[0] if found else None

    @cached_property
    def webview(self):
        if (self.selectors.get("webview")
                and self.window.element_info.class_name == "WinUIDesktopWin32WindowClass"):
            LOG.info("Шукаємо вбудовану панель у гілці Windows InputSite")
            native = {}
            for bridge in self.window.children(class_name="Microsoft.UI.Content.DesktopChildSiteBridge"):
                for site in bridge.children(class_name="InputSiteWindowClass"):
                    for pane in site.children(class_name=WEBVIEW_CLASS):
                        info = pane.element_info
                        if info.automation_id == "WebView" and pane.is_visible():
                            native[info.runtime_id or pane.handle or id(pane)] = pane
            if len(native) == 1:
                LOG.info("Вбудовану панель WhatsApp знайдено за її гілкою Windows")
                return next(iter(native.values()))
            if len(native) > 1:
                raise RuntimeError(f"У гілці Windows знайдено кілька вбудованих панелей WhatsApp ({len(native)}).")
            LOG.info("Гілка InputSite недоступна. Пошук панелі за профілем UIA")
        return self.one(self.window, "webview", required=False)

    def wait(self, get, label, timeout=None):
        activity = getattr(self, "activity", None)
        if activity:
            captions = {"save_dialog": "діалог збереження", "viewer": "переглядач відео", "scroll": "прокрутка",
                        "chat_info": "інформація про чат", "media_tab": "вкладка медіа"}
            activity(f"Очікуємо Windows · {captions.get(label, label)}")
        limit = self.timeout if timeout is None else timeout
        end = time.monotonic() + limit
        polls = 0
        LOG.info("Очікуємо %s. Ліміт пошуку: %g с", label, limit)
        while time.monotonic() < end:
            started = time.monotonic()
            self.checkpoint()
            end += time.monotonic() - started
            polls += 1
            try:
                result = get()
            except Exception as exc:
                # WinUI may remove a node after enumeration but before pywinauto wraps it.
                stale_wrapper = isinstance(exc, KeyError) and exc.args == (None,)
                unavailable = getattr(exc, "hresult", 0) in (-2147220991, 0x80040201)
                if not (stale_wrapper or unavailable):
                    raise
                LOG.debug("Елемент UIA зник під час оновлення екрана: %s", label)
                result = None
            if result is not None:
                LOG.info("Отримано %s. Перевірок: %d", label, polls)
                return result
            time.sleep(0.25)
        LOG.warning("Не отримано %s. Перевірок: %d", label, polls)
        raise TimeoutError(f"UIA: час очікування вичерпано ({label})")

    def text(self, parent, name):
        control = self.one(parent, name, required=False)
        if control is None:
            return None
        property_name = self.profile.get("text_properties", {}).get(name, "name")
        return getattr(control.element_info, property_name)

    def message(self, row, chat):
        id_field = self.profile.get("id_property", "automation_id")
        identity = getattr(row.element_info, id_field) or ""
        id_match = re.fullmatch(self.profile["message_id_pattern"], identity)
        if not id_match:
            raise RuntimeError("UIA не надав стабільний ID відеоповідомлення")
        caption = self.text(row, "caption")
        raw_date = self.text(row, "sent_at") or ""
        timestamp = parse_timestamp(raw_date, self.profile["date_formats"])
        return Message(chat, id_match.group(1), timestamp, self.text(row, "sender") or "",
                       caption or "", "read" if caption is not None else "review")

    def open_media(self):
        LOG.info("Перевіряємо, чи вже відкрито список медіа")
        if self.navigation_element("panel") is not None:
            LOG.info("Список медіа вже відкрито")
            return
        steps = (("chat_info", "кнопку інформації про чат"),
                 ("media_tab", "вкладку «Медіафайли»"))
        for name, label in steps:
            if self.selectors.get(name):
                if name == "chat_info" and self.navigation_element("media_tab") is not None:
                    LOG.info("Вкладка медіа вже доступна")
                    continue
                element = self.navigation_control(name, label)
                LOG.info("Активуємо %s", label)
                element.invoke()
                LOG.info("Команда UIA виконана: %s", name)

    def navigation_element(self, name, *, required=False):
        webview = self.webview
        if webview is not None:
            element = self.one(webview, name, required=False)
            if element is not None:
                return element
            if name == "chat_info":
                header = self.one(webview, "webview_chat_title", required=False)
                if header is not None:
                    LOG.info("Використовуємо кнопку «Інформація про групу» у панелі WhatsApp Desktop")
                    return header
            if name == "media_tab":
                media = self.group_media_link(webview)
                if media is not None:
                    return media
            if name == "panel":
                media_panel = self.one(webview, "webview_media_panel", required=False)
                if media_panel is not None:
                    return media_panel
        return self.one(self.window, name, required=required)

    def media_rows(self, panel):
        selector = self.selectors.get("webview_media_panel")
        store_grid = bool(selector and matches(panel, selector))
        row_selector = "webview_media_row" if store_grid else "message"
        video_selector = "webview_video_duration" if store_grid else "video"
        return [(row, self.controls(row, video_selector)) for row in self.controls(panel, row_selector)]

    def inspect_media(self, chat_title):
        self.verify_chat(chat_title)
        self.open_media()
        panel = self.navigation_control("panel", "список медіафайлів")
        rows = [(row, videos) for row, videos in self.media_rows(panel) if len(videos) == 1]
        if not rows:
            return "Список медіа відкрито. Видимих відео за профілем не знайдено.", "error"
        row, _ = rows[0]
        id_field = self.profile.get("id_property", "automation_id")
        identity = getattr(row.element_info, id_field) or ""
        if not re.fullmatch(self.profile["message_id_pattern"], identity):
            return (f"Список медіа знайдено. Видимих відео: {len(rows)}. "
                    "Сітка не надає стабільного ID повідомлення. Підпис і прив’язку до відео "
                    "потрібно перевірити в оригінальному повідомленні.", "attention")
        if not (self.text(row, "caption") or "").strip():
            return "Відео розпізнано. Для перевірки підпису відкрийте повідомлення з текстом.", "attention"
        return "Відео та підпис розпізнано.", "ok"

    def count_chat_videos(self):
        return sum(1 for _ in self.chat_video_rows())

    def chat_video_rows(self, scope=None):
        scope = self.webview if scope is None else scope
        if scope is None:
            return
        for row in self.controls(scope, "chat_video_message"):
            self.checkpoint()
            content = self.one(row, "chat_message_content", required=False)
            if content is not None and self.controls(content, "chat_video_marker"):
                yield content

    def inspect_open_viewer(self):
        preview = self.open_viewer_controls()
        return bool(preview[1].strip()) if preview is not None else None

    def viewer_marker(self):
        webview = self.webview
        return self.one(webview, "viewer_go_to_message", required=False) if webview is not None else None

    def open_viewer_controls(self):
        jump = self.viewer_marker()
        if jump is None:
            return None
        toolbar = jump.parent()
        if toolbar is None:
            LOG.debug("Панель переглядача вже перебудовується")
            return None
        save = self.one(toolbar, "viewer_save", required=False)
        if save is None:
            return None
        caption = self.one(toolbar, "viewer_caption_container", required=False)
        return save, self.read_viewer_caption(caption) if caption is not None else ""

    def read_viewer_caption(self, container):
        parts = []
        seen = set()
        for control in self.controls(container, "viewer_caption_text"):
            info = control.element_info
            identity = info.runtime_id
            if identity:
                if identity in seen:
                    continue
                seen.add(identity)
            text = info.name or ""
            if text:
                if parts and not parts[-1].endswith(("\r", "\n")) and not text.startswith(("\r", "\n")):
                    parts.append("\n")
                parts.append(text)
        if parts:
            LOG.info("Підпис зчитано з текстових елементів переглядача")
        return "".join(parts)

    def chat_preview(self, chat_title):
        preview = self.open_viewer_controls()
        if preview is not None:
            return preview
        if not self.selectors.get("chat_video_open"):
            return None
        content = next(self.chat_video_rows(), None)
        if content is None:
            return None
        return self.open_chat_video(chat_title, content)

    def close_open_viewer(self):
        preview = self.open_viewer_controls()
        if preview is None:
            return
        close = self.viewer_close_button(preview)
        if close is None:
            raise RuntimeError("Не знайдено кнопку закриття у відкритому переглядачі WhatsApp.")
        self.checkpoint()
        LOG.info("Закриваємо відкритий переглядач перед обходом історії")
        close.invoke()
        try:
            self.wait(lambda: True if self.viewer_marker() is None else None,
                      "закриття переглядача", timeout=self.navigation_timeout)
        except TimeoutError as exc:
            raise RuntimeError("Переглядач WhatsApp залишився відкритим. Закрийте його перед обходом.") from exc
        LOG.info("Переглядач закрито")

    def viewer_close_button(self, preview):
        button, _ = preview
        toolbar = button.parent()
        return self.one(toolbar, "viewer_close", required=False) if toolbar is not None else None

    def open_chat_video(self, chat_title, content):
        from pywinauto.uia_defines import NoPatternInterfaceError

        selector = self.selectors["chat_video_open"]
        candidates = [node for node in content.children(control_type="Button")
                      if matches(node, selector) and node.is_visible()]
        if len(candidates) != 1:
            raise RuntimeError("Кнопка відкриття пробного відео не визначена однозначно.")
        self.verify_chat(chat_title)
        self.checkpoint()
        LOG.info("Відкриваємо відео з повідомлення та перевіряємо стан переглядача")
        try:
            candidates[0].invoke()
        except NoPatternInterfaceError:
            from pywinauto import mouse

            mouse.click(coords=self.history_pointer(candidates[0]))
        try:
            return self.wait(self.open_viewer_controls, "переглядач після відкриття відео",
                             timeout=self.navigation_timeout)
        except TimeoutError as exc:
            raise ViewerOpenTimeout("Дія в повідомленні не відкрила переглядач із «Зберегти як…». "
                                    "Відкрийте одне відео вручну й повторіть пробний запуск.") from exc

    def chat_history(self):
        scope = self.webview
        if scope is None or not self.selectors.get("chat_video_open"):
            return None
        return self.one(scope, "chat_history_panel", required=False)

    def is_self_chat(self, panel, *, evidence=None):
        scope = self.webview
        if scope is None or not panel.is_visible():
            return False
        history = panel.rectangle()
        header_left = history.left - 60
        header_top = history.top - 120
        own_title = r".+\s+\((?:Ви|You)\)"
        self_subtitle = r"(?:Надіслати собі|Message yourself)"
        combined = re.compile(rf"{own_title}(?:\s*[,·—-]\s*|\s+){self_subtitle}", re.IGNORECASE)
        titles = []
        subtitles = []
        shared = False
        help_text = False
        pending = deque([(scope, 0)])
        for _ in range(180):
            if not pending:
                break
            self.checkpoint()
            node, depth = pending.popleft()
            rect = node.rectangle()
            bounded = rect.left < rect.right and rect.top < rect.bottom
            if bounded and (rect.right <= header_left or rect.left >= history.right
                            or rect.bottom <= header_top or rect.top >= history.top):
                continue
            if (bounded and header_left <= rect.left < history.right
                    and header_top <= rect.top < rect.bottom <= history.top and node.is_visible()):
                name = "".join(char for char in (node.element_info.name or "")
                               if unicodedata.category(char) != "Cf")
                name = " ".join(name.split())
                if combined.fullmatch(name):
                    shared = True
                    break
                if re.fullmatch(own_title, name, re.IGNORECASE):
                    titles.append(rect)
                    try:
                        hint = getattr(node.element_info.element, "CurrentHelpText", None)
                    except Exception:
                        hint = None  # An optional provider property must not break verification.
                    if isinstance(hint, str) and re.fullmatch(self_subtitle, " ".join(hint.split()), re.IGNORECASE):
                        help_text = True
                if re.fullmatch(self_subtitle, name, re.IGNORECASE):
                    subtitles.append(rect)
            if depth < 10:
                pending.extend((child, depth + 1) for child in node.children())
        paired = any(abs(title.left - subtitle.left) <= 32 and title.top <= subtitle.top <= title.bottom + 28
                     for title in titles for subtitle in subtitles)
        confirmed = shared or paired or help_text
        if evidence is not None:
            evidence.update(title=bool(titles) or shared, subtitle=bool(subtitles) or shared, help_text=help_text)
        LOG.info("UIA: ознаки чату із собою. Заголовок: %s. Підпис: %s. Підказка заголовка: %s. Підтверджено: %s",
                 bool(titles) or shared, bool(subtitles) or shared, help_text, confirmed)
        return confirmed

    def history_pointer(self, element, *, viewport=None):
        import win32gui

        self.window.set_focus()
        root = self.window.handle
        for _ in range(6):
            if win32gui.GetForegroundWindow() == root:
                break
            self.checkpoint()
            time.sleep(0.08)
        else:
            raise RuntimeError("Windows не активувала WhatsApp. Клацніть його вікно й повторіть.")

        def bounds(node):
            rect = node.rectangle()
            return rect.left, rect.top, rect.right, rect.bottom

        left, top, right, bottom = win32gui.GetClientRect(root)
        client = (*win32gui.ClientToScreen(root, (left, top)), *win32gui.ClientToScreen(root, (right, bottom)))
        rectangles = [bounds(element), client]
        if viewport is not None:
            rectangles.append(bounds(viewport))
        points = visible_pointer_points(rectangles, multiple=viewport is not None)
        if not points:
            raise RuntimeError("Панель WhatsApp поза видимою областю вікна.")
        is_child = ctypes.WinDLL("user32").IsChild
        is_child.argtypes = (wintypes.HWND, wintypes.HWND)
        is_child.restype = wintypes.BOOL
        for point in points:
            child = win32gui.WindowFromPoint(point)
            if win32gui.GetForegroundWindow() == root and (child == root or is_child(root, child)):
                return point
        raise RuntimeError("Видиму частину історії WhatsApp перекрито. Розгорніть вікно й повторіть.")

    def history_signature(self, panel):
        signature = []
        for node in panel.children():
            if node.is_visible():
                info = node.element_info
                rect = node.rectangle()
                signature.append((info.runtime_id, info.control_type, rect.top, rect.bottom))
        return tuple(signature)

    def turn_history(self, panel, signature, direction="up"):
        from pywinauto import mouse
        from pywinauto.uia_defines import NoPatternInterfaceError

        for attempt in range(2):
            self.checkpoint()
            viewport = panel.parent()
            direction_label = "вгору" if direction == "up" else "вниз"
            for candidate in ((panel, viewport) if attempt == 0 else ()):
                if candidate is None:
                    continue
                try:
                    if candidate.iface_scroll.CurrentVerticallyScrollable:
                        if direction == "down" and candidate.iface_scroll.CurrentVerticalScrollPercent >= 99.95:
                            LOG.info("UI Automation підтвердила найновішу позицію в історії")
                            return None
                        LOG.info("Прокручуємо історію %s через UI Automation", direction_label)
                        candidate.scroll(direction, "line")
                        break
                except NoPatternInterfaceError:
                    continue
            else:
                LOG.info("Прокручуємо %s колесом у видимій частині історії WhatsApp", direction_label)
                mouse.scroll(coords=self.history_pointer(panel, viewport=viewport or self.webview),
                             wheel_dist=3 if direction == "up" else -3)

            def changed():
                current = self.chat_history()
                if current is not None and history_moved(signature, self.history_signature(current), direction):
                    return current
                return None

            try:
                return self.wait(changed, "зміна видимих повідомлень", timeout=self.navigation_timeout)
            except TimeoutError:
                LOG.info("Рух історії %s не підтверджено. Спроба %d із 2.", direction_label, attempt + 1)
        return None

    def newest_history_panel(self, chat_title, panel):
        if self.open_viewer_controls() is not None:
            raise RuntimeError("Закрийте переглядач і відкрийте історію чату.")
        LOG.info("Шукаємо найновішу видиму частину історії")
        for _ in range(int(self.profile.get("max_pages", 2000))):
            self.checkpoint()
            self.verify_chat(chat_title)
            signature = self.history_signature(panel)
            if not signature:
                raise RuntimeError("Історія не надає видимих рядків.")
            newer = self.turn_history(panel, signature, direction="down")
            if newer is None:
                return panel
            panel = newer
        raise RuntimeError("Не вдалося знайти найновішу ділянку історії в межах ліміту.")

    def count_chat_history(self, chat_title, panel, record):
        panel = self.newest_history_panel(chat_title, panel)
        seen = set()
        for _ in range(int(self.profile.get("max_pages", 2000))):
            self.checkpoint()
            self.verify_chat(chat_title)
            signature = self.history_signature(panel)
            if not signature:
                raise RuntimeError("Історія не надає видимих рядків.")
            for content in reversed(list(self.chat_video_rows(panel))):
                key = content.element_info.runtime_id
                if key is None:
                    raise RuntimeError("Windows не надала ID видимого рядка для підрахунку.")
                if key in seen:
                    continue
                seen.add(key)
                length = ""
                for marker in self.controls(content, "chat_video_marker"):
                    found = re.search(r"\b\d{1,2}:\d{2}(?::\d{2})?$", marker.element_info.name or "")
                    if found:
                        length = found.group(0)
                        break
                record(length)
            panel = self.turn_history(panel, signature)
            if panel is None:
                return
        raise RuntimeError("Досягнуто ліміт ділянок історії під час підрахунку.")

    def text_post_rows(self, panel):
        for _, body in self.visible_text_posts(panel):
            yield body

    def visible_text_posts(self, panel, *, diagnostics=None, neutral_fallback=False):
        for row in self.controls(panel, "chat_video_message"):
            self.checkpoint()
            if diagnostics is not None:
                diagnostics["rows"] += 1
            if self.controls(row, "chat_video_marker", visible_only=False):
                if diagnostics is not None:
                    diagnostics["videos"] += 1
                continue
            body = self.text_message_body(row)
            if neutral_fallback and not body.strip():
                body = self.neutral_test_row_text(row)
                if body and diagnostics is not None:
                    diagnostics["fallback"] += 1
            if body:
                if diagnostics is not None and body.strip():
                    diagnostics["read"] += 1
                yield row, body

    def neutral_test_row_text(self, row):
        from comtypes import COMError
        from pywinauto.uia_defines import NoPatternInterfaceError

        def read_sample(text_range):
            if not text_range:
                return ""
            longest = max(map(len, NEUTRAL_TEXT_SAMPLES))
            rect = row.rectangle()
            for sample in NEUTRAL_TEXT_SAMPLES:
                match = text_range.FindText(sample, False, True)
                if not match:
                    continue
                coords = match.GetBoundingRectangles() or ()
                if any(visible_pointer_points(((rect.left, rect.top, rect.right, rect.bottom),
                                               (left, top, left + width, top + height)))
                       for left, top, width, height in zip(coords[::4], coords[1::4], coords[2::4], coords[3::4])):
                    candidate = text_range.GetText(longest + 1) or ""
                    if len(candidate) <= longest and candidate.strip().casefold() == sample.casefold():
                        return candidate.strip()
            return ""

        try:
            body = read_sample(row.iface_text.DocumentRange)
            if body:
                return body
        except (NoPatternInterfaceError, COMError):
            pass
        try:
            parent = row.parent()
            for _ in range(8):
                self.checkpoint()
                if parent is None:
                    break
                if parent.element_info.control_type == "Document":
                    return read_sample(parent.iface_text.RangeFromChild(row.element_info.element))
                parent = parent.parent()
        except (NoPatternInterfaceError, COMError):
            pass
        return ""

    def chat_message_date(self, panel, row):
        panel_top = panel.rectangle().top
        row_top = row.rectangle().top
        row_selector = self.selectors["chat_video_message"]
        today = date.today()
        relative_dates = {
            "сьогодні": today, "today": today,
            "вчора": today - timedelta(days=1), "учора": today - timedelta(days=1),
            "yesterday": today - timedelta(days=1),
        }
        candidates = []

        def visit(node, depth):
            self.checkpoint()
            if depth > 12 or not node.is_visible() or matches(node, row_selector):
                return
            rect = node.rectangle()
            if rect.top >= row_top or rect.bottom <= panel_top:
                return
            info = node.element_info
            if (info.control_type in ("Group", "Separator", "Text")
                    and panel_top <= rect.top < rect.bottom <= row_top):
                label = (info.name or "").strip()
                day = relative_dates.get(label.casefold())
                if day is not None:
                    candidates.append((rect.bottom, day.isoformat()))
                elif re.fullmatch(r"(?:\d{1,2}\.\d{1,2}\.\d{2}(?:\d{2})?|\d{4}-\d{2}-\d{2})", label):
                    parsed = parse_timestamp(label, ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d"))
                    if parsed:
                        candidates.append((rect.bottom, parsed.partition("T")[0]))
            for child in node.children():
                visit(child, depth + 1)

        for child in panel.children():
            visit(child, 0)
        return max(candidates)[1] if candidates else None

    def text_message_body(self, row):
        parts = []

        def read(node, inside_text=False):
            info = node.element_info
            if not node.is_visible() or info.control_type == "Button":
                return
            classes = (info.class_name or "").split()
            selectable = "selectable-text" in classes
            marked = selectable or "copyable-text" in classes
            if info.name and (selectable or ((inside_text or marked) and info.control_type in ("Text", "Hyperlink"))):
                parts.append(info.name)
                return
            for child in node.children():
                read(child, inside_text or marked)

        read(row)
        return "\n".join(parts)

    def walk_chat_history(self, chat_title, panel, visit, *, visit_text=None):
        if self.open_viewer_controls() is not None:
            raise RuntimeError("Закрийте переглядач і залиште відкритою історію чату.")
        count = 0
        handled = set()
        for page in range(1, int(self.profile.get("max_pages", 2000)) + 1):
            self.checkpoint()
            self.verify_chat(chat_title)
            signature = self.history_signature(panel)
            if not signature:
                raise RuntimeError("Панель історії не надає видимих рядків для перевірки прокрутки.")
            if visit_text:
                visible_text = 0
                for body in self.text_post_rows(panel):
                    visible_text += 1
                    visit_text(body)
                LOG.info("Історія чату, ділянка %d. Розпізнано текстових повідомлень без відео: %d",
                         page, visible_text)
            visible = list(self.chat_video_rows(panel)) if visit is not None else []
            keys = [row.element_info.runtime_id for row in visible]
            if any(not key for key in keys) or len(set(keys)) != len(keys):
                raise RuntimeError("Windows не надала унікальних ID видимих відео. Обхід зупинено.")
            pending = [index for index, key in enumerate(keys) if key not in handled]
            if visit is None:
                LOG.info("Історія чату, ділянка %d. Перевірено текстові повідомлення", page)
            else:
                LOG.info("Історія чату, ділянка %d. Видимих відео: %d, ще не оброблено: %d",
                         page, len(visible), len(pending))
            for index in reversed(pending):
                self.checkpoint()
                fresh = list(self.chat_video_rows(panel))
                if [row.element_info.runtime_id for row in fresh] != keys or self.history_signature(panel) != signature:
                    raise RuntimeError("Список повідомлень змінився. Зупинено для перевірки.")
                try:
                    preview = self.open_chat_video(chat_title, fresh[index])
                except ViewerOpenTimeout:
                    if self.viewer_marker() is not None or self.dialogs():
                        raise
                    self.verify_chat(chat_title)
                    current = self.chat_history()
                    if current is None or self.history_signature(current) != signature:
                        raise
                    LOG.warning("Переглядач не відкрився. Зберігаємо доступний текст повідомлення й рухаємося далі.")
                    visit((None, self.text_message_body(fresh[index])))
                    handled.add(keys[index])
                    count += 1
                    panel = current
                    continue
                close = self.viewer_close_button(preview)
                if close is None:
                    raise RuntimeError("У переглядачі не знайдено кнопку закриття. Обхід зупинено.")
                try:
                    visit(preview)
                    count += 1
                except BaseException:
                    try:
                        close.invoke()
                    except Exception:
                        LOG.exception("Не вдалося закрити переглядач після помилки")
                    raise
                close.invoke()

                def back_in_chat():
                    if self.viewer_marker() is not None:
                        return None
                    current = self.chat_history()
                    if current is not None and self.history_signature(current) == signature:
                        return current
                    return None

                try:
                    panel = self.wait(back_in_chat, "повернення до тієї самої позиції в історії",
                                      timeout=self.navigation_timeout)
                except TimeoutError as exc:
                    raise RuntimeError("Після закриття відео попередня позиція в чаті не відновилася. "
                                       "Обхід зупинено.") from exc
                handled.add(keys[index])
            panel = self.turn_history(panel, signature)
            if panel is None:
                LOG.info("Обхід завершено після двох прокруток без зміни видимих повідомлень.")
                return count
        raise RuntimeError("Досягнуто ліміт ділянок історії.")

    def group_media_link(self, webview):
        label = self.profile.get("group_media_label")
        if not label:
            return None
        allowed = {"Button", "Hyperlink", "ListItem"}
        candidates = [item for item in webview.descendants(title=label)
                      if item.element_info.control_type in allowed and item.is_visible()]
        if not candidates:
            pattern = re.escape(label) + r"(?:\s+\d+)?"
            candidates = [item for item in webview.descendants(control_type="Button")
                          if matches(item, {"name": pattern}) and item.is_visible()]
        if len(candidates) > 1:
            raise RuntimeError("Знайдено кілька рядків медіафайлів групи. Потрібна діагностика під курсором.")
        if candidates:
            LOG.info("Рядок медіафайлів групи знайдено за доступною назвою")
            return candidates[0]
        return None

    def navigation_control(self, name, label):
        LOG.info("Шукаємо %s", label)
        try:
            return self.wait(lambda: self.navigation_element(name),
                             name, timeout=self.navigation_timeout)
        except TimeoutError as exc:
            LOG.info("Немає збігів для селектора %s: %s", name, self.selectors.get(name))
            if name == "media_tab":
                raise RuntimeError("Профіль UIA не знайшов вкладку «Медіафайли». Залиште інформацію про групу "
                                   "відкритою. Натисніть «Створити cursor-diagnostic.json» і наведіть мишу на рядок "
                                   "медіафайлів, щоб отримати його точне ім’я та ідентифікатор.") from exc
            raise RuntimeError(f"Профіль UIA не знайшов {label}. "
                               "Відкрийте медіафайли з інформації про групу й натисніть «Профіль UIA».") from exc

    def scroll(self, panel, direction):
        panel.scroll(direction, self.profile.get("scroll_amount", "line"))
        time.sleep(0.65)

    def scroll_step(self, panel, direction, before):
        LOG.info("Прокрутка %s. Початкова позиція %.1f%%", "угору" if direction == "up" else "вниз", before)
        self.scroll(panel, direction)

        def moved():
            current = self.navigation_element("panel", required=True).iface_scroll
            if not current.CurrentVerticallyScrollable:
                return "список більше не прокручується"
            if abs(current.CurrentVerticalScrollPercent - before) >= 0.001:
                return f"{current.CurrentVerticalScrollPercent:.1f}%"
            return None

        try:
            after = self.wait(moved, "scroll", timeout=self.navigation_timeout)
            LOG.info("Позиція після прокрутки: %s", after)
        except TimeoutError as exc:
            raise RuntimeError("Список медіа перестав прокручуватися. Перевірте панель і профіль UIA.") from exc

    def current_chat(self):
        webview = self.webview
        scope = webview if webview is not None else self.window
        title = self.one(scope, "chat_title", required=False)
        name = (title.element_info.name or "").strip() if title else ""
        if not name and webview is not None:
            header = self.one(webview, "webview_chat_title", required=False)
            if header is not None:
                heading = header.element_info.name or ""
                name = re.sub(self.profile["webview_chat_title_prefix"], "", heading,
                              count=1, flags=re.IGNORECASE).strip()
            if not name:
                title = self.one(self.window, "chat_title", required=False)
                name = (title.element_info.name or "").strip() if title else ""
        if not name:
            raise RuntimeError("Вікно WhatsApp знайдено, але профіль UIA не розпізнав заголовок чату. "
                               "Відкрийте чат і натисніть «Профіль UIA» в додаткових параметрах.")
        return name

    def verify_chat(self, chat_title):
        if self.current_chat() != chat_title:
            raise RuntimeError("Назва відкритого чату не збігається із заданою")

    def seek_edge(self, max_pages, newest_first):
        direction = "down" if newest_first else "up"
        target = 100 if newest_first else 0
        LOG.info("Шукаємо %s списку медіафайлів", "кінець" if newest_first else "початок")
        for _ in range(max_pages):
            self.checkpoint()
            panel = self.navigation_element("panel", required=True)
            scroll = panel.iface_scroll
            if not scroll.CurrentVerticallyScrollable:
                break
            before = scroll.CurrentVerticalScrollPercent
            if abs(before - target) <= 0.05:
                time.sleep(1)
                current = self.navigation_element("panel", required=True).iface_scroll.CurrentVerticalScrollPercent
                if abs(current - target) <= 0.05:
                    break
            else:
                self.scroll_step(panel, direction, before)
        else:
            raise RuntimeError("Край списку медіафайлів не знайдено в межах max_pages")

    def scan(self, chat_title, chat_key, visit, *, visible_only=False, newest_first=False):
        LOG.info("Перевіряємо заголовок відкритого чату")
        self.verify_chat(chat_title)
        self.open_media()
        self.navigation_control("panel", "список медіафайлів")
        max_pages = int(self.profile.get("max_pages", 2000))
        if not visible_only:
            self.seek_edge(max_pages, newest_first)
        LOG.info("Переглядаємо відео у списку медіафайлів")
        total = 0
        seen = set()
        while total < max_pages:
            self.checkpoint()
            LOG.info("Переглядаємо видиму ділянку %d", total + 1)
            self.verify_chat(chat_title)
            panel = self.navigation_element("panel", required=True)
            identities = set()
            while True:
                fresh = []
                identities.clear()
                for row, videos in self.media_rows(panel):
                    if not videos:
                        continue
                    if len(videos) > 1:
                        raise RuntimeError("Профіль має виділяти окремий рядок із власним ID для кожного відео")
                    message = self.message(row, chat_key)
                    if message.key in identities:
                        raise RuntimeError("Два видимі відеоповідомлення мають однаковий UIA ID")
                    identities.add(message.key)
                    if message.key not in seen:
                        fresh.append((message, row))
                if not fresh:
                    break
                message, row = fresh[-1] if newest_first else fresh[0]
                self.checkpoint()
                self.verify_chat(chat_title)
                seen.add(message.key)
                if visit(message, row):
                    return len(seen)
                panel = self.navigation_element("panel", required=True)
            if visible_only:
                return len(seen)
            scroll = panel.iface_scroll
            target = 0 if newest_first else 100
            if not scroll.CurrentVerticallyScrollable or abs(scroll.CurrentVerticalScrollPercent - target) <= 0.05:
                if not seen:
                    LOG.warning("За поточним UIA-профілем видимих відеоповідомлень не знайдено")
                return len(seen)
            before = scroll.CurrentVerticalScrollPercent
            self.scroll_step(panel, "up" if newest_first else "down", before)
            total += 1
        raise RuntimeError("Досягнуто max_pages до кінця історії")

    def dialogs(self):
        selector = self.selectors["save_dialog"]
        native = native_save_dialog_handles(self.window.handle, self.app_pids, selector)
        if native:
            from pywinauto.controls.uiawrapper import UIAWrapper
            from pywinauto.uia_element_info import UIAElementInfo

            native_dialogs = {}
            for handle in native:
                try:
                    window = UIAWrapper(UIAElementInfo(handle))
                except KeyError as exc:
                    if exc.args != (None,):
                        raise
                    continue
                if matches(window, selector):
                    native_dialogs[handle] = window
            if native_dialogs:
                return native_dialogs
        windows = self.window.children()
        for pid in self.app_pids:
            windows.extend(self.ui.windows(process=pid))
        return {w.handle: w for w in windows if w.handle and w.is_visible() and matches(w, selector)}

    def wait_save_dialog(self, before):
        def new_dialog():
            found = [w for handle, w in self.dialogs().items() if handle not in before]
            if len(found) > 1:
                raise RuntimeError("UIA виявив кілька нових діалогів збереження")
            return found[0] if found else None

        try:
            return self.wait(new_dialog, "save_dialog")
        except TimeoutError:
            LOG.info("Діалог ще не з’явився. Додатково чекаємо, поки WhatsApp підготує відео")
            return self.wait(new_dialog, "запізнілий діалог збереження", timeout=max(10, self.timeout))

    def download(self, row, directory, mark_saved, *, save_button=None):
        LOG.info("Перевіряємо, чи є відкритий діалог збереження")
        before = set(self.dialogs())
        if before:
            try:
                self.wait(lambda: True if not self.dialogs() else None,
                          "закриття попереднього діалогу збереження", timeout=5)
            except TimeoutError as exc:
                raise RuntimeError("У WhatsApp відкрито попередній діалог «Зберегти як». "
                                   "Закрийте його й повторіть запуск.") from exc
            before = set()
        viewer_open = False
        dialog = None
        try:
            if save_button is not None:
                button = save_button
            elif self.selectors.get("open_video"):
                LOG.info("Відкриваємо перегляд відео")
                self.one(row, "open_video").invoke()
                viewer_open = True
                viewer = self.wait(lambda: self.one(self.window, "viewer", required=False), "viewer")
                button = self.one(viewer, "download")
            else:
                button = self.one(row, "download")
            LOG.info("Натискаємо кнопку збереження відео")
            button.invoke()

            dialog = self.wait_save_dialog(before)
            LOG.info("Читаємо запропоноване розширення файлу")
            edit = self.one(dialog, "filename")
            original_name = edit.get_value()
            extension = Path(original_name).suffix.lower()
            if Path(original_name).name != original_name or extension not in VIDEO_EXTENSIONS:
                raise ValueError("Діалог не надав початкову назву з відеорозширенням")
            target = directory / ("incoming" + extension)
            if target.exists():
                target.unlink()
            edit.set_edit_text(str(target))
            if edit.get_value() != str(target):
                raise RuntimeError("Не вдалося встановити шлях у діалозі збереження")
            LOG.info("Шлях запису підтверджено. Запускаємо збереження файлу %s", extension)
            self.one(dialog, "confirm_save").invoke()
            # Leave an in-flight save alone until the dialog closes and the file settles.
            activity = getattr(self, "activity", None)
            if activity:
                activity("Очікуємо запис відеофайлу")
            LOG.info("Очікуємо завершення запису файлу, до %g с", self.file_write_timeout)
            end = time.monotonic() + self.file_write_timeout
            previous = None
            stable_since = None
            while time.monotonic() < end:
                if dialog.handle not in self.dialogs() and target.is_file():
                    size = target.stat().st_size
                    now = time.monotonic()
                    if size and size == previous and stable_since is not None:
                        if now - stable_since >= 1.0 and can_read_exclusively(target):
                            if activity:
                                activity("Перевіряємо відеофайл")
                            LOG.info("Файл записано: %d байт. Перевіряємо SHA-256", size)
                            mark_saved(target, original_name)
                            return
                    else:
                        previous, stable_since = size, now
                time.sleep(0.25)
            raise TimeoutError("Файл не з’явився або його запис не завершився")
        finally:
            active_dialogs = self.dialogs()
            active = active_dialogs.get(dialog.handle) if dialog is not None else None
            if active is not None:
                LOG.info("Закриваємо діалог збереження")
                self.one(active, "cancel_save").invoke()
                self.wait(lambda: True if dialog.handle not in self.dialogs() else None,
                          "закриття діалогу після спроби збереження", timeout=5)
            if viewer_open:
                LOG.info("Закриваємо перегляд відео")
                self.one(self.window, "close_viewer").invoke()

    def diagnostic(self, path):
        def tree(control, depth):
            self.checkpoint()
            if depth > 24:
                return {"truncated": True}
            data = attributes(control)
            data["visible"] = control.is_visible()
            data["children"] = [tree(child, depth + 1) for child in control.children()]
            return data

        windows = {self.window.handle: self.window}
        for pid in self.app_pids:
            for window in self.ui.windows(process=pid, visible_only=True):
                windows.setdefault(window.handle, window)
        data = [tree(window, 0) for window in windows.values()]
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

