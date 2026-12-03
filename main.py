import logging
import shutil
import sqlite3
import sys
import time
import uuid
from datetime import datetime
from html import escape
from pathlib import Path

import comtypes
from PySide6.QtCore import QSettings, QThread, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QTabWidget, QTextBrowser,
    QVBoxLayout, QWidget,
)

from wavd.archive import (
    BACKUP_NAME, backup_index, failed_entries, inspect_archive, parse_period, preview_index_restore, restore_index, saved_entries,
)
from wavd.desktop import (
    Desktop, UIA_FIXTURE_DONE, UIA_FIXTURE_SAVE, UIA_FIXTURE_TEXT, UIA_FIXTURE_TITLE, inspect_uia_fixture, process_version,
)
from wavd.diagnostics import cursor_element, native_report, profile_report, save_report
from wavd.runner import (
    Interrupted, RunControl, archive_lock, check_profile, check_text_connection, check_text_save, keyword_examples,
    load_profile, run,
    save_pasted_text_sample,
    run_archive_demo, validate_pasted_text_sample,
)
from wavd.version import APP_NAME, VERSION

LOG = logging.getLogger("wavd")
BUNDLE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
MODES = {"full": "Завантажити відео", "all": "Завантажити всі відео в чаті", "count": "Порахувати відео",
         "resume": "Продовжити з останнього відео",
         "posts": "Зберегти тексти «виліт» без відео",
         "text_test": "Перевірити збереження тексту",
         "text_manual": "Вставити тестовий текст",
         "connection": "Перевірити підключення", "archive_review": "Перевірити архів",
         "archive_deep": "Поглиблена перевірка архіву", "index_backup": "Копія індексу",
         "index_restore": "Відновити індекс", "archive_demo": "Тест архіву без WhatsApp",
         "index_preview": "Переглянути резервну копію", "uia_fixture": "Тестове вікно Windows",
         "new": "Лише нові відео", "trial": "Перевірити одне відео",
         "retry": "Повторити", "check": "Перевірити медіа", "windows": "Вікно Windows",
         "profile": "Профіль UIA", "cursor": "Елемент під курсором", "diagnostic": "Повне дерево UIA"}
WORKFLOW_LABELS = {"chat": "Відкрити\nчат", "media": "Перевірити\nмедіа",
                   "trial": "Пробне\nвідео", "download": "Завантажити"}
CONNECTION_LABELS = {"window": "Вікно WhatsApp", "chat": "Відкрита бесіда", "text": "Видимий текст"}
DOWNLOAD_MODES = ("full", "new", "all", "resume", "trial", "retry")
LOCAL_MODES = ("text_manual", "archive_review", "archive_deep", "index_backup", "index_restore", "index_preview",
               "archive_demo", "uia_fixture")
LOW_DISK_BYTES = 512 * 1024**2
STEP_STYLES = {
    "pending": ("Не перевірено", "#e5eae7", "#bdcbc4", "#31453c"),
    "active": ("Триває", "#ffedce", "#bb721c", "#693a08"),
    "attention": ("Потрібна увага", "#ffedce", "#bb721c", "#693a08"),
    "ok": ("Готово", "#d9f2e3", "#258159", "#12462f"),
    "error": ("Помилка", "#fbe3e2", "#b83c37", "#81231f"),
}


class SignalHandler(logging.Handler):
    def __init__(self, signal):
        super().__init__()
        self.signal = signal

    def emit(self, record):
        self.signal.emit(self.format(record))


