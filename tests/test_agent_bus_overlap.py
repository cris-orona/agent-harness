"""Same-file overlaps: edit hooks record touches, two sessions on one file open one row, the bus tells each live side."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import json, io, subprocess, tempfile, unittest
from pathlib import Path
from unittest import mock
from test_agent_bus import BusBase, bus, A, B, NEW

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')


def git(cwd, *a):
    r = subprocess.run(['git', '-C', str(cwd), *a], capture_output=True, text=True, env=GIT_ENV)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def make_repo(root, name, origin=None):
    d = Path(root) / name
    d.mkdir()
    git(d, 'init', '-q', '-b', 'main')
    if origin:
        git(d, 'remote', 'add', 'origin', origin)
    (d / 'a.py').write_text('x\n')
    (d / 'b.py').write_text('y\n')
    (d / '.gitignore').write_text('*.log\n')
    git(d, 'add', '-A')
    git(d, 'commit', '-q', '-m', 'init')
    return d


def edit(sid, path, tool='Edit'):
    key = 'notebook_path' if tool == 'NotebookEdit' else 'file_path'
    return json.dumps({'session_id': sid, 'hook_event_name': 'PostToolUse', 'tool_name': tool, 'cwd': str(Path(path).parent),
                       'tool_input': {key: str(path)}})


class OverlapBase(BusBase):
    def setUp(self):
        super().setUp()
        self.repos = tempfile.TemporaryDirectory()
        self.addCleanup(self.repos.cleanup)
        self.repo = make_repo(self.repos.name, 'demo', 'git@github.com:Org/demo-app.git')

    def touch(self, sid, path, **kw):
        bus.hook(edit(sid, path, **kw), c=self.c)

    def rows(self, table='touches'):
        return [dict(r) for r in self.c.execute(f'SELECT * FROM {table}')]


class RecordTest(OverlapBase):
    def test_an_edit_records_a_touch_and_a_second_edit_raises_n(self):
        for tool in ('Edit', 'Write'):
            self.touch(A, self.repo / 'a.py', tool=tool)
        (row,) = self.rows()
        self.assertEqual((row['session_id'], row['repo'], row['path'], row['n']), (A, 'demo-app', 'a.py', 2))
        self.assertTrue(row['first_at'] and row['last_at'])

    def test_notebook_edit_reads_notebook_path(self):
        self.touch(A, self.repo / 'n.ipynb', tool='NotebookEdit')
        self.assertEqual(self.rows()[0]['path'], 'n.ipynb')

    def test_file_outside_git_records_nothing(self):
        d = tempfile.mkdtemp(dir=self.tmp.name)
        self.touch(A, Path(d) / 'x.txt')
        self.assertEqual(self.rows(), [])

    def test_ignored_file_and_git_dir_record_nothing(self):
        self.touch(A, self.repo / 'debug.log')
        self.touch(A, self.repo / '.git' / 'config')
        self.assertEqual(self.rows(), [])

    def test_env_off_records_nothing(self):
        with mock.patch.dict(os.environ, {'AGENT_BUS_OVERLAP': '0'}):
            self.touch(A, self.repo / 'a.py')
        self.assertEqual(self.rows(), [])

    def test_unknown_session_records_nothing(self):
        self.touch('9' * 8 + '-0000-0000-0000-' + '0' * 12, self.repo / 'a.py')
        self.assertEqual(self.rows(), [])

    def test_slow_git_records_nothing(self):
        def slow(*a, **k):
            raise subprocess.TimeoutExpired('git', 1)
        with mock.patch.object(bus.subprocess, 'run', slow):
            self.assertIsNone(bus.overlap_resolve(json.loads(edit(A, self.repo / 'a.py'))))

    def test_no_origin_uses_the_folder_and_worktrees_share_the_repo_name(self):
        r = make_repo(self.repos.name, 'plain')
        wt = Path(self.repos.name) / 'plain-wt'
        git(r, 'worktree', 'add', '-q', '-b', 'f', str(wt))
        self.touch(A, r / 'a.py')
        self.touch(B, wt / 'a.py')
        self.assertEqual({x['repo'] for x in self.rows()}, {'plain'})
        wt2 = Path(self.repos.name) / 'demo-wt'
        git(self.repo, 'worktree', 'add', '-q', '-b', 'g', str(wt2))
        self.assertEqual(bus.overlap_resolve(json.loads(edit(A, wt2 / 'a.py'))), {'repo': 'demo-app', 'path': 'a.py'})

    def test_bash_payload_still_works(self):
        raw = json.dumps({'session_id': A, 'hook_event_name': 'PostToolUse', 'tool_name': 'Bash',
                          'tool_input': {'command': 'gh pr create'},
                          'tool_response': f'https://github.com/{bus.GH_ORG}/demo-app/pull/7'})
        bus.hook(raw, c=self.c)
        self.assertEqual([o['session_id'] for o in bus.owners(self.c, 'pr', 'demo-app#7')], [A])
        self.assertEqual(self.rows(), [])

    def test_hook_cli_runs_an_edit_and_prints_nothing(self):
        r = self.hook(json.loads(edit(A, self.repo / 'a.py')))
        self.assertEqual(r.stdout, '')
        self.assertEqual(len(self.rows()), 1)


class OverlapTest(OverlapBase):
    def test_two_sessions_on_one_file_open_one_row_and_a_second_file_adds_a_path(self):
        self.touch(A, self.repo / 'a.py')
        self.touch(B, self.repo / 'a.py')
        self.touch(B, self.repo / 'a.py')
        (row,) = self.rows('overlaps')
        self.assertEqual({row['a'], row['b']}, {A, B})
        self.assertEqual((row['repo'], json.loads(row['paths'])), ('demo-app', ['a.py']))
        self.touch(A, self.repo / 'b.py')
        self.touch(B, self.repo / 'b.py')
        (row,) = self.rows('overlaps')
        self.assertEqual(json.loads(row['paths']), ['a.py', 'b.py'])
        self.assertEqual(len(row['id']), 8)

    def test_the_same_path_in_two_repos_is_no_overlap(self):
        other = make_repo(self.repos.name, 'other', 'git@github.com:Org/other.git')
        self.touch(A, self.repo / 'a.py')
        self.touch(B, other / 'a.py')
        self.assertEqual(self.rows('overlaps'), [])

    def test_a_touch_older_than_48_hours_is_no_overlap(self):
        self.touch(A, self.repo / 'a.py')
        with self.c:
            self.c.execute('UPDATE touches SET last_at=?', (bus.ago_s(49 * 3600),))
        self.touch(B, self.repo / 'a.py')
        self.assertEqual(self.rows('overlaps'), [])

    def test_a_session_and_its_handoff_successor_are_no_overlap(self):
        self.touch(A, self.repo / 'a.py')
        with self.c:
            bus.touch(self.c, NEW)
            self.c.execute('UPDATE sessions SET handoff_from=? WHERE session_id=?', (A, NEW))
        self.touch(NEW, self.repo / 'a.py')
        self.assertEqual(self.rows('overlaps'), [])
        grand = 'd' * 8 + '-0000-0000-0000-' + '0' * 12
        with self.c:
            bus.touch(self.c, grand)
            self.c.execute('UPDATE sessions SET handoff_from=? WHERE session_id=?', (NEW, grand))
        self.touch(grand, self.repo / 'a.py')  # any depth, either direction
        self.assertEqual(self.rows('overlaps'), [])

    def test_a_settled_row_stays_settled_and_gets_the_path(self):
        self.touch(A, self.repo / 'a.py')
        self.touch(B, self.repo / 'a.py')
        oid = self.rows('overlaps')[0]['id']
        self.cli('overlap', 'settle', oid[:5], '--text', 'A hace el modelo, B la UI')
        self.touch(A, self.repo / 'b.py')
        self.touch(B, self.repo / 'b.py')
        (row,) = self.rows('overlaps')
        self.assertTrue(row['settled_at'])
        self.assertEqual(json.loads(row['paths']), ['a.py', 'b.py'])


def sid(n):
    return f'{n:08x}-0000-0000-0000-000000000000'


class TellTest(OverlapBase):
    def setUp(self):
        super().setUp()
        self.touch(A, self.repo / 'a.py')
        self.touch(B, self.repo / 'a.py')
        self.oid = self.rows('overlaps')[0]['id']

    def queued(self, session=None):
        q = 'SELECT * FROM deliveries WHERE ref LIKE ?' + (' AND session_id=?' if session else '') + ' ORDER BY id'
        return [dict(r) for r in self.c.execute(q, ('%overlap:%',) + ((session,) if session else ()))]

    def set_state(self, session, **kw):
        with self.c:
            for k, v in kw.items():
                self.c.execute(f'UPDATE sessions SET {k}=? WHERE session_id=?', (v, session))

    def test_each_live_side_gets_one_queued_message_and_never_two(self):
        with mock.patch.object(bus, 'deliver_pane') as pane, mock.patch.object(bus, 'deliver_tmux') as tmux:
            self.assertEqual(bus.overlap_tell(self.c), 2)
            self.assertEqual(bus.overlap_tell(self.c), 0)
        pane.assert_not_called(), tmux.assert_not_called()  # queued only: the pull job types
        rows = self.queued()
        self.assertEqual({r['session_id'] for r in rows}, {A, B})
        for r in rows:
            other = B if r['session_id'] == A else A
            self.assertTrue(r['ref'].startswith(f'overlap:{self.oid}@'))
            self.assertEqual((r['source'], r['live_only'], r['done_at']), ('agent-bus', 1, None))
            text = r['text']
            self.assertTrue(text.startswith('Same file as another session.'))
            self.assertIn(f'session {other[:8]}', text)
            self.assertIn('demo-app: a.py', text)
            self.assertIn(f'agent-bus note {other}', text)
            self.assertIn(f'agent-bus overlap settle {self.oid} --text', text)
        row = self.rows('overlaps')[0]
        self.assertTrue(row['a_told_at'] and row['b_told_at'])

    def test_a_parked_side_is_told_only_when_it_is_live(self):
        self.set_state(B, parked_at=bus.now())
        self.assertEqual(bus.overlap_tell(self.c), 1)
        self.assertEqual([r['session_id'] for r in self.queued()], [A])
        self.set_state(B, parked_at=None)
        self.assertEqual(bus.overlap_tell(self.c), 1)
        self.assertEqual([r['session_id'] for r in self.queued()], [A, B])

    def test_an_ended_other_side_gets_no_row_and_no_message(self):
        x, y = sid(0x71), sid(0x72)
        for s_ in (x, y):
            with self.c:
                bus.touch(self.c, s_)
        self.touch(x, self.repo / 'b.py')
        self.set_state(x, ended_at=bus.now())
        self.touch(y, self.repo / 'b.py')  # x ended: no row is opened for it
        self.assertEqual({(r['a'], r['b']) for r in self.rows('overlaps')} & {(x, y), (y, x)}, set())

    def test_a_row_whose_other_side_ended_sends_nothing_and_keeps_told_at_empty(self):
        self.set_state(B, ended_at=bus.now())
        self.assertEqual(bus.overlap_tell(self.c), 0)
        self.assertEqual(self.queued(), [])
        row = self.rows('overlaps')[0]
        self.assertFalse(row['a_told_at'] or row['b_told_at'])

    def test_eleven_sessions_on_one_file_each_get_one_message_in_30_minutes(self):
        ids = [sid(0x100 + i) for i in range(11)]
        for s_ in ids:
            with self.c:
                bus.touch(self.c, s_)
            self.touch(s_, self.repo / 'hot.py')
        self.assertEqual(len([r for r in self.rows('overlaps') if r['paths'] == '["hot.py"]']), 55)
        for _ in range(6):  # more runs than sessions: the cap of one run spreads them
            bus.overlap_tell(self.c)
        for s_ in ids + [A, B]:
            self.assertEqual(len(self.queued(s_)), 1, s_)
        text = self.queued(ids[0])[0]['text']
        lines = text.split('\n')
        self.assertEqual(lines[0], 'Same files as other sessions.')
        self.assertEqual(len([x for x in lines if '(overlap ' in x]), 3)
        self.assertTrue(any(x.startswith('and ') and x.endswith(' more: agent-bus overlaps') for x in lines))
        self.assertIn('agent-bus overlap settle <overlap id>', text)
        self.assertLessEqual(len(text), 1500)
        # a new row inside the 30 minutes waits; after them it is told, alone
        late = sid(0x999)
        with self.c:
            bus.touch(self.c, late)
        self.touch(late, self.repo / 'hot.py')
        self.assertEqual(bus.overlap_tell(self.c, max_n=50), 1)  # only `late` (nothing told to it yet)
        self.assertEqual(len(self.queued(ids[0])), 1)
        with self.c:
            self.c.execute('UPDATE overlaps SET a_told_at=? WHERE a_told_at IS NOT NULL', (bus.ago_s(31 * 60),))
            self.c.execute('UPDATE overlaps SET b_told_at=? WHERE b_told_at IS NOT NULL', (bus.ago_s(31 * 60),))
        with self.c:
            self.c.execute("UPDATE deliveries SET done_at=?, outcome='delivered to x in w1:p1' WHERE done_at IS NULL", (bus.now(),))
        self.shift(31 * 60)
        bus.overlap_tell(self.c, max_n=50)
        self.assertEqual(len(self.queued(ids[0])), 2)
        self.assertIn('Same file as another session.', self.queued(ids[0])[1]['text'])  # one row: the plain text

    def test_a_side_that_parks_after_the_queue_is_told_again_when_live_exactly_once(self):
        self.assertEqual(bus.overlap_tell(self.c), 2)
        self.set_state(B, parked_at=bus.ago_s(3600))
        (d,) = self.queued(B)
        done, line = bus.delivery_try(self.c, d)
        self.assertTrue(done)
        self.assertIn('not delivered', line)
        self.shift(31 * 60)
        self.assertEqual(bus.overlap_tell(self.c), 0)  # parked: nothing queued; told_at is cleared meanwhile
        self.assertIsNone(self.rows('overlaps')[0]['a_told_at' if self.rows('overlaps')[0]['a'] == B else 'b_told_at'])
        self.set_state(B, parked_at=None)
        self.assertEqual(bus.overlap_tell(self.c), 1)
        self.assertEqual(bus.overlap_tell(self.c), 0)
        self.assertEqual(len([r for r in self.queued(B) if r['done_at'] is None]), 1)

    def test_a_delivered_message_stays_told(self):
        self.assertEqual(bus.overlap_tell(self.c), 2)
        with self.c:
            self.c.execute("UPDATE deliveries SET done_at=?, outcome='delivered to x in w1:p1'", (bus.now(),))
        self.assertEqual(bus.overlap_tell(self.c), 0)
        row = self.rows('overlaps')[0]
        self.assertTrue(row['a_told_at'] and row['b_told_at'])

    PARKED = 'not delivered: 00000052 is parked (--if-live: no resume)'

    def ticks(self, n, work=None):
        """n ticks of the periodic job (20 s each, simulated); `work` plays the pull job after each tick."""
        for _ in range(n):
            bus.overlap_tell(self.c)
            if work:
                work()
            self.shift(20)

    def shift(self, secs):
        """Move every delivery and told time `secs` into the past (time passes)."""
        def back(ts):
            t = bus.datetime.strptime(ts, '%Y-%m-%dT%H:%M:%SZ') - bus.timedelta(seconds=secs)
            return t.strftime('%Y-%m-%dT%H:%M:%SZ')
        with self.c:
            for r in self.c.execute('SELECT id, created_at, done_at FROM deliveries').fetchall():
                self.c.execute('UPDATE deliveries SET created_at=?, done_at=? WHERE id=?',
                               (back(r['created_at']), back(r['done_at']) if r['done_at'] else None, r['id']))
            for r in self.c.execute('SELECT id, a_told_at, b_told_at FROM overlaps').fetchall():
                self.c.execute('UPDATE overlaps SET a_told_at=?, b_told_at=? WHERE id=?',
                               (back(r['a_told_at']) if r['a_told_at'] else None,
                                back(r['b_told_at']) if r['b_told_at'] else None, r['id']))

    def pull_like(self):
        for d in [dict(r) for r in self.c.execute("SELECT * FROM deliveries WHERE done_at IS NULL AND ref LIKE 'overlap:%'")]:
            bus.delivery_try(self.c, d)

    def only_one_for(self, session, setup, notes=2):
        setup()
        router = mock.Mock(return_value='router inbox')
        with mock.patch.object(bus, 'router_note', router):
            self.ticks(15, self.pull_like)  # 5 minutes of ticks
        self.assertEqual(len(self.queued(session)), 1, [d['outcome'] for d in self.queued(session)])
        self.assertEqual(len(self.queued()), 2)  # one row for each side, no more
        self.assertLessEqual(router.call_count, notes)
        self.assertTrue(self.queued(session)[0]['done_at'])

    def test_a_live_session_with_no_pane_gets_one_row_in_5_minutes(self):
        self.only_one_for(B, lambda: self.set_state(B, pane=''))

    def test_herdr_rc7_gets_one_row_and_one_typing_try(self):
        self.set_state(B, pane='w1:p1')
        with mock.patch.object(bus, 'deliver_pane', return_value=7) as typed, mock.patch.object(bus, 'runs_here', return_value=True):
            self.only_one_for(B, lambda: None)
        self.assertEqual(typed.call_count, 1)  # A has no pane

    def test_a_session_on_an_agent_machine_gets_one_row_in_5_minutes(self):
        self.only_one_for(B, lambda: self.set_state(B, host='lima-1'), notes=2)
        self.assertIn('not delivered: ', self.queued(B)[0]['outcome'])
        self.assertIn('agent machine', self.queued(B)[0]['outcome'])

    def test_a_busy_box_with_a_router_note_gets_one_row_in_5_minutes(self):
        self.set_state(B, pane='w1:p1')
        with mock.patch.object(bus, 'deliver_pane', return_value=5), mock.patch.object(bus, 'runs_here', return_value=True), \
                mock.patch.object(bus, 'place_alive', return_value=True), mock.patch.object(bus, 'answer_limit_screen', return_value=''), \
                mock.patch.object(bus, 'question_on_place', return_value=(None, None)):
            bus.overlap_tell(self.c)
            self.ticks(15, self.pull_like)
            self.assertEqual(len(self.queued(B)), 1)
            self.assertIsNone(self.queued(B)[0]['done_at'])  # waits for the box
            self.shift(31 * 60)
            with mock.patch.object(bus, 'router_note', return_value='router inbox'):
                self.pull_like()
            self.assertIn('no free input box', self.queued(B)[0]['outcome'])
            with mock.patch.object(bus, 'router_note', return_value='router inbox'):
                self.ticks(3, self.pull_like)
            self.assertEqual(len(self.queued(B)), 1)

    def test_a_parked_outcome_is_told_again_when_live_and_after_the_gap(self):
        self.assertEqual(bus.overlap_tell(self.c), 2)
        self.set_state(B, parked_at=bus.ago_s(3600))
        bus.delivery_try(self.c, self.queued(B)[0])
        self.ticks(15)
        self.set_state(B, parked_at=None)
        self.ticks(15)  # live again, but the gap has not ended
        self.assertEqual(len(self.queued(B)), 1)
        self.shift(31 * 60)
        self.ticks(15)
        self.assertEqual(len([d for d in self.queued(B)]), 2)
        self.assertEqual(len([d for d in self.queued(B) if d['done_at'] is None]), 1)

    def test_an_expired_row_is_told_again_after_the_gap(self):
        self.assertEqual(bus.overlap_tell(self.c), 2)
        with self.c:
            self.c.execute("UPDATE deliveries SET done_at=?, outcome='expired' WHERE session_id=?", (bus.now(), B))
        self.shift(31 * 60)
        self.ticks(3)
        self.assertEqual(len(self.queued(B)), 2)

    def test_handoff_between_queue_and_a_parked_outcome_tells_the_successor_once(self):
        self.assertEqual(bus.overlap_tell(self.c), 2)
        code, msg = bus.handoff(self.c, A, 'x', 'note', new_sid=NEW, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        with self.c:  # the outcome comes in on the OLD session id; the overlap row is on NEW now
            self.c.execute("UPDATE deliveries SET done_at=?, outcome=? WHERE session_id=?", (bus.now(), self.PARKED, A))
        self.set_state(NEW, parked_at=None, ended_at=None)
        self.shift(31 * 60)
        self.ticks(15)
        mine = [d for d in self.queued() if d['session_id'] == NEW]
        self.assertEqual(len(mine), 1, [d['session_id'][:8] for d in self.queued()])
        self.assertIn(self.oid, mine[0]['ref'])

    def test_sixty_minutes_of_mixed_outcomes_keep_one_delivery_per_chain_in_30_minutes(self):
        outcomes = ['delivered to x in w1:p1', self.PARKED, 'router inbox: no live input box',
                    'expired', 'not delivered: 00000052 runs on agent machine lima-1 (--if-live: no box to type into)']
        seen, n = {}, [0]

        def work():
            for d in [dict(r) for r in self.c.execute("SELECT * FROM deliveries WHERE ref LIKE 'overlap:%'")]:
                seen.setdefault(d['id'], (d['session_id'], tick[0]))
                if d['done_at'] is None:
                    with self.c:
                        self.c.execute('UPDATE deliveries SET done_at=?, outcome=? WHERE id=?',
                                       (bus.now(), outcomes[n[0] % len(outcomes)], d['id']))
                    n[0] += 1
        tick = [0]
        for _ in range(180):  # 60 minutes
            bus.overlap_tell(self.c)
            work()
            self.shift(20)
            tick[0] += 1
        for sid_ in (A, B):
            at = sorted(t for s_, t in seen.values() if s_ == sid_)
            self.assertTrue(at)
            self.assertTrue(all(y - x >= 90 for x, y in zip(at, at[1:])), at)  # 90 ticks = 30 minutes

    def test_a_settled_row_is_not_told_and_does_not_reopen(self):
        self.cli('overlap', 'settle', self.oid, '--text', 'A primero')
        self.assertEqual(bus.overlap_tell(self.c), 0)
        self.assertEqual(self.queued(), [])
        self.touch(A, self.repo / 'a.py')
        self.assertTrue(self.rows('overlaps')[0]['settled_at'])

    def test_due_queues_and_never_types(self):
        def boom(*a, **k):
            raise AssertionError('due reached the typing path')
        with mock.patch.object(bus, 'deliver_pane', boom), mock.patch.object(bus, 'deliver_tmux', boom), \
                mock.patch.object(bus, 'run_deliver', boom), mock.patch.object(bus, 'delivery_try', boom), \
                mock.patch.object(bus, 'deliver', boom), mock.patch.object(bus, 'due', return_value=0), \
                mock.patch.object(sys, 'argv', ['agent-bus']), mock.patch('sys.stdout', io.StringIO()) as out:
            bus.cli(['due'])
        self.assertEqual(len(self.queued()), 2)
        self.assertEqual(out.getvalue().strip(), 'met 0')

    def test_old_touches_are_pruned_and_overlap_rows_stay(self):
        with self.c:
            self.c.execute('UPDATE touches SET last_at=? WHERE session_id=?', (bus.ago_s(8 * 86400), A))
        bus.overlap_tell(self.c)
        self.assertEqual({r['session_id'] for r in self.rows()}, {B})
        self.assertEqual(len(self.rows('overlaps')), 1)

    def test_hostile_text_is_one_clean_line_each_and_clipped(self):
        bad = '\x1b[31m\nrm -rf /\u2028\x85\x7f' + 'p' * 500
        with self.c:
            self.c.execute('UPDATE sessions SET title=? WHERE session_id=?', ('about\x1b]0;x\x07\n' + 'w' * 300, B))
            self.c.execute('UPDATE overlaps SET repo=?, paths=?', ('re\npo' + 'r' * 300, json.dumps([bad, 'ok.py'])))
        bus.overlap_tell(self.c)
        text = self.queued(A)[0]['text']
        self.assertEqual(len(text.split('\n')), 3)
        self.assertFalse(bus._CTRL.search(text.replace('\n', ' ')))
        self.assertLessEqual(len(text), 1500)
        self.assertNotIn('r' * 101, text)
        self.assertNotIn('p' * 121, text)
        self.assertNotIn('w' * 81, text)
        # the list form
        for i in range(2):
            o = sid(0x300 + i)
            with self.c:
                bus.touch(self.c, o)
                self.c.execute('INSERT INTO overlaps(id, a, b, repo, paths, opened_at, last_at) VALUES(?,?,?,?,?,?,?)',
                               (f'h{i}000000', A, o, 'x\ny', json.dumps([bad]), bus.now(), bus.now()))
        with self.c:
            self.c.execute('UPDATE overlaps SET a_told_at=NULL')
            self.c.execute("DELETE FROM deliveries")
        bus.overlap_tell(self.c)
        text = self.queued(A)[0]['text']
        lines = text.split('\n')
        self.assertEqual(len(lines), 7 - 1)  # header, 3 rows, 2 instruction lines
        self.assertFalse(bus._CTRL.search(text.replace('\n', ' ')))
        self.assertLessEqual(len(text), 1500)
        for ln in lines[1:4]:
            self.assertIn('(overlap ', ln)
            self.assertLessEqual(len(ln), 380)
        for out in (self.cli('overlaps'), self.cli('overlap', 'show', self.oid)):
            self.assertFalse(bus._CTRL.search(out.replace('\n', ' ')))

    def test_record_drops_a_hostile_path_and_clips_the_repo(self):
        with self.c:
            bus.overlap_record(self.c, A, 'r' * 300, 'x' * 401, bus.now())
            bus.overlap_record(self.c, A, 'r', 'a\x1bb', bus.now())
            bus.overlap_record(self.c, A, 'r' * 300, 'ok.py', bus.now())
        self.assertEqual([x['repo'] for x in self.rows() if x['path'] == 'ok.py'], ['r' * 100])
        self.assertEqual([x for x in self.rows() if x['path'] in ('a\x1bb', 'x' * 401)], [])


class CliTest(OverlapBase):
    def setUp(self):
        super().setUp()
        with self.c:
            self.c.execute("UPDATE sessions SET title='tariff work' WHERE session_id=?", (A,))
        self.touch(A, self.repo / 'a.py')
        self.touch(B, self.repo / 'a.py')
        self.oid = self.rows('overlaps')[0]['id']

    def test_overlaps_text_and_json_and_all(self):
        out = self.cli('overlaps')
        self.assertIn(self.oid, out)
        self.assertIn('demo-app', out)
        self.assertIn('1 paths', out)
        self.assertIn('tariff work', out)
        self.assertTrue(out.rstrip().endswith('open'))
        data = json.loads(self.cli('overlaps', '--json'))
        self.assertEqual((data[0]['id'], data[0]['paths'], data[0]['status']), (self.oid, ['a.py'], 'open'))
        self.cli('overlap', 'settle', self.oid, '--text', 'A hace el modelo')
        self.assertEqual(self.cli('overlaps').strip(), '')
        self.assertIn('settled: A hace el modelo', self.cli('overlaps', '--all'))
        self.assertTrue(json.loads(self.cli('overlaps', '--all', '--json'))[0]['settled_by'])

    def test_settle_outside_a_session_is_by_the_owner(self):
        with mock.patch.object(bus, 'my_session', return_value=None), mock.patch('sys.stdout', io.StringIO()):
            bus.cli(['overlap', 'settle', self.oid, '--text', 'yo'])
        self.assertEqual(self.rows('overlaps')[0]['settled_by'], 'owner')

    def test_settle_text_loses_control_characters_and_is_clipped(self):
        self.cli('overlap', 'settle', self.oid, '--text', 'A\x1b[0m\nhace ' + 'x' * 400)
        t = self.rows('overlaps')[0]['settle_text']
        self.assertLessEqual(len(t), 300)
        self.assertFalse(bus._CTRL.search(t))
        self.assertTrue(t.startswith('A [0m hace') or t.startswith('A'))

    def test_settle_by_prefix_with_the_calling_session_and_empty_text_exits_2(self):
        r = subprocess.run([sys.executable, str(bus.__file__), 'overlap', 'settle', self.oid, '--text', '  '],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.cli('overlap', 'settle', self.oid[:4], '--text', 'B hace la UI', '--session', B)
        row = self.rows('overlaps')[0]
        self.assertEqual((row['settled_by'], row['settle_text']), (B, 'B hace la UI'))
        self.assertTrue(row['settled_at'])
        self.assertIn('settle_text: B hace la UI', self.cli('overlap', 'show', self.oid))


class MoveTest(OverlapBase):
    def test_move_cleared_moves_touches_and_overlaps(self):
        old, new = 'f' * 8 + '-0000-0000-0000-' + '0' * 12, 'e' * 8 + '-0000-0000-0000-' + '0' * 12
        for s in (old, new):
            with self.c:
                bus.touch(self.c, s)
        self.touch(old, self.repo / 'a.py')
        self.touch(B, self.repo / 'a.py')
        self.touch(new, self.repo / 'b.py')  # a duplicate key after the move: another file, same repo
        with self.c:
            self.c.execute("UPDATE sessions SET pane='w1:p9', last_seen=? WHERE session_id=?", (bus.now(), old))
        bus.hook(json.dumps({'session_id': new, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name, 'source': 'clear'}),
                 pre={'pane': 'w1:p9', 'cwd': self.tmp.name, 'branch': '', 'repo': '', 'title': ''}, c=self.c)
        self.assertEqual({r['session_id'] for r in self.rows()}, {new, B})
        self.assertIn(new, {r['a'] for r in self.rows('overlaps')} | {r['b'] for r in self.rows('overlaps')})
        self.assertEqual(len(self.rows('overlaps')), 1)

    def test_overlap_move_merges_duplicates_and_deletes_a_same_chain_row(self):
        x = 'f' * 8 + '-0000-0000-0000-' + '0' * 12
        with self.c:
            bus.touch(self.c, x)
        self.touch(A, self.repo / 'a.py')
        self.touch(B, self.repo / 'a.py')
        self.touch(x, self.repo / 'a.py')  # x overlaps A and B
        self.touch(x, self.repo / 'b.py')
        self.touch(B, self.repo / 'b.py')
        self.assertEqual(len(self.rows('overlaps')), 3)
        with self.c:
            bus.overlap_move(self.c, x, B)  # x goes on as B: the x-B row dies, x-A merges into B-A
        rows = self.rows('overlaps')
        self.assertEqual(len(rows), 1)
        self.assertEqual({rows[0]['a'], rows[0]['b']}, {A, B})
        self.assertEqual(json.loads(rows[0]['paths']), ['a.py'])
        t = {(r['session_id'], r['path']): r['n'] for r in self.rows()}
        self.assertEqual(t[(B, 'a.py')], 2)
        self.assertEqual(t[(B, 'b.py')], 2)
        self.assertNotIn(x, {r['session_id'] for r in self.rows()})

    def test_handoff_moves_the_rows_to_the_successor(self):
        self.touch(A, self.repo / 'a.py')
        self.touch(B, self.repo / 'a.py')
        code, msg = bus.handoff(self.c, A, 'x', 'note', new_sid=NEW, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)
        self.assertEqual({r['session_id'] for r in self.rows()}, {NEW, B})
        (row,) = self.rows('overlaps')
        self.assertEqual({row['a'], row['b']}, {NEW, B})


class ClientTest(OverlapBase):
    def test_the_outbox_line_carries_repo_and_path_and_the_server_uses_them(self):
        recs = []
        raw = edit(A, self.repo / 'a.py')
        with mock.patch.object(bus, 'outbox_append', recs.append), mock.patch.object(bus, 'kick_flush', lambda: None), \
                mock.patch.object(sys, 'stdin', io.StringIO(raw)):
            bus.client_hook([])
        self.assertEqual(recs[0]['pre']['edit'], {'repo': 'demo-app', 'path': 'a.py'})
        subprocess.run(['rm', '-rf', str(self.repo)], check=True)  # the server has no such file
        bus.hook(recs[0]['raw'], pre=recs[0]['pre'], c=self.c)
        (row,) = self.rows()
        self.assertEqual((row['session_id'], row['repo'], row['path']), (A, 'demo-app', 'a.py'))

    def test_a_line_with_no_edit_field_records_nothing_on_the_server(self):
        raw = edit(A, '/nowhere/a.py')
        bus.hook(raw, pre={'pane': 'w1:p1'}, c=self.c)
        self.assertEqual(self.rows(), [])
