import hashlib
import json
import shutil
import logging
import re
import threading
import unicodedata
import uuid
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from .archive import Archive, FAILED_VIDEO_MARKER, Message, archive_lock, digest, in_period
from .desktop import Desktop

LOG = logging.getLogger("wavd")
TEXT_TEST_WORD = re.compile(r"\bвиліт(?:[^\S\r\n]*(?:№[^\S\r\n]*)?([0-9]+))?\b", re.IGNORECASE)
POST_KEYWORD = re.compile(r"(?<!\w)виліт(?!\w)", re.IGNORECASE)
POST_KEYWORD_LIMIT = 10
KEYWORD_EXAMPLES = ("Виліт 2", "ВИЛІТ №2", "Пробний виліт", "Вилітання")


def normalize_test_text(text):
    return "".join(char for char in unicodedata.normalize("NFC", text)
                   if unicodedata.category(char) != "Cf")


def post_keyword_end(body, pattern=POST_KEYWORD):
    visible = "".join(char for char in body if unicodedata.category(char) != "Cf")
    match = pattern.search(visible)
    return match.end() if match else None


def keyword_examples():
    examples = []
    for body in KEYWORD_EXAMPLES:
        end = post_keyword_end(body)
        examples.append((body, bool(TEXT_TEST_WORD.search(normalize_test_text(body))),
                         end is not None and end <= POST_KEYWORD_LIMIT))
    return examples


def text_history(profile, control, desktop_factory, report):
    report("window", "active", "Шукаємо вікно WhatsApp Desktop.")
    try:
        desktop = desktop_factory(profile, control.checkpoint)
    except Interrupted:
        raise
    except Exception:
        report("window", "error", "Підключення не вдалося. Перевірте, чи відкрито WhatsApp Desktop.")
        raise
    report("window", "ok", "Вікно WhatsApp Desktop знайдено.")
    report("chat", "active", "Перевіряємо відкриту історію.")
    evidence = {}
    try:
        panel = desktop.chat_history()
        self_chat = panel is not None and desktop.is_self_chat(panel, evidence=evidence)
    except Interrupted:
        raise
    except Exception:
        report("chat", "error", "Windows не змогла перевірити відкриту історію.")
        raise
    if panel is None:
        report("chat", "error", "Панель історії недоступна. Вийдіть із переглядача медіа й відкрийте бесіду.")
        raise RuntimeError("Windows не розпізнала історію чату. Скористайтеся кнопкою «Вставити тестовий текст».")
    labels = {"title": "заголовок", "subtitle": "підпис “Надіслати собі”", "help_text": "системна підказка"}
    states = {True: "є", False: "немає", None: "невідомо"}
    details = "Панель історії: є. " + "; ".join(
        f"{label}: {states[evidence.get(key)]}"
        for key, label in labels.items()) + "."
    if not self_chat:
        report("chat", "error", "Windows не підтвердила «Повідомлення собі». " + details)
        raise RuntimeError("Windows не підтвердила «Повідомлення собі». Скористайтеся кнопкою «Вставити тестовий текст».")
    report("chat", "ok", "Історію чату «Повідомлення собі» підтверджено. " + details)
    return desktop, panel


def diagnostic_text_rows(desktop, panel, report):
    stats = {"rows": 0, "read": 0, "videos": 0, "fallback": 0}
    try:
        rows = list(desktop.visible_text_posts(panel, diagnostics=stats, neutral_fallback=True))
    except Interrupted:
        raise
    except Exception:
        report("text", "error", "Windows не змогла прочитати видимі рядки.")
        raise
    counts = (f"Рядків: {stats['rows']}. Текстів: {stats['read']}. Пропущено відео: {stats['videos']}. "
              f"Зчитано резервним способом: {stats['fallback']}.")
    return rows, counts


def check_text_connection(profile, control, desktop_factory=Desktop, *, report):
    desktop, panel = text_history(profile, control, desktop_factory, report)
    report("text", "active", "Перевіряємо наявність видимого тексту.")
    rows, counts = diagnostic_text_rows(desktop, panel, report)
    if not any(body.strip() for _, body in rows):
        report("text", "error", "Windows не передала видимих текстових повідомлень. " + counts)
        raise RuntimeError("Текст у відкритій історії недоступний.")
    report("text", "ok", "Видиме текстове повідомлення доступне. " + counts)


