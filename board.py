import json
import os
import re
import sqlite3
import stat
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4


STATUSES = ('todo', 'in_progress', 'to_review', 'blocked', 'done')
PRIORITIES = ('high', 'normal', 'low')
HUMAN_ACTIONS = {
    'todo': {'blocked', 'to_review', 'done'},
    'in_progress': {'blocked'},
    'to_review': {'todo', 'blocked', 'done'},
    'blocked': {'todo', 'to_review'},
    'done': {'todo'},
}
PACKET_BYTES = 12_000
MAX_DEPTH = 3
MAX_LINKS = 8
COMMENT_LIMIT = 4000
HANDOFF_COMMENT_LIMIT = 1200
NOTE_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}\.md')
NOTE_LIMIT = 16
NOTE_BYTES = 16_384
MAX_TAGS = 6
TAG_LENGTH = 24
TAG = re.compile(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?')
TITLE_AREA = re.compile(r'^([A-Z][A-Z0-9]*-\d+\s+)?\[([A-Za-z0-9_-]{1,24})\]\s+')
ARCHIVE_DAYS = 30
ARCHIVE_PAGE_SIZE = 50
ARCHIVED = "t.status = 'done' and t.completed_at < ?"
ON_BOARD = "(t.status != 'done' or t.completed_at is null or t.completed_at >= ?)"
INTAKE_GUIDANCE = ('Is anything vague or missing? If yes, ask sharp follow-up questions to fill the gaps, '
                   'then rewrite the title and brief (goal, requirements, output). '
                   'If clear, skip the questions and confirm')
HOOK_EVENTS = (
    ('create_todo', 'New task in TODO', 'An agent created a task or subtask in TODO.'),
    ('todo_to_in_progress', 'TODO to In progress', 'An agent claimed a TODO task by reporting working.'),
    ('in_progress_to_review', 'In progress to To review', 'An agent handed off work by reporting review.'),
    ('in_progress_to_todo', 'Agent releases its claim', 'The agent that owns the claim reports idle to return unfinished work to TODO.'),
    ('brief_updated', 'Brief rewritten', 'An agent rewrote the title and brief.'),
    ('claim_after_review_return', 'Claim after review feedback', 'An agent claimed a task you returned from To review to TODO.'),
    ('claim_after_unblock', 'Claim after unblock', 'An agent claimed a task you moved from Blocked to TODO.'),
    ('claim_after_reopen', 'Claim after reopening', 'An agent claimed a task you reopened from Done.'),
    ('review_with_open_subtasks', 'Review with unfinished subtasks', 'An agent sent a parent task to review while at least one subtask was not Done.'),
    ('stale_task_version', 'Task changed before update', 'An agent update failed because its task or parent version was out of date.'),
)
CLAIM_FOLLOW_UPS = {
    'to_review': 'claim_after_review_return',
    'blocked': 'claim_after_unblock',
    'done': 'claim_after_reopen',
}
HOOK_KEYS = tuple(key for key, _, _ in HOOK_EVENTS)
HOOK_PROMPT_LIMIT = 4000
HOOKS_SETTING = 'hook_prompts'
CONFIG_PATH = Path(__file__).resolve().with_name('config.yml')

SCHEMA = """
create table if not exists tasks (
    id integer primary key,
    parent_id integer references tasks(id),
    title text not null,
    description text not null,
    priority text not null check (priority in ('high', 'normal', 'low')),
    status text not null check (status in ('todo', 'in_progress', 'to_review', 'blocked', 'done')),
    queued_from text,
    queued_comment_id integer,
    summary text not null default '',
    review text,
    links text not null default '[]',
    version integer not null default 1,
    attempts integer not null default 0,
    next_run_at real not null,
    created_at text not null,
    updated_at text not null
);
create table if not exists events (
    id integer primary key,
    task_id integer not null references tasks(id),
    author text not null check (author in ('human', 'agent', 'system')),
    kind text not null,
    body text not null,
    created_at text not null
);
create table if not exists settings (key text primary key, value text not null);
create table if not exists agent_claims (
    task_id integer primary key references tasks(id),
    claim_key text not null
);
create table if not exists tags (
    task_id integer not null references tasks(id) on delete cascade,
    tag text not null,
    primary key (task_id, tag)
);
create index if not exists task_parent on tasks(parent_id);
create index if not exists task_queue on tasks(status, next_run_at);
create index if not exists event_task on events(task_id, id);
create virtual table if not exists task_fts using fts5(title, description, summary, content='tasks', content_rowid='id');
create virtual table if not exists event_fts using fts5(body, content='events', content_rowid='id');
create trigger if not exists tasks_insert after insert on tasks begin
    insert into task_fts(rowid, title, description, summary) values(new.id, new.title, new.description, new.summary);
end;
create trigger if not exists tasks_update after update of title, description, summary on tasks
when old.title != new.title or old.description != new.description or old.summary != new.summary begin
    insert into task_fts(task_fts, rowid, title, description, summary)
    values('delete', old.id, old.title, old.description, old.summary);
    insert into task_fts(rowid, title, description, summary) values(new.id, new.title, new.description, new.summary);
end;
create trigger if not exists events_insert after insert on events begin
    insert into event_fts(rowid, body) values(new.id, new.body);
end;
"""

TASK_COLUMNS = """
    t.*,
    (select count(*) from events where task_id = t.id and kind = 'comment') as comment_count,
    (select count(*) from tasks where parent_id = t.id) as subtask_count,
    (select count(*) from tasks where parent_id = t.id and status = 'done') as subtasks_done,
    (select group_concat(tag, ',') from tags where task_id = t.id) as tags
"""


class BoardError(Exception):
    def __init__(self, message, status=400, *, hook=None):
        super().__init__(message)
        self.status = status
        self.hook = hook


def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def archive_cutoff():
    return (datetime.now(timezone.utc) - timedelta(days=ARCHIVE_DAYS)).isoformat(timespec='milliseconds')


def text(value, label, limit, required=False):
    if not isinstance(value, str):
        raise BoardError(f'{label} must be text.')
    value = value.strip()
    if (required and not value) or len(value) > limit:
        rule = f'1 to {limit}' if required else f'at most {limit}'
        raise BoardError(f'{label} must contain {rule} characters.')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise BoardError(f'{label} contains invalid Unicode.') from exc
    if any(ord(char) < 32 and char not in '\t\n\r' for char in value):
        raise BoardError(f'{label} contains an unsupported control character.')
    return value


def identifier(value, label):
    if type(value) is not int or not 0 < value <= 2**53 - 1:
        raise BoardError(f'{label} must be a positive integer.')
    return value


def link_input(value):
    if not isinstance(value, dict):
        raise BoardError('Each link must be an object.')
    kind = value.get('kind')
    if kind not in ('jira', 'mr', 'confluence'):
        raise BoardError('Choose Jira, merge request, or Confluence.')
    raw = text(value.get('url'), 'Link URL', 500, required=True)
    try:
        parsed = urlsplit(raw)
        port = parsed.port
        valid = parsed.scheme == 'https' and parsed.hostname and parsed.username is None and port != 0
    except ValueError:
        valid = False
    if not valid or re.search(r'[\s\\]', raw):
        raise BoardError('Use an HTTPS link without spaces or embedded credentials.')
    label = parsed.path.rstrip('/').rsplit('/', 1)[-1] or parsed.hostname
    return {'kind': kind, 'url': raw, 'label': label[:60]}


def link_key(link):
    return (link['kind'], link['url'])


def links_input(value):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_LINKS:
        raise BoardError(f'Provide at most {MAX_LINKS} links per task.')
    links = [link_input(item) for item in value]
    return list({link_key(link): link for link in links}.values())


def task_input(data):
    if not isinstance(data, dict):
        raise BoardError('Task data must be an object.')
    priority = data.get('priority', 'normal')
    if priority not in PRIORITIES:
        raise BoardError('Priority must be high, normal, or low.')
    return (
        text(data.get('title'), 'Title', 120, required=True),
        text(data.get('description', ''), 'Description', 4000),
        priority,
    )


def tags_input(value):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_TAGS:
        raise BoardError(f'Provide at most {MAX_TAGS} tags per task.')
    tags = list(dict.fromkeys(tag_input(item) for item in value))
    return sorted(tags)


def tag_input(value):
    tag = re.sub(r'[^a-z0-9-]', '', re.sub(r'[ _]+', '-', value.strip().casefold())) if isinstance(value, str) else ''
    if not tag or len(tag) > 24 or not TAG.fullmatch(tag):
        raise BoardError('Tags use 1 to 24 lowercase letters, digits, or dashes.')
    return tag


def title_tag(title):
    """Derive a seed tag from a leading [Area] marker in a task title."""
    match = re.search(r'\[([^\[\]]{1,32})\]', title)
    if not match:
        return None
    tokens = re.split(r'[ _-]+', match[1].strip())
    if not 1 <= len(tokens) <= 3 or not all(re.fullmatch(r'[A-Za-z0-9]+', token) for token in tokens):
        return None
    return '-'.join(tokens).casefold()[:24]


def match_terms(value, separator=' AND ', limit=8):
    words = list(dict.fromkeys(re.findall(r'[^\W_]+', value.casefold())))[:limit]
    return separator.join(f'"{word[:64]}"' for word in words)


def compact(value, max_bytes):
    encoded = value.encode('utf-8')
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes - 3].decode('utf-8', errors='ignore') + '…'


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def public_task(row):
    if row is None:
        return None
    task = dict(row)
    for key in ('attempts', 'next_run_at', 'queued_from', 'queued_comment_id'):
        del task[key]
    task['review'] = json.loads(task['review']) if task['review'] else None
    try:
        task['links'] = json.loads(task.get('links') or '[]')
    except (TypeError, ValueError):
        task['links'] = []
    task['links'] = [link for link in task['links'] if 'url' in link] if isinstance(task['links'], list) else []
    task['tags'] = [tag for tag in str(task.get('tags') or '').split(',') if tag]
    task['human_actions'] = sorted(HUMAN_ACTIONS.get(task['status'], ()))
    return task


