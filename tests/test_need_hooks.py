"""need-priority hooks, run as Taskwarrior runs them, against a throwaway task dir and a fake
`task` (it logs its calls and serves an export).

- on-exit does nothing for a command that changed no task (a report): no `task export`, no
  write, no log. It used to export every pending task and rewrite need.rc on every command.
- When tasks changed, on-exit rewrites need.rc only if the filter differs, and then touches
  config/.cmx_stale so tw rebuilds a cmx set that includes need.
- An unset filter (fresh install: need.rc ships it empty) is filled after any command.
- on-modify turns H/M/L into 2/4/6, as on-add does (it was in the repo but never shipped).
- on-add only assigns priority; the filter is on-exit's job (on-add's copy missed
  additional.filters).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ARGS = ['api:2', 'args:task count', 'command:count', 'rc:/x/.taskrc', 'data:/x', 'version:2.6.2']

NEED_RC = '''span=2
lookahead=2d
lookback=1w
priority.1.auto=+urgent
priority.3.auto=proj:home
context.need.read=OLD
'''


@pytest.fixture
def sandbox(tmp_path):
    task_dir = tmp_path / 'task'
    (task_dir / 'config').mkdir(parents=True)
    (task_dir / 'config' / 'need.rc').write_text(NEED_RC)
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    calls = tmp_path / 'task-calls'
    export = tmp_path / 'export.json'
    export.write_text(json.dumps([{'uuid': 'a', 'priority': '3'}, {'uuid': 'b', 'priority': '5'}]))
    fake = bin_ / 'task'
    fake.write_text(f'#!/bin/sh\necho "$*" >> {calls}\ncat {export}\n')
    fake.chmod(0o755)
    env = dict(os.environ, TW_TASK_DIR=str(task_dir), PATH=f"{bin_}:/usr/bin:/bin")
    env.pop('TW_DEBUG', None)

    class S:
        pass
    s = S()
    s.dir, s.calls, s.export = task_dir, calls, export
    s.need = task_dir / 'config' / 'need.rc'
    s.marker = task_dir / 'config' / '.cmx_stale'
    s.log = task_dir / 'logs' / 'debug' / 'on-exit.log'
    s.run = lambda hook, stdin='': subprocess.run(
        [sys.executable, str(REPO / hook)] + ARGS, input=stdin, capture_output=True, text=True,
        env=env, timeout=30)
    s.filter = lambda: next(l for l in s.need.read_text().splitlines()
                            if l.startswith('context.need.read='))
    return s


def test_exit_after_a_report_does_nothing(sandbox):
    r = sandbox.run('on-exit_need-priority.py', '')
    assert r.returncode == 0 and r.stdout == ''
    assert not sandbox.calls.exists()
    assert sandbox.need.read_text() == NEED_RC
    assert not sandbox.marker.exists() and not sandbox.log.exists()


def test_exit_fills_an_unset_filter_even_after_a_report(sandbox):
    sandbox.need.write_text(NEED_RC.replace('context.need.read=OLD', 'context.need.read='))
    sandbox.run('on-exit_need-priority.py', '')           # first command after a fresh install
    assert sandbox.filter().startswith('context.need.read=( priority:3 or priority:4 )')
    assert sandbox.marker.exists()


def test_exit_after_a_change_updates_and_marks_cmx(sandbox):
    r = sandbox.run('on-exit_need-priority.py', '{"uuid":"a","priority":"3"}\n')
    assert r.returncode == 0
    assert sandbox.filter() == ('context.need.read=( priority:3 or priority:4 ) or '
                                '( due.before:today+2d and due.after:today-1w ) or '
                                '( scheduled.before:today+2d and sched.after:today-1w )')
    assert sandbox.marker.exists()
    assert len(sandbox.log.read_text().splitlines()) == 1
    assert 'priority.1.auto=+urgent' in sandbox.need.read_text()     # the rest kept


def test_exit_with_an_unchanged_filter_writes_nothing(sandbox):
    sandbox.run('on-exit_need-priority.py', '{"uuid":"a"}\n')
    sandbox.marker.unlink()
    before = sandbox.need.stat().st_mtime_ns
    sandbox.run('on-exit_need-priority.py', '{"uuid":"b"}\n')
    assert sandbox.need.stat().st_mtime_ns == before
    assert not sandbox.marker.exists()


def test_exit_includes_additional_filters(sandbox):
    sandbox.need.write_text(NEED_RC + 'additional.filters=+next\n')
    sandbox.run('on-exit_need-priority.py', '{"uuid":"a"}\n')
    assert sandbox.filter().endswith(' or +next')


def test_exit_with_no_pending_tasks_clears_the_filter(sandbox):
    sandbox.export.write_text('[]')
    sandbox.run('on-exit_need-priority.py', '{"uuid":"a","status":"completed"}\n')
    assert sandbox.filter() == 'context.need.read='


@pytest.mark.parametrize('task,priority', [
    ({'description': 'fix roof', 'project': 'home'}, '3'),
    ({'description': 'pay now', 'tags': ['urgent']}, '1'),
    ({'description': 'whatever'}, '4'),
    ({'description': 'old style', 'priority': 'H'}, '2'),
    ({'description': 'mine', 'priority': '5'}, '5'),
    ({'description': 'weed', 'project': 'home.garden'}, '3'),       # 0.7.0: subprojects too
    ({'description': 'essay', 'project': 'homework'}, '4'),
    ({'description': 'both', 'project': 'home', 'tags': ['urgent']}, '1'),
])
def test_add_assigns_priority_and_leaves_the_filter(sandbox, task, priority):
    r = sandbox.run('on-add_need-priority.py', json.dumps(task) + '\n')
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)['priority'] == priority
    assert not sandbox.calls.exists()                   # no export during an add
    assert sandbox.filter() == 'context.need.read=OLD'


def test_rules_as_a_person_writes_them(sandbox):
    sandbox.need.write_text('priority.1.auto = project:clinic, +pain  # at once\npriority.7.auto=+dream\n')
    for task, want in (({'project': 'clinic'}, '1'), ({'tags': ['pain']}, '1'), ({'tags': ['dream']}, '4')):
        r = sandbox.run('on-add_need-priority.py', json.dumps(dict(task, description='x')) + '\n')
        assert json.loads(r.stdout)['priority'] == want
    sandbox.need.unlink()                               # no rules at all: the default
    r = sandbox.run('on-add_need-priority.py', '{"description":"x"}\n')
    assert r.returncode == 0 and json.loads(r.stdout)['priority'] == '4'


# ── on-modify: H/M/L on modify too ───────────────────────────────────────────

@pytest.mark.parametrize('new,priority', [('H', '2'), ('M', '4'), ('L', '6'), ('3', '3')])
def test_modify_normalizes_hml(sandbox, new, priority):
    old = {'uuid': 'a', 'description': 'x', 'priority': '5'}
    stdin = json.dumps(old) + '\n' + json.dumps(dict(old, priority=new)) + '\n'
    r = sandbox.run('on-modify_need-priority.py', stdin)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)['priority'] == priority
    assert not sandbox.calls.exists()                   # the filter is on-exit's job
    assert sandbox.filter() == 'context.need.read=OLD'


def test_modify_without_priority_passes_through(sandbox):
    task = {'uuid': 'a', 'description': 'no priority'}
    r = sandbox.run('on-modify_need-priority.py', json.dumps(task) + '\n' + json.dumps(task) + '\n')
    assert json.loads(r.stdout) == task


# ── text goes back as it came (0.7.1) ────────────────────────────────────────

@pytest.mark.parametrize('hook', ['on-add_need-priority.py', 'on-modify_need-priority.py'])
@pytest.mark.parametrize('text', ['party 🎉 café'.encode(), b'old \xed\xa0\xbc\xed\xbe\x89 bytes'])
def test_text_is_never_escaped_or_lost(sandbox, tmp_path, hook, text):
    """task stores an escaped emoji as bytes that aren't UTF-8; a task that has some must still work"""
    line = b'{"description":"' + text + b'","priority":"H"}\n'
    env = dict(os.environ, TW_TASK_DIR=str(sandbox.dir))
    r = subprocess.run([sys.executable, str(REPO / hook)], input=line * (2 if 'modify' in hook else 1),
                       capture_output=True, env=env)
    assert r.returncode == 0 and not r.stderr
    assert text in r.stdout and b'"priority": "2"' in r.stdout