def run_archive_demo(control):
    caption = "Тестове відео із симулятора"
    text = "Виліт 2 — тестове повідомлення без відео"
    failed_caption = "Тестовий підпис до недоступного відео"
    video = b"test-media-bytes"

    class TestDesktop:
        def __init__(self, _profile, checkpoint):
            self.checkpoint = checkpoint

        def chat_history(self):
            return "Тестова історія"

        def walk_chat_history(self, _chat, _panel, visit, *, visit_text):
            self.checkpoint()
            visit(("success", caption))
            visit_text(text)
            visit(("failure", failed_caption))
            return 2

        def download(self, _row, directory, store, *, save_button):
            self.checkpoint()
            if save_button == "failure":
                raise TimeoutError("Імітація невдалого збереження")
            path = directory / "incoming.mp4"
            path.write_bytes(video)
            store(path, "test.mp4")

        def dialogs(self):
            return ()

    with TemporaryDirectory() as directory:
        root = Path(directory)
        run(root, {}, "Тест симулятора", "", (None, None), control, TestDesktop, post_prefix="виліт")
        actual = {path.read_text(encoding="utf-8"): path.parent for path in root.glob("*/*/description.txt")}
        failed = f"{FAILED_VIDEO_MARKER}\n\n{failed_caption}"
        saved_video = actual.get(caption, root) / "video.mp4"
        expectations = (
            ("Відео з підписом", saved_video.is_file() and saved_video.read_bytes() == video),
            ("Текстове повідомлення", text in actual and not (actual[text] / "video.mp4").exists()),
            ("Опис після помилки відео", failed in actual and not (actual[failed] / "video.mp4").exists()),
        )
    for label, succeeded in expectations:
        LOG.info("Тест архіву. %s: %s", label, "готово" if succeeded else "помилка")
    if not all(succeeded for _, succeeded in expectations):
        raise RuntimeError("Не всі сценарії збереження пройшли. Результати записано в журналі.")
    return "\n".join(["Тестовий запуск без WhatsApp Desktop", *(f"{label} · Готово" for label, _ in expectations)])


def check_text_save(root, profile, control, desktop_factory=Desktop, *, report=None):
    if report is None:
        report = lambda *_: None
    desktop, panel = text_history(profile, control, desktop_factory, report)
    LOG.info("Розпізнано «Повідомлення собі». Шукаємо окреме слово «виліт» у видимих текстових повідомленнях")
    report("text", "active", "Шукаємо тестове повідомлення зі словом «виліт».")
    rows, counts = diagnostic_text_rows(desktop, panel, report)
    for row, body in rows:
        matches = list(TEXT_TEST_WORD.finditer(normalize_test_text(body)))
        if matches:
            break
    else:
        reason = ("Серед доступних повідомлень немає окремого слова «виліт»." if any(body.strip() for _, body in rows)
                  else "Windows не передала текст для пошуку.")
        report("text", "error", reason + " " + counts)
        raise RuntimeError("У видимих повідомленнях не знайдено «виліт». Можна вставити тестовий текст вручну.")
    control.checkpoint()
    if not desktop.is_self_chat(panel):
        report("text", "error", "Під час читання перестало підтверджуватися «Повідомлення собі».")
        raise RuntimeError("Під час перевірки змінився відкритий чат. Відкрийте «Повідомлення собі» й повторіть.")
    report("text", "active", "Тестове повідомлення знайдено. Записуємо опис. " + counts)
    message_date = desktop.chat_message_date(panel, row)
    path, created = write_text_sample(root, body, message_date, matches, pasted=False)
    end = post_keyword_end(body)
    if end is None:
        rule = "Форма збігу відрізняється від правила збереження текстів."
    elif end > POST_KEYWORD_LIMIT:
        rule = "Слово за межами перших 10 символів для режиму збереження текстів."
    else:
        rule = "Слово в межах перших 10 символів."
    outcome = "Опис збережено." if created else "Запис уже в архіві."
    report("text", "ok", f"{outcome} {rule} {counts}")
    return path, created


def validate_pasted_text_sample(body, date_text):
    matches = list(TEXT_TEST_WORD.finditer(normalize_test_text(body)))
    if not matches:
        raise ValueError("Вставте тестове повідомлення з окремим словом «виліт».")
    value = date_text.strip()
    try:
        message_date = date.fromisoformat(value).isoformat() if value else None
    except ValueError as exc:
        raise ValueError("Введіть дату у форматі РРРР-ММ-ДД або залиште поле порожнім.") from exc
    if value and value != message_date:
        raise ValueError("Введіть дату у форматі РРРР-ММ-ДД або залиште поле порожнім.")
    return matches, message_date


