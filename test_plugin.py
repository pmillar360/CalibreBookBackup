"""Run with calibre-debug -e test_plugin.py in the isolated config from README."""
import io
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from threading import Event
from zipfile import ZipFile

from calibre.customize.ui import initialized_plugins
from calibre.db.legacy import LibraryDatabase
from calibre.db.cache import Cache
from calibre.ebooks.metadata.book.base import Metadata
from calibre.gui2 import Application
from calibre.gui2.jobs import JobManager
from calibre.gui2.threaded_jobs import ThreadedJob
from qt.core import QColor, QMainWindow, QPalette, QPlainTextEdit
from calibre_plugins.cloud_sync.action import CloudAction, ReportHighlighter, Settings, settings_for
from calibre_plugins.cloud_sync.backup import Backup, Cancelled, bind, validate, MARKER

base = Path(os.environ['CALIBRE_CONFIG_DIRECTORY']).resolve()
assert base.parent == Path(__file__).resolve().parent and base.name.startswith('.test-config')
app = Application([])
# The copy tests use opaque byte fixtures and do not need Calibre's page indexing.
Cache.maintain_page_counts_in_background = False


class TestBackup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dest = self.root / 'out'
        self.dest.mkdir()
        self.library = self.make_library('A')
        self.db = self.library.new_api
        self.cfg = settings_for(self.library, {})
        self.cfg.update(enabled=True, folder=str(self.dest))
        self.profiles = {self.cfg['id']: self.cfg}
        bind(self.dest, self.cfg['id'])

    def make_library(self, name):
        db = LibraryDatabase(str(self.root / name))
        self.addCleanup(db.close)
        return db

    def add(self, title='Test', fmt='EPUB', data=b'original'):
        book = self.db.create_book_entry(Metadata(title, ['Author', 'Second']))
        self.db.add_format(book, fmt, io.BytesIO(data))
        return book

    def backup(self, preview=False, stop=None):
        results = []
        Backup(self.db, self.cfg, self.profiles, preview, stop or Event(),
               lambda n, total, title, result: results.append(result)).run()
        return results

    def test_existing(self):
        self.add()
        external = self.dest / 'Different.EPUB'
        external.write_bytes(b'original')
        self.assertIn('Matched', self.backup()[0])
        self.assertEqual(len(list(self.dest.iterdir())), 2)
        external.write_bytes(b'changed')
        self.assertIn('Conflict', self.backup()[0])
        self.assertEqual(external.read_bytes(), b'changed')

    def test_repeat_and_update(self):
        i = self.add(fmt='MOBI', data=b'fallback')
        self.db.add_format(i, 'EPUB', io.BytesIO(b'epub'))
        path = self.dest / 'Author' / 'Test - Author.epub'
        self.assertIn('Copied', self.backup(True)[0])
        self.assertFalse(path.exists())
        self.assertIn('Copied', self.backup()[0])
        self.assertEqual(path.read_bytes(), b'epub')
        self.assertEqual(self.backup(), ['Unchanged'])
        self.db.add_format(i, 'EPUB', io.BytesIO(b'new'))
        self.assertIn('Updated', self.backup()[0])
        self.assertEqual(path.read_bytes(), b'new')
        self.db.set_field('title', {i: 'New'})
        self.backup()
        self.assertFalse(path.exists())
        new = path.with_name('New - Author.epub')
        new.unlink()
        self.backup()
        self.assertTrue(new.exists())
        self.cfg['formats'].reverse()
        self.backup()
        self.assertFalse(new.exists())
        self.assertEqual(new.with_suffix('.mobi').read_bytes(), b'fallback')
        self.db.remove_books({i}, permanent=True)
        self.backup()
        self.assertTrue(new.with_suffix('.mobi').exists())

    def test_duplicates(self):
        self.add()
        self.add('Other title')
        self.add(data=b'other edition')
        preview = self.backup(True)
        self.assertIn('Matched', preview[1])
        self.assertNotEqual(preview[0], preview[2])
        self.assertFalse(list(self.dest.rglob('*.epub')))
        self.backup()
        self.backup()
        self.assertEqual(len(list(self.dest.rglob('*.epub'))), 2)

    def test_existing_collision(self):
        self.add()
        folder = self.dest / 'Author'
        folder.mkdir()
        external = folder / 'Test - Author.epub'
        external.write_bytes(b'other')
        self.backup()
        self.assertEqual(self.backup(), ['Unchanged'])
        self.assertEqual(external.read_bytes(), b'other')
        self.assertEqual(len(list(folder.glob('*.epub'))), 2)

    def test_disabled_auto_and_missing_format(self):
        self.add(fmt='TXT')
        self.assertEqual(self.backup(), ['Skipped — no preferred format (available: TXT)'])
        self.assertFalse(self.cfg['auto'])
        self.assertFalse(list(self.dest.rglob('*.txt')))
        self.dest.rename(self.root / 'offline')
        with self.assertRaises(FileNotFoundError):
            self.backup()

    def test_skipped_formats_in_preview_and_backup(self):
        book = self.add(fmt='TXT')
        self.db.add_format(book, 'PDF', io.BytesIO(b'pdf'))
        self.db.create_book_entry(Metadata('Empty', ['Author']))
        expected = ['Skipped — no preferred format (available: PDF, TXT)',
                    'Skipped — no files attached']
        self.assertEqual(self.backup(True), expected)
        self.assertEqual(self.backup(), expected)

    def test_conversion(self):
        self.add(fmt='TXT', data=b'A test book.\n\nThe end.')
        self.cfg.update(convert=True, formats=['EPUB', 'TXT'])
        self.assertIn('Convert', self.backup(True)[0])
        self.assertIn('Copied', self.backup()[0])
        with ZipFile(next(self.dest.rglob('*.epub'))) as z:
            self.assertEqual(z.read('mimetype'), b'application/epub+zip')
        self.assertEqual(self.backup(), ['Unchanged'])
        self.assertEqual(self.db.formats(1), ('TXT',))
        self.add('Duplicate', fmt='TXT', data=b'A test book.\n\nThe end.')
        self.assertIn('Matched', self.backup()[1])
        self.assertEqual(len(list(self.dest.rglob('*.epub'))), 1)

    def test_safety(self):
        self.add()
        stop = Event()
        stop.set()
        with self.assertRaises(Cancelled):
            self.backup(stop=stop)
        other = self.make_library('B')
        cfg = settings_for(other, self.profiles)
        self.assertFalse(cfg['enabled'])
        with self.assertRaises(ValueError):
            bind(self.dest, cfg['id'])
        for path in (self.dest, self.root, Path(other.library_path)):
            with self.assertRaises(ValueError):
                validate(str(path), cfg, self.profiles)
        self.cfg['enabled'] = False
        with self.assertRaises(ValueError):
            self.backup()
        self.cfg['enabled'] = True
        (self.dest / MARKER).unlink()
        with self.assertRaises(FileNotFoundError):
            self.backup()

    def test_incremental(self):
        self.add('Earlier')
        self.backup()
        duplicate = self.add('Same contents')
        new = self.add('New title', data=b'new')
        results = []
        engine = Backup(self.db, self.cfg, self.profiles, False, Event(),
                        lambda n, total, title, result: results.append((title, result)))
        with patch.object(self.db, 'all_book_ids', side_effect=AssertionError('Full library scan')), \
                patch('calibre_plugins.cloud_sync.backup.walk', side_effect=AssertionError('Full folder scan')), \
                patch.object(self.db, 'formats', wraps=self.db.formats) as formats:
            engine.run({duplicate, new})
            self.assertEqual([c.args[0] for c in formats.call_args_list], [duplicate, new])
        self.assertIn('Matched', results[0][1])
        self.assertIn('Copied', results[1][1])
        self.assertEqual(len(list(self.dest.rglob('*.epub'))), 2)

    def setup_jobs(self):
        gui = QMainWindow()
        gui.job_manager = JobManager()
        self.addCleanup(gui.job_manager.threaded_server.close)
        self.addCleanup(gui.job_manager.server.close)
        self.addCleanup(gui.job_manager.timer.stop)
        gui.current_db = self.library
        plugin = CloudAction(gui, '')
        plugin.do_genesis()
        self.assertEqual(plugin.qaction.text(), 'Book Backup')
        plugin.prefs['profiles'] = self.profiles
        plugin.initialization_complete()
        self.addCleanup(plugin.shutting_down)
        dialog = Settings(gui, plugin.cfg.copy(), self.profiles)
        dialog.auto.setChecked(True)
        dialog.accept()
        plugin.prefs['profiles'] = {self.cfg['id']: dialog.cfg}
        plugin.attach(self.library)
        return gui, plugin

    def test_report_highlighting(self):
        text = ('Skipped 2, Copied 1\n\nBook   |   Skipped — no preferred format (available: PDF)\n'
                'Empty   |   Skipped — no files attached\nSkipped   |   Copied — file.epub')
        for background, orange in [('white', '#ad5000'), ('#222222', '#ffb454')]:
            view = QPlainTextEdit()
            palette = view.palette()
            palette.setColor(QPalette.ColorRole.Base, QColor(background))
            view.setPalette(palette)
            highlighter = ReportHighlighter(view)
            view.setPlainText(text)
            highlighter.rehighlight()
            self.assertEqual(view.toPlainText(), text)
            for i in range(5):
                block = view.document().findBlockByNumber(i)
                ranges = block.layout().formats()
                if i in (2, 3):
                    self.assertEqual(ranges[0].format.foreground().color().name(), orange)
                    self.assertEqual((ranges[0].start, ranges[0].length), (0, block.length() - 1))
                else:
                    self.assertFalse(ranges)

    def test_auto(self):
        earlier = self.add('Earlier')
        gui, plugin = self.setup_jobs()
        self.db.add_format(earlier, 'MOBI', io.BytesIO(b'added format'))
        self.add('New book', data=b'new')
        for _ in range(100):
            time.sleep(.1)
            app.processEvents()
            if not plugin.worker and list(self.dest.rglob('*.epub')):
                break
        self.assertEqual([p.name for p in self.dest.rglob('*.epub')], ['New book - Author.epub'])
        self.assertEqual(len(gui.job_manager.jobs), 1)
        job = gui.job_manager.jobs[0]
        self.assertIsInstance(job, ThreadedJob)
        self.assertFalse(job.failed, job.details)
        self.assertIsNone(app.activeModalWidget())
        report = plugin.prefs['reports'][self.cfg['id']]
        self.assertIn('New book', report)
        self.assertNotIn('Earlier', report)
        other = self.make_library('B')
        plugin.library_about_to_change(self.library, other)
        gui.current_db = other
        plugin.library_changed(other)
        self.assertFalse(plugin.manual.isEnabled())
        self.assertFalse(plugin.listener)

    def test_batch_then_manual(self):
        self.add('Earlier')
        gui, plugin = self.setup_jobs()
        with patch.object(plugin, 'display') as popup:
            self.add('First', data=b'first')
            self.add('Second', data=b'second')
            for _ in range(100):
                time.sleep(.1)
                app.processEvents()
                if gui.job_manager.jobs and not plugin.worker:
                    break
            self.assertEqual(len(gui.job_manager.jobs), 1)
            self.assertIn('2 new books', gui.job_manager.jobs[0].description)
            self.assertEqual(len(list(self.dest.rglob('*.epub'))), 2)
            plugin.manual.trigger()
            for _ in range(60):
                time.sleep(.1)
                app.processEvents()
                if not plugin.worker:
                    break
            self.assertEqual(len(gui.job_manager.jobs), 2)
            self.assertIn('Earlier', plugin.prefs['reports'][self.cfg['id']])
            self.assertEqual(len(list(self.dest.rglob('*.epub'))), 3)
            popup.assert_not_called()


suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestBackup)
if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
    raise SystemExit(1)
