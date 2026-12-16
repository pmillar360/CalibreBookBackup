from collections import Counter
from datetime import datetime
from pathlib import Path
from queue import Queue, Empty
import re

from calibre.db.listeners import EventType
from calibre.gui2.actions import InterfaceAction
from calibre.gui2.threaded_jobs import ThreadedJob
from calibre.utils.config import JSONConfig
from qt.core import (QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
                     QColor, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QSyntaxHighlighter,
                     QPushButton, QTimer, QVBoxLayout, QToolButton)
from calibre_plugins.cloud_sync.backup import Backup, Cancelled, bind, validate, MARKER


def identity(db):
    return dict(id=str(db.new_api.library_id), path=str(Path(db.library_path).resolve()))


def settings_for(db, profiles):
    info = identity(db)
    saved = profiles.get(info['id'], {})
    if saved.get('path') == info['path']:
        return saved.copy()
    return dict(**info, enabled=False, auto=False, folder='', formats=['EPUB', 'MOBI'], convert=False)


class Settings(QDialog):
    def __init__(self, parent, cfg, profiles):
        super().__init__(parent)
        self.cfg, self.profiles = cfg, profiles
        self.setWindowTitle('Book Backup settings')
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('Library • ' + cfg['path']))
        self.enabled = QCheckBox('Enable backups for this library')
        self.enabled.setChecked(cfg['enabled'])
        layout.addWidget(self.enabled)
        row = QHBoxLayout()
        self.folder = QLineEdit(cfg['folder'])
        self.folder.setPlaceholderText('Choose an existing backup folder')
        row.addWidget(self.folder)
        browse = QPushButton('Browse…')
        browse.clicked.connect(self.browse)
        row.addWidget(browse)
        layout.addLayout(row)
        layout.addWidget(QLabel('Preferred formats, first choice first (comma-separated)'))
        self.formats = QLineEdit(', '.join(cfg['formats']))
        layout.addWidget(self.formats)
        self.convert = QCheckBox('Convert the first available fallback to EPUB if EPUB is missing')
        self.convert.setChecked(cfg['convert'])
        layout.addWidget(self.convert)
        self.auto = QCheckBox('Automatically back up newly added books')
        self.auto.setChecked(cfg['auto'])
        layout.addWidget(self.auto)
        layout.addWidget(QLabel('Enabling creates a library marker in the folder. Existing books are preserved.'))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def browse(self):
        path = QFileDialog.getExistingDirectory(self, 'Backup destination', self.folder.text())
        if path:
            self.folder.setText(path)

    def accept(self):
        if not self.enabled.isChecked():
            self.cfg.update(enabled=False, auto=False)
            super().accept()
            return
        try:
            formats = list(dict.fromkeys(f.strip().upper() for f in self.formats.text().split(',')))
            if any(not re.fullmatch('[A-Z0-9_]+', f) or f in ('RECIPE', 'DOWNLOADED_RECIPE') for f in formats):
                raise ValueError('Enter ebook formats such as EPUB, MOBI, AZW3.')
            if self.convert.isChecked() and (formats[0] != 'EPUB' or len(formats) < 2):
                raise ValueError('For conversion, list EPUB first and at least one source format.')
            root = validate(self.folder.text(), self.cfg, self.profiles)
            if str(root) == self.cfg['folder'] and not (root / MARKER).exists():
                if QMessageBox.question(self, 'Missing backup marker',
                        'The backup marker is missing. Register this folder again and treat all files as external?'
                        ) != QMessageBox.StandardButton.Yes:
                    return
            bind(root, self.cfg['id'])
            self.cfg.update(enabled=True, auto=self.auto.isChecked(), folder=str(root),
                            formats=formats, convert=self.convert.isChecked())
        except Exception as error:
            QMessageBox.warning(self, 'Cannot enable backup', str(error))
            return
        super().accept()


def run_backup(db, cfg, profiles, preview, ids, *, log, abort, notifications):
    lines, counts = [], Counter()

    def report(n, total, title, result):
        counts[result.split(' — ')[0]] += 1
        lines.append(f'{title}   |   {result}')
        notifications.put((n / total, f'{n}/{total} • {title}'))

    heading = 'Preview' if preview else ('Automatic backup' if ids is not None else 'Backup')
    try:
        Backup(db, cfg, profiles, preview, abort, report).run(ids)
    except Cancelled:
        heading += ' cancelled'
    except Exception as error:
        log(str(error))
        raise
    summary = ', '.join(f'{name} {num}' for name, num in counts.items()) or 'No books'
    text = f'{heading} • {datetime.now():%Y-%m-%d %H:%M}\n{summary}\n\n' + '\n'.join(lines)
    log(text)
    return text, summary


class ReportHighlighter(QSyntaxHighlighter):
    def __init__(self, view):
        super().__init__(view.document())
        dark = view.palette().base().color().lightness() < 128
        self.orange = QColor('#ffb454' if dark else '#ad5000')

    def highlightBlock(self, text):
        _, separator, result = text.rpartition('   |   ')
        if separator and result.startswith('Skipped — '):
            self.setFormat(0, self.currentBlock().length() - 1, self.orange)


