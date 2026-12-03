import csv
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wavd.archive import (
    Archive, Message, backup_index, failed_captions, folder_title, in_period, inspect_archive, parse_period,
    preview_index_restore, restore_index,
)
from wavd.desktop import (
    Desktop, NEUTRAL_TEXT_SAMPLES, ViewerOpenTimeout, find_whatsapp_window, history_moved, native_save_dialog_handles,
    parse_timestamp, visible_pointer_points,
)
from wavd.diagnostics import profile_report, store_window_hint
from wavd.runner import (
    Interrupted, RunControl, archive_lock, check_profile, check_text_connection, check_text_save, keyword_examples, run,
    save_pasted_text_sample, run_archive_demo,
)


def message(identity="1", date="2025-01-07T14:00:00", caption="Рядок\nhttps://example.org"):
    return Message("chat-uk", identity, date, "Олена", caption, "read")


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.archive = Archive(self.root)
        self.addCleanup(self.archive.db.close)

    def stage(self, item, data=b"sample video"):
        self.archive.begin(item)
        folder = self.archive.stage / item.key
        folder.mkdir(exist_ok=True)
        source = folder / "incoming.mp4"
        source.write_bytes(data)
        self.archive.stage_file(item.key, source, "Оригінал.MP4")

    def test_chronological_monthly_numbering_and_exact_caption(self):
        late = message("late", "2025-01-16T14:00:00", "Пізніше")
        early = message("early", caption="Двокрапка: [ ]\r\nдругий рядок")
        feb = message("feb", "2025-02-01T00:00:00")
        unknown = message("unknown", None, "")
        for item in (late, unknown, feb, early):
            self.stage(item)
        self.archive.publish(lambda: None)
        base = self.root / "2025" / "01" / "0001 — Двокрапка [ ] другий рядок"
        self.assertEqual((base / "description.txt").read_bytes(), early.caption.encode())
        meta = json.loads((base / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["original_filename"], "Оригінал.MP4")
        self.assertEqual(meta["sha256"], hashlib.sha256(b"sample video").hexdigest())
        self.assertEqual(meta["sender"], "Олена")
        self.assertTrue((base.parent / "0002 — Пізніше" / "video.mp4").exists())
        self.assertEqual(len(list((self.root / "2025" / "02").glob("0001*"))), 1)
        self.assertTrue((self.root / "Дата не визначена" / "0001 — Без опису").is_dir())
        self.assertEqual([tuple(row) for row in self.archive.statistics()][:2],
                         [("2025-01", 2, 24), ("2025-02", 1, 12)])

    def test_database_resume_and_same_video_in_distinct_messages(self):
        first, second = message("a", caption="Такий самий підпис"), message("b", caption="Такий самий підпис")
        self.stage(first)
        with self.assertRaises(Interrupted):
            self.archive.publish(lambda: (_ for _ in ()).throw(Interrupted()))
        with Archive(self.root) as reopened:
            self.assertEqual(reopened.begin(first), "staged")
            reopened.publish(lambda: None)
            self.assertEqual(reopened.begin(first), "saved")
        self.stage(second)
        with patch("wavd.archive.os.link", side_effect=OSError("Hard links unavailable")) as link:
            self.archive.publish(lambda: None)
            link.assert_called_once()
        paths = list((self.root / "2025" / "01").glob("*/video.mp4"))
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(path.read_bytes() == b"sample video" for path in paths))

    def test_recovers_folder_after_rename_before_commit(self):
        item = message(caption="Назва з [дужками]")
        self.stage(item)
        original = Path.rename

        def fail_after_rename(path, target):
            original(path, target)
            raise Interrupted()

        with patch.object(Path, "rename", fail_after_rename), self.assertRaises(Interrupted):
            self.archive.publish(lambda: None)
        self.assertEqual(self.archive.begin(item), "staged")
        self.archive.publish(lambda: None)
        self.assertEqual(self.archive.begin(item), "saved")
        self.assertEqual(len(list((self.root / "2025" / "01").iterdir())), 1)

    def test_caption_review_and_csv_formula_escaping(self):
        item = replace(message(caption=""), caption_status="review")
        self.stage(item)
        self.archive.publish(lambda: None)
        self.archive.retry_caption(replace(item, caption="=1+1", caption_status="read"))
        self.archive.report()
        with (self.root / "report.csv").open(encoding="utf-8-sig", newline="") as stream:
            row = next(csv.DictReader(stream))
        self.assertEqual(row["caption"], "'=1+1")
        self.assertEqual(row["caption_status"], "read")
        self.assertEqual((self.root / row["folder"] / "description.txt").read_bytes(), b"=1+1")

    def test_empty_file_is_rejected(self):
        item = message()
        with self.assertRaises(ValueError):
            self.stage(item, b"")
        self.assertEqual(self.archive.begin(item), "pending")

    def test_archive_inspection_checks_actual_files_and_reports_unfinished_entries(self):
        complete = message("complete", caption="Тестове відео")
        incomplete = message("incomplete", caption="Неповна пара")
        self.stage(complete)
        self.stage(incomplete, b"different video")
        self.archive.publish(lambda: None)
        folder = self.root / self.archive.outcome(incomplete.key)[1]
        (folder / "video.mp4").write_bytes(b"")
        (folder / "description.txt").unlink()
        self.archive.begin(message("pending"))
        self.archive.save_text_post("Тестовий чат", "Тестовий запис")

        report = inspect_archive(self.root, lambda: None)
        self.assertIn("Відео з описом: 1", report)
        self.assertIn("Лише опис: 1", report)
        self.assertIn("недоступними файлами: 1", report)
        self.assertIn("Незавершені записи: 1", report)
        self.assertIn("Неповна пара | Відео: порожній | Опис: відсутній", report)
        self.assertFalse((folder / "description.txt").exists())

    def test_deep_inspection_detects_same_size_change_and_unindexed_folder(self):
        item = message(caption="Перевірка SHA")
        self.stage(item, b"test-one")
        self.archive.publish(lambda: None)
        folder = self.root / self.archive.outcome(item.key)[1]
        (folder / "video.mp4").write_bytes(b"test-two")
        (folder.parent / "0099 — Без індексу").mkdir()
        output = self.root / "health.csv"
        report = inspect_archive(self.root, lambda: None, deep=True, csv_path=output)
        self.assertIn("Розбіжностей SHA-256: 1", report)
        self.assertIn("Папок без запису в індексі: 1", report)
        self.assertIn("0099 — Без індексу | Папка без запису в індексі", report)
        with output.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows[0]["sha256_status"], "не збігається")
        self.assertEqual(rows[1]["state"], "orphan")

    def test_backup_restores_records_and_progress_and_preserves_current_index(self):
        first = message("first")
        self.stage(first)
        self.archive.publish(lambda: None)
        self.archive.save_boundary("test", first.key)
        backup = backup_index(self.root, lambda: None)
        self.assertTrue(backup.is_file())
        second = message("second")
        self.archive.begin(second)
        self.archive.save_boundary("test", second.key)
        self.archive.db.close()

        index, previous = restore_index(self.root, lambda: None)
        self.assertTrue(previous.is_file())
        with Archive(self.root) as restored:
            self.assertEqual(restored.boundary("test"), first.key)
            self.assertIsNone(restored.db.execute("SELECT key FROM videos WHERE key=?", (second.key,)).fetchone())
        with closing(sqlite3.connect(previous)) as original:
            self.assertEqual(original.execute("SELECT message_key FROM scan_boundaries").fetchone()[0], second.key)

        before = index.read_bytes()
        backup.write_bytes(b"invalid backup")
        with self.assertRaises(sqlite3.DatabaseError):
            restore_index(self.root, lambda: None)
        self.assertEqual(index.read_bytes(), before)

    def test_dated_external_snapshots_are_distinct_and_restore_review_rejects_changed_file(self):
        self.archive.save_text_post("Тестовий чат", "Тестовий запис")
        with tempfile.TemporaryDirectory() as directory:
            location = Path(directory)
            first = backup_index(self.root, lambda: None, directory=location)
            second = backup_index(self.root, lambda: None, directory=location)
            self.assertNotEqual(first, second)
            self.assertEqual(first.parent, location.resolve())
            (self.root / "Дата не визначена" / "0099 — Без індексу").mkdir()
            detail, fingerprint = preview_index_restore(self.root, first, lambda: None)
            self.assertIn("Записів у копії: 1", detail)
            self.assertIn("поза індексом: 1", detail)
            before = (self.root / "archive.sqlite3").read_bytes()
            first.write_bytes(b"changed after preview")
            with self.assertRaisesRegex(OSError, "змінилася"):
                restore_index(self.root, lambda: None, selected_backup=first, fingerprint=fingerprint)
            self.assertEqual((self.root / "archive.sqlite3").read_bytes(), before)

    def test_corrupt_staging_can_be_retried(self):
        item = message()
        self.stage(item)
        (self.archive.stage / item.key / "incoming.mp4").write_bytes(b"modified")
        with self.assertLogs("wavd", level="ERROR"):
            self.archive.publish(lambda: None)
        self.assertEqual(self.archive.begin(item), "failed")
        self.stage(item)
        self.archive.publish(lambda: None)
        self.assertEqual(self.archive.begin(item), "saved")

    def test_failed_caption_is_exported_and_backfilled(self):
        item = message(caption="Опис\r\nhttps://example.org")
        self.archive.begin(item)
        self.assertEqual(failed_captions(self.root), [])
        self.archive.fail(item.key, "Відео недоступне")
        folder = self.root / "2025" / "01" / "0001 — Опис https example.org"
        path = folder / "description.txt"
        expected = f"Невдале завантаження відео\n\n{item.caption}".encode("utf-8")
        self.assertEqual(path.read_bytes(), expected)
        self.assertEqual(list(folder.iterdir()), [path])
        self.assertEqual(failed_captions(self.root), [item.caption])
        path.unlink()
        folder.rmdir()
        with self.archive.transaction():
            self.archive.db.execute("UPDATE videos SET folder=NULL WHERE key=?", (item.key,))
        with Archive(self.root) as reopened:
            reopened.restore_failed_descriptions(lambda: None)
        self.assertEqual(path.read_bytes(), expected)
        self.stage(item)
        self.archive.publish(lambda: None)
        self.assertEqual(failed_captions(self.root), [])
        self.assertEqual(path.read_bytes(), item.caption.encode("utf-8"))
        self.assertTrue((folder / "video.mp4").is_file())
        self.assertTrue((folder / "metadata.json").is_file())
        self.assertEqual(list(folder.parent.iterdir()), [folder])

    def test_period_and_timestamp(self):
        period = parse_period("2025-01-07", "2025-01-07")
        self.assertTrue(in_period(message(), *period))
        self.assertFalse(in_period(message(date=None), *period))
        self.assertTrue(in_period(message(date=None), None, None))
        with self.assertRaises(ValueError):
            parse_period("2025-02-01", "2025-01-01")
        self.assertEqual(parse_timestamp("07.01.2025 14:30", ["%d.%m.%Y %H:%M"]), "2025-01-07T14:30:00")
        self.assertIsNone(parse_timestamp("Вчора", ["%d.%m.%Y %H:%M"]))

    def test_windows_folder_title(self):
        self.assertEqual(folder_title(' \\/:*?"<>| \n '), "Без опису")
        self.assertEqual(folder_title("😀" * 60), "😀" * 50)


