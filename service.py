import argparse
import json
import logging
import os
import plistlib
import re
import signal
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from shlex import quote
from urllib.parse import parse_qs, urlsplit

from board import (ARCHIVE_DAYS, COMMENT_LIMIT, HANDOFF_COMMENT_LIMIT, HOOK_KEYS, HOOK_PROMPT_LIMIT,
                   INTAKE_GUIDANCE, NOTE_BYTES, STATUSES, Board, BoardError, encode, identifier, text)
from demo import seed
from storage import DATA, StorageError, database_lock, default_database, migrate_default
from worker import Worker


ROOT = Path(__file__).resolve().parent
LABEL = 'local.task-swarmer'
STATIC = {
    '/': ('web/index.html', 'text/html; charset=utf-8'),
    '/board': ('web/index.html', 'text/html; charset=utf-8'),
    '/app.css': ('web/app.css', 'text/css; charset=utf-8'),
    '/app.js': ('web/app.js', 'text/javascript; charset=utf-8'),
    '/mark.svg': ('web/mark.svg', 'image/svg+xml'),
}
TASK_ROUTE = re.compile(r'/api/tasks/([0-9]{1,16})(/action|/brief|/comment|/context|/links|/state|/tags)?')
NOTE_ROUTE = re.compile(r'/api/tasks/([0-9]{1,16})/notes/([a-z0-9][a-z0-9_-]{0,63}\.md)')
# JSON can encode one character as two six-byte surrogate escapes.
HOOK_SETTINGS_BYTES = 1024 + len(HOOK_KEYS) * (12 * HOOK_PROMPT_LIMIT + 64)
AGENT_INTAKE_BYTES = 64 * 1024
AGENT_REPORT_BYTES = 12 * (1600 + HANDOFF_COMMENT_LIMIT) + 512
AGENT_COMMENT_BYTES = 12 * COMMENT_LIMIT + 512


def query_integer(query, name, default, maximum):
    value = query.get(name, [str(default)])[0]
    if not re.fullmatch(r'[0-9]{1,10}', value) or not 1 <= int(value) <= maximum:
        raise BoardError(f'{name} must be an integer from 1 to {maximum}.')
    return int(value)


class Server(ThreadingHTTPServer):
    def __init__(self, port, board, worker, demo):
        self.board, self.worker, self.demo = board, worker, demo
        self.office_map = json.loads((ROOT / 'web' / 'office-map.json').read_text(encoding='utf-8'))
        super().__init__(('127.0.0.1', port), Handler)
        self.hosts = {f'{name}:{self.server_port}' for name in ('127.0.0.1', 'localhost')}
        self.origins = {f'http://{host}' for host in self.hosts}
        self.api_base = f'http://127.0.0.1:{self.server_port}'
        skill = str(ROOT / 'skills' / 'task-swarmer' / 'SKILL.md')
        port = f's#http://127\\.0\\.0\\.1:8787#{self.api_base}#g'
        # Copy the skill into the project with this server's port filled in.
        self.skill_command = (f'mkdir -p .claude/skills/task-swarmer && '
                              f"sed '{port}' {quote(skill)} > .claude/skills/task-swarmer/SKILL.md")