class Board:
    def __init__(self, path, config_path=None):
        self.path = path
        self.hook_defaults = load_config(CONFIG_PATH if config_path is None else config_path)
        with self.connect(transaction=False) as db:
            db.execute('pragma journal_mode = wal')
            db.executescript(SCHEMA)
        with self.connect(write=True) as db:
            columns = {row[1] for row in db.execute('pragma table_info(tasks)')}
            if 'links' not in columns:
                db.execute("alter table tasks add column links text not null default '[]'")
            if 'queued_from' not in columns:
                db.execute('alter table tasks add column queued_from text')
            if 'queued_comment_id' not in columns:
                db.execute('alter table tasks add column queued_comment_id integer')
            if 'completed_at' not in columns:
                db.execute('alter table tasks add column completed_at text')
                db.execute("""update tasks set completed_at = coalesce((
                    select e.created_at from events e where e.task_id = tasks.id
                    and e.author = 'human' and e.kind = 'status'
                    and e.body in ('Moved to DONE.', 'Approved and moved to DONE.')
                    order by e.id desc limit 1), updated_at) where status = 'done'""")
            db.execute("create index if not exists task_archive on tasks(completed_at, id) where status = 'done'")
            if not db.execute("select 1 from settings where key = 'tags_seeded'").fetchone():
                # Seed tags once from the leading [Area] marker in each title.
                rows = db.execute('select id, title from tasks').fetchall()
                for row in rows:
                    tag = title_tag(row['title'])
                    if tag:
                        db.execute('insert or ignore into tags values (?, ?)', (row['id'], tag))
                db.execute("insert into settings values ('tags_seeded', '1')")
            if not db.execute("select 1 from settings where key = 'titles_stripped'").fetchone():
                # One-time cleanup: tags now carry the [Area] label, so drop it from titles.
                # Titles without a strippable leading marker, and markers that would empty
                # the title, are left alone.
                for row in db.execute('select id, title from tasks').fetchall():
                    match = TITLE_AREA.match(row['title'])
                    rest = row['title'][match.end():].strip() if match else ''
                    if not rest:
                        continue
                    title = f'{match[1]}{rest}' if match[1] else rest
                    db.execute('update tasks set title = ? where id = ?', (title, row['id']))
                    self.event(db, row['id'], 'system', 'brief',
                               f'Moved the leading [{match[2]}] marker to tags.')
                db.execute("insert into settings values ('titles_stripped', '1')")

    @contextmanager
    def connect(self, write=False, transaction=True):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('pragma foreign_keys = on')
            if transaction:
                db.execute('begin immediate' if write else 'begin')
            yield db
            if transaction:
                db.commit()
        finally:
            db.close()

    def event(self, db, task_id, author, kind, body):
        cursor = db.execute(
            'insert into events(task_id, author, kind, body, created_at) values (?, ?, ?, ?, ?)',
            (task_id, author, kind, body, now()),
        )
        return cursor.lastrowid

    def attach_handoff(self, db, task, event_id):
        if event_id is not None:
            event = db.execute('select id, author, kind, created_at, body from events where id = ? and task_id = ?',
                               (event_id, task['id'])).fetchone()
            if event is not None:
                task['handoff_comment'] = dict(event)

    def task(self, db, task_id):
        row = db.execute(f'select {TASK_COLUMNS} from tasks t where id = ?', (task_id,)).fetchone()
        if row is None:
            raise BoardError('Task not found.', 404)
        return row

    def children(self, db, task_id, limit=-1):
        return db.execute(
            f'select {TASK_COLUMNS} from tasks t where parent_id = ? order by id desc limit ?',
            (task_id, limit),
        ).fetchall()

    def depth(self, db, parent_id):
        depth = 0
        while parent_id is not None:
            parent_id = self.task(db, parent_id)['parent_id']
            depth += 1
        return depth

    def insert_task(self, db, fields, parent_id=None, author='human', links=None, tags=None):
        if self.depth(db, parent_id) > MAX_DEPTH:
            raise BoardError(f'Tasks can have at most {MAX_DEPTH} levels of subtasks.')
        links = links_input(links)
        tags = tags_input(tags)
        stamp = now()
        task_id = db.execute(
            """insert into tasks(title, description, priority, parent_id, links, status, next_run_at, created_at, updated_at)
               values (?, ?, ?, ?, ?, 'todo', ?, ?, ?)""",
            (*fields, parent_id, encode(links or []).decode(), time.time(), stamp, stamp),
        ).lastrowid
        db.executemany('insert into tags values (?, ?)', [(task_id, tag) for tag in tags])
        self.event(db, task_id, author, 'created', 'Added to TODO.')
        for link in links or []:
            self.event(db, task_id, author, 'link', link_label(link))
        if parent_id is not None:
            self.event(db, parent_id, author, 'subtask', f'Created subtask #{task_id}: {fields[0]}')
            db.execute('update tasks set updated_at = ?, version = version + 1 where id = ?', (stamp, parent_id))
        return task_id

    def create(self, data, with_hook=False, *, agent_intake=False):
        fields = task_input(data)
        parent_id = data.get('parent_id')
        if parent_id is not None:
            identifier(parent_id, 'Parent ID')
        allowed = {'title', 'description', 'priority'}
        if agent_intake:
            allowed.add('comment')
        else:
            allowed.update(('parent_id', 'links', 'tags', 'version', 'claim_key'))
        if set(data) - allowed:
            raise BoardError('Send task fields only.')
        comment = text(data.get('comment', ''), 'Handoff comment', HANDOFF_COMMENT_LIMIT)
        key = data.get('claim_key')
        if key is not None and (not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key)):
            raise BoardError('A valid work claim key is required.')
        if key is not None and parent_id is None:
            raise BoardError('A work claim key requires a parent task.')
        version = identifier(data.get('version'), 'Version') if key is not None else None
        with self.connect(write=True) as db:
            if key is not None:
                parent = self.task(db, parent_id)
                claim = db.execute('select claim_key from agent_claims where task_id = ?', (parent_id,)).fetchone()
                if parent['version'] != version:
                    raise self.stale_version_error(db, 'The parent task changed. Read the latest task before adding subtasks.', with_hook)
                if claim is None or claim['claim_key'] != key or parent['status'] != 'in_progress':
                    raise BoardError('Only the agent that owns the parent work claim can create its subtasks.', 409)
            task_id = self.insert_task(db, fields, parent_id, author='agent' if agent_intake else 'human',
                                       links=data.get('links'), tags=data.get('tags'))
            comment_id = None
            if comment:
                comment_id = self.event(db, task_id, 'agent', 'comment', comment)
                db.execute('update tasks set queued_comment_id = ? where id = ?', (comment_id, task_id))
            task = public_task(self.task(db, task_id))
            if not with_hook:
                return task
            self.attach_handoff(db, task, comment_id)
            return task, self.hook(db, 'create_todo')

    def set_tags(self, task_id, data):
        if not isinstance(data, dict) or set(data) - {'tags'}:
            raise BoardError('Send tags only.')
        tags = tags_input(data.get('tags'))
        with self.connect(write=True) as db:
            task = self.task(db, task_id)
            current = [row['tag'] for row in db.execute('select tag from tags where task_id = ? order by tag', (task_id,))]
            if tags != current:
                db.execute('delete from tags where task_id = ?', (task_id,))
                db.executemany('insert into tags values (?, ?)', [(task_id, tag) for tag in tags])
                self.event(db, task_id, 'human', 'tag', f'Set tags: {", ".join(tags) if tags else "none"}.')
                db.execute('update tasks set updated_at = ?, version = version + 1 where id = ?', (now(), task_id))
            return public_task(self.task(db, task_id))

    def list(self):
        with self.connect() as db:
            rows = db.execute(f'''select {TASK_COLUMNS} from tasks t where {ON_BOARD}
                                  order by updated_at desc, id desc''', (archive_cutoff(),))
            return [public_task(row) for row in rows]

    def list_briefs(self, status, limit):
        with self.connect() as db:
            rows = db.execute(f'''select id, title, status, priority, parent_id from tasks t
                                  where {ON_BOARD} and (? is null or status = ?)
                                  order by updated_at desc, id desc limit ?''',
                              (archive_cutoff(), status, status, limit + 1)).fetchall()
            return {'tasks': [dict(row) for row in rows[:limit]], 'has_more': len(rows) > limit}

    def archive(self, page):
        with self.connect() as db:
            cutoff = archive_cutoff()
            total = db.execute(f'select count(*) from tasks t where {ARCHIVED}', (cutoff,)).fetchone()[0]
            page = min(page, max(1, (total + ARCHIVE_PAGE_SIZE - 1) // ARCHIVE_PAGE_SIZE))
            rows = db.execute(f'''select id, title, priority, status, completed_at, version from tasks t
                                  where {ARCHIVED} order by completed_at desc, id desc limit ? offset ?''',
                              (cutoff, ARCHIVE_PAGE_SIZE, (page - 1) * ARCHIVE_PAGE_SIZE))
            return {'tasks': [dict(row) for row in rows], 'page': page, 'page_size': ARCHIVE_PAGE_SIZE, 'total': total}

    def activity(self, limit):
        with self.connect() as db:
            rows = db.execute('select * from events order by id desc limit ?', (limit,))
            return [dict(row) for row in rows]

    def detail(self, task_id):
        with self.connect() as db:
            task = self.task(db, task_id)
            events = db.execute(
                'select * from events where task_id = ? order by id desc limit 60', (task_id,),
            )
            return {
                'task': public_task(task), 'events': [dict(row) for row in events],
                'subtasks': [public_task(row) for row in self.children(db, task_id)],
                'parent': public_task(self.task(db, task['parent_id'])) if task['parent_id'] else None,
                'notes': self.notes_list(task_id),
            }

    def act(self, task_id, data):
        action = data.get('action')
        if not isinstance(action, str) or action not in {'comment', 'todo', 'to_review', 'blocked', 'done'}:
            raise BoardError('Unknown task action.')
        version = identifier(data.get('version'), 'Version')
        body = text(data.get('body', ''), 'Comment', COMMENT_LIMIT, required=action == 'comment')
        with self.connect(write=True) as db:
            task = self.task(db, task_id)
            if task['version'] != version:
                raise BoardError('This task changed. Read the latest update and try again.', 409)
            if action == 'todo' and task['status'] == 'to_review' and not body:
                raise BoardError('Add a review comment before sending this task back to TODO.', 409)
            if action == 'done' and task['status'] == 'todo' and not body:
                raise BoardError('Add a short comment before marking a TODO task done.', 409)
            if action != 'comment':
                if action not in HUMAN_ACTIONS[task['status']]:
                    raise BoardError('This action is not available for the current status.', 409)
                db.execute(
                    """update tasks set status = ?, completed_at = ?, queued_from = ?,
                       review = case when ? = 'todo' then null else review end
                       where id = ?""",
                    (action, now() if action == 'done' else None,
                     task['status'] if action == 'todo' else None, action, task_id),
                )
                db.execute('delete from agent_claims where task_id = ?', (task_id,))
                self.event(db, task_id, 'human', 'status', f'Moved to {action.replace("_", " ").upper()}.')
            comment_id = self.event(db, task_id, 'human', 'comment', body) if body else None
            db.execute(
                """update tasks set version = version + 1, updated_at = ?, next_run_at = ?,
                   queued_comment_id = case when ? = 'comment' then queued_comment_id else ? end where id = ?""",
                (now(), time.time(), action, comment_id if action == 'todo' else None, task_id),
            )
            return public_task(self.task(db, task_id))

    def work_state(self):
        """The queue the agent reconciles against: every TODO and In progress task."""
        with self.connect() as db:
            rows = db.execute(
                """select id, title, status, version,
                          exists(select 1 from agent_claims c where c.task_id = t.id) as external_claim
                   from tasks t where status in ('todo', 'in_progress') order by status, id""",
            ).fetchall()
            state = {'todo': [], 'in_progress': []}
            for row in rows:
                state[row['status']].append(dict(row))
            return state

    def report_state(self, task_id, data, with_hook=False):
        """Accept a correction only from the agent that owns the work claim."""
        if set(data) - {'state', 'version', 'claim_key', 'note', 'comment'}:
            raise BoardError('Send work state and claim metadata only.')
        state = data.get('state')
        if state not in ('working', 'review', 'idle'):
            raise BoardError('State must be working, review, or idle.')
        version = identifier(data.get('version'), 'Version')
        key = data.get('claim_key')
        if not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key):
            raise BoardError('A valid work claim key is required.')
        note = text(data.get('note', ''), 'Note', 1600, required=state == 'review')
        comment = text(data.get('comment', ''), 'Handoff comment', HANDOFF_COMMENT_LIMIT)
        if comment and state == 'working':
            raise BoardError('Send a handoff comment only when releasing work or submitting it for review.')
        target = {'working': 'in_progress', 'review': 'to_review', 'idle': 'todo'}[state]
        with self.connect(write=True) as db:
            task = self.task(db, task_id)
            status = task['status']
            claim = db.execute('select claim_key from agent_claims where task_id = ?', (task_id,)).fetchone()
            owns = claim is not None and claim['claim_key'] == key
            if task['version'] != version:
                raise self.stale_version_error(db, 'The task changed. Compare the returned state before reporting again.', with_hook)
            if target == status and (status != 'in_progress' or owns):
                task = public_task(task)
                return (task, None) if with_hook else task
            if status == 'todo' and state == 'working' and claim is None:
                db.execute('insert into agent_claims values (?, ?)', (task_id, key))
            elif status == 'in_progress' and owns:
                db.execute('delete from agent_claims where task_id = ?', (task_id,))
            else:
                raise BoardError('This agent does not own the work, or the task needs a human decision.', 409)
            review = json.dumps({'outcome': 'ready', 'summary': note, 'decision': '', 'evidence': []}) if state == 'review' else None
            kind, label = {'working': ('status', 'Started work (agent report).'),
                           'review': ('review', note), 'idle': ('status', 'Returned to TODO (agent report).')}[state]
            report_id = self.event(db, task_id, 'agent', kind, label)
            checkpoint_id = None
            if note and state != 'review':
                checkpoint_id = self.event(db, task_id, 'agent', 'checkpoint', note)
            comment_id = self.event(db, task_id, 'agent', 'comment', comment) if comment else None
            handoff_id = comment_id or (report_id if state == 'review' else checkpoint_id)
            db.execute(
                """update tasks set status = ?, queued_from = null, queued_comment_id = ?, review = ?,
                   summary = coalesce(?, summary), next_run_at = ?, updated_at = ?, version = version + 1 where id = ?""",
                (target, handoff_id if state == 'idle' else None, review,
                 note if state == 'review' else None, time.time(), now(), task_id),
            )
            updated = public_task(self.task(db, task_id))
            if not with_hook:
                return updated
            self.attach_handoff(db, updated, task['queued_comment_id'] if state == 'working' else handoff_id)
            event = {'working': 'todo_to_in_progress', 'review': 'in_progress_to_review',
                     'idle': 'in_progress_to_todo'}[state]
            follow_up = None
            if state == 'working':
                follow_up = CLAIM_FOLLOW_UPS.get(task['queued_from'])
            elif state == 'review' and updated['subtasks_done'] < updated['subtask_count']:
                follow_up = 'review_with_open_subtasks'
            return updated, self.hook(db, event, follow_up=follow_up)

    def agent_comment(self, task_id, data, with_hook=False):
        """Let the agent that owns the work claim add a comment, such as a question or progress note."""
        if not isinstance(data, dict) or set(data) - {'comment', 'version', 'claim_key'}:
            raise BoardError('Send a comment and claim metadata only.')
        comment = text(data.get('comment'), 'Comment', COMMENT_LIMIT, required=True)
        version = identifier(data.get('version'), 'Version')
        key = data.get('claim_key')
        if not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key):
            raise BoardError('A valid work claim key is required.')
        with self.connect(write=True) as db:
            task = self.task(db, task_id)
            if task['version'] != version:
                raise self.stale_version_error(db, 'The task changed. Read the latest task before commenting.', with_hook)
            claim = db.execute('select claim_key from agent_claims where task_id = ?', (task_id,)).fetchone()
            if claim is None or claim['claim_key'] != key or task['status'] != 'in_progress':
                raise BoardError('Only the agent that owns the work claim can comment on the task.', 409)
            self.event(db, task_id, 'agent', 'comment', comment)
            db.execute('update tasks set updated_at = ?, version = version + 1 where id = ?', (now(), task_id))
            task = public_task(self.task(db, task_id))
            return (task, None) if with_hook else task

    def update_brief(self, task_id, data, with_hook=False):
        """Let the agent that owns the work claim rewrite the title and brief."""
        if not isinstance(data, dict) or set(data) - {'title', 'description', 'version', 'claim_key'}:
            raise BoardError('Send title, description, version, and claim metadata only.')
        title = text(data.get('title'), 'Title', 120, required=True)
        description = text(data.get('description'), 'Description', 4000, required=True)
        version = identifier(data.get('version'), 'Version')
        key = data.get('claim_key')
        if not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key):
            raise BoardError('A valid work claim key is required.')
        with self.connect(write=True) as db:
            task = self.task(db, task_id)
            if task['version'] != version:
                raise self.stale_version_error(db, 'The task changed. Read the latest task before rewriting the brief.', with_hook)
            claim = db.execute('select claim_key from agent_claims where task_id = ?', (task_id,)).fetchone()
            if claim is None or claim['claim_key'] != key or task['status'] != 'in_progress':
                raise BoardError('Only the agent that owns the work claim can rewrite the brief.', 409)
            if (title, description) == (task['title'], task['description']):
                task = public_task(task)
                return (task, None) if with_hook else task
            db.execute(
                'update tasks set title = ?, description = ?, updated_at = ?, version = version + 1 where id = ?',
                (title, description, now(), task_id),
            )
            self.event(db, task_id, 'agent', 'brief', 'Rewrote the title and brief after the intake check.')
            task = public_task(self.task(db, task_id))
            return (task, self.hook(db, 'brief_updated')) if with_hook else task

    def edit_brief(self, task_id, data):
        """Let the human fix a title or brief by hand; no work claim required."""
        if not isinstance(data, dict) or set(data) - {'title', 'description', 'version'}:
            raise BoardError('Send title, description, and version only.')
        title = text(data.get('title'), 'Title', 120, required=True)
        description = text(data.get('description', ''), 'Description', 4000)
        version = identifier(data.get('version'), 'Version')
        with self.connect(write=True) as db:
            task = self.task(db, task_id)
            if task['version'] != version:
                raise BoardError('This task changed. Read the latest task before editing the brief.', 409)
            if (title, description) == (task['title'], task['description']):
                return public_task(task)
            db.execute(
                'update tasks set title = ?, description = ?, updated_at = ?, version = version + 1 where id = ?',
                (title, description, now(), task_id),
            )
            self.event(db, task_id, 'human', 'brief', 'Edited the title and brief.')
            return public_task(self.task(db, task_id))

    def add_link(self, task_id, data):
        link = link_input(data)
        agent = 'claim_key' in data or 'version' in data
        if agent:
            version = identifier(data.get('version'), 'Version')
            key = data.get('claim_key')
            if not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key):
                raise BoardError('A valid work claim key is required.')
        with self.connect(write=True) as db:
            task = self.task(db, task_id)
            if agent:
                if task['version'] != version:
                    raise self.stale_version_error(db, 'The task changed. Read the latest task before adding a link.', False)
                claim = db.execute('select claim_key from agent_claims where task_id = ?', (task_id,)).fetchone()
                if claim is None or claim['claim_key'] != key or task['status'] != 'in_progress':
                    raise BoardError('Only the agent that owns the work claim can add the link.', 409)
            links = public_task(task)['links']
            if link_key(link) in {link_key(item) for item in links}:
                raise BoardError('That link is already attached to this task.', 409)
            if len(links) >= MAX_LINKS:
                raise BoardError(f'Provide at most {MAX_LINKS} links per task.')
            db.execute(
                'update tasks set links = ?, updated_at = ?, version = version + 1 where id = ?',
                (encode(links + [link]).decode(), now(), task_id),
            )
            self.event(db, task_id, 'agent' if agent else 'human', 'link', link_label(link))
            return public_task(self.task(db, task_id))

    @contextmanager
    def note_directory(self, task_id, create=False):
        path = Path(self.path).resolve()
        root, folder = path.with_name(f'{path.name}.notes'), str(task_id)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        if create:
            root.mkdir(mode=0o700, exist_ok=True)
        parent_fd = os.open(root, flags)
        try:
            if create:
                try:
                    os.mkdir(folder, mode=0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass
            folder_fd = os.open(folder, flags, dir_fd=parent_fd)
            try:
                yield folder_fd
            finally:
                os.close(folder_fd)
        finally:
            os.close(parent_fd)

    def notes_list(self, task_id):
        try:
            with self.note_directory(task_id) as fd:
                return note_names(fd)
        except OSError:
            return []

    def notes_read(self, task_id, name):
        check_note_name(name)
        with self.connect() as db:
            self.task(db, task_id)
            try:
                with self.note_directory(task_id) as fd:
                    return read_note(fd, name)
            except FileNotFoundError as exc:
                raise BoardError('Note not found.', 404) from exc
            except OSError as exc:
                raise BoardError('The note is not a readable file in this task.', 400) from exc

    def notes_write(self, task_id, data, name):
        check_note_name(name)
        body, revision = data.get('body'), data.get('revision')
        if not isinstance(body, str) or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', body):
            raise BoardError('Send a plain text Markdown note.')
        try:
            content = body.encode('utf-8')
        except UnicodeEncodeError as exc:
            raise BoardError('Send a valid UTF-8 note.') from exc
        if len(content) > NOTE_BYTES:
            raise BoardError('Notes can contain at most 16 KiB of text.', 413)
        if 'revision' not in data or (revision is not None and (
            not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{64}', revision)
        )):
            raise BoardError('Send the current note revision, or null to create a note.')
        with self.connect(write=True) as db:
            self.task(db, task_id)
            try:
                with self.note_directory(task_id, create=revision is None) as fd:
                    if revision is None:
                        if name in os.listdir(fd):
                            raise FileExistsError
                        if len(note_names(fd)) >= NOTE_LIMIT:
                            raise BoardError(f'Each task keeps at most {NOTE_LIMIT} notes.')
                    elif read_note(fd, name)['revision'] != revision:
                        raise BoardError('This note changed. Reload it before saving.', 409)
                    write_note(fd, name, content, create=revision is None)
            except FileExistsError as exc:
                raise BoardError('That note already exists. Open it before changing it.', 409) from exc
            except FileNotFoundError as exc:
                raise BoardError('This note was removed. Close the editor and reopen the task.', 409) from exc
            except OSError as exc:
                raise BoardError('The note could not be saved to this task.', 400) from exc
            verb = 'Created' if revision is None else 'Updated'
            self.event(db, task_id, 'human', 'note', f'{verb} note {name}.')
            db.execute('update tasks set updated_at = ?, version = version + 1 where id = ?', (now(), task_id))
        return {'name': name, 'body': body, 'revision': sha256(content).hexdigest()}

    def get_setting(self, key, default=None):
        with self.connect() as db:
            row = db.execute('select value from settings where key = ?', (key,)).fetchone()
            return row['value'] if row else default

    def set_setting(self, key, value):
        with self.connect(write=True) as db:
            db.execute('insert or replace into settings values (?, ?)', (key, value))

    def hook_overrides(self, db):
        row = db.execute('select value from settings where key = ?', (HOOKS_SETTING,)).fetchone()
        if row is None:
            return {}
        try:
            stored = json.loads(row['value'])
        except (TypeError, ValueError):
            return {}
        if not isinstance(stored, dict):
            return {}
        return {key: value for key, value in stored.items() if key in HOOK_KEYS and isinstance(value, str)}

    def hook(self, db, event, *, follow_up=None):
        overrides = self.hook_overrides(db)

        def select(key):
            prompt = overrides.get(key, self.hook_defaults.get(key, '')).strip()
            return {'event': key, 'prompt': prompt[:HOOK_PROMPT_LIMIT]} if prompt else None

        hook = select(event)
        extra = select(follow_up) if follow_up else None
        if hook and extra:
            hook['follow_up'] = extra
        return hook or extra

    def stale_version_error(self, db, message, with_hook):
        hook = self.hook(db, 'stale_task_version') if with_hook else None
        return BoardError(message, 409, hook=hook)

    def hook_prompts(self):
        with self.connect() as db:
            overrides = self.hook_overrides(db)
        defaults = {key: (self.hook_defaults.get(key) or '').strip() for key in HOOK_KEYS}
        entries = []
        for key, label, description in HOOK_EVENTS:
            prompt = overrides.get(key, defaults[key]).strip()
            entries.append({'event': key, 'label': label, 'description': description, 'prompt': prompt,
                            'default': defaults[key], 'overridden': prompt != defaults[key]})
        return entries

    def set_hook_prompts(self, data):
        if not isinstance(data, dict) or set(data) - set(HOOK_KEYS):
            raise BoardError('Send prompts for known hook events only.')
        prompts = {key: text(value, 'Hook prompt', HOOK_PROMPT_LIMIT) for key, value in data.items()}
        with self.connect(write=True) as db:
            overrides = self.hook_overrides(db)
            for key, prompt in prompts.items():
                if prompt == (self.hook_defaults.get(key) or '').strip():
                    overrides.pop(key, None)
                else:
                    overrides[key] = prompt
            if overrides:
                db.execute('insert or replace into settings values (?, ?)', (HOOKS_SETTING, encode(overrides).decode()))
            else:
                db.execute('delete from settings where key = ?', (HOOKS_SETTING,))
        return self.hook_prompts()

    def claim_demo(self):
        with self.connect(write=True) as db:
            task = db.execute(
                """select id, status from tasks where status in ('todo', 'in_progress') and next_run_at <= ?
                   and not exists (select 1 from agent_claims c where c.task_id = tasks.id)
                   order by case priority when 'high' then 0 when 'normal' then 1 else 2 end, next_run_at, id
                   limit 1""",
                (time.time(),),
            ).fetchone()
            if not task:
                return None
            task_id = task['id']
            if task['status'] == 'todo':
                db.execute("""update tasks set status = 'in_progress', queued_from = null, queued_comment_id = null,
                           updated_at = ? where id = ?""", (now(), task_id))
                self.event(db, task_id, 'agent', 'status', 'Started work.')
            db.execute('update tasks set version = version + 1 where id = ?', (task_id,))
            return dict(self.task(db, task_id))

    def current(self, task_id, version):
        with self.connect() as db:
            row = self.task(db, task_id)
            return row['version'] == version and row['status'] == 'in_progress'

    def settle_demo(self, task_id, version):
        summary = 'This is a simulated handoff. No model ran, and no files changed.'
        decision = 'Approve this example handoff or send it back to try the review workflow.'
        review = {'outcome': 'demo', 'summary': summary, 'decision': decision, 'evidence': []}
        with self.connect(write=True) as db:
            row = self.task(db, task_id)
            if row['version'] != version or row['status'] != 'in_progress':
                return False
            self.event(db, task_id, 'agent', 'review', f'{summary}\n\nDecision: {decision}')
            db.execute(
                """update tasks set status = 'to_review', summary = ?, review = ?,
                   updated_at = ?, version = version + 1 where id = ?""",
                (summary, encode(review).decode(), now(), task_id),
            )
            return True

    def search(self, query):
        terms = match_terms(query)
        if not terms:
            return []
        with self.connect() as db:
            tasks = db.execute(
                """select t.id as task_id, t.title, t.status, 'task' as kind,
                          snippet(task_fts, -1, '', '', '…', 22) as text
                   from task_fts join tasks t on t.id = task_fts.rowid
                   where task_fts match ? order by rank limit 20""",
                (terms,),
            ).fetchall()
            events = db.execute(
                """select t.id as task_id, t.title, t.status, e.kind,
                          snippet(event_fts, 0, '', '', '…', 22) as text
                   from event_fts join events e on e.id = event_fts.rowid join tasks t on t.id = e.task_id
                   where event_fts match ? order by rank limit 20""",
                (terms,),
            ).fetchall()
            return [dict(row) for row in (*tasks, *events)]

    def packet(self, task_id, query=''):
        with self.connect() as db:
            task = self.task(db, task_id)
            parent = self.task(db, task['parent_id']) if task['parent_id'] else None
            children = self.children(db, task_id, limit=10)
            packet = {
                'task': task_header(task, 2400, 1200),
                'intake_guidance': INTAKE_GUIDANCE,
                'parent': task_header(parent, 300, 300) if parent else None,
                'subtasks': [{'id': row['id'], 'title': compact(row['title'], 130), 'status': row['status']} for row in children],
                'more_subtasks': task['subtask_count'] > len(children),
                'recent': [], 'related_history': [], 'links': [], 'notes': [],
            }
            # The fixed-size headers fit once the description and summary are compacted.
            while len(encode(packet)) > PACKET_BYTES - 3000:
                for field in ('description', 'summary'):
                    value = packet['task'][field]
                    packet['task'][field] = value[:len(value) // 2]
            recent = db.execute(
                """select * from events where task_id = ? and kind in ('comment', 'checkpoint', 'review', 'subtask')
                   order by (author = 'human' and kind = 'comment') desc, id desc limit 8""",
                (task_id,),
            ).fetchall()
            for row in recent:
                append_event(packet, 'recent', row, 1300)
            for key, values in (
                ('links', [link_label(link) for link in public_task(task)['links']]),
                ('notes', self.notes_list(task_id)),
            ):
                for value in values:
                    packet[key].append(value)
                    if len(encode(packet)) > PACKET_BYTES:
                        packet[key].pop()
                        break
            terms = match_terms(query or f"{task['title']} {task['description']}", ' OR ', limit=16)
            if terms:
                hits = db.execute(
                    """select e.id, e.author, e.kind, e.created_at, snippet(event_fts, 0, '', '', '…', 30) as body
                       from event_fts join events e on e.id = event_fts.rowid
                       where event_fts match ? and e.task_id = ? order by rank limit 15""",
                    (terms, task_id),
                )
                included = {event['id'] for event in packet['recent']}
                for row in hits:
                    if row['id'] not in included and len(packet['related_history']) < 4:
                        append_event(packet, 'related_history', row, 350)
            return packet


def _config_prompt(value, where):
    value = value.strip()
    if len(value) > HOOK_PROMPT_LIMIT:
        raise ValueError(f'config.yml line {where}: hook prompt must contain at most {HOOK_PROMPT_LIMIT} characters.')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError(f'config.yml line {where}: hook prompt contains invalid Unicode.') from exc
    if any(ord(char) < 32 and char not in '\t\n\r' for char in value):
        raise ValueError(f'config.yml line {where}: hook prompt contains an unsupported control character.')
    return value


def _inline_prompt(raw, where):
    value = raw.strip()
    if value[:1] in ('"', "'"):
        quote = value[0]
        if len(value) < 2 or value[-1] != quote:
            raise ValueError(f'config.yml line {where}: close the quoted prompt.')
        if quote == '"':
            try:
                parsed = json.loads(value)
            except ValueError as exc:
                raise ValueError(f'config.yml line {where}: invalid quoted prompt.') from exc
            if not isinstance(parsed, str):
                raise ValueError(f'config.yml line {where}: hook prompt must be text.')
            return parsed
        return value[1:-1].replace("''", "'")
    return re.split(r'\s+#', value, maxsplit=1)[0].strip()


def _block_prompt(lines, style):
    if style == '>':
        paragraphs, current = [], []
        for line in lines:
            if line.strip():
                current.append(line.strip())
            elif current:
                paragraphs.append(' '.join(current))
                current = []
        if current:
            paragraphs.append(' '.join(current))
        return '\n'.join(paragraphs)
    while lines and not lines[-1].strip():
        lines.pop()
    return '\n'.join(lines)


def parse_config(source):
    """Parse the small YAML subset used by config.yml: a hooks mapping of event names to prompts."""
    lines = source.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    hooks, index, in_hooks, key_indent = {}, 0, False, None
    while index < len(lines):
        line, number = lines[index], index + 1
        stripped = line.strip()
        index += 1
        if not stripped or stripped.startswith('#'):
            continue
        leading = len(line) - len(line.lstrip())
        indent = len(line) - len(line.lstrip(' '))
        if '\t' in line[:leading]:
            raise ValueError(f'config.yml line {number}: use spaces, not tabs.')
        if indent == 0:
            if re.sub(r'\s+#.*$', '', stripped).strip() == 'hooks:':
                in_hooks, key_indent = True, None
                continue
            raise ValueError(f'config.yml line {number}: only a top-level hooks mapping is supported.')
        if not in_hooks:
            raise ValueError(f'config.yml line {number}: unexpected indentation.')
        if key_indent is None:
            key_indent = indent
        if indent != key_indent:
            raise ValueError(f'config.yml line {number}: unexpected indentation.')
        match = re.fullmatch(r'([a-z][a-z0-9_]*):(?:\s+(.*))?', stripped)
        if not match:
            raise ValueError(f'config.yml line {number}: expected "event: prompt".')
        key, rest = match.group(1), (match.group(2) or '').strip()
        if key not in HOOK_KEYS:
            raise ValueError(f'config.yml line {number}: unknown hook event "{key}".')
        if key in hooks:
            raise ValueError(f'config.yml line {number}: duplicate hook event "{key}".')
        if re.fullmatch(r'[|>][+-]?', rest.split(' #', 1)[0].strip()):
            block = []
            while index < len(lines):
                next_line = lines[index]
                if not next_line.strip():
                    block.append('')
                    index += 1
                    continue
                next_indent = len(next_line) - len(next_line.lstrip(' '))
                if next_indent <= key_indent:
                    break
                block.append(next_line)
                index += 1
            while block and not block[-1].strip():
                block.pop()
            indents = [len(item) - len(item.lstrip(' ')) for item in block if item.strip()]
            cut = min(indents) if indents else 0
            prompt = _block_prompt([item[cut:] if item.strip() else '' for item in block], rest[0])
            hooks[key] = _config_prompt(prompt, number)
        else:
            hooks[key] = _config_prompt(_inline_prompt(rest, number), number)
    return hooks


def load_config(path=CONFIG_PATH):
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        source = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f'Could not read {path.name}.') from exc
    return parse_config(source)


def check_note_name(name):
    if not isinstance(name, str) or not NOTE_NAME.fullmatch(name):
        raise BoardError('Use a lowercase Markdown filename, such as context.md.')


def note_names(directory):
    with os.scandir(directory) as entries:
        return sorted(entry.name for entry in entries if NOTE_NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False))[:NOTE_LIMIT]


