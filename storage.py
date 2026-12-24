import fcntl
import os
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


APP_SUPPORT = Path.home() / 'Library' / 'Application Support'
DATA = APP_SUPPORT / 'Task Swarmer'
LEGACY_DATA = APP_SUPPORT / 'Patchroom'
MIGRATION_KEY = 'task_swarmer_storage_migration'


class StorageError(Exception):
    pass


def sibling(db, suffix):
    return db.with_name(db.name + suffix)


def exists(path):
    # A dangling symlink or an unreadable location is not an empty slot.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def has_board_files(db):
    return any(exists(sibling(db, suffix)) for suffix in ('', '-wal', '-shm', '-journal', '.notes'))


def default_paths(demo):
    name = 'demo.sqlite3' if demo else 'board.sqlite3'
    return DATA / name, LEGACY_DATA / name


def read_only(path):
    return closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True))


def was_migrated(db):
    if db.is_symlink() or not db.is_file():
        return False
    try:
        with read_only(db) as connection:
            if not connection.execute("select 1 from sqlite_master where name = 'settings' and type = 'table'").fetchone():
                return False
            return connection.execute('select 1 from settings where key = ? and value = ?',
                                      (MIGRATION_KEY, db.name)).fetchone() is not None
    except sqlite3.Error as exc:
        raise StorageError(f'Cannot read the current board at {db}: {exc}. Keep both copies and see README.md under “If the upgrade stops”.') from exc


def default_database(demo):
    db, legacy = default_paths(demo)
    if not exists(db):
        if has_board_files(db):
            raise StorageError(f'Files for {db} exist without the database. Keep them and check README.md under “If the upgrade stops”.')
        if has_board_files(legacy):
            command = 'python3 service.py migrate-data' + (' --demo' if demo else '')
            raise StorageError(f'Legacy board files found at {legacy}. Stop the old service, then run {command}.')
    elif has_board_files(legacy) and not was_migrated(db):
        raise StorageError(f'Both {db} and legacy board files exist. Use --db to select the intended board. See README.md under “If the upgrade stops”.')
    return db.resolve()


@contextmanager
def database_lock(path):
    with sibling(path, '.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SystemExit('Task Swarmer is already running with this database.') from exc
        yield


def backup_database(source, target, demo):
    with read_only(source) as original, closing(sqlite3.connect(target)) as copy:
        original.backup(copy)  # Includes committed WAL pages without checkpointing the source.
        if copy.execute('pragma journal_mode = delete').fetchone() != ('delete',):
            raise StorageError('Could not make the database backup self-contained.')
        if copy.execute('pragma integrity_check').fetchall() != [('ok',)]:
            raise StorageError('The database backup did not pass the SQLite integrity check.')
        tables = {row[0] for row in copy.execute("select name from sqlite_master where type = 'table'")}
        if not {'tasks', 'events', 'settings'} <= tables:
            raise StorageError('The legacy file is not a Task Swarmer board database.')
        environment = copy.execute("select value from settings where key = 'environment'").fetchone()
        if environment and environment[0] != ('demo' if demo else 'live'):
            raise StorageError('Demo and live modes require separate databases.')
        with copy:
            # The marker commits with the backup. A separate file could outlive a failed copy.
            copy.execute('insert into settings values (?, ?)', (MIGRATION_KEY, target.name))


def migrate_default(demo):
    """Copy one stopped legacy board. Return the destination and whether it was copied."""
    target, source = default_paths(demo)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Match the lock names used by serve, including when a parent directory is a symlink.
    with database_lock(target.resolve()):
        if has_board_files(target):
            if was_migrated(target):
                return target, False
            raise StorageError(f'Will not overwrite existing board files at {target}. See README.md under “If the upgrade stops”.')
        if source.is_symlink() or not source.is_file():
            raise StorageError(f'No regular legacy database at {source}. Keep any remaining notes and SQLite sidecars.')
        source = source.resolve()
        with database_lock(source), TemporaryDirectory(prefix='.board-migration-', dir=target.parent) as directory:
            staged = Path(directory) / target.name
            backup_database(source, staged, demo)
            source_notes, staged_notes, target_notes = (sibling(db, '.notes') for db in (source, staged, target))
            if exists(source_notes):
                if source_notes.is_symlink() or not source_notes.is_dir():
                    raise StorageError('The legacy notes location is not a regular directory. No board files were copied.')
                shutil.copytree(source_notes, staged_notes, symlinks=True)
            if has_board_files(target):
                raise StorageError(f'Will not overwrite existing board files at {target}. See README.md under “If the upgrade stops”.')
            # Install the DB last. A crash before the link can leave notes, but not a usable partial board.
            copied_notes = staged_notes.is_dir()
            if copied_notes:
                staged_notes.rename(target_notes)
            try:
                os.link(staged, target)  # Publish atomically, without replacing an existing file.
            except OSError:
                if copied_notes:
                    target_notes.rename(staged_notes)
                raise
    return target, True