def save_pasted_text_sample(root, body, date_text, chat_name=""):
    matches, message_date = validate_pasted_text_sample(body, date_text)
    return write_text_sample(root, body, message_date, matches, pasted=True, chat_name=chat_name.strip() or None)


def write_text_sample(root, body, message_date, matches, *, pasted, chat_name=None):
    number = next((match[1] for match in matches if match[1] is not None), None)
    fields = {
        "schema_version": 1,
        "source": "WhatsApp Desktop",
        "chat": chat_name if pasted else "Повідомлення собі",
        "message_date": message_date,
        "keyword": "виліт",
        "keyword_with_number": f"виліт {number}" if number is not None else None,
        "text": body,
    }
    description = json.dumps(fields, ensure_ascii=False, indent=2) + "\n"
    previous = (json.dumps(dict(fields, message_date=None), ensure_ascii=False, indent=2) + "\n"
                if message_date is not None else None)
    entry = "Ручна перевірка збереження тексту" if pasted else "Перевірка збереження тексту"
    if pasted and chat_name:
        entry = f"{entry}: {chat_name}"
    with Archive(root) as archive:
        path, created = archive.save_text_post(entry, body, description=description, previous_description=previous)
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            saved = None
        if not created and isinstance(saved, dict) and "message_date" in saved:
            # A repeat check may no longer show the day separator.
            fields["message_date"] = saved["message_date"]
        if saved != fields:
            raise OSError("Існуючий файл має інший вміст. Перевірте файл за шляхом " + str(path))
    return path, created


class Interrupted(Exception):
    pass


class ViewerSaveError(Exception):
    pass


class RunControl:
    def __init__(self):
        self.condition = threading.Condition()
        self.paused = False
        self.stopping = False

    def pause(self, paused):
        with self.condition:
            self.paused = paused
            LOG.info("Запит користувача: %s", "пауза" if paused else "продовжити")
            self.condition.notify_all()

    def stop(self):
        with self.condition:
            self.stopping = True
            LOG.info("Запит користувача: зупинити")
            self.condition.notify_all()

    def checkpoint(self):
        with self.condition:
            if self.paused and not self.stopping:
                LOG.info("Поточну дію завершено. Очікуємо продовження")
            self.condition.wait_for(lambda: not self.paused or self.stopping)
            if self.stopping:
                raise Interrupted()


def load_profile(path):
    with Path(path).open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def check_profile(profile, control, desktop_factory=Desktop, *, stage=None):
    desktop = desktop_factory(profile, control.checkpoint)
    caption_found = desktop.inspect_open_viewer()
    if caption_found is not None:
        if stage:
            stage("chat", "pending")
            stage("media", "attention")
        caption_status = "підпис видно" if caption_found else "підпис не знайдено"
        message = (f"Переглядач відкрито: кнопка «Зберегти як…» доступна, {caption_status}. "
                   "Натисніть у WhatsApp «Перейти до повідомлення», щоб перевірити ID оригінального повідомлення.")
        LOG.info("%s", message)
        return message
    chat = desktop.current_chat()
    if stage:
        stage("chat", "ok")
        stage("media", "active")
    LOG.info("Чат розпізнано. Перевіряємо видиме відео та наявність підпису")
    chat_videos = desktop.count_chat_videos()
    if chat_videos:
        if stage:
            stage("media", "attention")
        message = (f"В історії чату знайдено відеоповідомлень: {chat_videos}. "
                   "Windows показує елемент відео. Дію відкриття переглядача безпосередньо "
                   "з цього повідомлення ще не підтверджено.")
        LOG.info("%s", message)
        return f"Чат: {chat}\n{message}"
    caption_status, media_state = desktop.inspect_media(chat)
    if stage:
        stage("media", media_state)
    LOG.info("%s", caption_status)
    return f"Чат: {chat}\n{caption_status}"


