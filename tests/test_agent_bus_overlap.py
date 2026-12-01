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


class TellTest(OverlapBase):
    def setUp(self):
        super().setUp()
        self.touch(A, self.repo / 'a.py')
        self.touch(B, self.repo / 'a.py')
        self.oid = self.rows('overlaps')[0]['id']

    def test_each_live_side_is_told_once_and_never_twice(self):
        with mock.patch.object(bus, 'deliver', return_value='delivered') as d:
            self.assertEqual(bus.overlap_tell(self.c), 2)
            self.assertEqual(bus.overlap_tell(self.c), 0)
        sent = {c.args[1]: c for c in d.call_args_list}
        self.assertEqual(set(sent), {A, B})
        for sid, other in ((A, B), (B, A)):
            call = sent[sid]
            self.assertEqual(call.kwargs['ref'], f'overlap:{self.oid}:' + ('a' if self.rows('overlaps')[0]['a'] == sid else 'b'))
            self.assertEqual((call.kwargs['source'], call.kwargs['live_only']), ('agent-bus', True))
            text = call.args[2]
            self.assertTrue(text.startswith('Same file as another session.'))
            self.assertIn(f'session {other[:8]}', text)
            self.assertIn('demo-app: a.py', text)
            self.assertIn(f'agent-bus note {other}', text)
            self.assertIn(f'agent-bus overlap settle {self.oid} --text', text)
        row = self.rows('overlaps')[0]
        self.assertTrue(row['a_told_at'] and row['b_told_at'])

    def test_a_parked_side_is_told_only_when_it_is_live(self):
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=? WHERE session_id=?', (bus.now(), B))
        with mock.patch.object(bus, 'deliver', return_value='ok') as d:
            self.assertEqual(bus.overlap_tell(self.c), 1)
            self.assertEqual([c.args[1] for c in d.call_args_list], [A])
            with self.c:
                self.c.execute('UPDATE sessions SET parked_at=NULL WHERE session_id=?', (B,))
            self.assertEqual(bus.overlap_tell(self.c), 1)
            self.assertEqual(d.call_args_list[-1].args[1], B)

    def test_an_ended_other_side_changes_line_2_and_an_ended_side_gets_nothing(self):
        with self.c:
            self.c.execute('UPDATE sessions SET ended_at=? WHERE session_id=?', (bus.now(), B))
        with mock.patch.object(bus, 'deliver', return_value='ok') as d:
            self.assertEqual(bus.overlap_tell(self.c), 1)
        text = d.call_args.args[2]
        self.assertEqual(d.call_args.args[1], A)
        self.assertIn('That session ended. Check its branch or pull request', text)
        self.assertNotIn('agent-bus note', text)

    def test_the_real_send_path_queues_one_delivery_for_each_side(self):
        self.assertEqual(bus.overlap_tell(self.c), 2)
        refs = {r[0] for r in self.c.execute("SELECT ref FROM deliveries")}
        self.assertEqual(refs, {f'overlap:{self.oid}:a', f'overlap:{self.oid}:b'})
        self.assertEqual(bus.overlap_tell(self.c), 0)

    def test_a_settled_row_is_not_told_and_does_not_reopen(self):
        self.cli('overlap', 'settle', self.oid, '--text', 'A primero')
        with mock.patch.object(bus, 'deliver') as d:
            self.assertEqual(bus.overlap_tell(self.c), 0)
        d.assert_not_called()
        self.touch(A, self.repo / 'a.py')
        self.assertTrue(self.rows('overlaps')[0]['settled_at'])

    def test_due_runs_the_tell(self):
        with mock.patch.object(bus, 'deliver', return_value='ok') as d:
            with mock.patch.object(bus, 'due', return_value=0):
                with mock.patch.object(sys, 'argv', ['agent-bus']), mock.patch('sys.stdout', io.StringIO()) as out:
                    bus.cli(['due'])
        self.assertEqual(d.call_count, 2)
        self.assertEqual(out.getvalue().strip(), 'met 0')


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
