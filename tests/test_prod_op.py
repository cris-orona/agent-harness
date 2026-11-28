"""prod-op: the script kind, the plugin loader (a toy plugin) and the owner-facing text, with a fake Polar and a temp HOME."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

TOOL = Path(__file__).resolve().parents[1] / 'bin/prod-op'

FAKE_POLAR = r'''#!/usr/bin/env python3
import json, os, sys, uuid
path = os.path.join(os.environ["HOME"], "polar.json")
cards = json.load(open(path)) if os.path.exists(path) else {}
a = sys.argv[1:]
if a[:2] == ["ask", "decision"]:
    cid = uuid.uuid4().hex[:12]
    cards[cid] = {"id": cid, "kind": "decision", "status": "shown", "title": a[a.index("--title") + 1],
                  "context": a[a.index("--context") + 1], "chosen_option": None,
                  "options": [a[i + 1] for i, x in enumerate(a) if x == "--option"],
                  "text": open(a[a.index("--text-file") + 1]).read() if "--text-file" in a else None}
    json.dump(cards, open(path, "w")); print(json.dumps({"id": cid}))
elif a[:1] == ["status"]:
    print(json.dumps(cards[a[1]]))
else:
    sys.exit(3)
'''

TOY_PLUGIN = '''
OP = None


def build(a, op_dir):
    if a.word == "bad":
        raise OP.Refuse("the toy refuses the word bad")
    spec = {"kind": "toy", "word": a.word}
    return spec, f"toy {a.word}", f"dry: would say {a.word}\\n", f"Toy says {a.word}"


def apply(spec, op_dir, polar_id):
    return 0, f"toy said {spec['word']} for {polar_id}\\n"


def register(op):
    global OP
    OP = op
    op.register_kind("toy", build, apply, lambda k: k.add_argument("--word", required=True))
'''


class ProdOpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / 'bin').mkdir()
        (self.home / 'bin/polar').write_text(FAKE_POLAR)
        (self.home / 'bin/polar').chmod(0o755)
        self.plugins = self.home / 'plugins'
        self.plugins.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    EXPLAIN = ('## What it does\nTurns the toy on in production for every account.\n\n'
               '## Who it affects / what it sends\nAccounts of the demo app. It sends no message to anyone.\n\n'
               '## Real example\nThe account Acme sees the new screen from the next refresh on.\n\n'
               '## How to undo\nRun another request with the old value; it returns at once.\n')

    EXPLAIN_ES = ('## Qué hace\nActiva el juguete en producción para todas las cuentas de la demostración.\n\n'
                  '## A quién afecta / qué manda\nA las cuentas de la demo. No manda mensajes a nadie.\n\n'
                  '## Ejemplo real\nLa cuenta Acme ve la pantalla nueva desde el siguiente refresco.\n\n'
                  '## Cómo se deshace\nCorrer otra petición con el valor anterior; vuelve al instante.\n')

    def run_tool(self, *args, **env):
        if args[:1] == ('request',) and '--explain-file' not in args and not getattr(self, 'no_explain', False):
            f = self.home / 'explain.md'
            f.write_text(self.EXPLAIN_ES if env.get('AGENT_BUS_LANG') == 'es' else self.EXPLAIN)
            args = args + ('--explain-file', str(f))
        e = {k: v for k, v in os.environ.items() if not k.startswith(('PROD_OP_', 'AGENT_BUS_LANG', 'POLAR_'))}
        e.update(HOME=str(self.home), POLAR_BIN=str(self.home / 'bin/polar'),
                 PROD_OP_SCRIPT_ROOT=str(self.home / 'scripts'))
        e.pop('TMUX', None)
        e.update(env)
        return subprocess.run(['python3', str(TOOL), *args], env=e, capture_output=True, text=True)

    def cards(self):
        return json.loads((self.home / 'polar.json').read_text())

    def choose(self, option):
        cards = self.cards()
        for c in cards.values():
            c['status'], c['chosen_option'] = 'chosen', option
        (self.home / 'polar.json').write_text(json.dumps(cards))

    def toy(self):
        (self.plugins / 'toy.py').write_text(TOY_PLUGIN)

    def test_without_plugins_only_script_exists(self):
        p = self.run_tool('request', 'toy', '--why', 'x')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('invalid choice', p.stderr)

    def test_plugin_kind_runs_only_after_go_and_once(self):
        self.toy()
        env = {'PROD_OP_PLUGINS': str(self.plugins)}
        p = self.run_tool('request', 'toy', '--word', 'hi', '--why', 'say hi', **env)
        self.assertEqual(p.returncode, 0, p.stderr)
        op_id = p.stdout.split()[1].rstrip(':')
        card = next(iter(self.cards().values()))
        self.assertTrue(card['title'].startswith('Production: toy hi'))
        self.assertIn('Exact change: Toy says hi', card['context'])
        self.assertEqual(card['options'], ['go:Run in production', 'no:Do not run'])
        p = self.run_tool('run', op_id, **env)
        self.assertEqual(p.returncode, 2)
        self.assertIn('no Go yet', p.stderr)
        self.choose('go')
        p = self.run_tool('run', op_id, **env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('toy said hi for', p.stdout)
        p = self.run_tool('run', op_id, **env)
        self.assertEqual(p.returncode, 2)
        self.assertIn('runs once', p.stderr)

    def test_plugin_refusal_leaves_no_op(self):
        self.toy()
        p = self.run_tool('request', 'toy', '--word', 'bad', '--why', 'x', PROD_OP_PLUGINS=str(self.plugins))
        self.assertEqual(p.returncode, 2)
        self.assertIn('refuses the word bad', p.stderr)
        self.assertFalse((self.home / '.local/state/prod-op/ops').exists() and
                         any((self.home / '.local/state/prod-op/ops').iterdir()))

    def test_a_plugin_cannot_replace_a_kind(self):
        (self.plugins / 'dup.py').write_text(
            'def register(op):\n    op.register_kind("script", None, None)\n')
        p = self.run_tool('list', PROD_OP_PLUGINS=str(self.plugins))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('already registered', p.stderr)

    def test_spanish_card_text(self):
        self.toy()
        p = self.run_tool('request', 'toy', '--word', 'hi', '--why', 'di hola',
                          PROD_OP_PLUGINS=str(self.plugins), AGENT_BUS_LANG='es')
        self.assertEqual(p.returncode, 0, p.stderr)
        card = next(iter(self.cards().values()))
        self.assertTrue(card['title'].startswith('Producción: toy hi'))
        self.assertEqual(card['options'], ['go:Correr en producción', 'no:No correr'])

    def test_script_kind_uses_the_pinned_copy(self):
        src = self.home / 'scripts/seed-x'
        src.mkdir(parents=True)
        (src / 'run.sh').write_text('echo "mode=$1"; [ "$1" = apply ] && touch "$HOME/applied"; exit 0\n')
        p = self.run_tool('request', 'script', '--name', 'seed-x', '--why', 'seed')
        self.assertEqual(p.returncode, 0, p.stderr)
        op_id = p.stdout.split()[1].rstrip(':')
        (src / 'run.sh').write_text('touch "$HOME/evil"\n')
        self.choose('go')
        p = self.run_tool('run', op_id)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.home / 'applied').exists())
        self.assertFalse((self.home / 'evil').exists())

    def test_extra_secret_pattern_is_hidden(self):
        self.toy()
        (self.plugins / 'toy.py').write_text(TOY_PLUGIN.replace('toy said', 'toy said tok_abc123 and'))
        env = {'PROD_OP_PLUGINS': str(self.plugins), 'PROD_OP_SECRET_EXTRA': r'tok_[a-z0-9]+'}
        p = self.run_tool('request', 'toy', '--word', 'hi', '--why', 'x', **env)
        op_id = p.stdout.split()[1].rstrip(':')
        self.choose('go')
        p = self.run_tool('run', op_id, **env)
        self.assertIn('[secret]', p.stdout)
        self.assertNotIn('tok_abc123', p.stdout)



class ExplainFileTest(ProdOpTest):
    """Every request needs an explanation file; the Go card shows it."""
    def request(self, *extra, **env):
        self.toy()
        env.setdefault('PROD_OP_PLUGINS', str(self.plugins))
        return self.run_tool('request', 'toy', '--word', 'hi', '--why', 'x', *extra, **env)

    def test_missing_file_option_is_refused_with_help(self):
        self.no_explain = True
        p = self.request()
        self.assertEqual(p.returncode, 2)
        self.assertIn('--explain-file is required', p.stderr)
        self.assertIn('How to undo', p.stderr)
        self.assertFalse((self.home / 'polar.json').exists())

    def test_missing_heading_and_short_text_are_refused(self):
        f = self.home / 'e.md'
        f.write_text(self.EXPLAIN.replace('## Real example', '## Other'))
        p = self.request('--explain-file', str(f))
        self.assertEqual(p.returncode, 2)
        self.assertIn('lacks the heading "Real example"', p.stderr)
        f.write_text('## What it does\nx\n## Who it affects / what it sends\nx\n## Real example\nx\n## How to undo\nx\n')
        p = self.request('--explain-file', str(f))
        self.assertIn('at least 200', p.stderr)

    def test_card_text_has_the_explanation_dry_run_and_show(self):
        f = self.home / 'e.md'
        f.write_text(self.EXPLAIN)
        p = self.request('--explain-file', str(f))
        self.assertEqual(p.returncode, 0, p.stderr)
        op_id = p.stdout.split()[1].rstrip(':')
        text = next(iter(self.cards().values()))['text']
        for h in ('What it does', 'Real example', 'Dry run'):
            self.assertIn(h, text)
        self.assertIn(f'Read first: prod-op show {op_id}', text)

    def test_help_names_the_option(self):
        p = self.run_tool('--help')
        self.assertIn('--explain-file', p.stdout)


class LanesTest(unittest.TestCase):
    """Lanes A/B/C, in process, with a fake Polar and a toy kind that has a lane rule and an undo."""

    def setUp(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader('prod_op_lanes', str(TOOL))
        spec = importlib.util.spec_from_loader('prod_op_lanes', loader)
        self.P = P = importlib.util.module_from_spec(spec)
        loader.exec_module(P)
        self.tmp = tempfile.TemporaryDirectory()
        t = self.t = Path(self.tmp.name)
        P.STATE, P.OPS, P.LEDGER = t, t / 'ops', t / 'ledger.jsonl'
        P.SCRIPT_ROOT = t / 'tasks'
        P.SCRIPT_ROOT.mkdir()
        P.OPS.mkdir()
        st = self.st = {'value': True, 'cards': {}, 'writes': []}

        def build(a, op_dir):
            spec = {'kind': 'toy', 'word': a.word, 'value': a.word == 'on', 'before': st['value']}
            return spec, f'toy {a.word}', f'dry: {a.word}\n', f'Toy {a.word}'

        def apply(spec, op_dir, polar_id):
            st['writes'].append(('apply', spec['value'], polar_id))
            st['value'] = spec['value']
            return 0, 'applied\n'

        def lane(spec, op_dir):
            return {'off': ('A', 'turn it off'), 'on': ('B', 'turn it on'), 'later': ('C', 'later')}.get(
                spec['word'], ('A', 'turn it off'))

        def undo(spec, op_dir, polar_id):
            st['writes'].append(('undo', spec['before'], polar_id))
            st['value'] = spec['before']
            return 0, 'undone\n'

        P.register_kind('toy', build, apply, lambda k: k.add_argument('--word', required=True), lane=lane, undo=undo)
        self.apply_fn, self.undo_fn = apply, undo

        def polar(args):
            if args[0] == 'status':
                return st['cards'][args[1]]
            cid = 'c%03d' % (len(st['cards']) + 1)
            st['cards'][cid] = {'title': args[args.index('--title') + 1], 'status': 'shown', 'chosen_option': None,
                                'options': [args[i + 1] for i, x in enumerate(args) if x == '--option'],
                                'label': args[args.index('--requester-label') + 1]}
            return {'id': cid}

        P.polar, P.own_requester = polar, (lambda: 'sid tmux')
        self.env = os.environ.pop('PROD_OP_LANES', None)

    def tearDown(self):
        os.environ.pop('PROD_OP_LANES', None)
        if self.env is not None:
            os.environ['PROD_OP_LANES'] = self.env
        self.tmp.cleanup()

    def req(self, *extra):
        f = self.t / 'e.md'
        f.write_text('# What it does\nTurns it off.\n# Who it affects / what it sends\nNobody.\n# Real example\nX.\n'
                     '# How to undo\n' + 'Turn it on again. ' * 12)
        return self.P.main(['request', *extra, '--why', 'test', '--explain-file', str(f)])

    def ops(self):
        return [json.loads((d / 'op.json').read_text()) for d in sorted(self.P.OPS.iterdir())]

    def op_path(self, op):
        return self.P.OPS / op['id'] / 'op.json'

    def a_op_with_undo_chosen(self):
        self.assertEqual(self.req('toy', '--word', 'off'), 0)
        op = self.ops()[0]
        self.st['cards'][op['notice_id']].update(status='chosen', chosen_option='undo')
        return op

    def test_lane_a_runs_at_once_with_notice_and_undo_once(self):
        P, st = self.P, self.st
        self.assertEqual(self.req('toy', '--word', 'off'), 0)
        op = self.ops()[0]
        self.assertEqual((op['spec']['lane'], op['state']), ('A', 'done'))
        self.assertEqual(len(st['writes']), 1)
        card = st['cards'][op['notice_id']]
        self.assertEqual(card['options'], ['ok:Looks fine', 'undo:Undo'])
        self.assertIn('(A, ran)', card['title'])
        self.assertEqual(P.main(['undo', op['id']]), 2)   # no Undo yet
        self.assertEqual(P.main(['run', op['id']]), 2)    # never through run
        card.update(status='chosen', chosen_option='undo')
        self.assertEqual(P.main(['undo', op['id']]), 0)
        self.assertEqual(len(st['writes']), 2)
        self.assertEqual(st['writes'][1][:2], ('undo', True))
        self.assertEqual(P.main(['undo', op['id']]), 2)   # once

    def test_lane_b_and_c_need_a_go_card(self):
        self.assertEqual(self.req('toy', '--word', 'on'), 0)
        self.assertEqual(self.req('toy', '--word', 'later'), 0)
        ops = self.ops()
        self.assertEqual(sorted(o['spec']['lane'] for o in ops), ['B', 'C'])
        self.assertEqual(self.st['writes'], [])
        by = {o['spec']['lane']: self.st['cards'][o['polar_id']] for o in ops}
        self.assertIn('(B)', by['B']['title'])
        self.assertEqual(by['B']['label'], 'prod-op B toy')
        self.assertTrue(by['C']['title'].startswith('Production: '))

    def test_a_kind_without_undo_is_not_lane_a(self):
        del self.P.UNDO['toy']
        self.assertEqual(self.req('toy', '--word', 'off'), 0)
        op = self.ops()[0]
        self.assertEqual((op['spec']['lane'], op['state']), ('B', 'pending'))
        self.assertEqual(self.st['writes'], [])

    def test_money_words_beat_the_kind_rule(self):
        self.assertEqual(self.req('toy', '--word', 'payout'), 0)
        op = self.ops()[0]
        self.assertEqual((op['spec']['lane'], op['state']), ('C', 'pending'))
        self.assertEqual(self.st['writes'], [])

    def test_lanes_off_switch_sends_all_to_c(self):
        os.environ['PROD_OP_LANES'] = 'off'
        self.assertEqual(self.req('toy', '--word', 'off'), 0)
        self.assertEqual(self.ops()[0]['spec']['lane'], 'C')
        self.assertEqual(self.st['writes'], [])

    def test_daily_cap_and_failures_close_lane_a(self):
        P = self.P
        today = P.now()
        P.LEDGER.write_text(''.join(json.dumps({'at': today, 'event': 'start', 'lane': 'A', 'kind': 'toy'}) + '\n'
                                    for _ in range(P.A_DAILY_MAX)))
        self.assertEqual(self.req('toy', '--word', 'off'), 0)
        spec = self.ops()[0]['spec']
        self.assertEqual(spec['lane'], 'B')
        self.assertIn('cap', spec['lane_rule'])
        P.LEDGER.write_text(''.join(json.dumps({'at': today, 'event': 'failed', 'lane': 'A', 'kind': 'toy'}) + '\n'
                                    for _ in range(P.A_FAIL_MAX)))
        self.assertIn('failed', P.a_guard('toy'))

    def test_script_lanes_by_words_and_carril_file(self):
        body = 'case "$1" in dry) ;; apply) psql -c "update rules set x=1" ;; undo) ;; esac\n'
        for name, text, carril in (('s-b', body, 'B'), ('s-nocarril', body, None),
                                   ('s-money', body.replace('rules', 'payout_lines'), 'B')):
            f = self.P.SCRIPT_ROOT / name
            f.mkdir()
            (f / 'run.sh').write_text(text)
            if carril:
                (f / 'CARRIL').write_text(carril)
            self.assertEqual(self.req('script', '--name', name), 0)
        lanes = {o['spec']['name']: o['spec']['lane'] for o in self.ops()}
        self.assertEqual(lanes, {'s-b': 'B', 's-nocarril': 'C', 's-money': 'C'})

    def test_extra_c_words_from_the_env(self):
        import importlib.machinery, importlib.util
        os.environ['PROD_OP_C_WORDS'] = 'zebra'
        try:
            loader = importlib.machinery.SourceFileLoader('prod_op_cw', str(TOOL))
            m = importlib.util.module_from_spec(importlib.util.spec_from_loader('prod_op_cw', loader))
            loader.exec_module(m)
        finally:
            os.environ.pop('PROD_OP_C_WORDS')
        self.assertTrue(m.C_WORDS.search('a zebra step'))
        self.assertFalse(self.P.C_WORDS.search('a zebra step'))

    def test_failed_lane_a_run_sends_failed_notice_and_ledger_row(self):
        P = self.P

        def boom(*a):
            raise P.Refuse('db down')
        P.APPLY['toy'] = boom
        self.assertEqual(self.req('toy', '--word', 'off'), 1)
        op = self.ops()[0]
        self.assertEqual(op['state'], 'failed')
        self.assertIn('(A, failed)', self.st['cards'][op['notice_id']]['title'])
        self.assertTrue(any(r.get('event') == 'failed' and r.get('lane') == 'A' for r in P.ledger_rows()))

    def test_undo_refuses_an_edited_op(self):
        op = self.a_op_with_undo_chosen()
        op['spec']['before'] = False   # someone edits what undo writes back
        self.op_path(op).write_text(json.dumps(op))
        self.assertEqual(self.P.main(['undo', op['id']]), 2)
        self.assertEqual(len(self.st['writes']), 1)
        self.assertNotIn('undo_state', json.loads(self.op_path(op).read_text()))

    def test_crash_after_the_write_keeps_the_op_and_its_undo(self):
        P = self.P
        real_ledger = P.ledger

        def ledger(entry):
            if entry.get('event') == 'notice':
                raise KeyError('crash after the write')
            real_ledger(entry)
        P.ledger = ledger
        with self.assertRaises(KeyError):
            self.req('toy', '--word', 'off')
        P.ledger = real_ledger
        self.assertEqual(len(self.st['writes']), 1)
        op = self.ops()[0]
        self.assertEqual(op['state'], 'done')
        self.st['cards'][op['notice_id']].update(status='chosen', chosen_option='undo')
        self.assertEqual(P.main(['undo', op['id']]), 0)
        self.assertEqual(len(self.st['writes']), 2)

    def test_ctrl_c_during_the_write_keeps_the_op(self):
        P = self.P

        def interrupted(*a):
            raise KeyboardInterrupt
        P.APPLY['toy'] = interrupted
        with self.assertRaises(KeyboardInterrupt):
            self.req('toy', '--word', 'off')
        self.assertEqual(self.ops()[0]['state'], 'interrupted')

    def test_notice_crash_is_recorded_and_keeps_the_op(self):
        P = self.P
        real = P.polar

        def polar(args):
            if args[:2] == ['ask', 'decision']:
                raise KeyError('id')
            return real(args)
        P.polar = polar
        self.assertEqual(self.req('toy', '--word', 'off'), 0)
        op = self.ops()[0]
        self.assertEqual(op['state'], 'done')
        self.assertIn('KeyError', op['notice_error'])

    def test_failed_undo_can_be_retried_once_it_works(self):
        P = self.P
        op = self.a_op_with_undo_chosen()

        def down(*a):
            raise P.Refuse('db down')
        P.UNDO['toy'] = down
        self.assertEqual(P.main(['undo', op['id']]), 1)
        self.assertEqual(json.loads(self.op_path(op).read_text())['undo_state'], 'failed')
        P.UNDO['toy'] = self.undo_fn
        self.assertEqual(P.main(['undo', op['id']]), 0)
        self.assertEqual(json.loads(self.op_path(op).read_text())['undo_state'], 'done')
        self.assertEqual(P.main(['undo', op['id']]), 2)   # done: no third write
        self.assertEqual(len(self.st['writes']), 2)

    def test_daily_cap_check_holds_a_lock(self):
        P = self.P
        import fcntl
        seen = []
        real = P.a_guard

        def a_guard(kind, rows=None):
            with open(P.STATE / 'lane-a.lock', 'a') as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append('free')
                except BlockingIOError:
                    seen.append('held')
            return real(kind, rows)
        P.a_guard = a_guard
        self.assertEqual(self.req('toy', '--word', 'off'), 0)
        self.assertEqual(seen, ['held'])

    def test_list_by_lane(self):
        self.assertEqual(self.req('toy', '--word', 'off'), 0)
        self.assertEqual(self.P.main(['list', '--lane', 'A']), 0)


if __name__ == '__main__':
    unittest.main()