def run_summary(archive, visited, chat_title, trial):
    saved = existing = descriptions = missing_captions = unresolved = failures = 0
    preview = ""
    for key, initial in visited.items():
        state, folder, caption = archive.outcome(key)
        saved += state == "saved" and initial != "saved"
        existing += initial == "saved"
        descriptions += (state == "failed" and bool(caption.strip()) and bool(folder)
                         and (archive.root / folder / "description.txt").is_file())
        missing_captions += not caption.strip()
        unresolved += state in ("pending", "staged")
        failures += state == "failed"
        if trial:
            result = {"saved": "Уже в архіві" if initial == "saved" else "Відео збережено",
                      "failed": "Відео не збережено", "staged": "Відео очікує на публікацію",
                      "pending": "Спробу перервано"}[state]
            location = f"\nПапка: {folder}" if folder else ""
            preview = f"Чат: {chat_title}\n{result}{location}\n\n{caption or 'Підпис недоступний'}\n\n"
    if trial and not visited and chat_title:
        preview = f"Чат: {chat_title}\nВідео для перевірки не оброблено.\n\n"
    counts = (f"Збережено: {saved}\nУже в архіві: {existing}\n"
              f"Невдалі завантаження: {failures}\n"
              f"Збережено лише опис: {descriptions}\nБез доступного підпису: {missing_captions}\n"
              f"Очікують завершення: {unresolved}")
    return preview, counts, {"videos": saved, "descriptions": descriptions, "attention": failures + unresolved}


def save_viewer_media(archive, desktop, preview, chat_key, visited, control, *, seek_key=None):
    button, caption = preview
    caption_status = "read" if caption else "review"
    key = None
    previous_state = None
    received = False
    with TemporaryDirectory(dir=archive.stage) as directory:
        def stage_video(file, original_name):
            nonlocal key, previous_state, received
            received = True
            identity = json.dumps([digest(file), caption], ensure_ascii=False).encode("utf-8")
            message = Message(chat_key, "trial:" + hashlib.sha256(identity).hexdigest(),
                              None, "", caption, caption_status)
            key = message.key
            if seek_key is not None:
                return
            state = archive.begin(message)
            previous_state = state
            visited.setdefault(key, state)
            if state not in ("saved", "staged"):
                staging = archive.stage / key
                staging.mkdir(exist_ok=True)
                target = staging / file.name
                shutil.move(file, target)
                archive.stage_file(key, target, original_name)

        try:
            desktop.download(None, Path(directory), stage_video, save_button=button)
        except Interrupted:
            raise
        except Exception as exc:
            if seek_key is not None:
                raise
            if key is None:
                message = Message(chat_key, "trial-failed:" + uuid.uuid4().hex, None, "", caption, caption_status)
                key = message.key
                visited[key] = archive.begin(message)
            archive.fail(key, exc)
            if not received and not desktop.dialogs():
                raise ViewerSaveError(str(exc)) from exc
            raise
    if seek_key is not None:
        return False, key if key == seek_key else None
    if key is not None:
        archive.publish(control.checkpoint, key=key)
    if key is not None and archive.outcome(key)[0] == "saved":
        return previous_state != "saved", key
    return False, None