class CloudAction(InterfaceAction):
    name = 'Book Backup'
    action_spec = (name, 'save.png', 'Back up the active Calibre library', None)
    action_add_menu = True
    popup_type = QToolButton.ToolButtonPopupMode.InstantPopup

    def genesis(self):
        # Keep existing library settings and reports from Calibre Cloud Sync.
        self.prefs = JSONConfig('plugins/calibre_cloud_sync')
        self.events = Queue()
        self.generation = 0
        self.listener = self.worker = None
        self.pending = set()
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.timeout.connect(self.automatic)
        menu = self.qaction.menu()
        self.manual = menu.addAction('Back Up Now', lambda: self.start())
        self.preview = menu.addAction('Preview Backup', lambda: self.start(preview=True))
        self.settings = menu.addAction('Settings…', self.configure)
        menu.addAction('Last Backup Report', self.show_report)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(150)

    def initialization_complete(self):
        self.attach(self.gui.current_db)

    def detach(self):
        self.generation += 1
        self.delay.stop()
        self.pending.clear()
        if self.worker:
            self.worker.abort.set()
        if self.listener:
            self.db.new_api.remove_listener(self.listener)
            self.listener = None

    def attach(self, db):
        self.detach()
        self.db = db
        self.cfg = settings_for(db, self.prefs.get('profiles', {}))
        if self.cfg['enabled'] and self.cfg['auto']:
            generation = self.generation

            def added(event, library, data):
                if event == EventType.book_created:
                    self.events.put((generation, 'added', data[0]))
                elif event == EventType.format_added:
                    self.events.put((generation, 'format', data[0]))

            self.listener = added
            db.new_api.add_listener(added)
        self.refresh()

    def refresh(self):
        for action in (self.manual, self.preview):
            action.setEnabled(bool(self.cfg['enabled'] and not self.worker))
        self.settings.setEnabled(not self.worker)

    def library_about_to_change(self, olddb, db):
        self.detach()

    def library_changed(self, db):
        self.attach(db)

    def shutting_down(self):
        self.detach()
        self.timer.stop()

    def configure(self):
        profiles = self.prefs.get('profiles', {}).copy()
        dialog = Settings(self.gui, self.cfg.copy(), profiles)
        generation = self.generation
        if dialog.exec() and generation == self.generation:
            profiles[self.cfg['id']] = dialog.cfg
            self.prefs['profiles'] = profiles
            self.attach(self.db)

    def automatic(self):
        if not self.pending or not self.cfg['auto']:
            return
        if self.worker or not self.settings.isEnabled():
            self.delay.start(3000)
            return
        ids, self.pending = self.pending, set()
        self.start(ids=ids)

    def start(self, preview=False, ids=None):
        if self.worker or not self.cfg['enabled'] or identity(self.gui.current_db) != identity(self.db):
            return
        generation = self.generation
        batch = None if ids is None else frozenset(ids)
        label = 'Preview' if preview else 'All books'
        if batch is not None:
            label = f'{len(batch)} new book' + ('s' if len(batch) != 1 else '')
        description = f'{self.name} • {Path(self.cfg["path"]).name} • {label}'
        events = self.events

        def finished(job):
            events.put((generation, 'done', job))

        self.preview_job = preview
        self.worker = ThreadedJob('book_backup', description, run_backup,
                                  (self.db.new_api, self.cfg.copy(), self.prefs['profiles'], preview, batch),
                                  {}, finished)
        self.gui.job_manager.run_threaded_job(self.worker)
        self.refresh()

    def complete(self, job):
        self.worker = None
        self.refresh()
        if job.killed:
            return
        if job.failed:
            summary = 'Backup failed'
            text = f'{summary} • {job.exception}'
        else:
            text, summary = job.result
        if self.preview_job:
            self.display(text)
        else:
            reports = self.prefs.get('reports', {}).copy()
            reports[self.cfg['id']] = text
            self.prefs['reports'] = reports
            self.gui.statusBar().showMessage(self.name + ' • ' + summary, 10000)

    def poll(self):
        # Calibre can cancel a queued job without calling its completion callback.
        if self.worker and self.worker.killed:
            self.worker = None
            self.refresh()
        while True:
            try:
                generation, kind, value = self.events.get_nowait()
            except Empty:
                return
            if kind == 'done' and value is self.worker:
                if generation == self.generation:
                    self.complete(value)
                else:
                    self.worker = None
                    self.refresh()
            elif generation == self.generation:
                if kind == 'added' or (kind == 'format' and value in self.pending):
                    self.pending.add(value)
                    self.delay.start(3000)

    def show_report(self):
        self.display(self.prefs.get('reports', {}).get(self.cfg['id'], 'No backup yet.'))

    def display(self, text):
        dialog = QDialog(self.gui)
        dialog.setWindowTitle(self.name + ' • ' + self.cfg['path'])
        layout = QVBoxLayout(dialog)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.highlighter = ReportHighlighter(view)
        view.setPlainText(text)
        layout.addWidget(view)
        dialog.resize(720, 440)
        dialog.exec()
