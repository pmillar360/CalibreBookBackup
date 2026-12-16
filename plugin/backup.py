"""Filesystem operations and backup policy. No Qt or Calibre imports."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

MARKER = '.calibre-cloud-sync.json'


class Cancelled(Exception):
    pass


def safe_name(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', value)
    value = ' '.join(value.split())[:100].rstrip('. ')
    if not value:
        raise ValueError('Empty title or author')
    if re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)', value, re.I):
        value = '_' + value
    return value


def overlaps(a, b):
    return a == b or a in b.parents or b in a.parents


def linked(path):
    return path.is_symlink() or getattr(path, 'is_junction', lambda: False)()


def validate(folder, library, profiles):
    if not folder or not Path(folder).is_absolute():
        raise ValueError('Choose an existing backup folder.')
    root = Path(folder).resolve(strict=True)
    if not root.is_dir() or root == root.parent:
        raise ValueError('Choose a dedicated folder.')
    for entry in [*profiles.values(), library]:
        if overlaps(root, Path(entry['path']).resolve()):
            raise ValueError('Backup would overlap a Calibre library.')
        if entry['id'] != library['id'] and entry.get('folder') and overlaps(
                root, Path(entry['folder']).resolve()):
            raise ValueError('Folder overlaps another backup.')
    for parent in (root, *root.parents):
        if (parent / 'metadata.db').exists() or (parent != root and (parent / MARKER).exists()):
            raise ValueError('Folder is inside a library or backup.')
    return root


def walk(root):
    def fail(error):
        raise error
    for base, dirs, names in os.walk(root, onerror=fail):
        base = Path(base)
        dirs[:] = [d for d in dirs if not linked(base / d)]
        if 'metadata.db' in names or (base != root and MARKER in names):
            raise ValueError('Destination contains a library or another backup.')
        for name in names:
            path = base / name
            if not linked(path) and path.is_file():
                yield path


def read_manifest(root, owner):
    path = root / MARKER
    if linked(path):
        raise ValueError('Unsafe backup manifest.')
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('version') != 1 or data.get('owner') != owner:
        raise ValueError('Backup belongs to a different library or version.')
    for record in data['books'].values():
        file = Path(record['file'])
        if (file.anchor or '..' in file.parts or len(file.parts) < 1
                or file.name == MARKER or not file.suffix or ':' in str(file)):
            raise ValueError('Invalid backup path.')
        if record['managed'] and len(file.parts) != 2:
            raise ValueError('Invalid managed file.')
    return data


def publish(temp, target):
    # Never overwrite a file that appeared after the scan.
    if os.name == 'nt':
        os.rename(temp, target)
    else:
        os.link(temp, target)


def save(root, data, first=False):
    if not first:
        if read_manifest(root, data['owner'])['revision'] != data['revision']:
            raise RuntimeError('Backup changed during this run. Please retry.')
        data['revision'] += 1
    with tempfile.NamedTemporaryFile(dir=root, delete=False, mode='w', encoding='utf-8') as out:
        temp = Path(out.name)
        try:
            json.dump(data, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        except Exception:
            out.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        if first:
            publish(temp, root / MARKER)
        else:
            os.replace(temp, root / MARKER)
    finally:
        temp.unlink(missing_ok=True)


def bind(root, owner):
    if (root / MARKER).exists():
        read_manifest(root, owner)
    else:
        for _ in walk(root):
            pass
        save(root, dict(version=1, owner=owner, revision=0, books={}), True)


def digest(path, check):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            check()
            h.update(chunk)
    return h.hexdigest()


def convert(source, dest, check):
    exe = Path(sys.executable).with_name('ebook-convert.exe' if os.name == 'nt' else 'ebook-convert')
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen([str(exe) if exe.exists() else 'ebook-convert', str(source), str(dest)],
                                stdout=log, stderr=subprocess.STDOUT,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            while proc.poll() is None:
                check()
                try:
                    proc.wait(timeout=.25)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if proc.returncode or not dest.is_file() or not dest.stat().st_size:
            log.seek(max(0, log.tell() - 500))
            raise ValueError('Conversion failed. ' + log.read().decode('utf-8', 'replace'))


class Backup:
    def __init__(self, db, profile, profiles, preview, stop, report):
        self.db, self.cfg, self.profiles = db, profile, profiles
        self.preview, self.stop, self.report = preview, stop, report
        self.files = {}
        self.authors = {}
        self.planned = {}
        self.reserved = set()

    def check(self):
        if self.stop.is_set():
            raise Cancelled()

    def index(self, file):
        self.files.setdefault((file.suffix.lower(), file.stat().st_size), set()).add(file)

    def run(self, ids=None):
        self.check()
        self.incremental = ids is not None
        if self.incremental and not ids:
            return
        cfg = self.cfg
        if not cfg['enabled'] or str(self.db.library_id) != cfg['id']:
            raise ValueError('Library disabled or changed.')
        self.root = validate(cfg['folder'], cfg, self.profiles)
        if str(self.root) != cfg['folder']:
            raise ValueError('Destination has moved. Reconfigure the folder.')
        self.data = read_manifest(self.root, cfg['id'])
        self.books = self.data['books']
        if not self.incremental:
            for path in walk(self.root):
                self.check()
                if path.name != MARKER and path.suffix:
                    self.index(path)
            self.authors = {p.name.casefold(): p for p in self.root.iterdir()
                            if not linked(p) and p.is_dir()}
        ids = sorted(self.db.all_book_ids() if ids is None else ids)
        for n, book in enumerate(ids, 1):
            self.check()
            label = str(book)
            try:
                label = self.db.field_for('title', book) or label
                result = self.one(book, label)
            except (OSError, ValueError, KeyError) as error:
                result = f'Error — {error}'
            self.report(n, len(ids), label, result)

    def one(self, book, title):
        uid = self.db.field_for('uuid', book)
        if not uid:
            raise ValueError('Missing book UUID')
        formats = self.db.formats(book)
        if not formats:
            return 'Skipped — no files attached'
        fmt = next((f for f in self.cfg['formats'] if f in formats), None)
        if not fmt:
            available = ', '.join(sorted(formats))
            return f'Skipped — no preferred format (available: {available})'
        if not re.fullmatch('[A-Z0-9_]+', fmt):
            raise ValueError('Invalid format')
        converting = self.cfg['convert'] and 'EPUB' not in formats
        ext = '.epub' if converting else '.' + fmt.lower()
        author = safe_name((self.db.field_for('authors', book) or ['Unknown'])[0])
        folder = self.authors.setdefault(author.casefold(), self.root / author)
        if linked(folder) or folder.resolve().parent != self.root:
            raise ValueError('Unsafe author folder')
        if (folder / MARKER).exists() or (folder / 'metadata.db').exists():
            raise ValueError('Author folder contains another library or backup.')
        stem = f'{safe_name(title)} - {author}'
        limit = min(200, 245 - len(str(folder)) - len(ext)) if os.name == 'nt' else 200
        if limit < 16:
            raise ValueError('Backup path too long')
        while len(stem) > limit or len(stem.encode()) > 210:
            stem = stem[:-1]
        target = folder / (stem + ext)
        old = self.books.get(uid)
        previous = self.root / old['file'] if old else None
        key = (str(target.relative_to(self.root)), fmt, converting)
        shared = old and any(k != uid and v['file'] == old['file'] for k, v in self.books.items())
        owned = old and old['managed'] and not shared
        present = False
        if old:
            if previous.resolve() != previous or linked(previous) or linked(previous.parent):
                raise ValueError('Unsafe existing path')
            present = previous.exists()
            if present and digest(previous, self.check) != old['hash']:
                return f'Conflict — externally modified {previous}'
        with tempfile.TemporaryDirectory() as work:
            source = Path(work) / ('source.' + fmt.lower())
            if not self.db.copy_format_to(book, fmt, str(source)) or not source.stat().st_size:
                raise ValueError('Cannot read source format')
            fingerprint = digest(source, self.check)
            if present and old['source'] == fingerprint and old['key'] == list(key):
                return 'Unchanged'
            signature = (fmt, converting, fingerprint)
            if self.preview and signature in self.planned:
                return f'Matched — {self.planned[signature].relative_to(self.root)}'
            output = source
            if converting:
                # EPUB conversion can generate different bytes each time.
                prior = next((v for v in self.books.values()
                              if v['source'] == fingerprint and v['key'][1:] == [fmt, True]
                              and (self.root / v['file']).is_file()), None)
                if prior:
                    output = self.root / prior['file']
                    if output.resolve() != output or digest(output, self.check) != prior['hash']:
                        return f'Conflict — externally modified {output}'
                elif self.preview:
                    self.planned[signature] = target
                    return f'Convert — {fmt} to EPUB for {target.name}'
                else:
                    output = Path(work) / 'converted.epub'
                    convert(source, output, self.check)
            checksum = digest(output, self.check) if converting else fingerprint
            if self.incremental:
                # Only check the expected target and known identical backups on disk.
                candidates = {self.root / v['file'] for v in self.books.values()
                              if v['hash'] == checksum and Path(v['file']).suffix.lower() == ext}
                if target.is_file():
                    candidates.add(target)
            else:
                candidates = self.files.get((ext, output.stat().st_size), ())
            match = None
            for file in sorted(candidates):
                if not file.exists() or file.resolve() != file or (owned and file == previous and target != previous):
                    continue
                if digest(file, self.check) == checksum:
                    match = file
                    break
            if match:
                target = match
                managed = any(v['managed'] and self.root / v['file'] == match for v in self.books.values())
                action = 'Matched'
            else:
                managed = True
                if (target.exists() or target in self.reserved) and not (owned and target == previous):
                    suffix = hashlib.sha256(uid.encode()).hexdigest()[:10]
                    target = folder / (stem[:limit - 13] + f' [{suffix}]' + ext)
                if linked(target) or target in self.reserved or (target.exists() and not (owned and target == previous)):
                    return f'Conflict — occupied {target}'
                action = 'Updated' if present and owned else 'Copied'
            result = f'{action} — {target.relative_to(self.root)}'
            if self.preview:
                self.planned[signature] = target
                self.reserved.add(target)
                return result
            self.check()
            if not match:
                folder.mkdir(exist_ok=True)
                if linked(folder) or folder.resolve().parent != self.root:
                    raise ValueError('Unsafe destination')
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as out:
                    temp = Path(out.name)
                try:
                    shutil.copyfile(output, temp)
                    if digest(temp, self.check) != checksum:
                        raise ValueError('Copy verification failed')
                    self.check()
                    if owned and present and previous == target:
                        if digest(target, self.check) != old['hash']:
                            raise ValueError('File changed during backup')
                        os.replace(temp, target)
                    else:
                        publish(temp, target)
                finally:
                    temp.unlink(missing_ok=True)
                self.index(target)
            self.books[uid] = dict(file=str(target.relative_to(self.root)), hash=checksum,
                                   source=fingerprint, managed=managed, key=list(key))
            try:
                save(self.root, self.data)
            except Exception as error:
                raise RuntimeError(f'Cannot save backup manifest. {error}') from error
            if owned and present and previous != target and digest(previous, self.check) == old['hash']:
                previous.unlink()
            return result