class Worker(QThread):
    line = Signal(str)
    result = Signal(str)
    progress = Signal(str, int)
    summary = Signal(str)
    step = Signal(str, str)
    cursor_saved = Signal(str)
    inventory_item = Signal(str)
    inventory_done = Signal(bool)
    connection_step = Signal(str, str, str)
    archive_report = Signal(str, str)
    description_ready = Signal(str)
    metrics = Signal(int, int, int)
    compatibility = Signal(str)
    restore_preview = Signal(str, str, str)
    activity = Signal(str)

    def report_diagnostic(self, name, data):
        path = self.root / name
        save_report(path, data)
        lines = [data["message"]]
        if "matches" in data:
            labels = {"chat_title": "Заголовок чату", "chat_info": "Інформація про чат",
                      "media_tab": "Вкладка медіа", "panel": "Список медіа",
                      "message": "Рядки повідомлень", "video": "Відео", "caption": "Підписи"}
            lines.extend(f"{labels[key]}: {count if count is not None else 'не перевірено'}"
                         for key, count in data["matches"].items())
        lines.append(f"Файл: {path}")
        LOG.info("Діагностичний звіт записано\n%s", "\n".join(lines))
        if self.mode == "cursor":
            self.cursor_saved.emit(str(path))

    def __init__(self, root, profile_path, chat_key, period, mode, retry_key, *, text_sample=None, local_task=None):
        super().__init__()
        self.root = root
        self.profile_path = profile_path
        self.chat_key = chat_key
        self.period = period
        self.mode = mode
        self.retry_key = retry_key
        self.text_sample = text_sample
        self.local_task = local_task
        self.control = RunControl()
        self.session = uuid.uuid4().hex[:8]
        self.inventory_complete = False
        self.active_step = None
        self.last_step = None
        self.last_connection = None

    def set_step(self, step, state):
        self.last_step = step
        if state == "active":
            self.active_step = step
        elif self.active_step == step:
            self.active_step = None
        self.step.emit(step, state)
        LOG.info("Крок «%s»: %s", WORKFLOW_LABELS[step].replace("\n", " "), STEP_STYLES[state][0])

    def report_connection(self, step, state, detail):
        self.last_connection = (step, state)
        self.connection_step.emit(step, state, detail)
        LOG.info("Підключення. %s: %s", CONNECTION_LABELS[step], detail)

    def connection_desktop(self, profile, checkpoint):
        desktop = self.observed_desktop(profile, checkpoint)
        try:
            version = process_version(desktop.window.element_info.process_id)
        except (AttributeError, OSError, ValueError):
            version = None
        self.compatibility.emit(f"WhatsApp Desktop: {version or 'версія недоступна'}")
        return desktop

    def observed_desktop(self, profile, checkpoint):
        return Desktop(profile, checkpoint, activity=self.activity.emit)

    def run(self):
        screen = SignalHandler(self.line)
        started = time.monotonic()
        formatter = logging.Formatter(f"%(asctime)s %(levelname)s [{self.session}] %(message)s")
        screen.setFormatter(formatter)
        LOG.addHandler(screen)
        LOG.setLevel(logging.INFO)
        logfile = None
        status = "Роботу перервано"
        try:
            if self.mode in ("check", "trial", "full", "all", "resume", "posts", "count", "new", "retry"):
                self.set_step("chat", "active")
            with archive_lock(self.root):
                logfile = logging.FileHandler(self.root / "downloader.log", encoding="utf-8")
                logfile.setFormatter(formatter)
                LOG.addHandler(logfile)
                LOG.info("Початок. Версія %s. Дія: %s", VERSION, MODES[self.mode])
                if self.mode in ("full", "new", "trial"):
                    first, last = self.period
                    LOG.info("Період: від %s до %s", first or "без межі", last or "без межі")
                if self.mode == "windows":
                    LOG.info("Запитуємо список вікон у Windows")
                    self.report_diagnostic("windows-diagnostic.json", native_report())
                    status = "Перевірку Windows завершено. Результат у журналі."
                elif self.mode == "text_manual":
                    self.control.checkpoint()
                    path, created = save_pasted_text_sample(self.root, *self.text_sample)
                    self.description_ready.emit(str(path))
                    self.metrics.emit(0, int(created), 0)
                    LOG.info("%s. Файл: %s", "Тестовий текст збережено" if created else "Тестовий текст уже в архіві", path)
                    status = "Перевірку тексту завершено. Повний шлях у журналі."
                elif self.mode in ("archive_review", "archive_deep"):
                    deep = self.mode == "archive_deep"
                    csv_path = self.root / f"archive-health-{datetime.now():%Y%m%d-%H%M%S-%f}.csv" if deep else None
                    report = inspect_archive(self.root, self.control.checkpoint, deep=deep, csv_path=csv_path)
                    self.archive_report.emit(report, str(csv_path) if csv_path else "")
                    LOG.info("%s", report.partition("\n\n")[0])
                    status = "Перевірку архіву завершено."
                elif self.mode == "index_backup":
                    path = backup_index(self.root, self.control.checkpoint, directory=self.local_task)
                    LOG.info("Резервну копію індексу записано: %s", path)
                    status = f"Копію індексу збережено. Файл {path.name}."
                elif self.mode == "index_restore":
                    backup, fingerprint = self.local_task or (None, None)
                    path, previous = restore_index(self.root, self.control.checkpoint,
                                                   selected_backup=backup, fingerprint=fingerprint)
                    LOG.info("Індекс відновлено: %s", path)
                    if previous is not None:
                        LOG.info("Попередній індекс: %s", previous)
                    status = "Індекс відновлено. Перевірте стан файлів через «Перевірити архів»."
                elif self.mode == "index_preview":
                    detail, fingerprint = preview_index_restore(self.root, self.local_task, self.control.checkpoint)
                    self.restore_preview.emit(str(self.local_task), detail, fingerprint)
                    status = "Копію перевірено. Можна переглянути відновлення."
                elif self.mode == "archive_demo":
                    self.archive_report.emit(run_archive_demo(self.control), "")
                    status = "Три тестові сценарії збереження пройшли."
                elif self.mode == "uia_fixture":
                    comtypes.CoInitializeEx(0)
                    try:
                        report = inspect_uia_fixture(self.local_task, self.control.checkpoint)
                    finally:
                        comtypes.CoUninitialize()
                    LOG.info("%s", report)
                    status = "Тестове вікно Windows пройшло перевірку."
                else:
                    LOG.info("Читаємо профіль UIA: %s", self.profile_path.name)
                    profile = load_profile(self.profile_path)
                    LOG.info("Профіль прочитано. Підключаємо Windows UI Automation")
                    comtypes.CoInitializeEx(0)
                    try:
                        status = self.run_with_uia(profile)
                    finally:
                        comtypes.CoUninitialize()
        except Interrupted:
            if self.active_step:
                self.set_step(self.active_step, "pending")
            status = "Зупинено. Збережений прогрес доступний після повторного запуску"
            if self.last_connection and self.last_connection[1] == "active":
                self.report_connection(self.last_connection[0], "pending", "Перевірку зупинено.")
        except Exception as exc:
            failed_step = self.active_step or self.last_step
            if failed_step:
                self.set_step(failed_step, "error")
            if self.mode in ("connection", "text_test"):
                if self.last_connection is None:
                    self.report_connection("window", "error", "Не вдалося почати перевірку. Перевірте папку архіву й профіль UIA.")
                elif self.last_connection[1] == "active":
                    self.report_connection(self.last_connection[0], "error", "Windows перервала перевірку на цьому кроці.")
            LOG.exception("Помилка: %s", exc)
            status = f"Помилка. {exc}"
        finally:
            if logfile:
                LOG.info("Завершення за %.1f с. %s", time.monotonic() - started, status)
                LOG.removeHandler(logfile)
                logfile.close()
            LOG.removeHandler(screen)
            if self.mode == "count":
                self.inventory_done.emit(self.inventory_complete)
        self.result.emit(status)

    def run_with_uia(self, profile):
        if self.mode in ("diagnostic", "profile", "cursor"):
            desktop = Desktop(profile, self.control.checkpoint)
            if self.mode == "diagnostic":
                path = self.root / "uia-diagnostic.json"
                LOG.info("Зчитуємо повне дерево UIA")
                desktop.diagnostic(path)
                LOG.info("Дерево UI Automation: %s", path)
            elif self.mode == "profile":
                LOG.info("Підраховуємо збіги профілю на поточному екрані")
                self.report_diagnostic("profile-diagnostic.json", profile_report(desktop))
            else:
                LOG.info("Наведіть курсор на потрібний елемент WhatsApp. Знімок буде через 5 секунд.")
                self.report_diagnostic("cursor-diagnostic.json", cursor_element(desktop, self.control.checkpoint))
            return "Діагностику збережено. Результат у журналі."
        if self.mode == "check":
            self.summary.emit(check_profile(profile, self.control, self.observed_desktop, stage=self.set_step))
            return "Перевірку завершено. Результат у журналі."
        if self.mode == "connection":
            check_text_connection(profile, self.control, self.connection_desktop, report=self.report_connection)
            return "Вікно, бесіду й видимий текст перевірено."
        if self.mode == "text_test":
            path, created = check_text_save(self.root, profile, self.control, self.connection_desktop,
                                           report=self.report_connection)
            self.description_ready.emit(str(path))
            self.metrics.emit(0, int(created), 0)
            LOG.info("%s. Файл: %s", "Тестовий текст збережено" if created else "Тестовий текст уже в архіві", path)
            return "Перевірку тексту завершено. Повний шлях у журналі."
        if self.mode == "count":
            complete = False
            count = 0

            def record(duration):
                nonlocal count
                count += 1
                self.inventory_item.emit(duration)

            try:
                desktop = self.observed_desktop(profile, self.control.checkpoint)
                desktop.close_open_viewer()
                chat = desktop.current_chat()
                self.set_step("chat", "ok")
                self.set_step("media", "active")
                panel = desktop.chat_history()
                if panel is None:
                    raise RuntimeError("Відкрийте історію чату й закрийте панель медіафайлів.")
                desktop.count_chat_history(chat, panel, record)
                complete = True
                self.inventory_complete = True
                self.set_step("media", "ok")
                return "Підрахунок завершено. Результат у списку відео."
            finally:
                LOG.info("Підрахунок відео: %d. Стан: %s", count, "завершено" if complete else "неповний")
        run(self.root, profile, None, self.chat_key, self.period, self.control,
            self.observed_desktop, progress=self.progress.emit, trial=self.mode == "trial",
            summary=self.summary.emit if self.mode in ("trial", "retry") else None,
            retry_key=self.retry_key, newest_only=self.mode == "new", stage=self.set_step,
            whole_history=self.mode in ("all", "resume", "posts"), resume_history=self.mode == "resume",
            post_prefix="виліт" if self.mode in ("full", "all", "posts") else None,
            text_only=self.mode == "posts", description_result=lambda path: self.description_ready.emit(str(path)),
            result_metrics=self.metrics.emit)
        return "Запуск завершено. Результат у журналі."


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} · {VERSION}")
        self.resize(740, 450)
        self.settings = QSettings("WAVD", "WhatsApp Video Downloader")
        self.worker = None
        self.closing = False
        self.result_path = None
        self.connection_report = {}
        self.pending_restore = None
        self.activity_started = 0.0
        self.activity_name = ""
        self.compatibility_line = ""
        self.root = QLineEdit(self.settings.value("root", str(Path.home() / "Documents" / "WhatsApp_Videos")))
        bundled_profile = BUNDLE / "uia-profile.json"
        saved_profile = Path(self.settings.value("profile", str(bundled_profile)))
        self.profile = QLineEdit(str(saved_profile if saved_profile.is_file() else bundled_profile))
        self.chat_key = QLineEdit(self.settings.value("chat_key", ""))
        self.chat_key.setPlaceholderText("Автоматично за назвою чату")
        self.first = QLineEdit(self.settings.value("first", ""))
        self.last = QLineEdit(self.settings.value("last", ""))
        for control in (self.first, self.last):
            control.setPlaceholderText("РРРР-ММ-ДД")
        self.root.setAccessibleName("Папка архіву")
        self.start = QPushButton("Завантажити відео")
        self.start.setObjectName("primary")
        self.all_button = QPushButton("Завантажити всі відео в чаті")
        self.all_button.clicked.connect(lambda: self.launch("all"))
        self.resume_button = QPushButton("Продовжити з останнього відео")
        self.resume_button.clicked.connect(lambda: self.launch("resume"))
        self.posts_button = QPushButton("Зберегти тексти «виліт» без відео")
        self.posts_button.clicked.connect(lambda: self.launch("posts"))
        self.text_test_button = QPushButton("Перевірити збереження тексту")
        self.text_test_button.setToolTip("Зберігає повне видиме повідомлення зі словом «виліт» із «Повідомлень собі».")
        self.text_test_button.clicked.connect(lambda: self.launch("text_test"))
        self.text_manual_button = QPushButton("Вставити тестовий текст")
        self.text_manual_button.clicked.connect(self.paste_test_text)
        self.count_button = QPushButton("Порахувати відео")
        self.count_button.clicked.connect(lambda: self.launch("count"))
        self.inventory_total = QLabel()
        self.inventory_total.setWordWrap(True)
        self.inventory_total.hide()
        self.inventory_list = QPlainTextEdit()
        self.inventory_list.setReadOnly(True)
        self.inventory_list.setAccessibleName("Знайдені відео у чаті")
        self.inventory_list.setMaximumHeight(125)
        self.inventory_list.hide()
        self.inventory_count = 0
        self.trial_button = QPushButton("Перевірити одне відео")
        self.trial_button.clicked.connect(lambda: self.launch("trial"))
        self.check_button = QPushButton("Перевірити підключення")
        self.check_button.clicked.connect(lambda: self.launch("connection"))
        self.archive_review_button = QPushButton("Перевірити архів")
        self.archive_review_button.clicked.connect(lambda: self.launch("archive_review"))
        self.cursor_button = QPushButton("Створити cursor-diagnostic.json")
        self.cursor_button.clicked.connect(lambda: self.launch("cursor"))
        self.newest_only = QCheckBox("Лише нові відео")
        self.newest_only.setChecked(self.settings.value("newest_only", False, type=bool))
        self.pause = QPushButton("Пауза")
        self.stop = QPushButton("Зупинити")
        self.diagnose = QPushButton("Повне дерево UIA")
        self.pause.setEnabled(False)
        self.stop.setEnabled(False)
        self.pause.hide()
        self.stop.hide()
        self.start.clicked.connect(lambda: self.launch("new" if self.newest_only.isChecked() else "full"))
        self.diagnose.clicked.connect(lambda: self.launch("diagnostic"))
        self.pause.clicked.connect(self.toggle_pause)
        self.stop.clicked.connect(self.request_stop)
        self.status = QLabel("Готово до запуску")
        self.status.setObjectName("status")
        self.status.setWordWrap(True)
        self.activity_label = QLabel()
        self.activity_label.setWordWrap(True)
        self.activity_label.hide()
        self.activity_timer = QTimer(self)
        self.activity_timer.setInterval(500)
        self.activity_timer.timeout.connect(self.refresh_activity)
        self.result_card = QLabel()
        self.result_card.setObjectName("resultCard")
        self.result_card.setWordWrap(True)
        self.result_card.hide()
        self.open_result_button = QPushButton("Відкрити результат")
        self.open_result_button.clicked.connect(self.open_result_file)
        self.open_result_button.hide()
        self.connection_panel = QFrame()
        self.connection_panel.setObjectName("card")
        connection_layout = QVBoxLayout(self.connection_panel)
        self.connection_rows = {}
        for key in CONNECTION_LABELS:
            label = QLabel()
            label.setWordWrap(True)
            self.connection_rows[key] = label
            connection_layout.addWidget(label)
        self.compatibility_label = QLabel()
        self.compatibility_label.setWordWrap(True)
        connection_layout.addWidget(self.compatibility_label)
        self.copy_check_button = QPushButton("Скопіювати діагностику")
        self.copy_check_button.clicked.connect(self.copy_connection_report)
        connection_layout.addWidget(self.copy_check_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.connection_panel.hide()
        self.counter = QLabel()
        self.counter.setObjectName("muted")
        self.counter.setWordWrap(True)
        self.counter.hide()
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setAccessibleName("Виконується завантаження")
        self.progress_bar.setFixedHeight(5)
        self.progress_bar.hide()
        self.failed_videos = QComboBox()
        self.failed_videos.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.failed_videos.setMinimumContentsLength(22)
        self.failed_videos.setAccessibleName("Невдалі завантаження")
        self.retry_button = QPushButton("Повторити")
        self.retry_button.clicked.connect(self.retry_selected)
        self.description_button = QPushButton("Відкрити опис")
        self.description_button.clicked.connect(self.open_failed_description)
        self.failed_videos.currentIndexChanged.connect(self.update_failed_actions)
        failed_label = QLabel("Невдалі завантаження")
        failed_label.setBuddy(self.failed_videos)
        self.root.editingFinished.connect(self.refresh_failed_videos)
        self.log = QPlainTextEdit()
        self.log.setAccessibleName("Журнал завантаження")
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(130)
        self.log.setMaximumBlockCount(2000)
        self.log_panel = QWidget()
        log_layout = QVBoxLayout(self.log_panel)
        log_layout.setContentsMargins(0, 0, 0, 0)
        log_layout.addWidget(self.log)
        log_file = QPushButton("Відкрити файл журналу")
        log_file.clicked.connect(self.open_log_file)
        log_layout.addWidget(log_file)

        heading = QLabel(APP_NAME)
        heading.setObjectName("heading")
        version = QLabel(f"Версія {VERSION}")
        version.setObjectName("muted")
        title_row = QHBoxLayout()
        title_row.addWidget(heading)
        title_row.addStretch()
        title_row.addWidget(version)
        intro = QLabel("Відкрийте чат у WhatsApp Desktop. Тут видно стан кожного кроку.")
        intro.setObjectName("muted")
        intro.setWordWrap(True)
        self.destination = self.picker(self.root, True)
        folder_label = QLabel("Папка архіву")
        folder_label.setBuddy(self.root)
        open_folder = QPushButton("Відкрити папку")
        open_folder.clicked.connect(self.open_folder)
        self.open_folder_button = open_folder
        destination_card = QFrame()
        destination_card.setObjectName("card")
        card_layout = QVBoxLayout(destination_card)
        card_layout.setContentsMargins(18, 14, 18, 14)
        card_layout.addWidget(folder_label)
        card_layout.addWidget(self.destination)
        self.disk_space = QLabel()
        self.disk_space.setWordWrap(True)
        card_layout.addWidget(self.disk_space)
        self.disk_timer = QTimer(self)
        self.disk_timer.setInterval(5000)
        self.disk_timer.timeout.connect(self.refresh_disk_space)
        self.root.editingFinished.connect(self.refresh_disk_space)
        self.refresh_disk_space()

        self.options = QFrame()
        self.options.setObjectName("card")
        form = QFormLayout()
        form.setContentsMargins(18, 14, 18, 14)
        form.setSpacing(8)
        form.addRow("Профіль UIA", self.picker(self.profile, False))
        self.filter_panel = QFrame()
        self.filter_panel.setObjectName("card")
        filters = QFormLayout(self.filter_panel)
        filters.addRow("Постійний ключ чату", self.chat_key)
        filters.addRow("Дата від", self.first)
        filters.addRow("Дата до", self.last)
        filter_button = self.disclosure("Період і ключ чату", self.filter_panel)
        diagnostic_buttons = QHBoxLayout()
        for label, mode in (("Вікно Windows", "windows"), ("Профіль UIA", "profile")):
            button = QPushButton(label)
            button.clicked.connect(lambda _checked=False, selected=mode: self.launch(selected))
            diagnostic_buttons.addWidget(button)
        form.addRow("Діагностика", diagnostic_buttons)
        form.addRow(self.diagnose)
        media_check = QPushButton("Перевірити медіа")
        media_check.clicked.connect(lambda: self.launch("check"))
        form.addRow(media_check)
        index_actions = QHBoxLayout()
        self.index_buttons = []
        for label, action in (("Копія індексу", self.choose_backup_directory),
                              ("Відновити індекс", self.confirm_index_restore)):
            button = QPushButton(label)
            button.clicked.connect(action)
            index_actions.addWidget(button)
            self.index_buttons.append(button)
        demo = QPushButton("Тест архіву без WhatsApp")
        demo.clicked.connect(lambda: self.launch("archive_demo"))
        form.addRow(demo)
        fixture = QPushButton("Тестове вікно Windows")
        fixture.clicked.connect(self.open_uia_fixture)
        form.addRow(fixture)
        self.options.setLayout(form)
        self.options_button = self.disclosure("Додаткові параметри", self.options)
        self.log_button = self.disclosure("Журнал", self.log_panel)
        self.files_panel = QWidget()
        files_layout = QVBoxLayout(self.files_panel)
        files_layout.setContentsMargins(0, 0, 0, 0)
        self.saved_videos = QComboBox()
        self.saved_videos.setAccessibleName("Збережені відео")
        self.saved_videos.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.saved_videos.currentIndexChanged.connect(self.show_archive_paths)
        self.saved_videos_label = QLabel("Завантажені відео")
        self.saved_videos_label.setBuddy(self.saved_videos)
        files_layout.addWidget(self.saved_videos_label)
        files_layout.addWidget(self.saved_videos)
        self.file_links = QTextBrowser()
        self.file_links.setAccessibleName("Повні шляхи до файлів архіву")
        self.file_links.setOpenLinks(False)
        self.file_links.anchorClicked.connect(self.open_archive_link)
        self.file_links.setMinimumHeight(128)
        files_layout.addWidget(self.file_links)
        self.files_button = self.disclosure("Файли архіву", self.files_panel)
        self.files_button.toggled.connect(self.refresh_visible_archive_files)
        self.root.editingFinished.connect(self.refresh_visible_archive_files)
        self.close_button = QPushButton("Закрити")
        self.close_button.clicked.connect(self.close)

        buttons = QHBoxLayout()
        for button in (self.start, self.trial_button):
            buttons.addWidget(button)
        buttons.addStretch()
        archive_actions = QHBoxLayout()
        archive_actions.addWidget(self.all_button)
        archive_actions.addWidget(self.resume_button)
        archive_actions.addWidget(self.count_button)
        archive_actions.addStretch()
        details = QHBoxLayout()
        details.addWidget(self.check_button)
        details.addWidget(self.options_button)
        details.addWidget(self.log_button)
        details.addStretch()
        failed_row = QHBoxLayout()
        failed_row.addWidget(self.failed_videos, 1)
        failed_row.addWidget(self.retry_button)
        failed_row.addWidget(self.description_button)
        layout = QVBoxLayout()
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)
        layout.addLayout(title_row)
        layout.addWidget(intro)
        layout.addWidget(destination_card)
        self.tabs = QTabWidget()
        self.tabs.setAccessibleName("Розділи програми")
        layout.addWidget(self.tabs, 1)
        downloads = self.scroll_tab("Завантаження")
        downloads.addLayout(self.workflow_bar())
        downloads.addLayout(buttons)
        downloads.addWidget(self.newest_only)
        downloads.addLayout(archive_actions)
        downloads.addWidget(self.posts_button, alignment=Qt.AlignmentFlag.AlignLeft)
        downloads.addWidget(filter_button, alignment=Qt.AlignmentFlag.AlignLeft)
        downloads.addWidget(self.filter_panel)
        downloads.addWidget(self.inventory_total)
        downloads.addWidget(self.inventory_list)
        downloads.addStretch()

        archive_tab = self.scroll_tab("Архів")
        archive_tab.addWidget(failed_label)
        archive_tab.addLayout(failed_row)
        archive_tab.addLayout(index_actions)
        file_actions = QHBoxLayout()
        file_actions.addWidget(open_folder)
        file_actions.addWidget(self.files_button)
        file_actions.addWidget(self.archive_review_button)
        self.archive_deep_button = QPushButton("Поглиблена перевірка")
        self.archive_deep_button.clicked.connect(lambda: self.launch("archive_deep"))
        file_actions.addWidget(self.archive_deep_button)
        file_actions.addStretch()
        archive_tab.addLayout(file_actions)
        archive_tab.addWidget(self.files_panel)
        archive_tab.addStretch()

        diagnosis = self.scroll_tab("Діагностика")
        diagnosis.addLayout(details)
        text_actions = QHBoxLayout()
        text_actions.addWidget(self.text_test_button)
        text_actions.addWidget(self.text_manual_button)
        text_actions.addStretch()
        diagnosis.addLayout(text_actions)
        diagnosis.addWidget(self.connection_panel)
        diagnosis.addWidget(self.cursor_button, alignment=Qt.AlignmentFlag.AlignLeft)
        diagnosis.addWidget(self.options)
        diagnosis.addWidget(self.log_panel, 1)
        diagnosis.addStretch()

        result_row = QHBoxLayout()
        result_row.addWidget(self.status, 1)
        result_row.addWidget(self.pause)
        result_row.addWidget(self.stop)
        result_row.addWidget(self.open_result_button)
        result_row.addWidget(self.close_button)
        layout.addLayout(result_row)
        layout.addWidget(self.counter)
        layout.addWidget(self.activity_label)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.result_card)
        container = QWidget()
        container.setObjectName("surface")
        container.setLayout(layout)
        self.setCentralWidget(container)
        self.setup_keyboard_navigation()
        self.setStyleSheet("""
            QWidget#surface { background: #f2f6f4; }
            QLabel { color: #152e28; font-size: 14px; }
            QLabel#heading { font-size: 29px; font-weight: 700; }
            QLabel#muted { color: #456057; }
            QLabel#status { font-weight: 650; }
            QLabel#resultCard { background: #e7f2eb; border: 1px solid #b3cebd; border-radius: 8px; padding: 8px; }
            QFrame#card { background: white; border: 1px solid #d5e3dc; border-radius: 12px; }
            QComboBox, QLineEdit, QPlainTextEdit {
                color: #152e28; background: white; border: 1px solid #b8cdc3;
                border-radius: 7px; padding: 7px; font-size: 13px;
            }
            QPushButton {
                color: #164b3c; background: white; border: 1px solid #b8cdc3;
                border-radius: 8px; padding: 9px 13px; font-size: 13px; font-weight: 600;
            }
            QPushButton:hover, QPushButton:checked { background: #e4f0ea; }
            QPushButton#primary { background: #146650; color: white; border-color: #146650; }
            QPushButton#primary:hover { background: #0c5140; }
            QPushButton:focus, QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus, QTabBar::tab:focus {
                border: 2px solid #287d65;
            }
            QPushButton:disabled, QPushButton#primary:disabled {
                color: #597169; background: #e2eae6; border-color: #d1ded7;
            }
            QProgressBar { background: #d5e3dc; border: none; border-radius: 2px; }
            QProgressBar::chunk { background: #146650; }
        """)
        self.refresh_failed_videos()

    def scroll_tab(self, title):
        page = QWidget()
        content = QVBoxLayout(page)
        content.setContentsMargins(12, 12, 12, 12)
        area = QScrollArea()
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setWidgetResizable(True)
        area.setWidget(page)
        self.tabs.addTab(area, title)
        return content

    def setup_keyboard_navigation(self):
        order = (self.root, self.tabs, self.start, self.trial_button, self.newest_only, self.all_button,
                 self.resume_button, self.count_button, self.posts_button, self.failed_videos, self.retry_button,
                 self.description_button, self.archive_review_button, self.archive_deep_button, self.check_button,
                 self.text_test_button, self.text_manual_button, self.options_button, self.log_button, self.close_button)
        for previous, following in zip(order, order[1:]):
            QWidget.setTabOrder(previous, following)
        QShortcut(QKeySequence("Ctrl+L"), self).activated.connect(self.focus_log)
        QShortcut(QKeySequence("Ctrl+O"), self).activated.connect(self.open_folder_button.click)
        for index in range(self.tabs.count()):
            QShortcut(QKeySequence(f"Ctrl+{index + 1}"), self).activated.connect(
                lambda index=index: self.tabs.setCurrentIndex(index))

    def focus_log(self):
        self.tabs.setCurrentIndex(2)
        self.log_button.setChecked(True)
        self.log.setFocus()

    def workflow_bar(self):
        self.workflow_steps = {}
        layout = QHBoxLayout()
        layout.setSpacing(8)
        layout.addStretch()
        for index, (key, title) in enumerate(WORKFLOW_LABELS.items()):
            if index:
                arrow = QLabel("→")
                arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
                arrow.setStyleSheet("color: #526a60; font-size: 22px;")
                layout.addWidget(arrow)
            column = QVBoxLayout()
            column.setSpacing(4)
            circle = QLabel(title)
            circle.setFixedSize(90, 90)
            circle.setAlignment(Qt.AlignmentFlag.AlignCenter)
            caption = QLabel()
            caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
            column.addWidget(circle, alignment=Qt.AlignmentFlag.AlignHCenter)
            column.addWidget(caption)
            layout.addLayout(column)
            self.workflow_steps[key] = (circle, caption)
            self.show_step(key, "pending")
        layout.addStretch()
        return layout

    def show_step(self, step, state):
        circle, caption = self.workflow_steps[step]
        text, fill, border, ink = STEP_STYLES[state]
        circle.setStyleSheet(f"background: {fill}; border: 2px solid {border}; border-radius: 45px; "
                             f"color: {ink}; font-size: 12px; font-weight: 700;")
        caption.setText(text)
        caption.setStyleSheet(f"color: {ink}; font-size: 11px;")
        circle.setAccessibleName(f"{circle.text().replace(chr(10), ' ')}, {text}")
        if state == "active":
            self.set_activity(WORKFLOW_LABELS[step].replace("\n", " "))

    def refresh_failed_videos(self):
        self.failed_videos.clear()
        try:
            entries = failed_entries(self.archive_path()) if self.root.text().strip() else []
            placeholder = "Виберіть опис відео" if entries else "Немає невдалих завантажень"
        except (OSError, ValueError, sqlite3.Error):
            entries = []
            placeholder = "Список недоступний"
        self.failed_videos.setPlaceholderText(placeholder)
        for key, caption, folder in entries:
            self.failed_videos.addItem(caption, (key, folder))
            self.failed_videos.setItemData(self.failed_videos.count() - 1, caption, Qt.ItemDataRole.ToolTipRole)
        self.failed_videos.setCurrentIndex(-1)
        self.failed_videos.setEnabled(bool(entries))
        self.update_failed_actions()

    def refresh_visible_archive_files(self, *_):
        if not self.files_button.isChecked():
            return
        selected = self.saved_videos.currentData()
        self.saved_videos.blockSignals(True)
        try:
            self.saved_videos.clear()
            for number, (folder, source, caption) in enumerate(saved_entries(self.archive_path()), 1):
                title = " ".join(caption.split()) or "Без опису"
                self.saved_videos.addItem(f"{number:04d} — {title}", (folder, source))
                self.saved_videos.setItemData(number - 1, caption or title, Qt.ItemDataRole.ToolTipRole)
            index = self.saved_videos.findData(selected) if selected else -1
            self.saved_videos.setCurrentIndex(index if index >= 0 else self.saved_videos.count() - 1)
        except (OSError, ValueError, sqlite3.Error):
            pass
        finally:
            self.saved_videos.blockSignals(False)
        self.saved_videos.setEnabled(bool(self.saved_videos.count()))
        self.saved_videos_label.setText(f"Завантажені відео ({self.saved_videos.count()})")
        self.saved_videos.setPlaceholderText("Немає збережених відео")
        self.show_archive_paths()

    def show_archive_paths(self, *_):
        try:
            root = self.archive_path()
        except (OSError, ValueError):
            self.file_links.setPlainText("Виберіть папку архіву.")
            return
        paths = [root]
        paths.extend(root / name for name in (
            "report.csv", "downloader.log", "archive.sqlite3", "uia-diagnostic.json", "cursor-diagnostic.json",
            "profile-diagnostic.json", "windows-diagnostic.json", BACKUP_NAME, "archive-before-restore.sqlite3",
        ))
        selected = self.saved_videos.currentData()
        if selected:
            folder, source = selected
            directory = root / folder
            paths.extend((directory / ("video" + Path(source).suffix.lower()),
                          directory / "description.txt", directory / "metadata.json"))
        links = []
        for path in paths:
            try:
                resolved = path.resolve()
                if resolved.is_relative_to(root) and resolved.exists():
                    links.append(f'<a href="{escape(resolved.as_uri())}">{escape(str(path))}</a>')
            except (OSError, ValueError, RuntimeError):
                continue
        self.file_links.setHtml("<br>".join(links) if links else "У папці архіву ще немає файлів.")

    def open_archive_link(self, url):
        try:
            root = self.archive_path()
            if not url.isLocalFile():
                raise OSError("Посилання не веде до локального файла.")
            path = Path(url.toLocalFile()).resolve()
            if not path.is_relative_to(root) or not path.exists():
                raise OSError("Файл або папка недоступні у вибраному архіві.")
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                raise OSError("Windows не відкрила цей шлях.")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Файли архіву", str(exc))

    def update_failed_actions(self):
        selected = self.failed_videos.currentData()
        self.retry_button.setEnabled(bool(selected) and self.worker is None)
        self.description_button.setEnabled(bool(selected and selected[1]) and self.worker is None)

    def retry_selected(self):
        selected = self.failed_videos.currentData()
        if selected:
            self.launch("retry", retry_key=selected[0])

    def open_failed_description(self):
        selected = self.failed_videos.currentData()
        if not selected or not selected[1]:
            return
        try:
            root = self.archive_path()
            path = (root / selected[1] / "description.txt").resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise OSError("Файл опису відсутній у вибраному архіві")
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                raise OSError("Windows не відкрила файл опису")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Опис відео", str(exc))

    def disclosure(self, title, panel):
        button = QPushButton(title)
        button.setCheckable(True)
        button.toggled.connect(panel.setVisible)
        panel.hide()
        return button

    def open_folder(self):
        try:
            root = self.archive_path()
            root.mkdir(parents=True, exist_ok=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(root))):
                raise OSError("Windows не відкрила папку архіву")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Папка архіву", str(exc))

    def open_log_file(self):
        try:
            path = self.archive_path() / "downloader.log"
            if not path.is_file():
                raise OSError("Журнал з’явиться після запуску перевірки або завантаження")
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                raise OSError("Windows не відкрила файл журналу")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Журнал", str(exc))

    def archive_path(self):
        value = self.root.text().strip()
        if not value:
            raise ValueError("Виберіть папку архіву")
        return Path(value).expanduser().resolve()

    def picker(self, field, directory):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(field)
        button = QPushButton("Вибрати…")
        button.clicked.connect(lambda: self.pick(field, directory))
        layout.addWidget(button)
        return row

    def pick(self, field, directory):
        if directory:
            path = QFileDialog.getExistingDirectory(self, "Папка архіву", field.text())
        else:
            path, _ = QFileDialog.getOpenFileName(self, "Профіль UIA", field.text(), "JSON (*.json)")
        if path:
            field.setText(path)
            if directory:
                self.refresh_failed_videos()
                self.refresh_visible_archive_files()
                self.refresh_disk_space()

    def refresh_disk_space(self):
        try:
            root = self.archive_path()
            location = next((path for path in (root, *root.parents) if path.is_dir()), None)
            if location is None:
                raise OSError("Немає доступної папки")
            free = shutil.disk_usage(location).free
        except (OSError, ValueError):
            self.disk_space.setText("Вільне місце визначити не вдалося.")
            self.disk_space.setStyleSheet("")
            return
        low = free < LOW_DISK_BYTES
        prefix = "Мало місця. " if low else ""
        self.disk_space.setText(f"{prefix}Вільно на диску архіву: {free / 1024**3:.2f} ГіБ")
        self.disk_space.setStyleSheet("color: #943c12; font-weight: 650;" if low else "")

    def save_settings(self):
        if self.root.text().strip():
            self.settings.setValue("root", self.root.text().strip())
        profile = self.profile.text().strip()
        if profile and Path(profile) != BUNDLE / "uia-profile.json":
            self.settings.setValue("profile", profile)
        else:
            self.settings.remove("profile")
        self.settings.setValue("chat_key", self.chat_key.text().strip())
        self.settings.setValue("first", self.first.text().strip())
        self.settings.setValue("last", self.last.text().strip())
        self.settings.setValue("newest_only", self.newest_only.isChecked())

    def choose_backup_directory(self):
        try:
            root = self.archive_path()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Копія індексу", str(exc))
            return
        directory = QFileDialog.getExistingDirectory(self, "Папка для датованої копії індексу", str(root))
        if directory:
            self.launch("index_backup", local_task=Path(directory))

    def confirm_index_restore(self):
        try:
            root = self.archive_path()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Відновити індекс", str(exc))
            return
        filename, _ = QFileDialog.getOpenFileName(self, "Оберіть резервну копію", str(root), "SQLite (*.sqlite3)")
        if filename:
            self.launch("index_preview", local_task=Path(filename))

    def show_restore_preview(self, filename, detail, fingerprint):
        if self.worker:
            self.pending_restore = (self.worker.root, Path(filename), detail, fingerprint)

    def ask_restore(self, root, backup, detail, fingerprint):
        if self.worker or self.closing or not self.root.text().strip() or self.archive_path() != root:
            return
        answer = QMessageBox.question(
            self, "Попередній перегляд відновлення",
            detail + "\n\nПоточний індекс буде збережено окремо. Відновити індекс із цієї копії?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.launch("index_restore", local_task=(backup, fingerprint))

    def open_uia_fixture(self):
        if self.worker:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Тест доступності Windows")
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.resize(560, 325)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(UIA_FIXTURE_TITLE))
        layout.addWidget(QLabel(UIA_FIXTURE_TEXT))
        confirm = QLabel("Очікуємо перевірку Windows")
        confirm.setWordWrap(True)
        button = QPushButton(UIA_FIXTURE_SAVE)
        button.clicked.connect(lambda: confirm.setText(UIA_FIXTURE_DONE))
        layout.addWidget(button)
        layout.addWidget(confirm)
        examples = QGridLayout()
        for column, caption in enumerate(("Контрольна фраза", "Перевірка тексту", "Перші 10 символів")):
            label = QLabel(caption)
            label.setStyleSheet("font-weight: 650;")
            examples.addWidget(label, 0, column)
        for row, (sample, in_check, in_prefix) in enumerate(keyword_examples(), 1):
            for column, value in enumerate((sample, "Так" if in_check else "Ні", "Так" if in_prefix else "Ні")):
                examples.addWidget(QLabel(value), row, column)
        layout.addLayout(examples)
        dialog.show()
        self.launch("uia_fixture", local_task=int(dialog.winId()))
        if self.worker:
            self.worker.result.connect(lambda status: confirm.setText(status) if status.startswith("Помилка.") else None)

    def paste_test_text(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Вставити тестовий текст")
        layout = QFormLayout(dialog)
        chat_name = QLineEdit(self.settings.value("test_chat_name", "", type=str))
        chat_name.setPlaceholderText("Наприклад, Симулятор (необов’язково)")
        layout.addRow("Назва чату", chat_name)
        text = QPlainTextEdit()
        text.setPlaceholderText("Вставте одне тестове повідомлення зі словом «виліт»")
        layout.addRow(text)
        message_date = QLineEdit()
        message_date.setPlaceholderText("РРРР-ММ-ДД (за наявності)")
        layout.addRow("Дата з месенджера", message_date)
        buttons = QDialogButtonBox()
        save = buttons.addButton("Зберегти", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Скасувати", QDialogButtonBox.ButtonRole.RejectRole)
        def accept_sample():
            try:
                validate_pasted_text_sample(text.toPlainText(), message_date.text())
            except ValueError as exc:
                QMessageBox.warning(dialog, "Перевірте поля", str(exc))
            else:
                dialog.accept()

        buttons.accepted.connect(accept_sample)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        save.setEnabled(False)
        text.textChanged.connect(lambda: save.setEnabled(bool(text.toPlainText().strip())))
        dialog.resize(480, 260)
        text.setFocus()
        if dialog.exec() == QDialog.DialogCode.Accepted:
            name = chat_name.text().strip()
            self.settings.setValue("test_chat_name", name)
            self.launch("text_manual", text_sample=(text.toPlainText(), message_date.text(), name))

    def launch(self, mode, *, retry_key=None, text_sample=None, local_task=None):
        if self.worker:
            return
        connection_check = mode in ("connection", "text_test")
        inspection = connection_check or mode in ("diagnostic", "check", "windows", "profile", "cursor", *LOCAL_MODES)
        uses_profile = mode != "windows" and mode not in LOCAL_MODES
        try:
            root = self.archive_path()
            profile = Path(self.profile.text().strip()).expanduser().resolve()
            if uses_profile and not connection_check and not profile.is_file():
                self.options_button.setChecked(True)
                self.tabs.setCurrentIndex(2)
                raise ValueError("Виберіть наявний файл профілю UIA")
            period = ((None, None) if inspection or mode in ("retry", "all", "resume", "posts", "count")
                      else parse_period(self.first.text(), self.last.text()))
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Перевірте поля", str(exc))
            return
        self.save_settings()
        self.worker = Worker(root, profile, self.chat_key.text().strip(), period, mode, retry_key,
                             text_sample=text_sample, local_task=local_task)
        self.log.clear()
        self.counter.hide()
        self.worker.line.connect(self.log.appendPlainText)
        self.worker.result.connect(self.show_result)
        self.worker.step.connect(self.show_step)
        self.worker.progress.connect(self.show_progress)
        self.worker.summary.connect(self.show_summary)
        self.worker.cursor_saved.connect(self.show_cursor_folder)
        self.worker.inventory_item.connect(self.add_inventory_item)
        self.worker.inventory_done.connect(self.finish_inventory)
        self.worker.connection_step.connect(self.show_connection_step)
        self.worker.compatibility.connect(self.set_compatibility)
        self.worker.metrics.connect(self.show_result_card)
        self.worker.restore_preview.connect(self.show_restore_preview)
        self.worker.activity.connect(self.set_activity)
        self.worker.archive_report.connect(self.show_archive_report)
        self.worker.description_ready.connect(self.show_description_result)
        self.worker.finished.connect(self.finished)
        self.start.setEnabled(False)
        self.all_button.setEnabled(False)
        self.resume_button.setEnabled(False)
        self.posts_button.setEnabled(False)
        self.text_test_button.setEnabled(False)
        self.text_manual_button.setEnabled(False)
        self.count_button.setEnabled(False)
        self.trial_button.setEnabled(False)
        self.check_button.setEnabled(False)
        self.archive_review_button.setEnabled(False)
        self.archive_deep_button.setEnabled(False)
        self.cursor_button.setEnabled(False)
        self.newest_only.setEnabled(False)
        self.update_failed_actions()
        self.destination.setEnabled(False)
        self.options.setEnabled(False)
        self.filter_panel.setEnabled(False)
        for button in self.index_buttons:
            button.setEnabled(False)
        self.open_folder_button.setEnabled(False)
        self.pause.setVisible(not inspection)
        self.pause.setEnabled(not inspection)
        self.stop.show()
        self.stop.setEnabled(True)
        self.progress_bar.show()
        self.log_button.setChecked(not connection_check and mode not in ("archive_review", "archive_deep", "archive_demo"))
        self.connection_panel.setVisible(connection_check)
        if connection_check:
            self.tabs.setCurrentIndex(2)
            self.set_compatibility("WhatsApp Desktop: версію ще не визначено")
            for step in CONNECTION_LABELS:
                self.show_connection_step(step, "pending", "")
            self.copy_check_button.setEnabled(False)
        if mode in ("full", "all", "resume", "posts", "new", "trial", "retry", "text_test", "text_manual"):
            self.result_path = None
            self.open_result_button.hide()
            self.result_card.hide()
        if mode in ("check", "trial", "full", "all", "resume", "posts", "count", "new", "retry"):
            for step in self.workflow_steps:
                self.show_step(step, "pending")
        if mode == "count":
            self.inventory_count = 0
            self.inventory_total.setText("Знайдено відео: 0. Підрахунок триває…")
            self.inventory_total.show()
            self.inventory_list.clear()
            self.inventory_list.show()
        if mode == "cursor":
            self.status.setText("Наведіть курсор на потрібний елемент WhatsApp. Не натискайте його.")
        else:
            self.status.setText("Діагностика…" if inspection else "Шукаємо відкритий чат…")
        if mode in DOWNLOAD_MODES:
            self.refresh_disk_space()
            self.disk_timer.start()
        self.set_activity(MODES[mode])
        self.activity_timer.start()
        self.worker.start()

    def show_progress(self, chat, count):
        self.counter.setText(f"{chat} · Отримано за цей запуск: {count}")
        self.counter.show()
        if self.worker and not self.worker.control.paused and not self.worker.control.stopping:
            self.status.setText("Отримуємо відео…" if count else "Чат знайдено. Шукаємо медіафайли…")

    def show_cursor_folder(self, path):
        folder = Path(path).parent
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            self.log.appendPlainText(f"Не вдалося відкрити Провідник. Звіт збережено тут: {path}")

    def add_inventory_item(self, duration):
        self.inventory_count += 1
        text = f" · {duration}" if duration else ""
        self.inventory_list.appendPlainText(f"Відео {self.inventory_count}{text}")
        self.inventory_total.setText(f"Знайдено відео: {self.inventory_count}. Підрахунок триває…")

    def finish_inventory(self, complete):
        suffix = "Оцінка за доступною історією." if complete else "Підрахунок неповний."
        self.inventory_total.setText(f"Знайдено відео: {self.inventory_count}. {suffix}")

    def show_result(self, status):
        self.status.setText(status)
        if status.startswith("Помилка.") and self.connection_panel.isHidden():
            self.log_button.setChecked(True)

    def set_activity(self, detail):
        self.activity_name = detail
        self.activity_started = time.monotonic()
        self.refresh_activity()
        self.activity_label.show()

    def refresh_activity(self):
        elapsed = int(time.monotonic() - self.activity_started)
        self.activity_label.setText(f"{self.activity_name} · {elapsed} с")
        self.activity_label.setStyleSheet("color: #8a411e; font-weight: 650;" if elapsed >= 10 else "")

    def show_result_card(self, videos, descriptions, attention):
        self.result_card.setText(f"Відео збережено: {videos}    Лише опис: {descriptions}    Потребують уваги: {attention}")
        self.result_card.show()

    def set_compatibility(self, whatsapp):
        windows = ".".join(str(part) for part in sys.getwindowsversion().platform_version)
        self.compatibility_line = f"Windows: {windows}\n{whatsapp}"
        self.compatibility_label.setText(self.compatibility_line)

    def show_connection_step(self, step, state, detail):
        label = self.connection_rows[step]
        title, background, border, foreground = STEP_STYLES[state]
        line = f"{CONNECTION_LABELS[step]} · {title}" + (f". {detail}" if detail else "")
        label.setText(line)
        label.setStyleSheet(f"background: {background}; color: {foreground}; border: 1px solid {border};"
                            "border-radius: 6px; padding: 4px 8px;")
        self.connection_report[step] = line
        if state == "active":
            self.set_activity(detail)
        if state != "pending":
            self.copy_check_button.setEnabled(True)

    def copy_connection_report(self):
        lines = [f"{APP_NAME} · {VERSION}", self.compatibility_line]
        lines.extend(self.connection_report[step] for step in CONNECTION_LABELS if step in self.connection_report)
        QApplication.clipboard().setText("\n".join(lines))

    def show_archive_report(self, report, csv_file=""):
        if self.closing:
            return
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(MODES[self.worker.mode] if self.worker else "Перевірка архіву")
        layout = QVBoxLayout(dialog)
        contents = QPlainTextEdit()
        contents.setReadOnly(True)
        contents.setPlainText(report)
        layout.addWidget(contents)
        buttons = QHBoxLayout()
        if csv_file:
            csv_button = QPushButton("Відкрити звіт CSV")
            csv_button.setToolTip(csv_file)
            csv_button.clicked.connect(lambda: self.open_archive_link(QUrl.fromLocalFile(csv_file)))
            buttons.addWidget(csv_button)
        buttons.addStretch()
        close = QPushButton("Закрити")
        close.clicked.connect(dialog.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        dialog.resize(680, 435)
        dialog.show()

    def show_description_result(self, path):
        self.result_path = Path(path)
        self.open_result_button.show()

    def open_result_file(self):
        if self.result_path is not None:
            if self.result_path.is_file():
                self.open_archive_link(QUrl.fromLocalFile(str(self.result_path)))
            else:
                QMessageBox.warning(self, "Результат", "Файл description.txt більше не доступний.")

    def show_summary(self, summary):
        self.log.appendPlainText(f"\nПідсумок запуску\n{summary}")
        self.log_button.setChecked(True)

    def toggle_pause(self):
        paused = not self.worker.control.paused
        self.worker.control.pause(paused)
        self.pause.setText("Продовжити" if paused else "Пауза")
        self.progress_bar.setVisible(not paused)
        self.status.setText("Пауза після поточної дії" if paused else "Виконується обхід…")
        self.set_activity("Пауза після поточної дії" if paused else "Продовжуємо обхід")

    def request_stop(self):
        self.worker.control.stop()
        self.pause.setEnabled(False)
        self.stop.setEnabled(False)
        self.status.setText("Зупинка після поточної дії…")
        self.set_activity("Очікуємо завершення поточної дії")

    def finished(self):
        self.worker.deleteLater()
        self.worker = None
        self.disk_timer.stop()
        self.activity_timer.stop()
        self.activity_label.hide()
        self.start.setEnabled(True)
        self.all_button.setEnabled(True)
        self.resume_button.setEnabled(True)
        self.posts_button.setEnabled(True)
        self.text_test_button.setEnabled(True)
        self.text_manual_button.setEnabled(True)
        self.count_button.setEnabled(True)
        self.trial_button.setEnabled(True)
        self.check_button.setEnabled(True)
        self.archive_review_button.setEnabled(True)
        self.archive_deep_button.setEnabled(True)
        self.cursor_button.setEnabled(True)
        self.newest_only.setEnabled(True)
        self.destination.setEnabled(True)
        self.options.setEnabled(True)
        self.filter_panel.setEnabled(True)
        for button in self.index_buttons:
            button.setEnabled(True)
        self.open_folder_button.setEnabled(True)
        self.pause.setEnabled(False)
        self.pause.setText("Пауза")
        self.stop.setEnabled(False)
        self.pause.hide()
        self.stop.hide()
        self.progress_bar.hide()
        restore = self.pending_restore
        self.pending_restore = None
        if self.closing:
            self.close()
        else:
            self.refresh_failed_videos()
            self.refresh_visible_archive_files()
            if restore:
                QTimer.singleShot(0, lambda: self.ask_restore(*restore))

    def closeEvent(self, event):
        if self.worker:
            LOG.info("Запитано закриття вікна після завершення поточної дії")
            self.closing = True
            self.close_button.setEnabled(False)
            self.request_stop()
            event.ignore()
        else:
            self.save_settings()
            self.settings.sync()
            event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(VERSION)
    window = Window()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

