import json

from board import now


TASKS = (
    ('Publish a typed event contract', 'Give the agent skill and web board one typed contract. Include one versioning example and a migration note.', 'high', 'to_review'),
    ('Pick a retry policy for flaky checks', 'Compare an immediate retry with a short backoff. Decide what to show when all attempts fail.', 'normal', 'to_review'),
    ('Add a context budget to the agent skill', 'Bound the context packet and preserve the newest human feedback. Test with long Unicode comments.', 'high', 'in_progress'),
    ('Summarize check output for review', 'Summarize relevant check output for review. Keep raw secrets out of project logs.', 'normal', 'todo'),
    ('Index task history for search', 'Index task text and comments. Retrieve relevant history without replaying the full conversation.', 'normal', 'todo'),
    ('Add an offline workspace guide', 'Document which features work offline and which need an independent agent.', 'low', 'todo'),
    ('Verify the release environment', 'Check the release environment after the owner grants access.', 'normal', 'blocked'),
    ('Save task events across restarts', 'Store every task update and review decision in the local database.', 'normal', 'done'),
)


def seed(board):
    with board.connect(write=True) as db:
        if db.execute("select 1 from settings where key = 'demo_seed'").fetchone():
            return
        for index, (title, description, priority, status) in enumerate(TASKS, start=1):
            task_id = board.insert_task(
                db, (title, description, priority),
                links=[{'kind': 'jira', 'url': f'https://task-swarmer.example.com/browse/DEMO-{index}'}] if index in (1, 3, 7) else None,
            )
            summary, review = '', None
            if status == 'to_review':
                if priority == 'high':
                    outcome = 'ready'
                    summary = 'The example contract now includes a schema version and a migration example.'
                    decision = 'Approve version 1, or send it back with any contract changes you want.'
                    evidence = ['Example: schema fixture passed.', 'Example: an older payload still loads.']
                else:
                    outcome = 'question'
                    summary = 'Both options recover a transient failure. Short backoff avoids a burst of immediate retries.'
                    decision = 'Should the agent retry the check once after 15 seconds, or report the first failure for review?'
                    evidence = ['Example: a transient failure recovered on the second run.']
                review = json.dumps({'outcome': outcome, 'summary': summary, 'decision': decision, 'evidence': evidence})
                board.event(db, task_id, 'agent', 'review', f'{summary}\n\nDecision: {decision}')
            elif status == 'in_progress':
                summary = 'Added the budget check. The next checkpoint covers Unicode comments.'
                board.event(db, task_id, 'agent', 'checkpoint', summary)
            elif status == 'blocked':
                board.event(db, task_id, 'human', 'comment', 'Wait for environment access before continuing.')
            elif status == 'done':
                summary = 'The example restart check kept the task timeline intact.'
                board.event(db, task_id, 'human', 'status', 'Approved and moved to DONE.')
            stamp = now()
            db.execute(
                'update tasks set status = ?, summary = ?, review = ?, updated_at = ?, completed_at = ? where id = ?',
                (status, summary, review, stamp, stamp if status == 'done' else None, task_id),
            )
        db.execute("insert into settings values ('demo_seed', '1'), ('worker_demo', '0')")