class Handler(BaseHTTPRequestHandler):
    server_version = 'Task Swarmer'
    sys_version = ''

    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, _format, *args):
        # Do not log URLs, search queries, or task contents.
        return

    def respond(self, status, mime, payload):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(payload)

    def json_response(self, status, data):
        if self.include_work_state:
            data = {**data, 'work_state': self.server.board.work_state()}
        self.respond(status, 'application/json; charset=utf-8', encode(data))

    def body(self, limit=24_576):
        if self.headers.get_content_type() != 'application/json':
            raise BoardError('Send application/json.', 415)
        try:
            size = int(self.headers.get('Content-Length', ''))
        except ValueError as exc:
            raise BoardError('A valid Content-Length is required.', 411) from exc
        if not 0 < size <= limit:
            raise BoardError('The request is empty or too large.', 413)
        try:
            body = json.loads(self.rfile.read(size).decode('utf-8'))
        except (ValueError, RecursionError) as exc:
            raise BoardError('Send a valid UTF-8 JSON object.') from exc
        if not isinstance(body, dict):
            raise BoardError('The request must be a JSON object.')
        return body

    def dispatch(self, write):
        self.include_work_state = False
        try:
            if self.headers.get('Host') not in self.server.hosts:
                raise BoardError('Use the local Task Swarmer address.', 403)
            origin = self.headers.get('Origin')
            if origin is not None and origin not in self.server.origins:
                raise BoardError('Requests from other sites are not allowed.', 403)
            if self.headers.get('Sec-Fetch-Site') in {'cross-site', 'same-site'}:
                raise BoardError('Requests from other sites are not allowed.', 403)
            if not self.path.startswith('/') or self.path.startswith('//'):
                raise BoardError('Use a local request path.')
            path = urlsplit(self.path)
            route = path.path
            self.include_work_state = route.startswith('/api/')
            board, worker = self.server.board, self.server.worker
            if not write and route in STATIC:
                name, mime = STATIC[route]
                file = ROOT / name
                if not file.is_file():
                    raise BoardError('The web UI is not installed.', 404)
                self.respond(200, mime, file.read_bytes())
                return
            if not write and route == '/api/board':
                self.json_response(200, {'tasks': board.list(), 'worker': worker.snapshot(),
                                         'demo_data': self.server.demo, 'office_map': self.server.office_map,
                                         'api_base': self.server.api_base,
                                         'skill_command': self.server.skill_command})
                return
            if not write and route == '/api/work-state':
                self.json_response(200, {})
                return
            if not write and route == '/api/tasks':
                query = parse_qs(path.query, keep_blank_values=True)
                status = query.get('status', [None])[0]
                if status is not None and status not in STATUSES:
                    raise BoardError('Unknown task status.')
                self.json_response(200, board.list_briefs(status, query_integer(query, 'limit', 20, 50)))
                return
            if not write and route == '/api/activity':
                limit = query_integer(parse_qs(path.query, keep_blank_values=True), 'limit', 20, 100)
                self.json_response(200, {'events': board.activity(limit)})
                return
            if not write and route == '/api/archive':
                page = query_integer(parse_qs(path.query, keep_blank_values=True), 'page', 1, 1_000_000_000)
                self.json_response(200, {**board.archive(page), 'retention_days': ARCHIVE_DAYS})
                return
            if not write and route == '/api/search':
                query = text(parse_qs(path.query).get('q', [''])[0], 'Search query', 180)
                self.json_response(200, {'results': board.search(query)})
                return
            if not write and route == '/api/office-map':
                self.json_response(200, {'map': self.server.office_map})
                return
            if not write and route == '/api/hooks':
                self.json_response(200, {'hooks': board.hook_prompts()})
                return
            if write and route == '/api/hooks':
                body = self.body(HOOK_SETTINGS_BYTES)
                if set(body) != {'hooks'} or not isinstance(body['hooks'], dict):
                    raise BoardError('Send hook prompts only.')
                self.json_response(200, {'hooks': board.set_hook_prompts(body['hooks'])})
                return
            if write and route in ('/api/tasks', '/api/agent/tasks'):
                agent_intake = route == '/api/agent/tasks'
                if agent_intake and (origin is not None or self.headers.get('Sec-Fetch-Site') is not None):
                    self.include_work_state = False
                    raise BoardError('Agent task creation is accepted from local agents only.', 403)
                body = self.body(AGENT_INTAKE_BYTES) if agent_intake else self.body()
                task, hook = board.create(body, with_hook=True, agent_intake=agent_intake)
                worker.wake.set()
                payload = {'task': task, 'intake_guidance': INTAKE_GUIDANCE}
                if hook and (agent_intake or 'claim_key' in body):
                    payload['hook'] = hook
                self.json_response(201, payload)
                return
            if write and route == '/api/worker':
                self.json_response(200, {'worker': worker.set_enabled(self.body().get('enabled'))})
                return
            if match := TASK_ROUTE.fullmatch(route):
                task_id = identifier(int(match[1]), 'Task ID')
                if not write and match[2] is None:
                    self.json_response(200, board.detail(task_id))
                    return
                if not write and match[2] == '/context':
                    query = text(parse_qs(path.query).get('q', [''])[0], 'Search query', 180)
                    self.json_response(200, board.packet(task_id, query))
                    return
                if write and match[2] == '/state':
                    if origin is not None or self.headers.get('Sec-Fetch-Site') is not None:
                        self.include_work_state = False
                        raise BoardError('Work reports are accepted from local agents only.', 403)
                    task, hook = board.report_state(task_id, self.body(AGENT_REPORT_BYTES), with_hook=True)
                    worker.wake.set()
                    self.json_response(200, {'task': task, **({'hook': hook} if hook else {})})
                    return
                if write and match[2] == '/brief':
                    if origin is not None or self.headers.get('Sec-Fetch-Site') is not None:
                        # Browsers edit briefs as the human; claim-key rewrites stay agent-only.
                        task = board.edit_brief(task_id, self.body())
                        payload = {'task': task}
                    else:
                        task, hook = board.update_brief(task_id, self.body(), with_hook=True)
                        payload = {'task': task, **({'hook': hook} if hook else {})}
                    self.json_response(200, payload)
                    return
                if write and match[2] == '/action':
                    task = board.act(task_id, self.body())
                    worker.wake.set()
                    self.json_response(200, {'task': task})
                    return
                if write and match[2] == '/comment':
                    if origin is not None or self.headers.get('Sec-Fetch-Site') is not None:
                        # Browsers comment through /action; this route stays claim-checked agent input.
                        self.include_work_state = False
                        raise BoardError('Agent comments are accepted from local agents only.', 403)
                    task, hook = board.agent_comment(task_id, self.body(AGENT_COMMENT_BYTES), with_hook=True)
                    self.json_response(200, {'task': task, **({'hook': hook} if hook else {})})
                    return
                if write and match[2] == '/links':
                    body = self.body()
                    if ('claim_key' in body or 'version' in body) and (
                        origin is not None or self.headers.get('Sec-Fetch-Site') is not None
                    ):
                        self.include_work_state = False
                        raise BoardError('Agent link reports are accepted from local agents only.', 403)
                    task = board.add_link(task_id, body)
                    worker.wake.set()
                    self.json_response(200, {'task': task})
                    return
                if write and match[2] == '/tags':
                    task = board.set_tags(task_id, self.body())
                    worker.wake.set()
                    self.json_response(200, {'task': task})
                    return
            if note := NOTE_ROUTE.fullmatch(route):
                task_id = identifier(int(note[1]), 'Task ID')
                if write:
                    self.json_response(200, board.notes_write(task_id, self.body(6 * NOTE_BYTES + 512), note[2]))
                else:
                    self.json_response(200, board.notes_read(task_id, note[2]))
                return
            raise BoardError('Not found.', 404)
        except BoardError as exc:
            payload = {'error': str(exc)}
            if exc.hook:
                payload['hook'] = exc.hook
            self.json_response(exc.status, payload)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except Exception as exc:
            logging.error('Request failed: %s', type(exc).__name__)
            self.include_work_state = False
            self.json_response(500, {'error': 'Task Swarmer could not complete this request.'})

    def do_GET(self):
        self.dispatch(write=False)

    def do_POST(self):
        self.dispatch(write=True)