class RunnerTests(unittest.TestCase):
    def test_isolated_archive_demo_checks_all_three_scenarios(self):
        with self.assertLogs("wavd", level="INFO"):
            report = run_archive_demo(RunControl())
        self.assertEqual(report.count("Готово"), 3)
        self.assertIn("без WhatsApp Desktop", report)
    def test_text_connection_reports_stage_without_including_message_content(self):
        desktop = Mock()
        desktop.is_self_chat.return_value = True
        desktop.visible_text_posts.return_value = [("row", "Приватний тест 123456789")]
        report = Mock()
        check_text_connection({}, RunControl(), Mock(return_value=desktop), report=report)
        self.assertEqual([(call.args[0], call.args[1]) for call in report.call_args_list if call.args[1] == "ok"],
                         [("window", "ok"), ("chat", "ok"), ("text", "ok")])
        self.assertNotIn("123456789", str(report.call_args_list))

        report.reset_mock()
        desktop.visible_text_posts.reset_mock()
        desktop.is_self_chat.return_value = False
        with self.assertRaisesRegex(RuntimeError, "Повідомлення собі"):
            check_text_connection({}, RunControl(), Mock(return_value=desktop), report=report)
        self.assertEqual(report.call_args.args[:2], ("chat", "error"))
        desktop.visible_text_posts.assert_not_called()

    def test_pasted_sample_saves_chat_name_and_deduplicates_per_chat(self):
        body = "Пробний виліт у симуляторі."
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path, created = save_pasted_text_sample(root, body, "", "  Тестовий чат 🧪  ")
            self.assertTrue(created)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["chat"], "Тестовий чат 🧪")
            self.assertEqual(save_pasted_text_sample(root, body, "", "Тестовий чат 🧪"), (path, False))
            other, created = save_pasted_text_sample(root, body, "", "Інша тестова бесіда")
            self.assertTrue(created)
            self.assertNotEqual(path, other)
            self.assertEqual(json.loads(other.read_text(encoding="utf-8"))["chat"], "Інша тестова бесіда")

    def test_pasted_sample_saves_without_whatsapp_and_accepts_date_on_repeat(self):
        body = "Пробний ВИЛІТ №3 у симуляторі.\nДругий рядок."
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path, created = save_pasted_text_sample(root, body, "")
            self.assertTrue(created)
            self.assertIsNone(json.loads(path.read_text(encoding="utf-8"))["message_date"])
            self.assertEqual(save_pasted_text_sample(root, body, "2026-12-02"), (path, False))
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((saved["text"], saved["keyword_with_number"], saved["message_date"], saved["chat"]),
                             (body, "виліт 3", "2026-12-02", None))

    def test_pasted_sample_rejects_invalid_date_or_missing_keyword_before_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "слово"):
                save_pasted_text_sample(root, "Пробне вилітання", "")
            with self.assertRaisesRegex(ValueError, "форматі"):
                save_pasted_text_sample(root, "Пробний виліт", "2026-02-30")
            self.assertEqual(list(root.iterdir()), [])

    def test_text_check_saves_full_matching_message_and_deduplicates(self):
        desktop = Mock()
        desktop.is_self_chat.return_value = True
        body = "Пробний ВИЛІТ №2 у симуляторі.\nДругий рядок опису."
        desktop.visible_text_posts.return_value = [("other", "Вилітання у симуляторі"), ("matched", body)]
        desktop.chat_message_date.return_value = "2026-12-02"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            control = RunControl()
            factory = Mock(return_value=desktop)
            path, created = check_text_save(root, {}, control, factory)
            self.assertTrue(created)
            contents = path.read_text(encoding="utf-8")
            self.assertIn("ВИЛІТ", contents)
            self.assertEqual(json.loads(contents), {
                "schema_version": 1,
                "source": "WhatsApp Desktop",
                "chat": "Повідомлення собі",
                "message_date": "2026-12-02",
                "keyword": "виліт",
                "keyword_with_number": "виліт 2",
                "text": body,
            })
            desktop.chat_message_date.assert_called_once_with(desktop.chat_history.return_value, "matched")
            desktop.chat_message_date.return_value = None
            self.assertEqual(check_text_save(root, {}, control, factory), (path, False))

    def test_text_check_upgrades_legacy_file_in_place_and_preserves_manual_edits(self):
        desktop = Mock()
        desktop.is_self_chat.return_value = True
        body = "Пробний виліт у симуляторі.\nДругий рядок."
        desktop.visible_text_posts.return_value = [("row", body)]
        desktop.chat_message_date.return_value = None
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with Archive(root) as archive:
                path, _ = archive.save_text_post("Перевірка збереження тексту", body)
            factory = Mock(return_value=desktop)
            control = RunControl()
            self.assertEqual(check_text_save(root, {}, control, factory), (path, False))
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["text"], body)
            self.assertIsNone(saved["message_date"])
            self.assertIsNone(saved["keyword_with_number"])

            edited = "Моя примітка"
            path.write_text(edited, encoding="utf-8")
            with self.assertRaisesRegex(OSError, "інший вміст"):
                check_text_save(root, {}, control, factory)
            self.assertEqual(path.read_text(encoding="utf-8"), edited)

    def test_text_check_does_not_read_an_unverified_chat(self):
        desktop = Mock()
        desktop.is_self_chat.return_value = False
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(RuntimeError, "Повідомлення собі"):
                check_text_save(root, {}, RunControl(), Mock(return_value=desktop))
            desktop.visible_text_posts.assert_not_called()
            self.assertEqual(list(root.iterdir()), [])

    def test_text_check_does_not_save_if_chat_changes(self):
        desktop = Mock()
        desktop.is_self_chat.side_effect = [True, False]
        desktop.visible_text_posts.return_value = [("row", "Пробний виліт у симуляторі.")]
        desktop.chat_message_date.return_value = None
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(RuntimeError, "змінився"):
                check_text_save(root, {}, RunControl(), Mock(return_value=desktop))
            self.assertEqual(list(root.iterdir()), [])

    def test_message_date_uses_preceding_day_separator_and_ignores_text_inside_messages(self):
        def element(kind, name, top, bottom, children=()):
            node = Mock()
            node.element_info = SimpleNamespace(name=name, control_type=kind)
            node.rectangle.return_value = SimpleNamespace(top=top, bottom=bottom)
            node.children.return_value = children
            return node

        earlier_day = element("Text", "01.12.2026", 110, 120)
        day = element("Text", "02.12.26", 140, 150)
        embedded = element("Text", "03.12.2026", 160, 170)
        earlier_message = element("DataItem", "", 155, 179, (embedded,))
        row = element("DataItem", "", 180, 210)
        later_day = element("Text", "04.12.2026", 220, 230)
        panel = element("Group", "", 100, 300, (earlier_day, day, earlier_message, row, later_day))
        desktop = Mock(selectors={"chat_video_message": {"control_type": "DataItem"}})
        self.assertEqual(Desktop.chat_message_date(desktop, panel, row), "2026-12-02")
        panel.children.return_value = (earlier_message, row, later_day)
        self.assertIsNone(Desktop.chat_message_date(desktop, panel, row))

    def test_self_chat_markers_can_be_packed_or_split_but_must_be_in_chat_header(self):
        def element(name, left, top, right, bottom, children=()):
            node = Mock()
            node.element_info.name = name
            node.rectangle.return_value = SimpleNamespace(left=left, top=top, right=right, bottom=bottom)
            node.children.return_value = children
            return node

        title = element("Мій номер (Ви)", 300, 50, 470, 68)
        subtitle = element("\u200eНадіслати собі", 300, 72, 455, 85)
        panel = element("", 250, 100, 800, 600)
        title_branch = element("", 260, 30, 480, 108, (title,))
        subtitle_branch = element("", 265, 30, 470, 115, (subtitle,))
        desktop = Mock(webview=element("", 0, 0, 800, 600, (title_branch, subtitle_branch, panel)))
        self.assertTrue(Desktop.is_self_chat(desktop, panel))

        packed = element("Мій номер (Ви), Надіслати собі", 300, 50, 480, 85)
        desktop.webview.children.return_value = (packed, panel)
        self.assertTrue(Desktop.is_self_chat(desktop, panel))

        desktop.webview.children.return_value = (title, panel)
        panel.children.return_value = (element("Надіслати собі", 300, 150, 470, 165),)
        self.assertFalse(Desktop.is_self_chat(desktop, panel))
        panel.children.assert_not_called()

        evidence = {}
        title.element_info.element.CurrentHelpText = "Надіслати собі"
        self.assertTrue(Desktop.is_self_chat(desktop, panel, evidence=evidence))
        self.assertEqual(evidence, {"title": True, "subtitle": False, "help_text": True})
        title.element_info.name = "Інша бесіда"
        self.assertFalse(Desktop.is_self_chat(desktop, panel))

    def test_keyword_examples_use_both_rules(self):
        self.assertEqual(keyword_examples(), [("Виліт 2", True, True), ("ВИЛІТ №2", True, True),
                                              ("Пробний виліт", True, False), ("Вилітання", False, False)])

    def test_text_save_reports_late_keyword_and_duplicate(self):
        desktop = Mock()
        desktop.visible_text_posts.return_value = [("row", "Пробний виліт у симуляторі")]
        desktop.chat_message_date.return_value = None
        report = Mock()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            factory = Mock(return_value=desktop)
            check_text_save(root, {}, RunControl(), factory, report=report)
            self.assertIn("за межами перших 10 символів", report.call_args.args[2])
            check_text_save(root, {}, RunControl(), factory, report=report)
            self.assertIn("Запис уже в архіві", report.call_args.args[2])

    def test_prefix_filters_text_only_and_saves_videos_with_any_caption(self):
        downloads = []

        class PostsDesktop:
            def __init__(self, profile, checkpoint):
                pass

            def close_open_viewer(self):
                pass

            def chat_history(self):
                return "panel"

            def newest_history_panel(self, title, panel):
                return panel

            def walk_chat_history(self, title, panel, visit, *, visit_text):
                for body in ("  ВИЛІТ 7\nДругий рядок", "\u200e1234 Виліт 2", "12345 Виліт 3",
                             "Тестовий виліт", "1234 вильоти", "1234 виліти", "  ВИЛІТ 7\nДругий рядок"):
                    visit_text(body)
                if visit is not None:
                    visit(("ordinary", "Тестовий підпис"))
                    visit(("save", "Виліт: симулятор"))
                    return 2
                return 0

            def download(self, row, directory, callback, *, save_button):
                downloads.append(save_button)
                path = directory / "incoming.mp4"
                path.write_bytes(b"test")
                callback(path, "test.mp4")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summaries = []
            run(root, {}, "Тест", "", (None, None), RunControl(), PostsDesktop,
                whole_history=True, post_prefix="виліт", summary=summaries.append)
            folder = root / "Дата не визначена" / "0001 — ВИЛІТ 7 Другий рядок"
            self.assertEqual([path.name for path in folder.iterdir()], ["description.txt"])
            self.assertEqual((folder / "description.txt").read_bytes(), "  ВИЛІТ 7\nДругий рядок".encode("utf-8"))
            formatted = next((root / "Дата не визначена").glob("0002*")) / "description.txt"
            self.assertEqual(formatted.read_bytes(), "\u200e1234 Виліт 2".encode("utf-8"))
            self.assertIn("Відповідають правилу текстових повідомлень: 2", summaries[0])
            self.assertEqual(downloads, ["ordinary", "save"])
            downloads.clear()
            run(root, {}, "Тест", "", (None, None), RunControl(), PostsDesktop,
                whole_history=True, post_prefix="виліт", text_only=True)
            self.assertEqual(downloads, [])
            self.assertEqual(len(list((root / "Дата не визначена").iterdir())), 4)

    def test_resume_matches_video_bytes_before_continuing(self):
        downloads = []

        class PreviewDesktop:
            def __init__(self, profile, checkpoint):
                self.previews = profile["previews"]

            def close_open_viewer(self):
                pass

            def chat_history(self):
                return "panel"

            def newest_history_panel(self, chat_title, panel):
                return panel

            def walk_chat_history(self, title, panel, visit):
                for preview in self.previews:
                    visit(preview)
                return len(self.previews)

            def download(self, row, directory, callback, *, save_button):
                downloads.append(save_button)
                path = directory / "incoming.mp4"
                path.write_bytes(save_button.encode())
                callback(path, "test.mp4")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            common = (root, {"previews": [("old", "Опис")]}, "Тест", "", (None, None),
                      RunControl(), PreviewDesktop)
            run(*common, whole_history=True)
            downloads.clear()
            previews = [("newer", "Інший опис"), ("wrong", "Опис"), ("old", "Опис"), ("next", "Далі")]
            run(root, {"previews": previews}, "Тест", "", (None, None), RunControl(), PreviewDesktop,
                whole_history=True, resume_history=True)
            self.assertEqual(downloads, ["wrong", "old", "next"])
            with Archive(root) as archive:
                self.assertEqual(archive.db.execute("SELECT count(*) FROM videos").fetchone()[0], 2)

    def test_whole_history_keeps_going_after_one_save_failure_and_locked_report(self):
        order = []

        class PreviewDesktop:
            def __init__(self, profile, checkpoint):
                pass

            def close_open_viewer(self):
                order.append("close")

            def current_chat(self):
                order.append("chat")
                return "Тест"

            def chat_history(self):
                return "panel"

            def newest_history_panel(self, chat_title, panel):
                return panel

            def walk_chat_history(self, title, panel, visit):
                visit(("unavailable", "Підпис невдалого відео"))
                visit(("available", "Підпис збереженого відео"))
                return 2

            def download(self, row, directory, callback, *, save_button):
                if save_button == "unavailable":
                    raise TimeoutError("Download did not finish")
                path = directory / "incoming.mp4"
                path.write_bytes(b"test video")
                callback(path, "test.mp4")

            def dialogs(self):
                return {}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summaries = []
            results = []
            with (patch.object(Archive, "report", side_effect=PermissionError("File open")),
                  self.assertLogs("wavd", level="WARNING") as logs):
                run(root, {}, None, "", (None, None), RunControl(), PreviewDesktop,
                    whole_history=True, summary=summaries.append, description_result=results.append)
            self.assertEqual(order, ["close", "chat"])
            self.assertIn("Збережено: 1", summaries[0])
            self.assertIn("Збережено лише опис: 1", summaries[0])
            self.assertTrue(any("report.csv" in line for line in logs.output))
            descriptions = [path.read_text(encoding="utf-8")
                            for path in (root / "Дата не визначена").glob("*/description.txt")]
            self.assertTrue(any("Невдале завантаження відео" in text for text in descriptions))
            self.assertEqual([path.read_text(encoding="utf-8") for path in results], ["Підпис збереженого відео"])

    def test_chat_viewer_trial_saves_caption_and_deduplicates_contents(self):
        class PreviewDesktop:
            def __init__(self, profile, checkpoint):
                pass

            def chat_preview(self, title):
                return "save-button", "Тестовий підпис"

            def download(self, row, directory, callback, *, save_button):
                if save_button != "save-button":
                    raise AssertionError("Wrong save control")
                path = directory / "incoming.mp4"
                path.write_bytes(b"test file")
                callback(path, "test.mp4")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summaries = []
            for _ in range(2):
                run(root, {}, "Тест", "", (None, None), RunControl(), PreviewDesktop,
                    trial=True, summary=summaries.append)
            folders = list((root / "Дата не визначена").iterdir())
            self.assertEqual(len(folders), 1)
            self.assertEqual((folders[0] / "description.txt").read_text(encoding="utf-8"), "Тестовий підпис")
            self.assertIn("Уже в архіві: 1", summaries[-1])

    def test_incremental_boundary_preflight_and_targeted_retry(self):
        old, failed, newest = (message(identity) for identity in ("old", "failed", "newest"))
        downloads = []
        scanned = []

        class DesktopStub:
            def __init__(self, profile, checkpoint):
                self.profile = profile

            def current_chat(self):
                return "chat-uk"

            def inspect_media(self, title):
                return "Відео та підпис розпізнано.", "ok"

            def inspect_open_viewer(self):
                return None

            def count_chat_videos(self):
                return 0

            def scan(self, title, key, visit, *, visible_only=False, newest_first=False):
                rows = self.profile["rows"]
                if newest_first:
                    rows = list(reversed(rows))
                for count, item in enumerate(rows, 1):
                    scanned.append(item.message_id)
                    if visit(item, item.message_id):
                        return count
                return len(rows)

            def download(self, identity, folder, saved):
                downloads.append(identity)
                if identity == self.profile.get("unavailable"):
                    raise OSError("Video unavailable")
                path = folder / "incoming.mp4"
                path.write_bytes(identity.encode())
                saved(path, "video.mp4")

            def dialogs(self):
                return {}

        control = RunControl()
        period = (None, None)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertIn("Відео та підпис розпізнано",
                          check_profile({"rows": [old]}, control, DesktopStub))
            self.assertEqual(downloads, [])
            self.assertFalse((root / "archive.sqlite3").exists())
            with self.assertLogs("wavd", level="WARNING"):
                run(root, {"rows": [old, failed], "unavailable": "failed"}, None, "", period, control,
                    DesktopStub, newest_only=True)
            with Archive(root) as archive:
                old_folder = archive.outcome(failed.key)[1]
            scanned.clear()
            downloads.clear()
            profile = {"rows": [old, failed, newest]}
            run(root, profile, None, "", period, control, DesktopStub, newest_only=True)
            self.assertEqual(scanned, ["newest", "failed"])
            self.assertEqual(downloads, ["newest"])
            downloads.clear()
            run(root, profile, None, "", period, control, DesktopStub, retry_key=failed.key)
            self.assertEqual(downloads, ["failed"])
            with Archive(root) as archive:
                self.assertEqual(archive.outcome(failed.key)[:2], ("saved", old_folder))

    def test_trial_reports_one_caption_and_does_not_process_second_video(self):
        first = message("first", caption="Опис першого відео")
        second = message("second", caption="")
        summaries = []
        downloads = []
        stages = []

        class DesktopStub:
            def __init__(self, profile, checkpoint):
                self.available = profile["available"]

            def scan(self, title, key, visit, *, visible_only=False):
                if not visible_only:
                    raise AssertionError("Trial must use only visible rows")
                for count, item in enumerate((first, second), 1):
                    if visit(item, item.message_id):
                        return count

            def download(self, identity, folder, saved):
                downloads.append(identity)
                if not self.available:
                    raise OSError("Video unavailable")
                path = folder / "incoming.mp4"
                path.write_bytes(b"video")
                saved(path, "video.mp4")

            def dialogs(self):
                return {}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertLogs("wavd", level="WARNING"):
                run(root, {"available": False}, "Чат", "", (None, None), RunControl(), DesktopStub,
                    trial=True, summary=summaries.append, stage=lambda step, state: stages.append((step, state)))
            self.assertEqual(stages, [("chat", "ok"), ("media", "active"), ("media", "ok"),
                                      ("trial", "active"), ("trial", "error")])
            stages.clear()
            run(root, {"available": True}, "Чат", "", (None, None), RunControl(), DesktopStub,
                trial=True, summary=summaries.append, stage=lambda step, state: stages.append((step, state)))
            self.assertEqual(stages[-1], ("trial", "ok"))
            run(root, {"available": True}, "Чат", "", (None, None), RunControl(), DesktopStub,
                trial=True, summary=summaries.append)
            self.assertEqual(downloads, ["first"] * 4)
            self.assertIn(first.caption, summaries[0])
            self.assertIn("Збережено лише опис: 1", summaries[0])
            self.assertIn("Збережено: 1", summaries[1])
            self.assertIn("Уже в архіві: 1", summaries[2])
            with Archive(root) as archive:
                self.assertEqual(archive.db.execute("SELECT count(*) FROM videos").fetchone()[0], 1)

    def test_restart_skips_saved_and_retries_failed(self):
        first, second = message("first"), message("second")
        downloads = []
        detected = []

        class DesktopStub:
            def __init__(self, profile, checkpoint):
                self.profile = profile

            def current_chat(self):
                return "Поточний чат"

            def scan(self, title, key, visit):
                detected.append((title, key))
                for item in (second, first):
                    visit(item, item.message_id)
                return 2

            def download(self, identity, folder, saved):
                downloads.append(identity)
                if identity == "second" and not self.profile["available"]:
                    raise IOError("Missing video")
                path = folder / "incoming.mp4"
                path.write_bytes(b"video")
                saved(path, "video.mp4")

            def dialogs(self):
                return {}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            progress = []
            with self.assertLogs("wavd", level="WARNING"):
                run(root, {"available": False}, "title", "key", (None, None), RunControl(), DesktopStub)
            run(root, {"available": True}, None, "", (None, None), RunControl(), DesktopStub,
                progress=lambda chat, count: progress.append((chat, count)))
            self.assertEqual(detected[-1], ("Поточний чат", "Поточний чат"))
            self.assertEqual(progress, [("Поточний чат", 0), ("Поточний чат", 1)])
            self.assertEqual(downloads, ["second", "second", "second", "first", "second"])
            with Archive(root) as archive:
                self.assertEqual(archive.begin(second), "saved")

    def test_resume_and_stop_release_waiting_checkpoint(self):
        control = RunControl()
        control.pause(True)
        entered = threading.Event()
        completed = threading.Event()

        def wait():
            entered.set()
            control.checkpoint()
            completed.set()

        worker = threading.Thread(target=wait, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(1))
        self.assertFalse(completed.is_set())
        control.pause(False)
        self.assertTrue(completed.wait(1))
        worker.join(1)
        control.pause(True)
        control.stop()
        with self.assertRaises(Interrupted):
            control.checkpoint()

    @unittest.skipUnless(os.name == "nt", "Windows archive lock")
    def test_windows_lock_prevents_simultaneous_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with archive_lock(root):
                with self.assertRaises(RuntimeError), archive_lock(root):
                    self.fail("unexpected concurrent lock")
            with archive_lock(root):
                self.assertTrue((root / ".wavd.lock").exists())


