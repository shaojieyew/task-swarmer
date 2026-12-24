import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import storage
from board import Board, BoardError
from demo import seed


SERVICE = Path(__file__).resolve().with_name('service.py')


class StorageUpgradeTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        support = self.home / 'Library' / 'Application Support'
        self.legacy = support / 'Patchroom'
        self.current = support / 'Task Swarmer'
        self.legacy.mkdir(parents=True)
        self.source = self.legacy / 'board.sqlite3'
        self.target = self.current / 'board.sqlite3'

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, '-B', SERVICE, *args], env={**os.environ, 'HOME': str(self.home)},
            capture_output=True, timeout=10,
        )

    def ok(self, *args):
        run = self.cli(*args)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        return run.stdout

    def refuses(self, message, *args):
        run = self.cli(*args)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(message, run.stderr.decode())

    def test_live_copy_preserves_wal_history_notes_settings_and_claims(self):
        old = Board(self.source)
        old.set_setting('environment', 'live')
        old.set_hook_prompts({'claim_after_review_return': 'Check the parser fixture.'})
        key = 'a' * 32
        active = old.create({'title': 'Active job', 'tags': ['parser'],
                             'links': [{'kind': 'jira', 'url': 'https://example.com/browse/FIX-12'}]})
        note = old.notes_write(active['id'], {'body': '# Note\nKeep café in the fixture.\n', 'revision': None}, 'parser.md')
        active = old.detail(active['id'])['task']
        active = old.report_state(active['id'], {'state': 'working', 'version': active['version'], 'claim_key': key})
        queued = old.create({'title': 'Review feedback'})
        queued = old.act(queued['id'], {'action': 'to_review', 'version': queued['version']})
        queued = old.act(queued['id'], {'action': 'todo', 'version': queued['version'], 'body': 'Check the empty row.'})
        queued = old.act(queued['id'], {'action': 'comment', 'version': queued['version'], 'body': 'Unrelated comment.'})
        archived = old.create({'title': 'Finished job'})
        archived = old.act(archived['id'], {'action': 'done', 'version': archived['version'], 'body': 'Snapshot evidence.'})
        with old.connect(write=True) as db:
            db.execute('update tasks set completed_at = ? where id = ?', ('2000-01-01T00:00:00+00:00', archived['id']))

        with closing(sqlite3.connect(self.source)) as keeper:
            keeper.execute('pragma wal_checkpoint(truncate)').fetchall()
            wal_task = old.create({'title': 'Committed in the WAL'})
            # The keeper leaves the committed pages in the WAL. Reading only the main file must miss this ID.
            with closing(sqlite3.connect(f'{self.source.as_uri()}?immutable=1', uri=True)) as main_only:
                self.assertIsNone(main_only.execute('select id from tasks where id = ?', (wal_task['id'],)).fetchone())
            sidecars = [self.source, storage.sibling(self.source, '-wal')]
            before = [file.read_bytes() for file in sidecars]
            self.assertIn(b'Copied the board', self.ok('migrate-data'))
            self.assertEqual([file.read_bytes() for file in sidecars], before)

        packet = json.loads(self.ok('context', str(wal_task['id'])))
        self.assertEqual(packet['task']['title'], wal_task['title'])
        new = Board(self.target)
        for task in (active, queued, archived, wal_task):
            self.assertEqual(new.detail(task['id']), old.detail(task['id']))
        self.assertEqual(new.notes_read(active['id'], 'parser.md'), note)
        self.assertEqual(new.get_setting('environment'), 'live')
        self.assertEqual(new.hook_prompts(), old.hook_prompts())
        self.assertEqual(new.archive(1), old.archive(1))
        self.assertEqual(new.search('snapshot evidence')[0]['task_id'], archived['id'])

        report = {'state': 'idle', 'version': active['version'], 'claim_key': key}
        with self.assertRaises(BoardError):
            new.report_state(active['id'], {**report, 'claim_key': 'b' * 32})
        self.assertEqual(new.report_state(active['id'], report)['status'], 'todo')
        self.assertEqual(old.detail(active['id'])['task']['status'], 'in_progress')
        claimed, hook = new.report_state(queued['id'], {'state': 'working', 'version': queued['version'], 'claim_key': key},
                                         with_hook=True)
        self.assertEqual(claimed['handoff_comment']['body'], 'Check the empty row.')
        self.assertEqual(hook['follow_up']['prompt'], 'Check the parser fixture.')
        self.assertIsNone(old.get_setting(storage.MIGRATION_KEY))
        self.assertIn(b'Already migrated', self.ok('migrate-data'))
        self.assertEqual(new.detail(queued['id'])['task']['status'], 'in_progress')
        self.assertEqual(old.detail(queued['id'])['task']['status'], 'todo')

    def test_demo_migrates_separately_without_reseeding(self):
        live = Board(self.source)
        live.create({'title': 'Live only'})
        old = Board(self.legacy / 'demo.sqlite3')
        old.set_setting('environment', 'demo')
        seed(old)
        old.set_setting('worker_demo', '1')
        extra = old.create({'title': 'Sample board edit'})
        self.ok('migrate-data', '--demo')
        self.assertFalse(self.target.exists())
        new = Board(self.current / 'demo.sqlite3')
        seed(new)
        self.assertEqual(new.list(), old.list())
        self.assertEqual(new.get_setting('worker_demo'), '1')
        data = json.loads(self.ok('context', str(extra['id']), '--demo'))
        self.assertEqual(data['task']['title'], extra['title'])
        self.refuses('python3 service.py migrate-data', 'context', '1')

    def test_default_start_requires_upgrade_but_custom_path_still_works(self):
        Board(self.source).create({'title': 'Do not hide this board'})
        self.refuses('python3 service.py migrate-data', 'serve', '--port', '0')
        self.assertFalse(self.target.exists())
        custom = self.home / 'custom.sqlite3'
        task = Board(custom).create({'title': 'Custom board'})
        packet = json.loads(self.ok('context', str(task['id']), '--db', custom))
        self.assertEqual(packet['task']['title'], task['title'])
        self.assertFalse(self.target.exists())

    def test_active_source_lock_refuses_copy(self):
        Board(self.source).create({'title': 'Existing board'})
        with storage.database_lock(self.source):
            self.refuses('already running with this database', 'migrate-data')
            self.assertFalse(self.target.exists())
        self.ok('migrate-data')
        self.assertTrue(self.target.is_file())

    def test_existing_destination_is_neither_overwritten_nor_selected_silently(self):
        Board(self.source).create({'title': 'Original board'})
        self.current.mkdir()
        Board(self.target).create({'title': 'Independent board'})
        before = self.target.read_bytes()
        self.refuses('Will not overwrite', 'migrate-data')
        self.refuses('Use --db to select the intended board', 'serve', '--port', '0')
        self.assertEqual(self.target.read_bytes(), before)
        packet = json.loads(self.ok('context', '1', '--db', self.target))
        self.assertEqual(packet['task']['title'], 'Independent board')

    def test_unreadable_current_board_never_falls_back_to_legacy_copy(self):
        Board(self.source).create({'title': 'Earlier snapshot'})
        self.ok('migrate-data')
        # Model an unreadable destination after the upgrade. Neither command may replace it.
        unreadable = b'This fixture is not a readable SQLite file.'
        self.target.write_bytes(unreadable)
        original = self.source.read_bytes()
        self.refuses('Cannot read the current board', 'serve', '--port', '0')
        self.refuses('Cannot read the current board', 'migrate-data')
        self.assertEqual(self.target.read_bytes(), unreadable)
        self.assertEqual(self.source.read_bytes(), original)

    def test_restart_uses_committed_current_wal_after_unclean_exit(self):
        Board(self.source).create({'title': 'Earlier snapshot'})
        self.ok('migrate-data')
        subprocess.run([sys.executable, '-B', '-c', '''
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute('pragma journal_mode = wal')
conn.execute('update tasks set title = ? where id = 1', ('New work after migration',))
conn.commit()
os._exit(0)
''', self.target], check=True, capture_output=True, timeout=10)
        self.assertGreater(storage.sibling(self.target, '-wal').stat().st_size, 32)
        packet = json.loads(self.ok('context', '1'))
        self.assertEqual(packet['task']['title'], 'New work after migration')
        self.assertEqual(Board(self.source).detail(1)['task']['title'], 'Earlier snapshot')

    def test_failed_publish_can_retry_without_replacing_any_data(self):
        board = Board(self.source)
        task = board.create({'title': 'Keep my note'})
        note = board.notes_write(task['id'], {'body': '# Keep this\n', 'revision': None}, 'keep.md')
        with patch.multiple(storage, DATA=self.current, LEGACY_DATA=self.legacy):
            with patch('storage.os.link', side_effect=OSError('Simulated publish failure')):
                with self.assertRaisesRegex(OSError, 'publish failure'):
                    storage.migrate_default(False)
            self.assertFalse(self.target.exists())
            self.assertFalse(storage.sibling(self.target, '.notes').exists())
            self.assertFalse(list(self.current.glob('.board-migration-*')))
            self.assertEqual(board.notes_read(task['id'], 'keep.md'), note)
            self.assertEqual(storage.migrate_default(False), (self.target, True))
        self.assertEqual(Board(self.target).notes_read(task['id'], 'keep.md'), note)

    def test_orphan_notes_are_not_discarded_or_opened_as_empty_board(self):
        notes = storage.sibling(self.source, '.notes')
        notes.mkdir()
        self.refuses('Legacy board files found', 'serve', '--port', '0')
        self.refuses('No regular legacy database', 'migrate-data')
        partial = storage.sibling(self.target, '.notes')
        partial.mkdir()
        self.refuses('exist without the database', 'serve', '--port', '0')
        self.refuses('Will not overwrite', 'migrate-data')
        self.assertTrue(notes.is_dir() and partial.is_dir())
        self.assertFalse(self.target.exists())

    def test_non_board_database_does_not_publish(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute('create table other (id integer primary key)')
        before = self.source.read_bytes()
        self.refuses('not a Task Swarmer board database', 'migrate-data')
        self.assertFalse(self.target.exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_launch_agent_uses_new_label_and_log_names_without_copying_data(self):
        Board(self.source).create({'title': 'Leave in place'})
        plist = plistlib.loads(self.ok('launch-agent'))
        self.assertEqual(plist['Label'], 'local.task-swarmer')
        self.assertEqual(Path(plist['StandardOutPath']), self.current / 'task-swarmer.log')
        self.assertEqual(Path(plist['StandardErrorPath']), self.current / 'task-swarmer.error.log')
        custom = self.home / 'custom' / 'board.sqlite3'
        plist = plistlib.loads(self.ok('launch-agent', '--port', '8899', '--db', custom, '--demo'))
        self.assertEqual(plist['ProgramArguments'][-3:], ['--db', str(custom), '--demo'])
        self.assertEqual(Path(plist['StandardErrorPath']), custom.parent / 'task-swarmer.error.log')
        self.assertFalse(self.target.exists())
        self.assertFalse(custom.exists())
