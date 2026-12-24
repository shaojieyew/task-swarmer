import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from board import Board, BoardError, HOOK_KEYS, HOOK_PROMPT_LIMIT, MAX_DEPTH, PACKET_BYTES, encode, parse_config
from demo import seed
from service import Server
from worker import Worker


def request_json(port, method, route, body=None, headers=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        conn.request(method, route, encode(body) if body is not None else None,
                     {'Content-Type': 'application/json', **(headers or {})})
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def start_server(test, server):
    test.addCleanup(server.server_close)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    test.addCleanup(thread.join, 3)
    test.addCleanup(server.shutdown)


class BoardTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'board.sqlite3'
        self.board = Board(self.path)

    def task(self, title='Fix the formatter', **fields):
        return self.board.create({'title': title, **fields})

    def action(self, task, action, body=''):
        return self.board.act(task['id'], {'action': action, 'version': task['version'], 'body': body})

    def report(self, task, state, note='', key='a' * 32):
        data = {'state': state, 'version': task['version'], 'claim_key': key}
        if note:
            data['note'] = note
        return self.board.report_state(task['id'], data)

    def in_review(self, task, note='Ready for review.'):
        return self.report(self.report(task, 'working'), 'review', note)

    def test_human_gates_and_stale_reviews(self):
        task = self.task()
        with self.assertRaises(BoardError):
            self.action(task, 'done')
        working = self.report(task, 'working')
        self.assertEqual(working['status'], 'in_progress')
        updated = self.action(working, 'comment', 'Skip the optional formatter plugin.')
        with self.assertRaises(BoardError) as error:
            self.report(working, 'review', 'Outdated')
        self.assertEqual(error.exception.status, 409)
        review = self.report(updated, 'review', 'Ready to review')
        self.assertEqual(review['status'], 'to_review')
        self.assertIsNone(self.board.claim_demo())
        with self.assertRaises(BoardError) as error:
            self.action(working, 'done')
        self.assertEqual(error.exception.status, 409)
        done = self.action(review, 'done', 'Reviewed the change.')
        self.assertEqual(done['status'], 'done')
        self.assertIsNone(self.board.claim_demo())
        todo = self.action(done, 'todo', 'Try a different plugin.')
        self.assertIsNone(todo['review'])
        self.assertEqual(self.board.claim_demo()['id'], task['id'])

    def test_subtasks_keep_context_separate_and_limit_nesting(self):
        parent = self.task('Parent task')
        child = self.board.create({'title': 'Child task', 'parent_id': parent['id'],
                                   'description': 'private child context', 'priority': 'low'})
        self.assertEqual(child['status'], 'todo')
        detail = self.board.detail(parent['id'])
        self.assertEqual([item['id'] for item in detail['subtasks']], [child['id']])
        self.assertTrue(any(event['kind'] == 'subtask' for event in detail['events']))
        self.assertNotIn('private child context', encode(self.board.packet(parent['id'])).decode())
        self.assertEqual([item['id'] for item in self.board.packet(parent['id'])['subtasks']], [child['id']])
        self.assertEqual(self.board.packet(child['id'])['parent']['id'], parent['id'])
        level = parent
        for _ in range(MAX_DEPTH):
            level = self.board.create({'title': f'Nested under {level["id"]}', 'parent_id': level['id']})
        with self.assertRaises(BoardError):
            self.board.create({'title': 'Too deep', 'parent_id': level['id']})

    def test_claim_hooks_follow_human_returns_once(self):
        defaults = {entry['event']: entry['prompt'] for entry in self.board.hook_prompts()}
        cases = (('to_review', 'claim_after_review_return', 'Check the invalid input case.'),
                 ('blocked', 'claim_after_unblock', ''),
                 ('done', 'claim_after_reopen', 'Check the new input format.'))
        for origin, event, comment in cases:
            with self.subTest(origin=origin):
                task = self.task(origin)
                if origin == 'to_review':
                    task = self.in_review(task)
                else:
                    task = self.action(task, origin, 'Earlier decision.')
                ready = self.action(task, 'todo', comment)
                ready = self.action(ready, 'comment', 'A separate comment after moving the task.')
                request = {'state': 'working', 'claim_key': 'a' * 32, 'version': ready['version']}
                with self.assertRaises(BoardError) as stale:
                    self.board.report_state(task['id'], {**request, 'version': task['version']}, with_hook=True)
                self.assertEqual(stale.exception.hook['event'], 'stale_task_version')
                claimed, hook = self.board.report_state(task['id'], request, with_hook=True)
                self.assertEqual(hook['event'], 'todo_to_in_progress')
                self.assertEqual(hook['follow_up'], {'event': event, 'prompt': defaults[event]})
                if comment:
                    self.assertEqual(claimed['handoff_comment']['body'], comment)
                    self.assertEqual(claimed['handoff_comment']['author'], 'human')
                else:
                    self.assertNotIn('handoff_comment', claimed)
                self.assertNotIn('queued_comment_id', claimed)
                same, repeated = self.board.report_state(task['id'], {**request, 'version': claimed['version']}, with_hook=True)
                self.assertIsNone(repeated)
                self.assertNotIn('handoff_comment', same)
                released = self.report(claimed, 'idle')
                _, again = self.board.report_state(task['id'], {**request, 'version': released['version']}, with_hook=True)
                self.assertNotIn('follow_up', again)

    def test_review_hook_only_when_subtasks_remain_open(self):
        parent = self.task('Parent')
        child = self.task('Child', parent_id=parent['id'])
        parent = self.report(self.board.detail(parent['id'])['task'], 'working')
        data = {'state': 'review', 'note': 'Ready.', 'claim_key': 'a' * 32}
        review, hook = self.board.report_state(parent['id'], {**data, 'version': parent['version']}, with_hook=True)
        self.assertEqual(hook['event'], 'in_progress_to_review')
        self.assertEqual(hook['follow_up']['event'], 'review_with_open_subtasks')
        self.action(child, 'done', 'Checked the result.')
        parent = self.report(self.action(review, 'todo', 'Include the child result.'), 'working')
        _, hook = self.board.report_state(parent['id'], {**data, 'version': parent['version']}, with_hook=True)
        self.assertEqual(hook['event'], 'in_progress_to_review')
        self.assertNotIn('follow_up', hook)

    def test_review_send_back_requires_comment(self):
        task = self.task()
        review = self.in_review(task, 'Needs a decision')
        self.assertEqual(review['human_actions'], ['blocked', 'done', 'todo'])
        with self.assertRaises(BoardError) as error:
            self.action(review, 'todo')
        self.assertEqual(error.exception.status, 409)
        self.assertIn('review comment', error.exception.args[0])
        requeued = self.action(review, 'todo', 'Needs a narrower goal.')
        self.assertEqual(requeued['status'], 'todo')

    def test_links_validate_dedupe_and_migrate(self):
        task = self.task('Linked', links=[
            {'kind': 'jira', 'url': 'https://acme.atlassian.net/browse/TEAM-12'},
            {'kind': 'mr', 'url': 'https://gitlab.com/group/app/-/merge_requests/7'},
            {'kind': 'confluence', 'url': 'https://acme.atlassian.net/wiki/spaces/TEAM/pages/9/Plan'},
            {'kind': 'jira', 'url': 'https://acme.atlassian.net/browse/TEAM-12'},  # duplicate
        ])
        self.assertEqual([link['kind'] for link in task['links']], ['jira', 'mr', 'confluence'])
        self.assertEqual(task['links'][2]['label'], 'Plan')
        for bad in [
            {'kind': 'jira', 'url': 'http://acme.example.com/browse/AB-1'},
            {'kind': 'jira', 'url': 'https://user:pw@example.com/AB-1'},
            {'kind': 'jira', 'url': 'https://example.com/a b'},
            {'kind': 'note', 'path': '../escape.md'},
            {'kind': 'calendar', 'url': 'https://example.com/x'},
        ]:
            with self.assertRaises(BoardError):
                self.board.add_link(task['id'], bad)
        self.assertEqual(len(self.board.detail(task['id'])['task']['links']), 3)
        # A duplicate through add_link is rejected:
        with self.assertRaises(BoardError) as error:
            self.board.add_link(task['id'], {'kind': 'mr', 'url': 'https://gitlab.com/group/app/-/merge_requests/7'})
        self.assertEqual(error.exception.status, 409)
        # Only the short label is indexed, never the full URL:
        self.assertEqual(self.board.search('TEAM-12')[0]['task_id'], task['id'])
        self.assertEqual(self.board.search('atlassian'), [])
        # A database from before links and notes existed still opens and upgrades.
        old = Path(self.path).with_name('old.sqlite3')
        legacy = sqlite3.connect(old)
        legacy.executescript(
            """create table tasks (
                id integer primary key, parent_id integer, title text not null, description text not null,
                priority text not null, status text not null, summary text not null default '', review text,
                version integer not null default 1, attempts integer not null default 0, next_run_at real not null,
                created_at text not null, updated_at text not null);"""
        )
        legacy.execute("insert into tasks(title, description, priority, status, next_run_at, created_at, updated_at)"
                       " values ('Legacy', 'd', 'normal', 'todo', 0, 't', 't')")
        legacy.executescript("""create table events (
            id integer primary key, task_id integer not null references tasks(id), author text not null,
            kind text not null, body text not null, created_at text not null);
            insert into tasks(id, title, description, priority, status, next_run_at, created_at, updated_at)
            values (2, 'Approved long ago', 'd', 'normal', 'done', 0, '2000-01-01T00:00:00.000+00:00', 't'),
                   (3, 'No approval event', 'd', 'normal', 'done', 0, '2000-01-01T00:00:00.000+00:00',
                    '2000-01-03T00:00:00.000+00:00');
            insert into events(task_id, author, kind, body, created_at)
            values (2, 'human', 'status', 'Approved and moved to DONE.', '2000-01-02T00:00:00.000+00:00'),
                   (2, 'human', 'comment', 'Recent comment', 't');""")
        legacy.close()
        board = Board(old)
        self.assertEqual([(task['id'], task['completed_at']) for task in board.archive(1)['tasks']],
                         [(3, '2000-01-03T00:00:00.000+00:00'), (2, '2000-01-02T00:00:00.000+00:00')])
        self.assertEqual(len(board.list()), 1)
        migrated = board.list()[0]
        self.assertEqual(migrated['links'], [])
        board.add_link(migrated['id'], {'kind': 'jira', 'url': 'https://acme.atlassian.net/browse/LEG-1'})
        self.assertEqual(board.list()[0]['links'][0]['kind'], 'jira')
        self.assertEqual(board.notes_list(migrated['id']), [])

    def test_notes_are_local_files_with_optimistic_revisions(self):
        task = self.task('Noted')
        task_id = task['id']
        body = '# Spec\n\n    Keep it local.\n'
        created = self.board.notes_write(task_id, {'body': body, 'revision': None}, 'spec.md')
        disk = self.path.with_name(f'{self.path.name}.notes') / str(task_id) / 'spec.md'
        self.assertEqual(disk.read_text(encoding='utf-8'), body)
        with self.assertRaises(BoardError) as error:
            self.board.notes_write(task_id, {'body': '', 'revision': None}, 'spec.md')
        self.assertEqual(error.exception.status, 409)
        first = created['revision']
        updated = self.board.notes_write(task_id, {'body': 'revised', 'revision': first}, 'spec.md')
        self.assertNotEqual(updated['revision'], first)
        self.assertEqual(self.board.notes_read(task_id, 'spec.md'), updated)
        disk.write_text('External edit', encoding='utf-8')
        for revision in (first, updated['revision']):
            with self.assertRaises(BoardError) as error:
                self.board.notes_write(task_id, {'body': 'stale', 'revision': revision}, 'spec.md')
            self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.board.notes_read(task_id, 'spec.md')['body'], 'External edit')
        for name in ('../other.md', 'UPPER.md'):
            with self.assertRaises(BoardError):
                self.board.notes_write(task_id, {'body': 'x', 'revision': None}, name)
        self.assertEqual(self.board.detail(task_id)['notes'], ['spec.md'])
        packet = self.board.packet(task_id, 'revised external keep')
        self.assertEqual(packet['notes'], ['spec.md'])
        self.assertNotIn('revised', encode(packet).decode())
        self.assertNotIn('External edit', encode(packet).decode())
        self.assertEqual(self.board.search('revised'), [])
        self.assertEqual(self.board.search('spec')[0]['task_id'], task_id)

    def test_note_files_are_scoped_to_task_and_database(self):
        task_id = self.task()['id']
        created = self.board.notes_write(task_id, {'body': 'one', 'revision': None}, 'scope.md')
        directory = self.path.with_name(f'{self.path.name}.notes') / str(task_id)
        (directory / 'alias.md').symlink_to(directory / 'scope.md')
        sibling = Board(self.path.with_name('different.sqlite3'))
        sibling_id = sibling.create({'title': 'Different board'})['id']
        self.assertEqual(sibling_id, task_id)
        self.assertEqual(sibling.detail(sibling_id)['notes'], [])
        for name, board in [('alias.md', self.board), ('scope.md', sibling)]:
            with self.assertRaises(BoardError):
                board.notes_read(task_id, name)
        with self.assertRaises(BoardError):
            self.board.notes_write(task_id, {'body': 'ignore', 'revision': created['revision']}, 'alias.md')
        self.assertEqual(self.board.notes_read(task_id, 'scope.md')['body'], 'one')

    def test_packet_stays_bounded_with_many_links(self):
        query = 'q' * 380
        links = [{'kind': 'jira', 'url': f'https://acme.atlassian.net/browse/T-{i}?{query}=x'} for i in range(8)]
        task = self.task('Swamped', description='🐈' * 2000, links=links)
        self.action(task, 'comment', 'Latest feedback: ' + 'a' * 3000)
        packet = self.board.packet(task['id'])
        self.assertLessEqual(len(encode(packet)), PACKET_BYTES)
        self.assertTrue(packet['links'])
        self.assertNotIn(query, encode(packet).decode())
        self.assertTrue(packet['task']['description'])

    def test_budget_fts_and_restart(self):
        task = self.task('Task', description='🐈' * 3000)
        other = self.task('Other')
        self.action(other, 'comment', 'unique cross-task secret')
        task = self.action(task, 'comment', 'zygote evidence recorded')
        for _ in range(12):
            task = self.action(task, 'comment', '\\' * 4000)
        task = self.action(task, 'comment', 'Read this newest decision first: ' + '🛰' * 3000)
        reopened = Board(self.path)
        packet = reopened.packet(task['id'], 'zygote other')
        self.assertLessEqual(len(encode(packet)), PACKET_BYTES)
        self.assertIn('newest decision', packet['recent'][0]['body'])
        self.assertTrue(any('zygote' in event['body'] for event in packet['related_history']))
        self.assertNotIn('cross-task secret', encode(packet).decode())
        hits = reopened.search('"zygote" OR ***')
        self.assertEqual(hits, [])  # Search treats operators as ordinary words.
        self.assertEqual(reopened.search('zygote')[0]['task_id'], task['id'])

    def test_tags_create_edit_and_seed(self):
        task = self.task(tags=['SFDC', 'sfdc', 'CDP'])
        self.assertEqual(task['tags'], ['cdp', 'sfdc'])
        self.assertEqual(self.board.list()[0]['tags'], ['cdp', 'sfdc'])
        for bad in (['ok'] * 7, ['!!!'], ['x' * 25], ['-dash'], 'nope'):
            with self.assertRaises(BoardError):
                self.task(tags=bad)
        tagged = self.board.set_tags(task['id'], {'tags': ['retl', 'c'] * 1})
        self.assertEqual(tagged['tags'], ['c', 'retl'])
        self.assertIn('Set tags: c, retl.', [event['body'] for event in self.board.detail(task['id'])['events']])
        self.assertEqual(self.board.set_tags(task['id'], {'tags': ['c', 'retl']})['version'], tagged['version'])
        self.assertEqual(self.board.set_tags(task['id'], {'tags': []})['tags'], [])
        # A leading [Area] title marker seeds a tag once on migration; prose in brackets does not.
        with self.board.connect(write=True) as db:
            db.execute("delete from settings where key = 'tags_seeded'")
            stamp = '2026-01-01T00:00:00.000+00:00'
            for title in ('[SFDC-rETL] Probe the seeder', '[CDP core ontology guide] Build the guide'):
                db.execute("""insert into tasks(title, description, priority, status, next_run_at, created_at, updated_at)
                              values (?, '', 'normal', 'todo', 0, ?, ?)""", (title, stamp, stamp))
        seeded = {task['title']: task['tags'] for task in Board(self.path).list()}
        self.assertEqual(seeded['[SFDC-rETL] Probe the seeder'], ['sfdc-retl'])
        self.assertEqual(seeded['[CDP core ontology guide] Build the guide'], [])

    def test_title_marker_migration_strips_leading_area(self):
        # One-time cleanup: the seeded tag carries the area label, so the title loses it.
        with self.board.connect(write=True) as db:
            db.execute("delete from settings where key in ('tags_seeded', 'titles_stripped')")
            stamp = '2026-01-01T00:00:00.000+00:00'
            for title in ('[SFDC] Reduce cluster start overhead', 'ADV-32656 [Monitoring] Deploy shadowing',
                          '[CDP core ontology guide] Keep prose markers', '[No tail]'):
                db.execute("""insert into tasks(title, description, priority, status, next_run_at, created_at, updated_at)
                              values (?, '', 'normal', 'todo', 0, ?, ?)""", (title, stamp, stamp))
        reopened = Board(self.path)
        tagged = {task['title']: task['tags'] for task in reopened.list()}
        self.assertEqual(tagged['Reduce cluster start overhead'], ['sfdc'])
        self.assertEqual(tagged['ADV-32656 Deploy shadowing'], ['monitoring'])
        self.assertIn('[CDP core ontology guide] Keep prose markers', tagged)
        self.assertIn('[No tail]', tagged)  # No title left after the marker: kept as-is.
        self.assertTrue(reopened.search('cluster start overhead'))  # FTS followed the rename.
        task = next(task for task in reopened.list() if task['title'] == 'Reduce cluster start overhead')
        self.assertIn('Moved the leading [SFDC] marker to tags.',
                      [event['body'] for event in reopened.detail(task['id'])['events']])

    def test_human_moves_waiting_tasks_to_review(self):
        # TODO and Blocked tasks can wait for the human in To review.
        for status, body in (('todo', ''), ('blocked', 'The owner is waiting on my review.')):
            task = self.task(f'Waiting on me from {status}')
            if status == 'blocked':
                task = self.action(task, 'blocked', 'External dependency.')
            self.assertIn('to_review', task['human_actions'])
            moved = self.action(task, 'to_review', body)
            self.assertEqual(moved['status'], 'to_review')
            self.assertIsNone(moved['review'])
            self.assertEqual(self.action(moved, 'todo', 'Back to TODO.')['status'], 'todo')

    def test_todo_can_finish_directly_with_a_comment(self):
        task = self.task('Finished it myself')
        with self.assertRaises(BoardError) as error:
            self.action(task, 'done')
        self.assertEqual(error.exception.status, 409)
        done = self.action(task, 'done', 'I fixed this by hand; no agent claim was made.')
        self.assertEqual(done['status'], 'done')
        self.assertIsNotNone(done['completed_at'])

    def test_human_edits_the_brief(self):
        task = self.task('Typo in the brief', description='Old text')
        edited = self.board.edit_brief(task['id'], {'title': 'Fixed title', 'description': 'New text',
                                                    'version': task['version']})
        self.assertEqual((edited['title'], edited['description']), ('Fixed title', 'New text'))
        self.assertEqual(edited['version'], task['version'] + 1)
        self.assertIn('Edited the title and brief.',
                      [event['body'] for event in self.board.detail(task['id'])['events']])
        with self.assertRaises(BoardError) as error:
            self.board.edit_brief(task['id'], {'title': 'Conflict', 'description': '', 'version': task['version']})
        self.assertEqual(error.exception.status, 409)
        with self.assertRaises(BoardError):
            self.board.edit_brief(task['id'], {'title': 'No version', 'description': ''})

    def test_demo_is_idempotent_and_starts_paused(self):
        seed(self.board)
        seed(self.board)
        self.assertEqual(len(self.board.list()), 8)
        worker = Worker(self.board, demo=True, poll_seconds=1)
        self.assertFalse(worker.snapshot()['enabled'])
        self.assertEqual(worker.snapshot()['state'], 'paused')

    def test_work_state_reports_and_claims(self):
        task = self.task('Independent work')
        claim_key = 'a' * 32

        def report(task, state, note='', key=claim_key):
            return self.board.report_state(task['id'], {'state': state, 'version': task['version'],
                                                         'claim_key': key, 'note': note})

        self.assertEqual(self.board.work_state()['todo'][0]['version'], task['version'])
        self.assertFalse(self.board.work_state()['todo'][0]['external_claim'])
        with self.assertRaises(BoardError):
            report(task, 'review', 'Cannot skip the claim.')
        working = report(task, 'working')
        self.assertEqual(report(working, 'working'), working)
        self.assertTrue(self.board.work_state()['in_progress'][0]['external_claim'])
        self.assertIsNone(self.board.claim_demo())
        for state in ('working', 'idle', 'review'):
            with self.assertRaises(BoardError) as error:
                report(working, state, 'This is not my task.', 'b' * 32)
            self.assertEqual(error.exception.status, 409)
        updated = self.action(working, 'comment', 'New instructions.')
        with self.assertRaises(BoardError) as error:
            report(working, 'idle')
        self.assertEqual(error.exception.status, 409)
        released = report(updated, 'idle', 'No longer working here.')
        self.assertEqual(released['status'], 'todo')
        self.assertFalse(self.board.work_state()['in_progress'])
        working = report(released, 'working', key='b' * 32)
        review = report(working, 'review', 'Fixture added; please check.', key='b' * 32)
        self.assertEqual(review['status'], 'to_review')
        self.assertEqual(review['review']['summary'], 'Fixture added; please check.')
        with self.assertRaises(BoardError):
            report(review, 'working', key='b' * 32)
        approved = self.action(review, 'done')
        with self.assertRaises(BoardError):
            report(approved, 'idle', key='b' * 32)
        history = [event['body'] for event in self.board.detail(task['id'])['events']]
        self.assertIn('Returned to TODO (agent report).', history)
        self.assertNotIn('This is not my task.', history)

    def test_config_parses_hook_prompts(self):
        hooks = parse_config('''# comment
hooks:
  create_todo: |
    First line.
    Second line.
  todo_to_in_progress: >
    Folded one
    folded two.

    New paragraph.
  brief_updated: "Quoted prompt"
  in_progress_to_todo: ''
''')
        self.assertEqual(hooks['create_todo'], 'First line.\nSecond line.')
        self.assertEqual(hooks['todo_to_in_progress'], 'Folded one folded two.\nNew paragraph.')
        self.assertEqual(hooks['brief_updated'], 'Quoted prompt')
        self.assertEqual(hooks['in_progress_to_todo'], '')
        self.assertEqual(parse_config('hooks:\n'), {})
        for bad in ('other: hooks\n', 'hooks:\n  unknown_event: |\n    x\n',
                    'hooks:\n  create_todo: |\n    x\n  create_todo: |\n    y\n',
                    'hooks:\n  create_todo:\n    unexpected\n', 'hooks:\n\tcreate_todo: x\n',
                    'hooks:\n  create_todo: "unclosed\n'):
            with self.assertRaises(ValueError, msg=bad):
                parse_config(bad)
        missing = Board(Path(self.path.parent) / 'other.sqlite3', config_path=Path(self.path.parent) / 'missing.yml')
        self.assertTrue(all(entry['default'] == '' for entry in missing.hook_prompts()))

    def test_hooks_follow_agent_updates_and_overrides(self):
        defaults = {entry['event']: entry for entry in self.board.hook_prompts()}
        self.assertEqual(list(defaults), list(HOOK_KEYS))
        self.assertTrue(all(entry['prompt'] and not entry['overridden'] for entry in defaults.values()))
        task, hook = self.board.create({'title': 'Hooked task'}, with_hook=True)
        self.assertEqual(hook, {'event': 'create_todo', 'prompt': defaults['create_todo']['prompt']})
        self.assertNotIn('hook', self.task())
        data = lambda state, **extra: {'state': state, 'version': task['version'], 'claim_key': 'a' * 32, **extra}
        task, hook = self.board.report_state(task['id'], data('working'), with_hook=True)
        self.assertEqual(hook['event'], 'todo_to_in_progress')
        task, hook = self.board.report_state(task['id'], data('working'), with_hook=True)
        self.assertIsNone(hook)
        rewritten = {'title': 'Clear title', 'description': 'Clear brief.', 'version': task['version'], 'claim_key': 'a' * 32}
        task, hook = self.board.update_brief(task['id'], rewritten, with_hook=True)
        self.assertEqual(hook['event'], 'brief_updated')
        task, hook = self.board.update_brief(task['id'], {**rewritten, 'version': task['version']}, with_hook=True)
        self.assertIsNone(hook)
        task, hook = self.board.report_state(task['id'], data('idle', version=task['version']), with_hook=True)
        self.assertEqual(hook['event'], 'in_progress_to_todo')
        task, hook = self.board.report_state(task['id'], data('working', version=task['version']), with_hook=True)
        task, hook = self.board.report_state(task['id'], data('review', version=task['version'], note='Done.'), with_hook=True)
        self.assertEqual(hook['event'], 'in_progress_to_review')

        saved = {entry['event']: entry for entry in self.board.set_hook_prompts(
            {'create_todo': 'Custom hook.', 'in_progress_to_review': ''})}
        self.assertEqual(saved['create_todo']['prompt'], 'Custom hook.')
        self.assertTrue(saved['create_todo']['overridden'])
        self.assertEqual(saved['in_progress_to_review']['prompt'], '')
        self.assertTrue(saved['in_progress_to_review']['overridden'])
        self.assertFalse(saved['brief_updated']['overridden'])
        self.assertEqual(self.board.create({'title': 'Again'}, with_hook=True)[1]['prompt'], 'Custom hook.')
        self.board.set_hook_prompts({'create_todo': saved['create_todo']['default'],
                                     'in_progress_to_review': saved['in_progress_to_review']['default']})
        restored = {entry['event']: entry for entry in self.board.hook_prompts()}
        self.assertTrue(all(not entry['overridden'] for entry in restored.values()))
        for bad in ({'unknown_event': 'x'}, {'create_todo': 1}, {'create_todo': 'x' * 4001}, ['create_todo']):
            with self.assertRaises(BoardError):
                self.board.set_hook_prompts(bad)

    def test_archive_uses_completion_time_and_preserves_context(self):
        old = self.task('Long finished')
        recent = self.task('Freshly done')
        cutoff = '2000-02-01T00:00:00.000+00:00'
        for expected in (old, recent):
            done = self.action(self.in_review(expected, 'Complete.'), 'done')
            self.assertIsNotNone(done['completed_at'])
        with self.board.connect(write=True) as db:
            db.execute('update tasks set completed_at = ? where id = ?', ('2000-01-31T23:59:59.999+00:00', old['id']))
            db.execute('update tasks set completed_at = ? where id = ?', (cutoff, recent['id']))
        updated = self.action(self.board.detail(old['id'])['task'], 'comment', 'Kept for reference.')
        with patch('board.archive_cutoff', return_value=cutoff):
            self.assertEqual([item['id'] for item in self.board.list()], [recent['id']])
            self.assertEqual([item['id'] for item in self.board.archive(1)['tasks']], [old['id']])
            self.assertEqual(self.board.search('Long finished')[0]['task_id'], old['id'])
            self.assertEqual(self.board.packet(old['id'])['task']['id'], old['id'])
            reopened = self.action(updated, 'todo', 'Needs another pass.')
            self.assertIsNone(reopened['completed_at'])
            self.assertIn(reopened['id'], {task['id'] for task in self.board.list()})
            self.assertEqual(self.board.archive(1)['total'], 0)


class DemoWorkerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.board = Board(self.directory / 'demo.sqlite3')
        seed(self.board)

    def test_live_worker_is_off_and_cannot_be_enabled(self):
        live = Board(self.directory / 'live.sqlite3')
        worker = Worker(live, poll_seconds=1)
        self.assertEqual(worker.snapshot(), {
            'mode': 'off', 'state': 'off', 'task_id': None, 'message': '',
            'enabled': False, 'poll_seconds': 1,
        })
        with self.assertRaises(BoardError) as error:
            worker.set_enabled(True)
        self.assertEqual(error.exception.status, 409)
        self.assertFalse(worker.run_one())
        self.assertEqual(live.list(), [])

    def test_pause_and_resume(self):
        worker = Worker(self.board, demo=True, poll_seconds=1)
        self.assertFalse(worker.run_one())
        self.assertEqual(worker.set_enabled(True)['state'], 'idle')
        self.assertTrue(Worker(self.board, demo=True, poll_seconds=1).snapshot()['enabled'])
        self.assertEqual(worker.set_enabled(False)['state'], 'paused')
        self.assertFalse(worker.run_one())

    def test_demo_hands_off_free_work_and_respects_external_claims(self):
        board = Board(self.directory / 'claims.sqlite3')
        claimed = board.create({'title': 'Taken by an agent', 'priority': 'high'})
        free = board.create({'title': 'Free for the demo', 'priority': 'high'})
        key = 'c' * 32
        claimed = board.report_state(claimed['id'], {'state': 'working', 'version': claimed['version'], 'claim_key': key})
        worker = Worker(board, demo=True, poll_seconds=1)
        worker.set_enabled(True)
        with patch('worker.time.sleep'):
            self.assertTrue(worker.run_one())
        self.assertEqual(worker.snapshot()['task_id'], free['id'])
        handed_off = board.detail(free['id'])['task']
        self.assertEqual(handed_off['status'], 'to_review')
        self.assertEqual(handed_off['review']['outcome'], 'demo')
        self.assertIn('No model ran', handed_off['review']['summary'])
        untouched = board.detail(claimed['id'])['task']
        self.assertEqual(untouched['status'], 'in_progress')
        self.assertEqual(untouched['version'], claimed['version'])
        self.assertEqual(board.work_state()['in_progress'], [{
            'id': claimed['id'], 'title': claimed['title'], 'status': 'in_progress',
            'version': claimed['version'], 'external_claim': 1,
        }])
        with patch('worker.time.sleep'):
            self.assertFalse(worker.run_one())
        self.assertEqual(worker.snapshot()['state'], 'idle')

    def test_pausing_mid_run_keeps_work_unclaimed_until_resume(self):
        board = Board(self.directory / 'pause.sqlite3')
        task = board.create({'title': 'Pause me'})
        worker = Worker(board, demo=True, poll_seconds=1)
        worker.set_enabled(True)
        with patch('worker.time.sleep', side_effect=lambda _seconds: worker.set_enabled(False)):
            self.assertTrue(worker.run_one())
        self.assertEqual(worker.snapshot()['state'], 'paused')
        paused = board.detail(task['id'])['task']
        self.assertEqual(paused['status'], 'in_progress')
        self.assertFalse(board.work_state()['in_progress'][0]['external_claim'])
        self.assertFalse(worker.run_one())
        worker.set_enabled(True)
        with patch('worker.time.sleep'):
            self.assertTrue(worker.run_one())
        finished = board.detail(task['id'])['task']
        self.assertEqual(finished['status'], 'to_review')
        self.assertEqual(finished['review']['outcome'], 'demo')

    def test_demo_does_not_settle_after_a_human_decision(self):
        board = Board(self.directory / 'cancel.sqlite3')
        task = board.create({'title': 'Blocked mid-run'})
        worker = Worker(board, demo=True, poll_seconds=1)
        worker.set_enabled(True)
        blocked = {}

        def block(_seconds):
            current = board.detail(task['id'])['task']
            blocked.update(board.act(current['id'], {'action': 'blocked', 'version': current['version'], 'body': ''}))

        with patch('worker.time.sleep', side_effect=block):
            self.assertTrue(worker.run_one())
        after = board.detail(task['id'])['task']
        self.assertEqual(after['status'], 'blocked')
        self.assertIsNone(after['review'])
        self.assertEqual(after['version'], blocked['version'])


class HttpTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.board = Board(Path(directory.name) / 'board.sqlite3')
        self.server = Server(0, self.board, Worker(self.board), False)
        start_server(self, self.server)

    def request(self, method, route, body=None, headers=None):
        return request_json(self.server.server_port, method, route, body, headers)

    def test_loopback_and_human_api(self):
        status, data = self.request('POST', '/api/tasks', {'title': 'Teach FTS'})
        self.assertEqual(status, 201)
        task = data['task']
        self.assertEqual(self.request('GET', '/api/board')[1]['tasks'], [task])
        self.assertIn('work_state', self.request('GET', '/api/board')[1])
        self.assertIn('work_state', self.request('GET', '/api/tasks')[1])
        self.assertIn('work_state', self.request('GET', f"/api/tasks/{task['id']}/context")[1])
        briefs = self.request('GET', '/api/tasks')[1]
        self.assertEqual({key: briefs[key] for key in ('tasks', 'has_more')}, {'tasks': [{'id': task['id'], 'title': task['title'], 'status': 'todo', 'priority': 'normal', 'parent_id': None}], 'has_more': False})
        page = self.request('GET', '/api/archive')[1]
        self.assertEqual(page['retention_days'], 30)
        self.assertEqual(page['tasks'], [])
        self.assertEqual(page['work_state']['todo'][0]['id'], task['id'])
        self.assertEqual(self.request('GET', f"/api/tasks/{task['id']}")[1]['task']['id'], task['id'])
        self.assertEqual(self.request('GET', '/api/board')[1]['tasks'], [task])
        self.assertEqual(self.request('GET', f"/api/tasks/{task['id']}/context")[1]['task']['id'], task['id'])
        status, result = self.request('POST', f"/api/tasks/{task['id']}/action", {
            'action': 'blocked', 'version': task['version'], 'body': 'Need a reviewer.',
        })
        self.assertEqual(status, 200)
        self.assertEqual(result['task']['status'], 'blocked')
        self.assertEqual(self.request('GET', '/api/search?q=reviewer')[1]['results'][0]['task_id'], task['id'])

    def test_activity_reads_persisted_events_across_tasks(self):
        first = self.board.create({'title': 'First task'})
        second = self.board.create({'title': 'Second task'})
        self.board.act(first['id'], {'action': 'comment', 'version': first['version'], 'body': 'Decision recorded.'})
        status, result = self.request('GET', '/api/activity?limit=2')
        self.assertEqual(status, 200)
        events = result['events']
        self.assertEqual([event['task_id'] for event in events], [first['id'], second['id']])
        self.assertEqual(events[0]['body'], 'Decision recorded.')
        self.assertEqual(Board(self.board.path).activity(2), events)
        self.assertEqual(self.request('GET', '/api/activity?limit=101')[0], 400)

    def test_agent_links_require_current_claim_and_record_agent_activity(self):
        task = self.board.create({'title': 'Link work'})
        key = 'a' * 32
        task = self.board.report_state(task['id'], {'state': 'working', 'version': task['version'], 'claim_key': key})
        route = f"/api/tasks/{task['id']}/links"
        link = {'kind': 'jira', 'url': 'https://example.com/browse/EX-1', 'version': task['version'], 'claim_key': key}
        headers = {'Origin': f'http://127.0.0.1:{self.server.server_port}'}
        self.assertEqual(self.request('POST', route, link, headers)[0], 403)
        self.assertEqual(self.request('POST', route, {**link, 'claim_key': 'b' * 32})[0], 409)
        status, result = self.request('POST', route, link)
        self.assertEqual(status, 200)
        self.assertEqual(result['task']['version'], task['version'] + 1)
        self.assertEqual(result['task']['links'][0]['url'], link['url'])
        self.assertEqual(self.request('POST', route, link)[0], 409)
        self.assertEqual(self.board.activity(1)[0]['author'], 'agent')
        self.assertEqual(self.request('POST', route, {'kind': 'jira', 'url': 'https://example.com/browse/EX-2'}, headers)[0], 200)
        self.assertEqual(self.board.activity(1)[0]['author'], 'human')

    def test_board_page_serves_the_web_app(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        self.addCleanup(conn.close)
        conn.request('GET', '/board')
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader('Content-Type'), 'text/html; charset=utf-8')
        self.assertIn(b'id="view-board"', response.read())

    def test_live_board_has_no_worker_controls(self):
        worker = self.request('GET', '/api/board')[1]['worker']
        self.assertEqual((worker['mode'], worker['state'], worker['enabled']), ('off', 'off', False))
        status, denied = self.request('POST', '/api/worker', {'enabled': True})
        self.assertEqual(status, 409)
        self.assertIn('sample board', denied['error'])
        self.assertEqual(self.request('GET', '/api/board')[1]['worker']['enabled'], False)

    def test_agent_report_conflict_includes_fresh_state(self):
        task = self.request('POST', '/api/tasks', {'title': 'External'})[1]['task']
        before = self.request('GET', '/api/board')[1]
        self.assertEqual(before['work_state']['todo'][0]['external_claim'], 0)
        route = f"/api/tasks/{task['id']}/state"
        data = {'state': 'working', 'version': task['version'], 'claim_key': 'f' * 32}
        status, denied = self.request('POST', route, data, {'Origin': f'http://127.0.0.1:{self.server.server_port}'})
        self.assertEqual(status, 403)
        self.assertNotIn('work_state', denied)
        status, claimed = self.request('POST', route, data)
        self.assertEqual(status, 200)
        state = claimed['work_state']
        self.assertEqual(state['in_progress'][0]['version'], claimed['task']['version'])
        self.assertEqual(state['in_progress'][0]['external_claim'], 1)
        self.assertFalse(state['todo'])
        self.assertNotIn(data['claim_key'], json.dumps(claimed))
        error, payload = self.request('POST', route, {**data, 'state': 'idle'})
        self.assertEqual(error, 409)
        self.assertEqual(payload['work_state'], state)

    def test_office_map_is_shared_with_the_ui(self):
        status, data = self.request('GET', '/api/office-map')
        self.assertEqual(status, 200)
        floor = data['map']
        self.assertEqual(self.request('GET', '/api/board')[1]['office_map'], floor)
        self.assertEqual(set(floor['zones']), {'todo', 'in_progress', 'to_review', 'blocked'})
        self.assertEqual(floor['off_floor_statuses'], ['done'])
        open_office = floor['zones']['in_progress']
        queue = floor['zones']['to_review']
        self.assertLessEqual(open_office['x'], queue['x'])
        self.assertLessEqual(open_office['y'], queue['y'])
        self.assertLessEqual(queue['x'] + queue['w'], open_office['x'] + open_office['w'])
        self.assertLessEqual(queue['y'] + queue['h'], open_office['y'] + open_office['h'])
        order = floor['hit_test_order']
        self.assertLess(order.index('to_review'), order.index('in_progress'))

    def test_tags_endpoint_and_review_move(self):
        task = self.request('POST', '/api/tasks', {'title': 'Tagged', 'tags': ['cdp', 'SFDC retl']})[1]['task']
        self.assertEqual(task['tags'], ['cdp', 'sfdc-retl'])
        status, data = self.request('POST', f"/api/tasks/{task['id']}/tags", {'tags': ['SFDC', 'retl']})
        self.assertEqual(status, 200)
        self.assertEqual(data['task']['tags'], ['retl', 'sfdc'])
        self.assertEqual(self.request('POST', f"/api/tasks/{task['id']}/tags", {'tags': ['!']})[0], 400)
        self.assertEqual(self.request('POST', f"/api/tasks/{task['id']}/tags", {'extra': 1})[0], 400)
        version = data['task']['version']
        status, moved = self.request('POST', f"/api/tasks/{task['id']}/action",
                                     {'action': 'to_review', 'version': version})
        self.assertEqual((status, moved['task']['status']), (200, 'to_review'))
        self.assertEqual(self.request('POST', f"/api/tasks/{task['id']}/tags", {'tags': []})[1]['task']['tags'], [])

    def test_browser_brief_edit_and_skill_command(self):
        data = self.request('GET', '/api/board')[1]
        self.assertEqual(data['api_base'], f'http://127.0.0.1:{self.server.server_port}')
        skill = str(Path(__file__).resolve().with_name('skills') / 'task-swarmer' / 'SKILL.md')
        command = data['skill_command']
        self.assertTrue(command.startswith('mkdir -p .claude/skills/task-swarmer && sed '))
        self.assertIn(f'http://127.0.0.1:{self.server.server_port}', command)
        self.assertIn(skill, command)
        self.assertTrue(command.endswith('.claude/skills/task-swarmer/SKILL.md'))
        self.assertNotIn('$PWD', command)
        self.assertNotIn('mcp', command.lower())
        self.assertTrue(Path(skill).read_text(encoding='utf-8').startswith('---\nname: task-swarmer\n'))
        task = self.request('POST', '/api/tasks', {'title': 'Editable'})[1]['task']
        headers = {'Sec-Fetch-Site': 'same-origin', 'Origin': f'http://127.0.0.1:{self.server.server_port}'}
        status, edited = self.request('POST', f"/api/tasks/{task['id']}/brief",
                                      {'title': 'Renamed by hand', 'description': 'Fixed the typo.',
                                       'version': task['version']}, headers)
        self.assertEqual((status, edited['task']['title']), (200, 'Renamed by hand'))
        stale = self.request('POST', f"/api/tasks/{task['id']}/brief",
                             {'title': 'Conflict', 'description': '', 'version': task['version']}, headers)
        self.assertEqual(stale[0], 409)

    def test_hooks_api_and_agent_response_hooks(self):
        status, data = self.request('GET', '/api/hooks')
        self.assertEqual(status, 200)
        entries = {entry['event']: entry for entry in data['hooks']}
        self.assertEqual(list(entries), list(HOOK_KEYS))
        self.assertTrue(entries['create_todo']['prompt'])
        status, saved = self.request('POST', '/api/hooks', {'hooks': {'create_todo': 'Custom API hook.'}})
        self.assertEqual(status, 200)
        entries = {entry['event']: entry for entry in saved['hooks']}
        self.assertEqual(entries['create_todo']['prompt'], 'Custom API hook.')
        self.assertTrue(entries['create_todo']['overridden'])
        self.assertTrue(entries['todo_to_in_progress']['prompt'])
        for bad in ({'hooks': {'unknown': 'x'}}, {'hooks': ['x']}, {'create_todo': 'x'}, {'hooks': {'create_todo': 3}}):
            self.assertEqual(self.request('POST', '/api/hooks', bad)[0], 400)

        status, created = self.request('POST', '/api/tasks', {'title': 'Human task'})
        self.assertEqual(status, 201)
        self.assertNotIn('hook', created)
        task = created['task']
        headers = {'Sec-Fetch-Site': 'same-origin', 'Origin': f'http://127.0.0.1:{self.server.server_port}'}
        edited = self.request('POST', f"/api/tasks/{task['id']}/brief",
                              {'title': 'Human edit', 'description': '', 'version': task['version']}, headers)[1]
        self.assertNotIn('hook', edited)

        route = f"/api/tasks/{task['id']}/state"
        working = {'state': 'working', 'version': edited['task']['version'], 'claim_key': 'a' * 32}
        status, claimed = self.request('POST', route, working)
        self.assertEqual(status, 200)
        self.assertEqual(claimed['hook'], {'event': 'todo_to_in_progress', 'prompt': entries['todo_to_in_progress']['prompt']})
        again = self.request('POST', route, {**working, 'version': claimed['task']['version']})[1]
        self.assertNotIn('hook', again)
        version = again['task']['version']
        rewritten = self.request('POST', f"/api/tasks/{task['id']}/brief",
                                 {'title': 'Agent title', 'description': 'Agent brief.', 'version': version,
                                  'claim_key': 'a' * 32})[1]
        self.assertEqual(rewritten['hook']['event'], 'brief_updated')
        version = rewritten['task']['version']
        reviewed = self.request('POST', route, {'state': 'review', 'version': version, 'claim_key': 'a' * 32,
                                                'note': 'Ready.'})[1]
        self.assertEqual(reviewed['hook']['event'], 'in_progress_to_review')

        self.request('POST', '/api/hooks', {'hooks': {'in_progress_to_review': ''}})
        other = self.request('POST', '/api/tasks', {'title': 'Second task'})[1]['task']
        claimed = self.request('POST', f"/api/tasks/{other['id']}/state",
                               {'state': 'working', 'version': other['version'], 'claim_key': 'b' * 32})[1]
        reviewed = self.request('POST', f"/api/tasks/{other['id']}/state",
                                {'state': 'review', 'version': claimed['task']['version'], 'claim_key': 'b' * 32,
                                 'note': 'Ready.'})[1]
        self.assertNotIn('hook', reviewed)

    def test_settings_can_save_all_prompts_at_the_unicode_limit(self):
        prompt = '🌱' * HOOK_PROMPT_LIMIT
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        self.addCleanup(conn.close)
        body = json.dumps({'hooks': dict.fromkeys(HOOK_KEYS, prompt)}, ensure_ascii=True).encode('ascii')
        conn.request('POST', '/api/hooks', body, {'Content-Type': 'application/json'})
        with conn.getresponse() as response:
            self.assertEqual(response.status, 200)
            saved = json.loads(response.read())['hooks']
        self.assertEqual({row['event']: row['prompt'] for row in saved}, dict.fromkeys(HOOK_KEYS, prompt))

    def test_agent_task_creation_is_loopback_json_only(self):
        headers = {'Sec-Fetch-Site': 'same-origin', 'Origin': f'http://127.0.0.1:{self.server.server_port}'}
        status, denied = self.request('POST', '/api/agent/tasks', {'title': 'From a browser'}, headers)
        self.assertEqual(status, 403)
        self.assertIn('local agents', denied['error'])
        status, error = self.request('POST', '/api/agent/tasks', {'title': 'Bad fields', 'parent_id': 1})
        self.assertEqual(status, 400)
        self.assertIn('task fields', error['error'])
        status, created = self.request('POST', '/api/agent/tasks',
                                       {'title': 'Agent intake task', 'description': 'Goal: check intake.',
                                        'priority': 'low', 'claim_key': 'a' * 32})
        self.assertEqual(status, 400)
        status, created = self.request('POST', '/api/agent/tasks',
                                       {'title': 'Agent intake task', 'description': 'Goal: check intake.',
                                        'priority': 'low'})
        self.assertEqual(status, 201)
        task = created['task']
        self.assertEqual((task['status'], task['priority'], task['parent_id']), ('todo', 'low', None))
        self.assertIn('hook', created)
        self.assertIn('intake_guidance', created)
        self.assertNotIn('hook', self.request('POST', '/api/tasks', {'title': 'Human task'})[1])

    def test_agent_comment_needs_an_owned_current_claim(self):
        task = self.request('POST', '/api/tasks', {'title': 'Feedback loop'})[1]['task']
        route = f"/api/tasks/{task['id']}"
        key = 'a' * 32
        data = {'version': task['version'], 'claim_key': key, 'comment': 'The importer path is covered.'}
        self.assertEqual(self.request('POST', f'{route}/comment', data)[0], 409)
        claimed = self.request('POST', f'{route}/state', {'version': task['version'], 'claim_key': key,
                                                         'state': 'working'})[1]['task']
        headers = {'Sec-Fetch-Site': 'same-origin', 'Origin': f'http://127.0.0.1:{self.server.server_port}'}
        current = {**data, 'version': claimed['version']}
        self.assertEqual(self.request('POST', f'{route}/comment', current, headers)[0], 403)
        status, stale = self.request('POST', f'{route}/comment', data)
        self.assertEqual(status, 409)
        self.assertEqual(stale['hook']['event'], 'stale_task_version')
        status, foreign = self.request('POST', f'{route}/comment', {**current, 'claim_key': 'b' * 32})
        self.assertEqual(status, 409)
        self.assertNotIn('hook', foreign)
        status, commented = self.request('POST', f'{route}/comment', current)
        self.assertEqual(status, 200)
        self.assertEqual(commented['task']['version'], claimed['version'] + 1)
        self.assertEqual(commented['task']['status'], 'in_progress')
        events = self.request('GET', route)[1]['events']
        comments = [(event['author'], event['body']) for event in events if event['kind'] == 'comment']
        self.assertEqual(comments, [('agent', current['comment'])])
        self.assertNotIn(key, json.dumps(commented))

    def test_agent_handoff_comment_follows_the_task(self):
        created = self.request('POST', '/api/agent/tasks',
                               {'title': 'Commented intake', 'description': 'Goal: carry the comment.',
                                'comment': 'The user asked for this in chat.'})[1]
        task = created['task']
        self.assertEqual(task['handoff_comment']['kind'], 'comment')
        self.assertEqual(task['handoff_comment']['body'], 'The user asked for this in chat.')
        self.assertEqual(task['handoff_comment']['author'], 'agent')
        self.assertIn('hook', created)
        route = f"/api/tasks/{task['id']}/state"

        def report(state, version, **extra):
            return self.request('POST', route, {'state': state, 'version': version, 'claim_key': 'a' * 32, **extra})[1]

        claimed = report('working', task['version'])
        self.assertEqual(claimed['task']['handoff_comment']['body'], 'The user asked for this in chat.')
        released = report('idle', claimed['task']['version'], note='Pausing.', comment='Waiting on credentials.')
        self.assertEqual(released['task']['handoff_comment']['body'], 'Waiting on credentials.')
        returned = released['task']
        self.assertEqual(returned['status'], 'todo')
        next_claim = report('working', returned['version'])
        self.assertEqual(next_claim['task']['handoff_comment']['body'], 'Waiting on credentials.')
        handed = report('review', next_claim['task']['version'], note='Ready.',
                        comment='Checks and evidence are in the summary.')
        self.assertEqual(handed['task']['handoff_comment']['body'], 'Checks and evidence are in the summary.')
        self.assertEqual(handed['task']['status'], 'to_review')
        self.assertEqual(self.request('POST', route, {'state': 'working', 'version': handed['task']['version'],
                                                      'claim_key': 'a' * 32, 'comment': 'No comments on claims'})[0], 400)
        self.assertNotIn('a' * 32, json.dumps(handed))

    def test_rejects_untrusted_browser_and_bad_inputs(self):
        for headers in ({'Origin': 'https://outside.invalid'}, {'Host': 'outside.invalid'}, {'Sec-Fetch-Site': 'cross-site'}):
            self.assertEqual(self.request('POST', '/api/tasks', {'title': 'injected'}, headers)[0], 403)
        self.assertEqual(self.request('POST', '/api/tasks', {'title': 'bad', 'parent_id': True})[0], 400)
        self.assertEqual(self.request('POST', '/api/tasks', {'title': 'bad\0'})[0], 400)
        self.assertEqual(self.request('GET', '/api/tasks/9007199254740992')[0], 400)
        self.assertEqual(self.board.list(), [])


class DemoHttpTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.board = Board(Path(directory.name) / 'demo.sqlite3')
        seed(self.board)
        self.server = Server(0, self.board, Worker(self.board, demo=True, poll_seconds=1), True)
        start_server(self, self.server)

    def request(self, method, route, body=None):
        return request_json(self.server.server_port, method, route, body)

    def test_demo_controls_start_paused_and_toggle(self):
        status, data = self.request('GET', '/api/board')
        self.assertEqual(status, 200)
        self.assertTrue(data['demo_data'])
        self.assertEqual(len(data['tasks']), 8)
        self.assertEqual((data['worker']['mode'], data['worker']['state'], data['worker']['enabled']), ('demo', 'paused', False))
        status, data = self.request('POST', '/api/worker', {'enabled': True})
        self.assertEqual(status, 200)
        self.assertEqual((data['worker']['state'], data['worker']['enabled']), ('idle', True))
        status, data = self.request('POST', '/api/worker', {'enabled': False})
        self.assertEqual(status, 200)
        self.assertEqual((data['worker']['state'], data['worker']['enabled']), ('paused', False))
        self.assertEqual(self.request('POST', '/api/worker', {'enabled': 'yes'})[0], 400)


if __name__ == '__main__':
    unittest.main()
