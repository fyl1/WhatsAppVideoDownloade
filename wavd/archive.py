import csv
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".3gp", ".wmv", ".mpeg", ".mpg"}
LOG = logging.getLogger("wavd")
FAILED_VIDEO_MARKER = "Невдале завантаження відео"
INDEX_NAME = "archive.sqlite3"
BACKUP_NAME = "archive-backup.sqlite3"
BEFORE_RESTORE_NAME = "archive-before-restore.sqlite3"


@contextmanager
def archive_lock(root):
    import msvcrt

    root.mkdir(parents=True, exist_ok=True)
    with (root / ".wavd.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("Цей архів уже відкритий іншим процесом") from exc
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


class InvalidStagedFile(Exception):
    pass


@dataclass(frozen=True)
class Message:
    chat: str
    message_id: str
    sent_at: str | None
    sender: str
    caption: str
    caption_status: str

    @property
    def key(self):
        value = json.dumps([self.chat, self.message_id], ensure_ascii=False)
        return hashlib.sha256(value.encode("utf-8")).hexdigest()


def in_period(message, start, end):
    if not message.sent_at:
        return start is None and end is None
    day = datetime.fromisoformat(message.sent_at).date()
    return (start is None or start <= day) and (end is None or day <= end)


def parse_period(first, last):
    start, end = (date.fromisoformat(s.strip()) if s.strip() else None for s in (first, last))
    if start and end and start > end:
        raise ValueError("Початкова дата пізніша за кінцеву")
    return start, end


def folder_title(caption):
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', ' ', caption)
    cleaned = ' '.join(cleaned.split())
    return cleaned.encode("utf-16-le")[:200].decode("utf-16-le", errors="ignore").rstrip(" .") or "Без опису"


def digest(path, checkpoint=None):
    with path.open("rb") as stream:
        if checkpoint is None:
            return hashlib.file_digest(stream, "sha256").hexdigest()
        checksum = hashlib.sha256()
        for part in iter(lambda: stream.read(1024 * 1024), b""):
            checkpoint()
            checksum.update(part)
        return checksum.hexdigest()


def validate_index(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise sqlite3.DatabaseError("Перевірка цілісності індексу не пройшла.")
        db.execute("SELECT key, message, sent_at, state, source, size, sha256, folder, error, attempts FROM videos LIMIT 0")
        db.execute("SELECT scope, message_key FROM scan_boundaries LIMIT 0")


def backup_index(root, checkpoint, *, directory=None):
    root = Path(root).resolve()
    index, backup = root / INDEX_NAME, root / BACKUP_NAME
    if not index.is_file():
        raise FileNotFoundError("Спочатку створіть індекс, зберігши тестовий запис.")
    if directory is not None:
        directory = Path(directory).resolve()
        backup = directory / f"archive-index-{datetime.now():%Y%m%d-%H%M%S-%f}.sqlite3"

    def progress(status, _remaining, _total):
        checkpoint()
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
            raise TimeoutError("Індекс зайнятий іншим процесом.")

    with TemporaryDirectory(dir=backup.parent) as scratch:
        staged = Path(scratch) / BACKUP_NAME
        deadline = time.monotonic() + 10
        with (closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as source,
              closing(sqlite3.connect(staged)) as target):
            source.backup(target, pages=128, progress=progress)
        validate_index(staged)
        checkpoint()
        staged.replace(backup)
    return backup


def preview_index_restore(root, backup, checkpoint):
    root, backup = Path(root).resolve(), Path(backup).resolve()
    if backup == root / INDEX_NAME:
        raise ValueError("Виберіть резервну копію замість поточного індексу.")
    fingerprint = digest(backup, checkpoint)
    validate_index(backup)
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        entries = db.execute("SELECT count(*) FROM videos").fetchone()[0]
        indexed = {os.path.normcase(os.path.normpath(folder))
                   for (folder,) in db.execute("SELECT folder FROM videos WHERE folder IS NOT NULL")}
    orphans = len(archive_folders_without_index(root, indexed, checkpoint))
    modified = datetime.fromtimestamp(backup.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    detail = (f"Файл: {backup}\nДата копії: {modified}\nЗаписів у копії: {entries}\n"
              f"Папок, які залишаться поза індексом: {orphans}")
    if digest(backup, checkpoint) != fingerprint:
        raise OSError("Копія індексу змінилася під час перевірки. Повторіть перегляд.")
    return detail, fingerprint


def restore_index(root, checkpoint, *, selected_backup=None, fingerprint=None):
    root = Path(root).resolve()
    index, backup = root / INDEX_NAME, root / BACKUP_NAME
    if selected_backup is not None:
        backup = Path(selected_backup).resolve()
        if backup == index:
            raise ValueError("Виберіть резервну копію замість поточного індексу.")
    previous = root / BEFORE_RESTORE_NAME
    if not backup.is_file():
        raise FileNotFoundError("Резервну копію індексу не знайдено.")
    has_previous = index.is_file()
    for path in (index, backup):
        if any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise OSError("Для індексу є активні журнали SQLite. Закрийте інші програми, які працюють із базою.")
    with TemporaryDirectory(dir=root) as scratch:
        staged = Path(scratch) / INDEX_NAME
        shutil.copyfile(backup, staged)
        if fingerprint is not None and digest(staged, checkpoint) != fingerprint:
            raise OSError("Копія індексу змінилася після перегляду. Перевірте її знову.")
        validate_index(staged)
        checkpoint()
        if has_previous:
            original = Path(scratch) / BEFORE_RESTORE_NAME
            shutil.copyfile(index, original)
            checkpoint()
            original.replace(previous)
        staged.replace(index)
    return index, previous if has_previous else None


class Archive:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.stage = self.root / ".wavd-staging"
        self.stage.mkdir(exist_ok=True)
        self.db = sqlite3.connect(self.root / "archive.sqlite3", timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS videos (
                key TEXT PRIMARY KEY, message TEXT NOT NULL, sent_at TEXT,
                state TEXT NOT NULL, source TEXT, size INTEGER, sha256 TEXT,
                folder TEXT UNIQUE, error TEXT, attempts INTEGER NOT NULL DEFAULT 0
            )
        """)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS scan_boundaries (
                scope TEXT PRIMARY KEY, message_key TEXT NOT NULL
            )
        """)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def begin(self, message):
        with self.transaction():
            self.db.execute("""
                INSERT OR IGNORE INTO videos (key, message, sent_at, state)
                VALUES (?, ?, ?, 'pending')
            """, (message.key, json.dumps(asdict(message), ensure_ascii=False), message.sent_at))
            return self.db.execute("SELECT state FROM videos WHERE key=?", (message.key,)).fetchone()[0]

    def retry_caption(self, message):
        if message.caption_status != "read":
            return
        with self.transaction():
            row = self.db.execute("SELECT * FROM videos WHERE key=?", (message.key,)).fetchone()
            if row is None or row["state"] == "staged":
                return
            previous = json.loads(row["message"])
            if previous["caption_status"] == "read":
                return
            previous.update(caption=message.caption, caption_status="read")
            serialized = json.dumps(previous, ensure_ascii=False)
            if row["state"] == "saved":
                output = self.root / row["folder"]
                meta_path = output / "metadata.json"
                metadata = json.loads(meta_path.read_text(encoding="utf-8"))
                metadata.update(caption=message.caption, caption_status="read")
                for path, value in ((output / "description.txt", message.caption),
                                    (meta_path, json.dumps(metadata, ensure_ascii=False, indent=2))):
                    temp = path.with_suffix(path.suffix + ".tmp")
                    temp.write_bytes(value.encode("utf-8"))
                    temp.replace(path)
            elif row["state"] == "failed":
                folder = self._reserve_failed_folder(row, previous)
                self._write_failed_description(folder, previous["caption"])
            self.db.execute("UPDATE videos SET message=? WHERE key=?", (serialized, message.key))

    def attempted(self, key):
        with self.transaction():
            self.db.execute("UPDATE videos SET attempts=attempts+1 WHERE key=?", (key,))

    def fail(self, key, error, *, invalid_staging=False):
        allowed_state = "staged" if invalid_staging else "pending"
        with self.transaction():
            updated = self.db.execute("""
                UPDATE videos SET state='failed', error=?
                WHERE key=? AND state IN (?, 'failed')
                RETURNING key, message, folder
            """, (str(error), key, allowed_state)).fetchone()
            if updated:
                message = json.loads(updated["message"])
                folder = self._reserve_failed_folder(updated, message)
        if updated:
            self._write_failed_description(folder, message["caption"])

    def _next_folder(self, month, caption):
        parent = self.root / month
        parent.mkdir(parents=True, exist_ok=True)
        numbers = (int(item.name.split(" — ", 1)[0]) for item in parent.iterdir()
                   if re.match(r"^[0-9]+ — ", item.name))
        return month / f"{max(numbers, default=0) + 1:04d} — {folder_title(caption)}"

    def _reserve_failed_folder(self, row, message):
        relative = row["folder"] or self._next_folder(message_month(message["sent_at"]), message["caption"])
        folder = self.root / relative
        if not row["folder"]:
            self.db.execute("UPDATE videos SET folder=? WHERE key=?", (str(relative), row["key"]))
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _write_failed_description(self, folder, caption, *, only_missing=False):
        target = folder / "description.txt"
        if only_missing and target.is_file():
            return
        text = f"{FAILED_VIDEO_MARKER}\n\n{caption}" if caption else FAILED_VIDEO_MARKER
        temporary = folder / "description.txt.tmp"
        temporary.write_bytes(text.encode("utf-8"))
        temporary.replace(target)

    def restore_failed_descriptions(self, checkpoint):
        keys = self.db.execute("""
            SELECT key FROM videos WHERE state='failed' ORDER BY sent_at IS NULL, sent_at, rowid
        """).fetchall()
        for item in keys:
            checkpoint()
            with self.transaction():
                row = self.db.execute("SELECT * FROM videos WHERE key=? AND state='failed'", (item[0],)).fetchone()
                if row is None:
                    continue
                message = json.loads(row["message"])
                folder = self._reserve_failed_folder(row, message)
            self._write_failed_description(folder, message["caption"], only_missing=True)

    def stage_file(self, key, source, original_name):
        source = Path(source)
        if (not original_name or Path(original_name).name != original_name
                or source.suffix.lower() not in VIDEO_EXTENSIONS
                or Path(original_name).suffix.lower() != source.suffix.lower()):
            raise ValueError("Збережений файл має непідтримуване розширення")
        size = source.stat().st_size
        if size == 0:
            raise ValueError("WhatsApp зберіг порожній файл")
        sha = digest(source)
        with self.transaction():
            state = self.db.execute("SELECT state FROM videos WHERE key=?", (key,)).fetchone()[0]
            if state in ("staged", "saved"):
                return
            self.db.execute("UPDATE videos SET state='staged', source=?, size=?, sha256=?, error=NULL WHERE key=?",
                            (original_name, size, sha, key))

    def outcome(self, key):
        row = self.db.execute("SELECT state, folder, message FROM videos WHERE key=?", (key,)).fetchone()
        return row["state"], row["folder"], json.loads(row["message"])["caption"]

    def failed_message(self, key):
        row = self.db.execute("SELECT message FROM videos WHERE key=? AND state='failed'", (key,)).fetchone()
        return Message(**json.loads(row[0])) if row else None

    def boundary(self, scope):
        row = self.db.execute("SELECT message_key FROM scan_boundaries WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else None

    def last_viewer_video(self, chat):
        row = self.db.execute("""
            SELECT key FROM videos WHERE state='saved' AND json_extract(message, '$.chat')=?
            AND json_extract(message, '$.message_id') LIKE 'trial:%'
            ORDER BY rowid DESC LIMIT 1
        """, (chat,)).fetchone()
        return row[0] if row else None

   def save_text_post(self, chat, body, *, message_date=None, description=None, previous_description=None):
    original = body.encode("utf-8")
    contents = description.encode("utf-8") if description is not None else original
    previous = previous_description.encode("utf-8") if previous_description is not None else None
    identity = hashlib.sha256(original).hexdigest()
    message = Message(chat, "text:" + identity, message_date, "", body, "read")
    self.begin(message)
    with self.transaction():
        row = self.db.execute("SELECT folder, state FROM videos WHERE key=?", (message.key,)).fetchone()
        # Тепер папка формується за датою повідомлення (або "Дата не визначена")
        relative = row["folder"] or str(self._next_folder(message_month(message_date), body))
        folder = self.root / relative
        folder.mkdir(parents=True, exist_ok=True)
        if not row["folder"]:
            self.db.execute("UPDATE videos SET folder=? WHERE key=?", (relative, message.key))
        
        path = folder / "description.txt"
        meta_path = folder / "metadata.json"
        
        with self.transaction():
            state = self.db.execute("SELECT state FROM videos WHERE key=?", (message.key,)).fetchone()[0]
            already_saved = state == "text_saved" and path.is_file() and meta_path.is_file()
            if already_saved and (description is None or path.read_bytes() not in (original, previous)):
                return path, False
            
            # 1. Зберігаємо description.txt
            temporary = folder / "description.txt.tmp"
            temporary.write_bytes(contents)
            temporary.replace(path)
            
            # 2. Зберігаємо metadata.json (за тим самим принципом, що й для відео)
            metadata = {
                "schema_version": 1,
                "source": "WhatsApp Desktop",
                "chat": chat,
                "message_id": "text:" + identity,
                "message_date": message_date,
                "keyword": "виліт",
                "text": body,
                "archive_key": message.key,
                "type": "text_post"
            }
            meta_temp = folder / "metadata.json.tmp"
            meta_temp.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
            meta_temp.replace(meta_path)
            
            self.db.execute("UPDATE videos SET state='text_saved' WHERE key=?", (message.key,))
            return path, not already_saved

    def save_boundary(self, scope, key):
        with self.transaction():
            self.db.execute("""
                INSERT INTO scan_boundaries (scope, message_key) VALUES (?, ?)
                ON CONFLICT(scope) DO UPDATE SET message_key=excluded.message_key
            """, (scope, key))

    def publish(self, checkpoint, *, key=None):
        rows = self.db.execute("""
            SELECT key FROM videos WHERE state='staged' AND (? IS NULL OR key=?)
            ORDER BY sent_at IS NULL, sent_at, rowid
        """, (key, key))
        for key in [row[0] for row in rows]:
            checkpoint()
            LOG.info("Переносимо відео %s у місячний архів", key[:12])
            try:
                self._publish_one(key)
                LOG.info("Відео %s збережено у місячному архіві", key[:12])
            except InvalidStagedFile as exc:
                self.fail(key, exc, invalid_staging=True)
                LOG.error("%s", exc)

    def _publish_one(self, key):
        # Hold the write lock until the folder and its database entry agree.
        with self.transaction():
            row = self.db.execute("SELECT * FROM videos WHERE key=? AND state='staged'", (key,)).fetchone()
            if row is None:
                return
            message = json.loads(row["message"])
            month = message_month(row["sent_at"])
            parent = self.root / month
            parent.mkdir(parents=True, exist_ok=True)
            extension = Path(row["source"]).suffix.lower()
            filename = "video" + extension
            # Recover a folder renamed just before a process interruption.
            relative = None
            candidates = ([self.root / row["folder"]] if row["folder"]
                          else parent.glob("* — " + glob_literal(folder_title(message["caption"]))))
            for folder in candidates:
                metadata = folder / "metadata.json"
                if metadata.is_file() and (folder / filename).is_file():
                    existing = json.loads(metadata.read_text(encoding="utf-8"))
                    if existing.get("archive_key") == key and digest(folder / filename) == row["sha256"]:
                        relative = folder.relative_to(self.root)
                        break
            if relative is None:
                relative = row["folder"] or self._next_folder(month, message["caption"])
                delivery = self.stage / key / "delivery"
                duplicate = self.db.execute("SELECT folder, source FROM videos WHERE state='saved' AND sha256=?",
                                            (row["sha256"],)).fetchone()
                source = self.stage / key / ("incoming" + extension)
                if not source.is_file() or digest(source) != row["sha256"]:
                    raise InvalidStagedFile(f"Проміжний файл відсутній або пошкоджений: {source}")
                delivery.mkdir(exist_ok=True)
                target = delivery / filename
                target.unlink(missing_ok=True)
                if duplicate:
                    prior = self.root / duplicate["folder"] / ("video" + Path(duplicate["source"]).suffix.lower())
                    try:
                        if digest(prior) == row["sha256"]:
                            os.link(prior, target)
                    except OSError:
                        pass
                if not target.exists():
                    shutil.copyfile(source, target)
                (delivery / "description.txt").write_bytes(message["caption"].encode("utf-8"))
                metadata = {**message, "archive_key": key, "original_filename": row["source"],
                            "filename": filename, "size_bytes": row["size"], "sha256": row["sha256"]}
                (delivery / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2),
                                                        encoding="utf-8")
                destination = self.root / relative
                if row["folder"] and destination.is_dir():
                    for part in (filename, "description.txt", "metadata.json"):
                        (delivery / part).replace(destination / part)
                else:
                    delivery.rename(destination)
            self.db.execute("UPDATE videos SET state='saved', folder=? WHERE key=?", (str(relative), key))
        shutil.rmtree(self.stage / key, ignore_errors=True)

    def report(self):
        columns = ("chat", "message_id", "sent_at", "sender", "caption", "caption_status", "state",
                   "source", "size", "sha256", "folder", "attempts", "error")
        with self.transaction():
            temp = self.root / "report.csv.tmp"
            with temp.open("w", newline="", encoding="utf-8-sig") as stream:
                writer = csv.DictWriter(stream, fieldnames=columns)
                writer.writeheader()
                for row in self.db.execute("SELECT * FROM videos ORDER BY sent_at IS NULL, sent_at, rowid"):
                    data = {**dict(row), **json.loads(row["message"])}
                    writer.writerow({k: csv_cell(data[k]) for k in columns})
            temp.replace(self.root / "report.csv")

    def statistics(self):
        return self.db.execute("""
            SELECT coalesce(substr(sent_at, 1, 7), 'Дата не визначена'), count(*), sum(size)
            FROM videos WHERE state='saved' GROUP BY 1 ORDER BY 1
        """).fetchall()


def message_month(sent_at):
    return Path(sent_at[:4], sent_at[5:7]) if sent_at else Path("Дата не визначена")


def glob_literal(value):
    return value.replace("[", "[[]")


def failed_entries(root):
    database = Path(root).resolve() / "archive.sqlite3"
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        messages = db.execute("""
            SELECT key, message, folder FROM videos WHERE state='failed'
            ORDER BY sent_at IS NULL, sent_at, rowid
        """)
        return [(key, json.loads(message)["caption"] or "Без опису", folder)
                for key, message, folder in messages]


def failed_captions(root):
    return [caption for _, caption, _ in failed_entries(root)]


def saved_entries(root):
    database = Path(root).resolve() / "archive.sqlite3"
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        return [(folder, source, json.loads(message)["caption"])
                for folder, source, message in db.execute("""
            SELECT folder, source, message FROM videos
            WHERE state='saved' AND folder IS NOT NULL AND source IS NOT NULL
            ORDER BY rowid
        """)]


def inspect_archive(root, checkpoint, *, deep=False, csv_path=None):
    root = Path(root).resolve()
    database = root / "archive.sqlite3"
    has_index = database.is_file()
    if not has_index and not deep:
        return "В архіві ще немає індексу збережених повідомлень."

    def file_status(path):
        try:
            path = path.resolve()
            if not path.is_relative_to(root):
                return "поза архівом"
            if not path.is_file():
                return "відсутній"
            return "є" if path.stat().st_size else "порожній"
        except (OSError, RuntimeError, ValueError):
            return "недоступний"

    details = []
    csv_rows = []
    indexed = set()
    checked = mismatches = errors = unknown = 0
    complete = descriptions = problems = unfinished = 0
    if has_index:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            rows = db.execute("SELECT folder, source, state, sha256 FROM videos ORDER BY rowid").fetchall()
    else:
        rows = []
    for folder, source, state, sha256 in rows:
        checkpoint()
        if folder:
            indexed.add(os.path.normcase(os.path.normpath(folder)))
        if state in ("pending", "staged"):
            unfinished += 1
            csv_rows.append((folder or "", state, "", "", ""))
            continue
        if not folder:
            problems += 1
            details.append("Запис без папки в індексі архіву")
            csv_rows.append(("", state, "без папки", "без папки", ""))
            continue
        directory = root / folder
        description = file_status(directory / "description.txt")
        extension = Path(source).suffix.lower() if source else ""
        if state == "saved":
            path = directory / ("video" + extension)
            video = file_status(path) if extension in VIDEO_EXTENSIONS else "відсутній"
            complete += video == "є" and description == "є"
            descriptions += video != "є" and description == "є"
            problems += video != "є" or description != "є"
            detail = f"{folder} | Відео: {video} | Опис: {description}"
            hash_status = ""
            if deep and video == "є":
                if not sha256:
                    unknown += 1
                    hash_status = "відсутня в індексі"
                else:
                    try:
                        equal = digest(path.resolve(), checkpoint) == sha256.lower()
                    except OSError:
                        errors += 1
                        hash_status = "не вдалося прочитати файл"
                    else:
                        checked += 1
                        mismatches += not equal
                        hash_status = "збігається" if equal else "не збігається"
            if hash_status:
                detail += f" | SHA-256: {hash_status}"
            details.append(detail)
            csv_rows.append((folder, state, video, description, hash_status))
        else:
            descriptions += description == "є"
            problems += description != "є"
            status = "Текстове повідомлення" if state == "text_saved" else "Відео не збережено"
            details.append(f"{folder} | {status} | Опис: {description}")
            csv_rows.append((folder, state, "", description, ""))
    summary = (f"Відео з описом: {complete}\nЛише опис: {descriptions}\n"
               f"Записи з відсутніми, порожніми або недоступними файлами: {problems}\n"
               f"Незавершені записи: {unfinished}")
    if deep:
        orphaned = archive_folders_without_index(root, indexed, checkpoint)
        summary += (f"\nКонтрольних сум звірено: {checked}\nРозбіжностей SHA-256: {mismatches}"
                    f"\nКонтрольні суми відсутні в індексі: {unknown}\nПомилок читання: {errors}"
                    f"\nПапок без запису в індексі: {len(orphaned)}")
        details.extend(f"{folder} | Папка без запису в індексі" for folder in orphaned)
        csv_rows.extend((folder, "orphan", "", "", "") for folder in orphaned)
    if csv_path is not None:
        csv_path = Path(csv_path)
        with TemporaryDirectory(dir=csv_path.parent) as scratch:
            temporary = Path(scratch) / csv_path.name
            with temporary.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(("folder", "state", "video", "description", "sha256_status"))
                for row in csv_rows:
                    checkpoint()
                    writer.writerow([csv_cell(item) for item in row])
            checkpoint()
            temporary.replace(csv_path)
    return "\n\n".join((summary, "\n".join(details))) if details else summary


def archive_folders_without_index(root, indexed, checkpoint):
    months = [root / "Дата не визначена"]
    for year in root.glob("[0-9][0-9][0-9][0-9]"):
        if year.is_dir() and year.resolve().is_relative_to(root):
            months.extend(month for month in year.iterdir() if re.fullmatch(r"0[1-9]|1[0-2]", month.name))
    orphans = []
    for month in months:
        checkpoint()
        if not month.is_dir() or not month.resolve().is_relative_to(root):
            continue
        for folder in month.iterdir():
            checkpoint()
            if folder.is_dir() and re.match(r"^[0-9]+ — ", folder.name):
                relative = str(folder.relative_to(root))
                if os.path.normcase(relative) not in indexed:
                    orphans.append(relative)
    return sorted(orphans)


def csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value