def board_path(args):
    if args.db:
        return args.db.expanduser().resolve()
    try:
        return default_database(args.demo)
    except (OSError, StorageError) as exc:
        raise SystemExit(str(exc)) from exc


def serve(args):
    db = board_path(args)
    db.parent.mkdir(parents=True, exist_ok=True)
    with database_lock(db):
        try:
            board = Board(db)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        environment = board.get_setting('environment')
        if (args.demo and environment == 'live') or (not args.demo and environment == 'demo'):
            raise SystemExit('Demo and live modes require separate databases.')
        board.set_setting('environment', 'demo' if args.demo else 'live')
        if args.demo:
            seed(board)
        worker = Worker(board, demo=args.demo, poll_seconds=args.poll_seconds)
        server = Server(args.port, board, worker, args.demo)
        server.timeout = 0.5
        running = True

        def stop(_signum, _frame):
            nonlocal running
            running = False

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, stop)
        try:
            if args.demo:
                worker.thread.start()
            print(f'Task Swarmer is listening on http://127.0.0.1:{server.server_port} (worker: {worker.mode})', flush=True)
            while running:
                server.handle_request()
        finally:
            worker.close()
            server.server_close()


def print_plist(args):
    argv = [sys.executable, str(Path(__file__).resolve()), 'serve', '--port', str(args.port), '--poll-seconds', str(args.poll_seconds)]
    if args.db:
        argv.extend(['--db', str(args.db.expanduser().resolve())])
    if args.demo:
        argv.append('--demo')
    data = args.db.expanduser().resolve().parent if args.db else DATA
    data.mkdir(parents=True, exist_ok=True)
    plistlib.dump({
        'Label': LABEL,
        'ProgramArguments': argv,
        'WorkingDirectory': str(ROOT),
        'RunAtLoad': True,
        'KeepAlive': True,
        'ThrottleInterval': 10,
        'StandardOutPath': str(data / 'task-swarmer.log'),
        'StandardErrorPath': str(data / 'task-swarmer.error.log'),
    }, sys.stdout.buffer)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description='Task Swarmer, a local agent workbench.')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('serve', 'launch-agent'):
        cmd = commands.add_parser(name)
        cmd.add_argument('--demo', action='store_true', help='Use the sample board and simulated worker.')
        cmd.add_argument('--port', default=8787, type=int)
        cmd.add_argument('--poll-seconds', default=3, type=int, help='Poll interval for the demo worker.')
        cmd.add_argument('--db', type=Path)
    context = commands.add_parser('context', help='Print a bounded task context packet.')
    context.add_argument('task_id', type=int)
    context.add_argument('--query', default='')
    context.add_argument('--demo', action='store_true')
    context.add_argument('--db', type=Path)
    migration = commands.add_parser('migrate-data', help='Copy a stopped legacy board to the new default location.')
    migration.add_argument('--demo', action='store_true', help='Copy the sample board instead of the live board.')
    args = parser.parse_args()
    if args.command == 'migrate-data':
        try:
            target, copied = migrate_default(args.demo)
        except (OSError, sqlite3.Error, StorageError) as exc:
            parser.error(f'Data migration did not complete: {exc}')
        if copied:
            print(f'Copied the board and any notes to {target}. The legacy board was kept.')
        else:
            print(f'Already migrated to {target}. No board data was replaced.')
        return
    if args.command == 'context':
        path = board_path(args)
        if not path.is_file():
            parser.error('Database not found. Start Task Swarmer first.')
        try:
            print(encode(Board(path).packet(identifier(args.task_id, 'Task ID'), text(args.query, 'Query', 180))).decode())
        except BoardError as exc:
            parser.error(str(exc))
        return
    if not 0 <= args.port <= 65535 or not 1 <= args.poll_seconds <= 300:
        parser.error('Set a valid port and a poll interval from 1 to 300 seconds.')
    if args.command == 'serve':
        serve(args)
    else:
        print_plist(args)


if __name__ == '__main__':
    main()
