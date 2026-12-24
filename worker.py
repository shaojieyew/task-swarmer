import threading
import time

from board import BoardError


class Worker:
    """Sample-board simulator. Live boards have no built-in worker."""

    DEMO_STEPS = 12
    DEMO_STEP_SECONDS = 0.25

    def __init__(self, board, demo=False, poll_seconds=3):
        self.board = board
        self.mode = 'demo' if demo else 'off'
        self.poll_seconds = poll_seconds
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.generation = 0
        self.enabled = demo and board.get_setting('worker_demo', '1') == '1'
        self.state = 'idle' if self.enabled else ('off' if not demo else 'paused')
        self.message = ''
        self.task_id = None
        self.thread = threading.Thread(target=self.loop, name='swarmtask-demo-worker', daemon=True)

    def snapshot(self):
        with self.lock:
            return {
                'mode': self.mode, 'state': self.state, 'task_id': self.task_id, 'message': self.message,
                'enabled': self.enabled, 'poll_seconds': self.poll_seconds,
            }

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise BoardError('Enabled must be true or false.')
        if self.mode != 'demo':
            raise BoardError('The demo worker is available only on the sample board (--demo).', 409)
        with self.lock:
            if enabled != self.enabled:
                self.board.set_setting('worker_demo', '1' if enabled else '0')
                self.generation += 1
                self.enabled = enabled
                self.state = 'idle' if enabled else 'paused'
                self.message = ''
                self.task_id = None
        self.wake.set()
        return self.snapshot()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join(timeout=6)

    def loop(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if self.run_one():
                    continue
            except Exception:
                # Do not log task context to launchd logs.
                with self.lock:
                    self.state = 'error' if self.enabled else 'paused'
                    self.message = 'The demo worker could not update the board. Check the database and restart the service.'
                    self.task_id = None
            self.wake.wait(self.poll_seconds)

    def run_one(self):
        with self.lock:
            if not self.enabled:
                return False
            task = self.board.claim_demo()
            if not task:
                self.state, self.task_id, self.message = 'idle', None, ''
                return False
            task_id, version = task['id'], task['version']
            generation = self.generation
            self.state, self.task_id, self.message = 'running', task_id, 'Working on the current task.'

        def cancelled():
            with self.lock:
                changed = self.generation != generation
            return changed or self.stop.is_set() or not self.board.current(task_id, version)

        for _ in range(self.DEMO_STEPS):
            if cancelled():
                return True
            time.sleep(self.DEMO_STEP_SECONDS)
        if cancelled():
            return True
        with self.lock:
            if self.generation == generation and not self.stop.is_set():
                self.board.settle_demo(task_id, version)
        return True