def read_note(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BoardError('Only regular Markdown files are supported.')
        content = file.read(NOTE_BYTES + 1)
    if len(content) > NOTE_BYTES:
        raise BoardError('Notes can contain at most 16 KiB of text.', 413)
    try:
        body = content.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise BoardError('The note must contain UTF-8 text.') from exc
    return {'name': name, 'body': body, 'revision': sha256(content).hexdigest()}


def write_note(directory, name, content, create):
    temp = f'.{uuid4().hex}.tmp'
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, 'wb') as file:
            file.write(content)
        if create:
            os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        else:
            os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
            return
    finally:
        try:
            os.unlink(temp, dir_fd=directory)
        except FileNotFoundError:
            pass


def link_label(link):
    names = {'jira': 'Jira', 'mr': 'MR', 'confluence': 'Confluence'}
    return f'{names[link["kind"]]}: {link["label"]}'


def task_header(task, description_bytes, summary_bytes):
    return {
        'id': task['id'], 'title': task['title'], 'status': task['status'], 'priority': task['priority'],
        'tags': ', '.join(public_task(task)['tags']),
        'description': compact(task['description'], description_bytes), 'summary': compact(task['summary'], summary_bytes),
    }


def append_event(packet, key, row, max_bytes):
    event = {name: row[name] for name in ('id', 'author', 'kind', 'created_at')}
    body = compact(row['body'], max_bytes)
    for value in (body, compact(body, 230)):
        event['body'] = value
        packet[key].append(event)
        if len(encode(packet)) <= PACKET_BYTES:
            return
        packet[key].pop()