def run(root, profile, chat_title, chat_key, period, control, desktop_factory=Desktop,
        progress=None, *, trial=False, summary=None, retry_key=None, newest_only=False, stage=None,
        whole_history=False, resume_history=False, post_prefix=None, text_only=False, description_result=None,
        result_metrics=None):
    visited = {}
    single = trial or retry_key is not None
    destination_step = "trial" if trial else "download"
    media_found = False
    finished_scan = False
    text_saved = 0
    last_text_description = None
    text_seen = set()
    text_matches = text_duplicates = text_late = 0
    prefix_pattern = re.compile(r"(?<!\w)" + re.escape(post_prefix) + r"(?!\w)", re.IGNORECASE) if post_prefix else None
    with Archive(root) as archive:
        try:
            if not single:
                LOG.info("Перевіряємо наявність описів попередніх невдалих спроб")
                archive.restore_failed_descriptions(control.checkpoint)
            desktop = desktop_factory(profile, control.checkpoint)
            if whole_history:
                desktop.close_open_viewer()
            chat_title = chat_title or desktop.current_chat()
            chat_key = chat_key or chat_title
            resume_scope = json.dumps(["history-resume", chat_key])
            resume_key = None
            resume_caption = ""
            if resume_history:
                resume_key = archive.boundary(resume_scope) or archive.last_viewer_video(chat_key)
                if resume_key is None:
                    raise RuntimeError("У цьому архіві ще немає збереженого відео з історії цього чату.")
                resume_caption = archive.outcome(resume_key)[2]
                LOG.info("Шукаємо контрольну точку останнього відео: %s", resume_key[:12])
            if retry_key is not None:
                failed = archive.failed_message(retry_key)
                if failed is None:
                    raise RuntimeError("Вибраного відео вже немає серед невдалих завантажень.")
                if failed.chat != chat_key:
                    raise RuntimeError("Відкрийте чат вибраного відео й використайте той самий постійний ключ чату.")
                if failed.message_id.startswith("trial-failed:"):
                    raise RuntimeError("Цей опис збережено без ID повідомлення. Відкрийте потрібне відео "
                                       "й скористайтеся кнопкою «Перевірити одне відео».")
            if stage:
                stage("chat", "ok")
                stage("media", "active")
            scope = json.dumps([chat_key, *(day.isoformat() if day else None for day in period)])
            boundary = archive.boundary(scope) if newest_only else None
            newest = None
            LOG.info("Чат розпізнано. Починаємо обхід")
            completed = 0

            def notify():
                if progress:
                    progress(chat_title, completed)

            notify()

            def visit_viewer(preview):
                nonlocal completed, media_found, resume_key
                if not media_found:
                    media_found = True
                    if stage:
                        stage("media", "ok")
                        stage(destination_step, "active")
                if preview[0] is None:
                    if resume_key is None:
                        caption = preview[1]
                        message = Message(chat_key, "trial-failed:" + uuid.uuid4().hex,
                                          None, "", caption, "read" if caption else "review")
                        visited[message.key] = archive.begin(message)
                        archive.fail(message.key, "Переглядач відео не відкрився")
                    return
                if resume_key is not None:
                    if preview[1] != resume_caption:
                        return
                    _, match = save_viewer_media(archive, desktop, preview, chat_key, visited, control,
                                                 seek_key=resume_key)
                    if match:
                        LOG.info("Контрольну точку підтверджено. Продовжуємо з наступного відео.")
                        resume_key = None
                    return
                try:
                    saved, key = save_viewer_media(archive, desktop, preview, chat_key, visited, control)
                except ViewerSaveError as exc:
                    if single:
                        raise
                    LOG.warning("Відео не збережено. Опис записано. Продовжуємо після повернення в чат: %s", exc)
                    return
                if key is not None and not single:
                    archive.save_boundary(resume_scope, key)
                if saved:
                    completed += 1
                    notify()

            def visit_text(body):
                nonlocal text_saved, media_found, text_matches, text_duplicates, text_late, last_text_description
                if body in text_seen:
                    return
                text_seen.add(body)
                end = post_keyword_end(body, prefix_pattern)
                if end is None:
                    return
                if end > POST_KEYWORD_LIMIT:
                    text_late += 1
                    return
                text_matches += 1
                if not media_found and stage:
                    stage("media", "ok")
                    stage(destination_step, "active")
                media_found = True
                path, created = archive.save_text_post(chat_key, body)
                if created:
                    last_text_description = path
                    text_saved += 1
                    LOG.info("Текстове повідомлення збережено в архіві")
                else:
                    text_duplicates += 1

            def visit(message, row):
                nonlocal completed, newest, media_found
                if not media_found:
                    media_found = True
                    if stage:
                        stage("media", "ok")
                if retry_key is not None and message.key != retry_key:
                    return
                if newest_only and newest is None:
                    newest = message.key
                if newest_only and message.key == boundary:
                    LOG.info("Досягнуто межу попереднього обходу")
                    return True
                if retry_key is None and not in_period(message, *period):
                    LOG.info("Відео %s пропущено за фільтром періоду", message.key[:12])
                    return
                if stage and not visited:
                    stage(destination_step, "active")
                state = archive.begin(message)
                visited[message.key] = state
                archive.retry_caption(message)
                label = message.key[:12]
                LOG.info("Відео %s. Дата: %s. Підпис: %s",
                         label, "визначена" if message.sent_at else "невідома",
                         "зчитано" if message.caption.strip() else "відсутній")
                if state in ("saved", "staged"):
                    LOG.info("Відео %s: %s", label, "уже в архіві" if state == "saved" else "очікує публікації")
                    return single
                directory = archive.stage / message.key
                directory.mkdir(exist_ok=True)
                for attempt in range(1, 4):
                    control.checkpoint()
                    archive.attempted(message.key)
                    LOG.info("Відео %s: спроба збереження %d із 3", label, attempt)
                    try:
                        desktop.download(row, directory,
                                         lambda path, name: archive.stage_file(message.key, path, name))
                        completed += 1
                        LOG.info("Відео %s отримано й перевірено", label)
                        notify()
                        return single
                    except Interrupted:
                        raise
                    except Exception as exc:
                        archive.fail(message.key, exc)
                        LOG.warning("Відео %s, спроба %d: %s", label, attempt, exc)
                        state = archive.begin(message)
                        if state == "failed":
                            LOG.info("Відео %s: записано description.txt із позначкою помилки", label)
                        if state == "staged":
                            raise
                        if control.stopping or desktop.dialogs():
                            raise
                LOG.error("Відео %s: вичерпано всі три спроби", label)
                return single

            if trial:
                try_preview = getattr(desktop, "chat_preview", None)
                preview = try_preview(chat_title) if try_preview and period == (None, None) else None
                if preview is not None:
                    visit_viewer(preview)
                    count = 1
                else:
                    count = desktop.scan(chat_title, chat_key, visit, visible_only=True)
                    if visited:
                        archive.publish(control.checkpoint, key=next(iter(visited)))
            elif retry_key is not None:
                count = desktop.scan(chat_title, chat_key, visit, newest_first=True)
                if retry_key not in visited:
                    if stage and media_found:
                        stage(destination_step, "active")
                    raise RuntimeError("Вибране відео не знайдено в доступній історії чату.")
                archive.publish(control.checkpoint, key=retry_key)
            elif newest_only:
                count = desktop.scan(chat_title, chat_key, visit, newest_first=True)
                for key in reversed(visited):
                    archive.publish(control.checkpoint, key=key)
                if newest:
                    control.checkpoint()
                    archive.save_boundary(scope, newest)
            else:
                history = getattr(desktop, "chat_history", None)
                history_panel = history() if history and period == (None, None) else None
                if whole_history and history_panel is None:
                    raise RuntimeError("Відкрийте історію чату. Сітка медіафайлів не підходить для цього режиму.")
                if history_panel is not None:
                    if whole_history:
                        history_panel = desktop.newest_history_panel(chat_title, history_panel)
                    if prefix_pattern:
                        count = desktop.walk_chat_history(chat_title, history_panel,
                                                          None if text_only else visit_viewer, visit_text=visit_text)
                    else:
                        count = desktop.walk_chat_history(chat_title, history_panel, visit_viewer)
                    if resume_key is not None:
                        raise RuntimeError("Останнє відео не знайдено в доступній історії. "
                                           "Нові записи не додано. Запустіть повне завантаження для повторного обходу.")
                else:
                    count = desktop.scan(chat_title, chat_key, visit)
                    archive.publish(control.checkpoint)
            finished_scan = True
            LOG.info("Відеоповідомлень знайдено: %d", count)
        finally:
            if description_result:
                candidates = [last_text_description] if last_text_description else []
                for key, prior in visited.items():
                    state, folder, _ = archive.outcome(key)
                    if state not in ("saved", "failed") or not folder or (prior == "saved" and not single):
                        continue
                    candidates.append(archive.root / folder / "description.txt")
                latest, latest_time = None, -1
                for path in candidates:
                    try:
                        modified = path.stat().st_mtime_ns if path.is_file() else -1
                    except OSError:
                        continue
                    if modified >= 0 and modified >= latest_time:
                        latest, latest_time = path, modified
                if latest:
                    description_result(latest)
            LOG.info("Формуємо report.csv")
            try:
                archive.report()
            except OSError as exc:
                LOG.warning("Не вдалося оновити report.csv: %s. Підсумок доступний у журналі.", exc)
            totals = archive.statistics()
            for month, count, size in totals:
                LOG.info("%s | відео %d | %.2f МіБ", month, count, size / 1048576)
            preview, counts, metrics = run_summary(archive, visited, chat_title, single)
            if result_metrics:
                result_metrics(metrics["videos"], metrics["descriptions"] + text_saved, metrics["attention"])
            if prefix_pattern:
                counts += (f"\nРозпізнано різних текстів без відео: {len(text_seen)}"
                           f"\nВідповідають правилу текстових повідомлень: {text_matches}"
                           f"\nШукане слово після 10-го символу або виходить за межу: {text_late}"
                           f"\nТекстів уже в архіві: {text_duplicates}"
                           f"\nЗбережено текстових повідомлень: {text_saved}")
            LOG.info("Підсумок запуску\n%s", counts)
            if summary:
                summary(preview + counts)
            if stage and finished_scan:
                if not media_found:
                    stage("media", "error")
                elif visited or not single:
                    stage(destination_step, "error" if metrics["attention"] else "ok")

