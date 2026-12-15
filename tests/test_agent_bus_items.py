"""agent-bus initiative items: who has each item, stats, commands, computed initiative output, park."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _isolate  # noqa: F401,E402
import importlib.machinery, importlib.util, json, subprocess, tempfile, unittest
from unittest import mock
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / 'bin/agent-bus'
loader = importlib.machinery.SourceFileLoader('agent_bus_items', str(PATH))
spec = importlib.util.spec_from_loader('agent_bus_items', loader)
bus = importlib.util.module_from_spec(spec)
loader.exec_module(bus)


def sid(ch):
    return ch * 8 + '-0000-0000-0000-' + '0' * 12
A, B, C = sid('a'), sid('b'), sid('c')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ['AGENT_BUS_DB'] = os.path.join(self.tmp.name, 'bus.db')
        os.environ['AGENT_BUS_STATE_DIR'] = self.tmp.name
        os.environ['AGENT_BUS_NO_MOVE'] = '1'
        self.c = bus.connect()
        for s in (A, B):
            with self.c:
                bus.touch(self.c, s)
        bus.initiative_set(self.c, 'demo', None, title='Demo')

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def run_cli(self, *a):
        env = dict(os.environ, CLAUDE_SESSION_ID='')
        return subprocess.run([sys.executable, str(PATH), *a], capture_output=True, text=True, env=env, timeout=20)

    def cli(self, *a, code=0):
        r = self.run_cli(*a)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r

    def js(self, *a, code=0):
        return json.loads(self.cli(*a, code=code).stdout)

    def add(self, title, *extra, slug='demo'):
        return self.js('initiative', 'item', 'add', slug, '--title', title, *extra)['id']

    def who(self, iid):
        d = self.js('initiative', 'items', 'demo', '--json', '--all')
        return {x['id']: x['who'] for x in d['items']}[iid]


class WhoTest(Base):
    def test_who_for_each_case(self):
        o = self.add('o', '--waits', 'Cris', '--wait-kind', 'owner')
        p = self.add('p', '--waits', 'Alex', '--wait-kind', 'person')
        a = self.add('a')
        self.cli('initiative', 'item', 'take', str(a), '--session', A)
        g = self.add('g')
        self.cli('initiative', 'item', 'take', str(g), '--session', sid('9'))  # a session the bus does not know... touched below
        d = self.add('d')
        self.cli('initiative', 'item', 'done', str(d))
        x = self.add('x')
        self.cli('initiative', 'item', 'drop', str(x), '--why', 'no aplica')
        fr = self.add('fr')
        self.assertEqual([self.who(i) for i in (o, p, a, d, x, fr)], ['owner', 'person', 'agent', '', '', 'free'])
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at='2026-01-01T00:00:00Z' WHERE session_id=?", (sid('9'),))
        self.assertEqual(self.who(g), 'free')  # holder gone

    def test_wait_beats_holder_and_parked_holder_counts(self):
        a = self.add('a')
        self.cli('initiative', 'item', 'take', str(a), '--session', A)
        self.cli('initiative', 'item', 'wait', str(a), '--on', 'Cris', '--kind', 'owner')
        self.assertEqual(self.who(a), 'owner')
        self.cli('initiative', 'item', 'unblock', str(a))
        with self.c:
            self.c.execute("UPDATE sessions SET parked_at='2026-01-01T00:00:00Z', ended_at='2026-01-01T00:00:00Z' "
                           "WHERE session_id=?", (A,))
        self.assertEqual(self.who(a), 'agent')


class StatsTest(Base):
    def stats(self):
        return bus.initiative_item_stats(self.c, 'demo')

    def test_none_without_items(self):
        self.assertIsNone(self.stats())

    def test_deferred_is_not_an_owner_wait(self):
        a = self.add('later', '--waits', 'Diferido por decisión del dueño', '--wait-kind', 'deferred')
        self.add('o', '--waits', 'Cris', '--wait-kind', 'owner')
        s = self.stats()
        self.assertEqual((s['wait_owner'], s['wait_deferred'], s['wait_other'], s['free'], s['flow']),
                         (1, 1, 0, 0, 'waiting'))
        self.cli('initiative', 'item', 'wait', str(a), '--on', 'Cris decide', '--kind', 'owner')
        s = self.stats()
        self.assertEqual((s['wait_owner'], s['wait_deferred']), (2, 0))

    def test_deferred_item_is_not_taken_until_unblocked(self):
        a = self.add('later', '--waits', 'Diferido por decisión del dueño', '--wait-kind', 'deferred')
        s = self.stats()
        self.assertEqual((s['flow'], s['free'], s['wait_owner'], s['wait_deferred']), ('waiting', 0, 0, 1))
        r = self.js('initiative', 'item', 'take', str(a), '--session', A, code=2)
        self.assertIn('deferred', r['error'])
        self.assertEqual(self.who(a), 'deferred')
        self.cli('initiative', 'item', 'unblock', str(a))
        self.assertEqual(self.who(a), 'free')
        self.js('initiative', 'item', 'take', str(a), '--session', A)
        self.assertEqual(self.who(a), 'agent')

    def test_flows(self):
        a = self.add('a')
        self.assertEqual(self.stats()['flow'], 'free')
        self.cli('initiative', 'item', 'take', str(a), '--session', A)
        s = self.stats()
        self.assertEqual((s['flow'], s['doing'], s['free'], s['total']), ('moving', 1, 0, 1))
        self.cli('initiative', 'item', 'wait', str(a), '--on', 'una fecha', '--kind', 'date')
        s = self.stats()
        self.assertEqual((s['flow'], s['wait_other']), ('waiting', 1))
        self.add('o', '--waits', 'Cris', '--wait-kind', 'owner')
        self.add('p', '--waits', 'Ana', '--wait-kind', 'person')
        s = self.stats()
        self.assertEqual((s['wait_owner'], s['wait_person'], s['wait_other'], s['flow']), (1, 1, 1, 'waiting'))
        for i in range(1, 4):
            self.cli('initiative', 'item', 'done', str(i))
        s = self.stats()
        self.assertEqual((s['flow'], s['done'], s['total']), ('done', 3, 3))
        self.cli('initiative', 'item', 'drop', '3', '--why', 'x')  # dropped: out of the total
        self.assertEqual(self.stats()['total'], 2)


class CommandTest(Base):
    def test_duplicate_and_if_new(self):
        a = self.add('Punto uno')
        r = self.js('initiative', 'item', 'add', 'demo', '--title', '  punto UNO ', code=2)
        self.assertIn('error', r)
        r = self.js('initiative', 'item', 'add', 'demo', '--title', 'punto uno', '--if-new')
        self.assertEqual(r, {'id': a, 'existing': True})
        self.cli('initiative', 'item', 'drop', str(a), '--why', 'x')
        self.assertNotEqual(self.add('Punto uno'), a)  # a dropped title can come back

    def test_add_refusals(self):
        for args in (('--title', ''), ('--title', 'x' * 201), ('--title', 'a', '--lane', 'huge'),
                     ('--title', 'a', '--source', 'jira'), ('--title', 'a', '--waits', 'Cris'),
                     ('--title', 'a', '--wait-kind', 'owner'), ('--title', 'a', '--waits', 'x', '--wait-kind', 'bad')):
            self.assertIn('error', self.js('initiative', 'item', 'add', 'demo', *args, code=2), args)
        self.assertIn('error', self.js('initiative', 'item', 'add', 'nope-x', '--title', 'a', code=2))
        bus.initiative_set(self.c, 'fin', None, title='Fin', state='done')
        self.assertIn('error', self.js('initiative', 'item', 'add', 'fin', '--title', 'a', code=2))

    def test_add_take_joins(self):
        r = self.js('initiative', 'item', 'add', 'demo', '--title', 'a', '--take', '--session', A)
        self.assertEqual(self.who(r['id']), 'agent')
        self.assertTrue(bus.owners(self.c, 'initiative', 'demo'))

    def test_take_release_and_gone_holder(self):
        i = self.add('a')
        self.js('initiative', 'item', 'take', str(i), '--session', A)
        r = self.js('initiative', 'item', 'take', str(i), '--session', B, code=2)
        self.assertIn(A[:8], r['error'])
        self.js('initiative', 'item', 'release', str(i), '--session', A)
        row = self.c.execute('SELECT state, holder FROM initiative_items WHERE id=?', (i,)).fetchone()
        self.assertEqual((row['state'], row['holder']), ('open', ''))
        self.js('initiative', 'item', 'take', str(i), '--session', B)
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at='2026-01-01T00:00:00Z' WHERE session_id=?", (B,))
        self.js('initiative', 'item', 'take', str(i), '--session', A)  # B is gone
        self.assertEqual(self.c.execute('SELECT holder FROM initiative_items WHERE id=?', (i,)).fetchone()[0], A)

    def test_take_needs_session_and_open_item(self):
        i = self.add('a')
        with self.assertRaises(bus.ItemError):
            bus.item_take(self.c, i, None)
        self.cli('initiative', 'item', 'done', str(i))
        self.assertIn('error', self.js('initiative', 'item', 'take', str(i), '--session', A, code=2))

    def test_wait_unblock_done_reopen(self):
        i = self.add('a')
        self.cli('initiative', 'item', 'wait', str(i), '--on', 'Cris', '--kind', 'owner', '--ref', 'card-1')
        row = self.c.execute('SELECT * FROM initiative_items WHERE id=?', (i,)).fetchone()
        self.assertEqual((row['waits_on'], row['wait_kind'], row['ref']), ('Cris', 'owner', 'card-1'))
        self.assertTrue(row['wait_since'])
        self.cli('initiative', 'item', 'unblock', str(i))
        row = self.c.execute('SELECT * FROM initiative_items WHERE id=?', (i,)).fetchone()
        self.assertEqual((row['waits_on'], row['wait_kind'], row['wait_since']), ('', '', None))
        self.cli('initiative', 'item', 'wait', str(i), '--on', 'x', '--kind', 'date')
        self.cli('initiative', 'item', 'done', str(i), '--ref', 'pr-1')
        row = self.c.execute('SELECT * FROM initiative_items WHERE id=?', (i,)).fetchone()
        self.assertEqual((row['state'], row['wait_kind'], row['ref']), ('done', '', 'pr-1'))
        self.assertTrue(row['done_at'])
        self.cli('initiative', 'item', 'reopen', str(i))
        row = self.c.execute('SELECT * FROM initiative_items WHERE id=?', (i,)).fetchone()
        self.assertEqual((row['state'], row['holder'], row['done_at']), ('open', '', None))
        self.assertIn('error', self.js('initiative', 'item', 'wait', str(i), '--on', 'x', '--kind', 'bad', code=2))

    def test_drop_needs_why_and_writes_event(self):
        i = self.add('Cosa')
        self.assertIn('error', self.js('initiative', 'item', 'drop', str(i), code=2))
        self.cli('initiative', 'item', 'drop', str(i), '--why', 'ya no hace falta')
        self.assertIsNone(self.c.execute("SELECT text FROM initiative_notes WHERE slug='demo'").fetchone())
        ev = self.c.execute("SELECT data FROM events WHERE type='item_drop'").fetchone()[0]
        self.assertIn('ya no hace falta', ev)

    def test_move_and_list(self):
        a, b, c = self.add('a'), self.add('b'), self.add('c')
        ids = lambda: [x['id'] for x in self.js('initiative', 'items', 'demo', '--json')['items']]
        self.assertEqual(ids(), [a, b, c])
        self.cli('initiative', 'item', 'move', str(c), '--first')
        self.assertEqual(ids(), [c, a, b])
        self.cli('initiative', 'item', 'move', str(c), '--before', str(b))
        self.assertEqual(ids(), [a, c, b])
        self.cli('initiative', 'item', 'move', str(a), '--last')
        self.assertEqual(ids(), [c, b, a])
        bus.initiative_set(self.c, 'other', None, title='Other')
        o = self.add('o', slug='other')
        self.assertIn('error', self.js('initiative', 'item', 'move', str(a), '--before', str(o), code=2))
        self.cli('initiative', 'item', 'done', str(a))
        self.assertEqual(ids(), [c, b])
        self.assertEqual(len(self.js('initiative', 'items', 'demo', '--json', '--all')['items']), 3)

    def test_edit_and_table(self):
        i = self.add('a')
        self.cli('initiative', 'item', 'edit', str(i), '--title', 'nuevo', '--lane', 'large', '--ref', 'r')
        row = self.c.execute('SELECT title, lane, ref FROM initiative_items WHERE id=?', (i,)).fetchone()
        self.assertEqual(tuple(row), ('nuevo', 'large', 'r'))
        out = self.cli('initiative', 'items', 'demo').stdout
        self.assertIn('nuevo', out)
        self.assertEqual(out.splitlines()[0].split(), ['id', 'who', 'state', 'lane', 'title', 'waits_on', 'holder', 'ref'])


class ComputedTest(Base):
    def test_list_json_with_items(self):
        bus.initiative_set(self.c, 'demo', A, state='active', progress=(1, 10, 2))
        for t in ('l1', 'l2', 'l3', 'l4'):
            self.add(t)
        self.add('o', '--waits', 'Cris', '--wait-kind', 'owner')
        d = self.js('initiatives', '--json')[0]
        self.assertEqual(d['state'], 'active')
        self.assertEqual(d['next_step'], 'Libres (4): l1 · l2 · l3 · y 1 más')
        self.assertEqual(d['waits_on'], '1 esperan a Cris')
        self.assertEqual((d['progress_done'], d['progress_total'], d['progress_doing']), (0, 5, 0))
        self.assertEqual(d['progress_typed'], {'done': 1, 'total': 10, 'doing': 2})
        self.assertEqual((d['state_typed'], d['next_step_typed'], d['waits_on_typed']), ('active', None, ''))
        self.assertEqual(d['items']['free'], 4)
        self.assertEqual(self.js('initiative', 'show', 'demo')['open_items'][0]['title'], 'l1')

    def test_deferred_summary(self):
        self.add('a', '--waits', 'Cris', '--wait-kind', 'owner')
        b = self.add('b', '--waits', 'Cris', '--wait-kind', 'owner')
        self.cli('initiative', 'item', 'wait', str(b), '--on', 'Se retoma cuando el dueño lo pida', '--kind', 'deferred')
        d = self.js('initiatives', '--json')[0]
        self.assertEqual(d['waits_on'], '1 esperan a Cris · 1 diferidos por decisión del dueño')
        self.assertEqual((d['items']['wait_owner'], d['items']['wait_deferred']), (1, 1))
        rows = self.js('initiative', 'items', 'demo', '--json')['items']
        self.assertEqual([x['who'] for x in rows], ['owner', 'deferred'])

    def test_waiting_paused_and_summary(self):
        a = self.add('a', '--waits', 'Cris', '--wait-kind', 'owner')
        self.add('b', '--waits', 'Ana', '--wait-kind', 'person')
        self.add('c', '--waits', 'lunes', '--wait-kind', 'date')
        d = self.js('initiatives', '--json')[0]
        self.assertEqual((d['state'], d['next_step'], d['waits_on']),
                         ('waiting', 'Sin puntos libres', '1 esperan a Cris · 1 a una persona · 1 a una fecha o liberación'))
        bus.initiative_set(self.c, 'demo', A, state='paused')
        d = self.js('initiatives', '--json')[0]
        self.assertEqual((d['state'], d['state_typed']), ('paused', 'paused'))
        self.assertTrue(a)

    def test_all_done_next_step(self):
        a = self.add('a')
        self.cli('initiative', 'item', 'done', str(a))
        d = self.js('initiatives', '--json')[0]
        self.assertEqual((d['state'], d['next_step']), ('active', 'Todos los puntos están hechos. Proponer «hecha» al dueño.'))

    def test_without_items_unchanged(self):
        d = self.js('initiatives', '--json')[0]
        self.assertNotIn('items', d)
        self.assertNotIn('progress_typed', d)
        self.assertEqual((d['state'], d['next_step'], d['waits_on']), ('active', None, None))

    def test_note_state_waiting_ignored_with_items_only(self):
        r = self.cli('initiative', 'note', 'demo', '--session', A, '--text', 'n1', '--state', 'waiting', '--waits', 'x',
                     '--next', 'y')
        row = self.c.execute("SELECT state, waits_on, next_step FROM initiatives WHERE slug='demo'").fetchone()
        self.assertEqual(tuple(row), ('waiting', 'x', 'y'))  # no items: applied
        self.add('a')
        bus.initiative_set(self.c, 'demo', A, state='active')
        r = self.cli('initiative', 'note', 'demo', '--session', A, '--text', 'n2', '--state', 'waiting', '--waits', 'z',
                     '--next', 'w')
        self.assertIn('computed from the items', r.stderr)
        row = self.c.execute("SELECT state, waits_on, next_step FROM initiatives WHERE slug='demo'").fetchone()
        self.assertEqual(row['state'], 'active')
        self.assertNotEqual(row['next_step'], 'w')
        self.assertNotEqual(row['waits_on'], 'z')
        self.assertEqual(self.c.execute("SELECT count(*) FROM initiative_notes").fetchone()[0], 2)  # text still written
        self.cli('initiative', 'note', 'demo', '--session', A, '--text', 'n3', '--state', 'paused')
        self.assertEqual(self.c.execute("SELECT state FROM initiatives WHERE slug='demo'").fetchone()[0], 'paused')


class MirrorTest(Base):
    def sync(self, rows, code=0):
        f = Path(self.tmp.name) / 'rows.json'
        f.write_text(json.dumps(rows))
        return self.js('initiative', 'item', 'sync-mirror', 'demo', '--json-file', str(f), code=code)

    def row(self, n=1, **kw):
        return dict({'source_ref': f'o/r#{n}', 'title': f'#{n} T', 'ref': f'https://x/{n}', 'state': 'open', 'holder': ''}, **kw)

    def items(self):
        return self.js('initiative', 'items', 'demo', '--json', '--all')['items']

    def test_insert_update_done_idempotent(self):
        self.assertEqual(self.sync([self.row(1), self.row(2)]), {'inserted': 2, 'updated': 0, 'done': 0, 'unchanged': 0})
        self.assertEqual(self.sync([self.row(1), self.row(2)]), {'inserted': 0, 'updated': 0, 'done': 0, 'unchanged': 2})
        r = self.sync([self.row(1, title='#1 New', state='doing', holder=A)])
        self.assertEqual(r, {'inserted': 0, 'updated': 1, 'done': 0, 'unchanged': 0})
        it = {x['source_ref']: x for x in self.items()}
        self.assertEqual((it['o/r#1']['title'], it['o/r#1']['state'], it['o/r#1']['holder'], it['o/r#1']['source']),
                         ('#1 New', 'doing', A, 'github'))
        self.assertEqual(self.who(it['o/r#1']['id']), 'agent')
        r = self.sync([self.row(1, state='done')])  # row 2 is absent: left as it is
        self.assertEqual(r, {'inserted': 0, 'updated': 0, 'done': 1, 'unchanged': 0})
        it = {x['source_ref']: x for x in self.items()}
        self.assertEqual((it['o/r#1']['state'], it['o/r#2']['state']), ('done', 'open'))
        self.assertTrue(it['o/r#1']['done_at'])
        self.assertEqual(self.sync([self.row(1, state='done')])['unchanged'], 1)

    def test_bad_input(self):
        for rows in ([{'title': 'x'}], [self.row(1, state='dropped')], {'a': 1}):
            self.assertIn('error', self.sync(rows, code=2))
        self.assertEqual(self.items(), [])

    def test_mirrored_item_is_read_only(self):
        self.sync([self.row(1)])
        i = str(self.items()[0]['id'])
        for args in (('edit', i, '--title', 'x'), ('done', i), ('drop', i, '--why', 'x'),
                     ('wait', i, '--on', 'Cris', '--kind', 'owner'), ('unblock', i), ('take', i, '--session', A),
                     ('release', i), ('reopen', i), ('move', i, '--first')):
            r = self.js('initiative', 'item', *args, code=2)
            self.assertIn('GitHub owns this item: change the issue (https://x/1)', r['error'], args)
        self.assertEqual(self.items()[0]['state'], 'open')
        self.assertEqual(len(self.js('initiative', 'items', 'demo', '--json')['items']), 1)  # listing works


class MirrorViewTest(Base):
    """Mirrored rows show in the list only: the computed view of the initiative ignores them."""
    def rows(self, n=3):
        return [{'source_ref': f'o/r#{i}', 'title': f'#{i} T', 'ref': f'https://x/{i}', 'state': 'open'} for i in range(1, n + 1)]

    def test_waiting_initiative_unchanged_by_sync(self):
        self.cli('initiative', 'note', 'demo', '--session', A, '--text', 'estado', '--state', 'waiting',
                 '--next', 'paso escrito', '--waits', 'Cris', '--progress', '2/5')
        before = self.js('initiatives', '--json')[0]
        bus.item_sync_mirror(self.c, 'demo', self.rows(), 'test')
        after = self.js('initiatives', '--json')[0]
        for k in ('state', 'next_step', 'waits_on', 'progress_done', 'progress_total'):
            self.assertEqual(after[k], before[k], k)
        self.assertEqual(after['state'], 'waiting')
        self.assertNotIn('items', after)
        items = self.js('initiative', 'items', 'demo', '--json')
        self.assertEqual(len(items['items']), 3)
        self.assertIsNone(items['stats'])
        show = self.js('initiative', 'show', 'demo')
        self.assertEqual(len(show['mirrored_items']), 3)
        self.assertIn('github', self.cli('initiative', 'items', 'demo').stdout)

    def test_native_items_count_without_mirrored(self):
        self.add('native')
        bus.item_sync_mirror(self.c, 'demo', self.rows(), 'test')
        d = self.js('initiatives', '--json')[0]
        self.assertEqual((d['items']['total'], d['items']['free']), (1, 1))
        self.assertNotIn('#1 T', d['next_step'])

    def test_add_and_edit_refuse_source_github(self):
        r = self.js('initiative', 'item', 'add', 'demo', '--title', 'a', '--source', 'github', code=2)
        self.assertIn('only sync-mirror writes GitHub items', r['error'])
        i = self.add('b')
        r = self.js('initiative', 'item', 'edit', str(i), '--source', 'github', code=2)
        self.assertIn('only sync-mirror writes GitHub items', r['error'])
        bus.item_sync_mirror(self.c, 'demo', self.rows(1), 'test')
        g = self.c.execute("SELECT id FROM initiative_items WHERE source='github'").fetchone()[0]
        self.assertIn('GitHub owns', self.js('initiative', 'item', 'edit', str(g), '--source', 'native', code=2)['error'])

    def test_unique_index_and_lost_race(self):
        bus.item_sync_mirror(self.c, 'demo', self.rows(1), 'test')
        with self.assertRaises(bus.sqlite3.IntegrityError):
            self.c.execute("INSERT INTO initiative_items(slug, title, source, source_ref) VALUES('demo','x','github','o/r#1')")
        # a run that read "no row" before another run inserted it: the insert does nothing, the row is updated
        real = self.c.execute
        calls = []
        class Cx:
            def __getattr__(s, n): return getattr(self.c, n)
            def __enter__(s): return self.c.__enter__()
            def __exit__(s, *a): return self.c.__exit__(*a)
            def execute(s, sql, *a):
                if sql.startswith('SELECT * FROM initiative_items WHERE slug=? AND source=') and not calls:
                    calls.append(1)
                    return real('SELECT * FROM initiative_items WHERE 0')
                return real(sql, *a)
        r = bus.item_sync_mirror(Cx(), 'demo', [dict(self.rows(1)[0], title='#1 New')], 'test')
        self.assertEqual(r, {'inserted': 0, 'updated': 1, 'done': 0, 'unchanged': 0})
        self.assertEqual(self.c.execute("SELECT count(*) FROM initiative_items WHERE source='github'").fetchone()[0], 1)

    def test_only_mirrored_rows_keep_typed_set_values(self):
        bus.item_sync_mirror(self.c, 'demo', self.rows(2), 'test')
        r = self.run_cli('initiative', 'set', 'demo', '--state', 'waiting', '--next', 'paso', '--waits', 'Cris')
        self.assertNotIn('computed from the items', r.stderr)
        d = self.js('initiative', 'show', 'demo')
        self.assertEqual((d['state'], d['next_step'], d['waits_on']), ('waiting', 'paso', 'Cris'))

    def test_native_title_may_equal_mirrored_title(self):
        bus.item_sync_mirror(self.c, 'demo', self.rows(1), 'test')
        self.assertTrue(self.add('#1 T'))

    def test_insert_touches_initiative(self):
        self.c.execute("UPDATE initiatives SET updated_at='2020-01-01T00:00:00Z' WHERE slug='demo'")
        bus.item_sync_mirror(self.c, 'demo', self.rows(1), 'test')
        self.assertGreater(self.c.execute("SELECT updated_at FROM initiatives WHERE slug='demo'").fetchone()[0], '2021')


class ParkTest(Base):
    def park(self, skip=None):
        with self.c:
            self.c.execute("UPDATE sessions SET cwd=? WHERE session_id=?", (self.tmp.name, A))
        with mock.patch.object(bus, 'spawn_stage', lambda s: None), mock.patch.object(bus, 'tab_of_pane', lambda p: None), \
                mock.patch.object(bus, 'observe_model', lambda *a, **k: None):
            return bus.park(self.c, A, ['time:+3h'], 'x', '', allow_dirty=True, polar_fn=lambda s: [], skip_items=skip)

    def setUp(self):
        super().setUp()
        self.cli('initiative', 'join', 'demo', '--session', A)
        self.cli('initiative', 'note', 'demo', '--session', A, '--text', 'estado')

    def test_refused_with_free_item_then_skip(self):
        i = self.add('Punto libre')
        code, msg = self.park()
        self.assertEqual(code, 2, msg)
        self.assertIn(f'{i}: Punto libre', msg)
        self.assertIn('Do a free item of this initiative before you park', msg)
        self.assertIn('--skip-items', msg)
        self.assertEqual(self.c.execute('SELECT parked_at FROM sessions WHERE session_id=?', (A,)).fetchone()[0], None)
        code, msg = self.park('sin acceso')
        self.assertEqual(code, 0, msg)
        # the skip is an event, not a note: the last note stays the real status note
        self.assertEqual(self.c.execute("SELECT text FROM initiative_notes ORDER BY id DESC LIMIT 1").fetchone()[0], 'estado')
        ev = self.c.execute("SELECT data FROM events WHERE type='park_skip_items'").fetchone()[0]
        self.assertIn('sin acceso', ev)

    def test_note_due_text_depends_on_items(self):
        with self.c:
            self.c.execute("UPDATE initiative_notes SET at='2020-01-01T00:00:00Z'")
        code, msg = self.park()
        self.assertEqual(code, 2)
        self.assertIn('--state waiting --waits', msg)  # no items: old advice
        self.add('o', '--waits', 'Cris', '--wait-kind', 'owner')
        code, msg = self.park()
        self.assertEqual(code, 2)
        self.assertNotIn('--state waiting', msg)
        self.assertIn('item wait <id> --on', msg)

    def test_mirrored_free_item_does_not_refuse(self):
        bus.item_sync_mirror(self.c, 'demo', [{'source_ref': 'o/r#1', 'title': '#1 x', 'state': 'open'}], 'test')
        self.assertEqual(self.park()[0], 0)

    def test_allowed_when_no_item_is_free(self):
        self.add('o', '--waits', 'Cris', '--wait-kind', 'owner')
        self.assertEqual(self.park()[0], 0)


class ReviewFixTest(Base):
    def test_drop_writes_event_not_note(self):
        self.cli('initiative', 'note', 'demo', '--session', A, '--text', 'estado real')
        a = self.add('a')
        self.cli('initiative', 'item', 'drop', str(a), '--why', 'no aplica', '--session', A)
        last = self.js('initiatives', '--json')[0]['last_note']['text']
        self.assertEqual(last, 'estado real')
        self.assertEqual(self.c.execute("SELECT count(*) FROM events WHERE type='item_drop'").fetchone()[0], 1)

    def test_take_race_loses(self):
        i = self.add('a')
        r = bus.item_get(self.c, i)  # session A reads the free item
        bus.item_take(self.c, i, B)  # session B takes it meanwhile
        with self.assertRaises(bus.ItemError) as e:
            with self.c:
                bus.item_write(self.c, i, A, guard=(['open', 'doing'], r['holder'] or ''), holder=A, state='doing')
        self.assertIn('was taken meanwhile', str(e.exception))
        self.assertEqual(bus.item_get(self.c, i)['holder'], B)

    def test_take_of_ended_holder_succeeds(self):
        i = self.add('a')
        bus.item_take(self.c, i, B)
        with self.c:
            self.c.execute("UPDATE sessions SET ended_at='2026-01-01T00:00:00Z' WHERE session_id=?", (B,))
        self.assertEqual(bus.item_take(self.c, i, A)['holder'], A)

    def test_state_guard_on_done(self):
        i = self.add('a')
        r = bus.item_get(self.c, i)
        self.cli('initiative', 'item', 'drop', str(i), '--why', 'x')
        with self.assertRaises(bus.ItemError):
            with self.c:
                bus.item_write(self.c, i, A, guard=([r['state']], None), state='done')

    def test_reopen_and_edit_check_duplicates(self):
        one = self.add('two')
        self.cli('initiative', 'item', 'drop', str(one), '--why', 'x')
        self.add('two')
        self.cli('initiative', 'item', 'reopen', str(one), code=2)
        other = self.add('three')
        self.cli('initiative', 'item', 'edit', str(other), '--title', 'Two', code=2)

    def test_add_take_failed_join_reports_error(self):
        r = self.run_cli('initiative', 'item', 'add', 'demo', '--title', 'x', '--take', '--session', 'nope')
        # an unknown session still joins; the add must not leave a half-done state either way
        n = self.c.execute("SELECT count(*) FROM initiative_items").fetchone()[0]
        self.assertEqual(n, 1 if r.returncode == 0 else 0, r.stdout + r.stderr)


class HolderFollowsSuccessorTest(Base):
    """An item holder follows the session that continues its holder (handoff, fresh wake, /clear)."""
    def holder(self, iid):
        return self.c.execute('SELECT holder FROM initiative_items WHERE id=?', (iid,)).fetchone()[0]

    def taken(self, title='x', *extra):
        i = self.add(title, *extra)
        self.cli('initiative', 'item', 'take', str(i), '--session', A)
        return i

    def handoff(self):
        code, msg = bus.handoff(self.c, A, 'x', 'n', new_sid=C, allow_dirty=True, spawn=False)
        self.assertEqual(code, 0, msg)

    def test_handoff_moves_open_items_and_keeps_wait_fields(self):
        i = self.taken('w', '--waits', 'Alex', '--wait-kind', 'person')
        before = self.c.execute('SELECT waits_on, wait_kind, wait_since FROM initiative_items WHERE id=?', (i,)).fetchone()
        self.handoff()
        self.assertEqual(self.holder(i), C)
        after = self.c.execute('SELECT waits_on, wait_kind, wait_since FROM initiative_items WHERE id=?', (i,)).fetchone()
        self.assertEqual(tuple(before), tuple(after))
        self.assertEqual(after['waits_on'], 'Alex')

    def test_fresh_wake_moves_open_items(self):
        i = self.taken()
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=? WHERE session_id=?', (bus.now(), A))
            bus.touch(self.c, C)
            bus.event(self.c, A, 'fresh-pending', {'new': C})
        bus.fresh_finish(self.c, A, C, [], 7200, 'found running')
        self.assertEqual(self.holder(i), C)

    def test_done_and_dropped_keep_their_holder(self):
        d, x = self.taken('d'), self.taken('x')
        self.cli('initiative', 'item', 'done', str(d), '--session', A)
        self.cli('initiative', 'item', 'drop', str(x), '--why', 'no', '--session', A)
        self.handoff()
        self.assertEqual((self.holder(d), self.holder(x)), (A, A))

    def test_descendant_takes_item_of_ended_parked_ancestor(self):
        i = self.taken()
        with self.c:  # holder both ended and parked, with a successor: seen after a later re-park of the old id or with a
        # successor made for a stuck session, not after a normal handoff
            bus.touch(self.c, C)
            self.c.execute('UPDATE sessions SET parked_at=?, ended_at=? WHERE session_id=?', (bus.now(), bus.now(), A))
            self.c.execute('UPDATE sessions SET handoff_from=? WHERE session_id=?', (A, C))
        self.cli('initiative', 'item', 'take', str(i), '--session', C)
        self.assertEqual(self.holder(i), C)

    def test_clear_moves_unfinished_items_to_the_new_id(self):
        i = self.taken('w', '--waits', 'Alex', '--wait-kind', 'person')
        before = self.c.execute('SELECT state, waits_on, wait_kind, wait_since FROM initiative_items WHERE id=?',
                                (i,)).fetchone()

        def start(s, source):
            bus.hook(json.dumps({'session_id': s, 'hook_event_name': 'SessionStart', 'cwd': self.tmp.name,
                                 'source': source}), host='server-1', tmux='desk', c=self.c)
        start(A, 'startup')
        bus.hook(json.dumps({'session_id': A, 'hook_event_name': 'SessionEnd', 'reason': 'clear'}),
                 host='server-1', tmux='desk', c=self.c)
        start(C, 'clear')
        self.assertEqual(self.holder(i), C)
        after = self.c.execute('SELECT state, waits_on, wait_kind, wait_since FROM initiative_items WHERE id=?',
                               (i,)).fetchone()
        self.assertEqual(tuple(before), tuple(after))

    def test_holder_move_guards_old_server_and_empty_id(self):
        import sqlite3
        m = sqlite3.connect(':memory:')
        self.assertEqual(bus.item_holder_move(m, A, C), 0)  # no initiative_items table: no raise
        self.assertEqual(bus.item_holder_move(self.c, A, ''), 0)
        self.assertEqual(bus.item_holder_move(self.c, A, None), 0)
        self.assertEqual(bus.item_holder_move(self.c, A, A), 0)

    def test_unrelated_live_or_parked_holder_still_refuses(self):
        i = self.taken()
        with self.c:
            bus.touch(self.c, C)
        self.cli('initiative', 'item', 'take', str(i), '--session', C, code=2)
        with self.c:
            self.c.execute('UPDATE sessions SET parked_at=? WHERE session_id=?', (bus.now(), A))
        self.cli('initiative', 'item', 'take', str(i), '--session', C, code=2)
        self.assertEqual(self.holder(i), A)


class OldServerTest(Base):
    def test_old_server_without_table(self):
        self.add('a')
        with self.c:
            self.c.execute('DROP TABLE initiative_items')
        os.environ['AGENT_BUS_NO_SCHEMA'] = ''
        # connect() recreates the table, so use the open connection with the table gone
        self.assertEqual(bus.initiative_list(self.c)[0]['slug'], 'demo')
        self.assertEqual(bus.initiative_set(self.c, 'demo', A, text='n', state='waiting', waits_on='x'), (0, 'ok'))
        self.assertEqual(self.c.execute("SELECT state FROM initiatives").fetchone()[0], 'waiting')
        self.assertEqual(bus.free_items_of_session(self.c, A), [])