class DesktopTests(unittest.TestCase):
    def test_neutral_text_range_is_bounded_to_visible_exact_test_row(self):
        class MissingPattern(Exception):
            pass

        class COMFailure(Exception):
            pass

        modules = {
            "comtypes": Mock(COMError=COMFailure),
            "pywinauto.uia_defines": Mock(NoPatternInterfaceError=MissingPattern),
        }
        desktop = Mock()
        row = Mock()
        row.rectangle.return_value = SimpleNamespace(left=250, top=90, right=800, bottom=140)
        row.parent.return_value = None
        text_range = row.iface_text.DocumentRange
        sample = NEUTRAL_TEXT_SAMPLES[0]
        match = Mock()
        text_range.FindText.side_effect = lambda phrase, *_: match if phrase == sample else None
        text_range.GetText.return_value = sample
        with patch.dict(sys.modules, modules):
            match.GetBoundingRectangles.return_value = (300, 95, 120, 20)
            self.assertEqual(Desktop.neutral_test_row_text(desktop, row), sample)
            text_range.GetText.return_value = sample + " та інший текст"
            self.assertEqual(Desktop.neutral_test_row_text(desktop, row), "")
            match.GetBoundingRectangles.return_value = (300, 155, 120, 20)
            text_range.GetText.reset_mock()
            self.assertEqual(Desktop.neutral_test_row_text(desktop, row), "")
            text_range.GetText.assert_not_called()
            match.GetBoundingRectangles.return_value = (300, 95, 120, 20)
            text_range.GetText.return_value = sample
            row.iface_text.DocumentRange = None
            document = Mock()
            document.element_info.control_type = "Document"
            document.iface_text.RangeFromChild.return_value = text_range
            row.parent.return_value = document
            self.assertEqual(Desktop.neutral_test_row_text(desktop, row), sample)
            document.iface_text.RangeFromChild.assert_called_once_with(row.element_info.element)

    def test_read_counters_distinguish_video_unreadable_text_and_fallback(self):
        desktop = Mock()
        desktop.controls.side_effect = [["video", "plain", "fallback", "unreadable"], ["marker"], [], [], []]
        desktop.text_message_body.side_effect = ["Звичайний текст", "", ""]
        desktop.neutral_test_row_text.side_effect = [NEUTRAL_TEXT_SAMPLES[0], ""]
        stats = dict(rows=0, read=0, videos=0, fallback=0)
        rows = list(Desktop.visible_text_posts(desktop, "history", diagnostics=stats, neutral_fallback=True))
        self.assertEqual(len(rows), 2)
        self.assertEqual(stats, dict(rows=4, read=2, videos=1, fallback=1))
    def test_history_skips_open_timeout_after_verifying_same_position(self):
        desktop = object.__new__(Desktop)
        desktop.profile = {"max_pages": 2}
        desktop.navigation_timeout = 1
        desktop.checkpoint = Mock()
        desktop.verify_chat = Mock()
        desktop.open_viewer_controls = Mock(return_value=None)
        desktop.viewer_marker = Mock(return_value=None)
        desktop.dialogs = Mock(return_value={})
        panel, missing, available = Mock(), Mock(), Mock()
        missing.element_info.runtime_id = (1,)
        available.element_info.runtime_id = (2,)
        desktop.history_signature = Mock(return_value=("same position",))
        desktop.chat_history = Mock(return_value=panel)
        desktop.chat_video_rows = Mock(return_value=[available, missing])
        desktop.open_chat_video = Mock(side_effect=[ViewerOpenTimeout(), ("save", "Другий підпис")])
        desktop.text_message_body = Mock(return_value="Перший підпис")
        desktop.viewer_close_button = Mock()
        desktop.turn_history = Mock(return_value=None)
        visits = []
        with self.assertLogs("wavd", level="WARNING"):
            self.assertEqual(desktop.walk_chat_history("Чат", panel, visits.append), 2)
        self.assertEqual(visits, [(None, "Перший підпис"), ("save", "Другий підпис")])
        desktop.viewer_close_button.return_value.invoke.assert_called_once_with()

    def test_text_message_reads_split_body_but_not_quoted_button(self):
        def node(pid, role, text="", classes="", children=()):
            control = self.window(pid, text, classes, children)
            control.element_info.control_type = role
            return control

        quote = node(2, "Button", children=(node(3, "Text", "Виліт у цитаті", "selectable-text"),))
        body = node(4, "Group", classes="copyable-text", children=(
            node(5, "Text", "Виліт 2"),
            node(6, "Text", "Опис симуляції"),
        ))
        author = node(7, "Text", "Автор")
        row = node(1, "DataItem", children=(author, quote, body))
        desktop = object.__new__(Desktop)
        self.assertEqual(desktop.text_message_body(row), "Виліт 2\nОпис симуляції")

    def test_native_save_dialog_matches_app_or_owner_and_excludes_other_apps(self):
        win32gui = Mock(error=OSError)
        win32process = Mock()
        win32gui.EnumWindows.side_effect = lambda callback, data: [callback(h, data) for h in (1, 2, 3, 4)]
        win32gui.IsWindowVisible.side_effect = lambda h: h != 4
        win32gui.GetClassName.return_value = "#32770"
        win32gui.GetWindowText.return_value = "Зберегти як"
        win32gui.GetWindow.side_effect = lambda h, _: 100 if h == 2 else 0
        win32process.GetWindowThreadProcessId.side_effect = lambda h: (1, 55 if h == 1 else 99)
        with patch.dict(sys.modules, {"win32gui": win32gui, "win32process": win32process}):
            handles = native_save_dialog_handles(100, {55}, {"class_name": "#32770", "name": "Зберегти як"})
        self.assertEqual(handles, [1, 2])

    def test_save_dialog_wait_accepts_late_dialog_and_ignores_old_handles(self):
        desktop = object.__new__(Desktop)
        desktop.timeout = 30
        old, late = Mock(), Mock()
        desktop.dialogs = Mock(side_effect=[{10: old}, {10: old, 20: late}])

        def poll(get, label, timeout=None):
            result = get()
            if result is None:
                raise TimeoutError(label)
            return result

        desktop.wait = Mock(side_effect=poll)
        self.assertIs(desktop.wait_save_dialog({10}), late)
        self.assertEqual(desktop.wait.call_args.kwargs["timeout"], 30)

    def test_viewer_caption_joins_text_nodes_without_repeating_same_element(self):
        desktop = object.__new__(Desktop)
        container = Mock()
        first, second = Mock(), Mock()
        first.element_info.runtime_id = (1,)
        second.element_info.runtime_id = (2,)
        first.element_info.name = "Перший рядок"
        second.element_info.name = "Другий рядок\r\nТретій рядок"
        desktop.controls = Mock(return_value=[first, first, second])
        self.assertEqual(desktop.read_viewer_caption(container), "Перший рядок\nДругий рядок\r\nТретій рядок")
        desktop.controls.assert_called_once_with(container, "viewer_caption_text")

    def test_wait_retries_disappearing_windows_controls(self):
        desktop = object.__new__(Desktop)
        desktop.checkpoint = Mock()
        unavailable = OSError("Element unavailable")
        unavailable.hresult = -2147220991
        getter = Mock(side_effect=[KeyError(None), unavailable, "ready"])
        with patch("wavd.desktop.time.sleep"):
            self.assertEqual(desktop.wait(getter, "закриття", timeout=1), "ready")
        with self.assertRaises(KeyError):
            desktop.wait(Mock(side_effect=KeyError("bad selector")), "закриття", timeout=1)

    def test_history_motion_rejects_layout_jitter_and_wrong_direction(self):
        before = (((1,), "DataItem", 100, 150), ((2,), "DataItem", 150, 220))
        jitter = (((1,), "DataItem", 101, 151), ((2,), "DataItem", 151, 221))
        upward = (((1,), "DataItem", 140, 190), ((2,), "DataItem", 190, 260))
        self.assertFalse(history_moved(before, jitter, "up"))
        self.assertFalse(history_moved(before, upward, "down"))
        self.assertTrue(history_moved(before, upward, "up"))

    def test_close_open_viewer_targets_its_own_toolbar_and_confirms_close(self):
        desktop = object.__new__(Desktop)
        save, close = Mock(), Mock()
        desktop.open_viewer_controls = Mock(return_value=(save, ""))
        desktop.viewer_marker = Mock(return_value=None)
        desktop.one = Mock(return_value=close)
        desktop.checkpoint = Mock()
        desktop.navigation_timeout = 1
        desktop.close_open_viewer()
        desktop.one.assert_called_once_with(save.parent.return_value, "viewer_close", required=False)
        close.invoke.assert_called_once_with()
        desktop.viewer_marker.assert_called_once_with()

    def test_viewer_control_can_disappear_from_tree_during_close(self):
        desktop = object.__new__(Desktop)
        marker = Mock()
        marker.parent.return_value = None
        desktop.viewer_marker = Mock(return_value=marker)
        desktop.one = Mock()
        self.assertIsNone(desktop.open_viewer_controls())
        desktop.one.assert_not_called()

    def test_history_wheel_points_stay_inside_viewport_and_window(self):
        panel = (330, -4100, 1000, 875)
        window = (0, 130, 880, 880)
        viewport = (340, 170, 874, 807)
        points = visible_pointer_points([panel, window, viewport], multiple=True)
        self.assertEqual(len(points), 5)
        self.assertTrue(all(340 < x < 874 and 170 < y < 807 for x, y in points))
        self.assertEqual(visible_pointer_points([panel, (0, 900, 880, 1050)]), [])

    def test_inventory_lists_overlapping_rows_once(self):
        desktop = object.__new__(Desktop)
        desktop.profile = {"max_pages": 3}
        desktop.checkpoint = lambda: None
        desktop.verify_chat = Mock()
        newest, older = Mock(), Mock()
        desktop.newest_history_panel = Mock(return_value=newest)
        desktop.history_signature = lambda panel: (panel,)
        overlap, latest, earliest = [Mock() for _ in range(3)]
        for index, row in enumerate((overlap, latest, earliest)):
            row.element_info.runtime_id = (index,)
        desktop.chat_video_rows = lambda panel: [overlap, latest] if panel is newest else [earliest, overlap]
        marker = Mock()
        marker.element_info.name = "Відео 0:24"
        desktop.controls = lambda row, name: [marker] if row is latest else []
        desktop.turn_history = Mock(side_effect=[older, None])
        result = []
        desktop.count_chat_history("Чат", newest, result.append)
        self.assertEqual(result, ["0:24", "", ""])

    def test_history_walk_closes_each_viewer_then_advances(self):
        desktop = object.__new__(Desktop)
        desktop.profile = {"max_pages": 4}
        desktop.navigation_timeout = 1
        desktop.checkpoint = lambda: None
        desktop.verify_chat = Mock()
        desktop.open_viewer_controls = Mock(return_value=None)
        desktop.viewer_marker = Mock(side_effect=[Mock(), None, None])
        desktop.webview = Mock()
        first, overlap, older = Mock(), Mock(), Mock()
        first_video, older_video = Mock(), Mock()
        first_video.element_info.runtime_id = (1,)
        older_video.element_info.runtime_id = (2,)
        desktop.chat_history = Mock(side_effect=[first, older])
        desktop.history_signature = lambda panel: (panel,)
        desktop.chat_video_rows = lambda panel: [older_video, first_video] if panel is older else [first_video]
        desktop.open_chat_video = lambda title, row: row
        desktop.viewer_close_button = Mock()
        desktop.turn_history = Mock(side_effect=[overlap, older, None])
        recorded = []
        self.assertEqual(desktop.walk_chat_history("Чат", first, recorded.append), 2)
        self.assertEqual(recorded, [first_video, older_video])
        self.assertEqual(desktop.viewer_close_button.return_value.invoke.call_count, 2)
        self.assertEqual(desktop.turn_history.call_count, 3)

    def test_group_media_label_ignores_global_media_button(self):
        desktop = object.__new__(Desktop)
        label = "Медіафайли, посилання та документи"
        desktop.profile = {"group_media_label": label}
        global_button = self.window(1, "Медіафайли")
        group_button = self.window(2, f"{label} 792")
        for button in (global_button, group_button):
            button.element_info.control_type = "Button"
        pane = self.window(3, "")
        pane.descendants.side_effect = [[], [global_button, group_button]]
        self.assertIs(desktop.group_media_link(pane), group_button)

    def test_exact_navigation_id_uses_native_filter(self):
        class NativeInfo:
            def _get_elements(self):
                raise AssertionError("Test intercepts the native call")

        desktop = object.__new__(Desktop)
        desktop.selectors = {"media_tab": {"automation_id": "MediaTab"}}
        pane = Mock(element_info=NativeInfo())
        with patch("wavd.desktop.descendants_with_id", return_value=[]) as search:
            self.assertEqual(desktop.controls(pane, "media_tab"), [])
        search.assert_called_once_with(pane, "MediaTab", {})
        pane.descendants.assert_not_called()

    def test_native_store_scope_avoids_82_duplicate_descendant_matches(self):
        desktop = object.__new__(Desktop)
        desktop.profile = {"webview_chat_title_prefix": "^Інформація про групу "}
        desktop.selectors = {"webview": {"automation_id": "WebView"},
                             "webview_chat_title": {"control_type": "Button", "name": "Інформація про групу .+"}}
        header = self.window(7, "Інформація про групу Приклад")
        header.element_info.control_type = "Button"
        pane = self.window(6, "", "Microsoft.UI.Xaml.Controls.WebView2")
        pane.element_info.automation_id = "WebView"
        pane.descendants.return_value = [header]
        site = self.window(5, "", "InputSiteWindowClass", [pane])
        bridge = self.window(4, "", "Microsoft.UI.Content.DesktopChildSiteBridge", [site])
        desktop.window = self.window(1, "WhatsApp", "WinUIDesktopWin32WindowClass", [bridge])
        desktop.window.descendants.return_value = [pane] * 82
        self.assertEqual(desktop.current_chat(), "Приклад")
        desktop.window.descendants.assert_not_called()
        self.assertIs(desktop.webview, pane)

    def test_store_window_fallback_excludes_browser_and_known_other_processes(self):
        self.assertTrue(store_window_hint("", "WinUIDesktopWin32WindowClass", "WhatsApp"))
        self.assertFalse(store_window_hint("", "Chrome_WidgetWin_1", "WhatsApp"))
        self.assertFalse(store_window_hint("another.exe", "WinUIDesktopWin32WindowClass", "WhatsApp"))

    def test_profile_report_scopes_duplicate_tree_and_explains_missing_panel(self):
        desktop = object.__new__(Desktop)
        desktop.window = self.window(1, "WhatsApp")
        desktop.selectors = {"webview": {"automation_id": "WebView"},
                             "webview_chat_title": {"control_type": "Button", "name": "Інформація про групу .+"},
                             "panel": {"automation_id": "MediaList"}}
        pane = self.window(2, "")
        pane.element_info.automation_id = "WebView"
        button = self.window(3, "Інформація про групу Приватна назва")
        button.element_info.control_type = "Button"
        desktop.window.descendants.return_value = [pane, button, button]
        pane.descendants.return_value = [button]
        report = profile_report(desktop)
        self.assertEqual(report["matches"]["chat_title"], 1)
        self.assertEqual(report["matches"]["panel"], 0)
        self.assertIsNone(report["matches"]["message"])
        self.assertNotIn("Приватна назва", json.dumps(report, ensure_ascii=False))
        self.assertIn("медіафайли", report["message"])
        self.assertIs(desktop.navigation_element("chat_info"), button)

    @staticmethod
    def window(pid, name, class_name="Window", children=()):
        window = Mock(handle=pid * 10)
        window.element_info = Mock(process_id=pid, class_name=class_name)
        window.element_info.name = name
        window.element_info.automation_id = ""
        window.element_info.control_type = "Window"
        window.children.return_value = list(children)
        window.is_visible.return_value = True
        return window

    def test_detects_root_exe_even_with_different_title_and_ignores_browser(self):
        app = self.window(1, "Назва чату — WhatsApp")
        browser = self.window(2, "WhatsApp")
        processes = {1: "WhatsApp.Root.exe", 2: "msedge.exe"}
        self.assertEqual(find_whatsapp_window([browser, app], {"name": "WhatsApp"}, processes.get),
                         (app, {1}))
        with self.assertRaisesRegex(RuntimeError, "Вікно WhatsApp Desktop не знайдено"):
            find_whatsapp_window([browser], {"name": "WhatsApp"}, processes.get)

    def test_detects_legacy_host_by_its_whatsapp_child(self):
        app = self.window(1, "WhatsApp")
        host = self.window(2, "WhatsApp", "ApplicationFrameWindow", [app])
        processes = {1: "WhatsApp.exe", 2: "ApplicationFrameHost.exe"}
        self.assertEqual(find_whatsapp_window([host], {}, processes.get), (host, {1}))

    def test_multiple_windows_require_unique_match(self):
        app = self.window(1, "WhatsApp")
        other = self.window(2, "Відеодзвінок")
        dialog = self.window(3, "Зберегти як", "#32770")
        windows = [app, other, dialog]
        lookup = lambda pid: "WhatsApp.Root.exe"
        self.assertEqual(find_whatsapp_window(windows, {"name": "WhatsApp"}, lookup), (app, {1}))
        with self.assertRaisesRegex(RuntimeError, "кілька вікон"):
            find_whatsapp_window(windows, {}, lookup)

    def test_save_dialog_writes_only_staging_target(self):
        desktop = object.__new__(Desktop)
        desktop.selectors = {}
        desktop.timeout = 30
        desktop.file_write_timeout = 60
        desktop.checkpoint = lambda: None
        dialog = Mock(handle=123)
        active = {}
        desktop.dialogs = lambda: dict(active)
        button = Mock()
        button.invoke.side_effect = lambda: active.update({123: dialog})
        edit = Mock()
        current_name = ["Назва з WhatsApp.mp4"]
        edit.get_value.side_effect = lambda: current_name[0]
        edit.set_edit_text.side_effect = lambda value: current_name.__setitem__(0, value)
        confirm = Mock()

        clock = [0]
        confirm.invoke.side_effect = active.clear

        def advance(_):
            clock[0] += 1
            if clock[0] == 45:
                Path(current_name[0]).write_bytes(b"video")
        controls = {"download": button, "filename": edit, "confirm_save": confirm}
        desktop.one = lambda parent, name: controls[name]
        with tempfile.TemporaryDirectory() as directory:
            stage = Path(directory)
            saved = Mock()
            with (patch("wavd.desktop.time.sleep", side_effect=advance),
                  patch("wavd.desktop.time.monotonic", side_effect=lambda: clock[0]),
                  patch("wavd.desktop.can_read_exclusively", return_value=True)):
                desktop.download(Mock(), stage, saved)
            saved.assert_called_once_with(stage / "incoming.mp4", "Назва з WhatsApp.mp4")
            self.assertEqual(list(stage.iterdir()), [stage / "incoming.mp4"])

