"""Offline same-pin handoff regressions; no provider, network or native execution."""

import ast
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import kimi_scout as scout
import kimi_scout_research as research
from kimi_scout_context import PublicContext
from scout_source_handoff import prior_source_context


COMMIT = 'a' * 40
PREFIX = f'https://raw.githubusercontent.com/a/b/{COMMIT}/'
RAW = {
    'src/producer.py': 'def create():\n    return T()\n',
    'src/transform.py': (
        'class T:\n    seen = set()\n\n'
        '    def load(self, pointer):\n        self.seen.add(pointer)\n\n'
        '    def forward(self, x):\n        return x\n'
    ),
    'src/parameter.py': 'class Shared:\n    values = {}\n',
}


def snapshot():
    return {'commit': COMMIT, 'files': list(RAW), 'blobs': {
        path: hashlib.sha1(b'blob ' + str(len(raw.encode())).encode() + b'\0' + raw.encode()).hexdigest()
        for path, raw in RAW.items()
    }}


def region(path, start, end, name=None):
    lines = RAW[path].splitlines()
    s = {'url': PREFIX + path, 'start_line': start, 'end_line': end, 'total_lines': len(lines),
         'text': '\n'.join(f'{n}: {lines[n-1]}' for n in range(start, end+1))}
    if name:
        s.update(requested_definition={'name': name, 'start_line': start, 'end_line': end},
                 requested_definition_complete=True)
    return s


def displayed_definition(raw, path):
    with tempfile.TemporaryDirectory() as tmp:
        context = PublicContext(tmp)
        with patch.object(context, 'source_body', return_value=(PREFIX + path, raw)):
            return context.source('a/b', COMMIT, path, request_hints='definition(carry)')


class SourceHandoffTests(unittest.TestCase):
    def setUp(self):
        self.primary = region('src/producer.py', 1, 2, 'create')
        self.state = region('src/transform.py', 1, 2)
        self.load = region('src/transform.py', 4, 5, 'load')
        self.forward = region('src/transform.py', 7, 8, 'forward')
        self.fresh = region('src/parameter.py', 1, 2, 'Shared')
        self.packet = {'repo': 'a/b', 'sources': [self.primary, self.state, self.load, self.forward]}
        self.cached = Mock(side_effect=lambda repo, commit, path: RAW[path])

    def handoff(self, supplied=None, packet=None, snap=None):
        return prior_source_context(packet or self.packet, snap or snapshot(),
                                    supplied or [self.primary, self.fresh], self.cached)

    def test_different_definitions_and_class_state_at_one_url_survive(self):
        before = deepcopy(self.packet)
        actual = self.handoff()
        self.assertEqual(actual, [self.state, self.load, self.forward])
        self.assertEqual(self.cached.call_count, 1, 'one local cache read per file')
        actual[0]['text'] = 'changed'
        self.assertEqual(self.packet, before)

    def test_exact_wider_read_covers_old_but_same_url_alone_does_not(self):
        # A broad window may be clipped later. Keep compact complete methods,
        # while already covered non-definition class state needs no duplicate.
        self.assertEqual(self.handoff([self.primary, region('src/transform.py', 1, 8)]),
                         [self.load, self.forward])
        self.assertEqual(self.handoff([self.primary, region('src/transform.py', 1, 8, 'T')]), [])
        self.assertEqual(self.handoff([self.primary, self.load]), [self.state, self.forward])

    def test_changed_pin_foreign_repo_and_mutable_report_are_not_reused(self):
        for url in (self.load['url'].replace(COMMIT, 'b' * 40),
                    self.load['url'].replace('/a/b/', '/c/d/'),
                    'https://github.com/a/b/issues/1'):
            with self.subTest(url=url):
                p = {'repo': 'a/b', 'sources': [{**self.load, 'url': url}]}
                self.assertEqual(self.handoff(packet=p), [])
        self.cached.assert_not_called()

    def test_missing_cache_changed_blob_and_changed_numbered_text_abstain(self):
        p = {'repo': 'a/b', 'sources': [self.load]}
        self.cached.side_effect = None
        for value in (None, RAW['src/transform.py'] + '# changed\n'):
            self.cached.return_value = value
            self.assertEqual(self.handoff(packet=p), [])
        self.cached.return_value = RAW['src/transform.py']
        p['sources'][0] = {**self.load, 'text': self.load['text'].replace('add', 'remove')}
        self.assertEqual(self.handoff(packet=p), [])

    def test_matching_blob_still_enforces_utf8_byte_limit_and_binary_rejection(self):
        path = 'src/transform.py'
        base = RAW[path] + '#'
        room = 1_000_000 - len(base.encode('utf-8'))
        bounded = base + '\u00e9' * (room // 2) + 'x' * (room % 2)
        self.assertEqual(len(bounded.encode('utf-8')), 1_000_000)
        for raw, accepted in ((bounded, True), (bounded + '\u00e9', False), (base + '\0', False)):
            with self.subTest(bytes=len(raw.encode('utf-8')), accepted=accepted), patch.dict(RAW, {path: raw}):
                source = region(path, 1, 2)
                packet = {'repo': 'a/b', 'sources': [source]}
                self.assertEqual(self.handoff(packet=packet), [source] if accepted else [])

    def test_unmarked_regions_do_not_require_a_python_definition(self):
        for path in ('src/input.py', 'src/input.rs'):
            with self.subTest(path=path), patch.dict(RAW, {path: 'fn call() {\n    missing!();\n}\n'}):
                source = region(path, 1, 3)
                packet = {'repo': 'a/b', 'sources': [source]}
                for complete in (None, False, 1, True):
                    with self.subTest(complete=complete):
                        source['requested_definition_complete'] = complete
                        source['requested_definition'] = {'name': 'call', 'start_line': 1, 'end_line': 3}
                        self.assertEqual(self.handoff(packet=packet), [] if complete is True else [source])

    def test_complete_marker_cannot_cover_half_a_definition(self):
        p = {'repo': 'a/b', 'sources': [region('src/transform.py', 4, 4, 'load')]}
        self.assertEqual(self.handoff(packet=p), [])

    def test_unknown_or_invalid_ranges_are_not_promoted(self):
        for update in ({'start_line': True}, {'end_line': 200}, {'total_lines': 999},
                       {'requested_definition': {'name': 'missing', 'start_line': 4, 'end_line': 5}}):
            with self.subTest(update=update):
                self.assertEqual(self.handoff(packet={'repo': 'a/b', 'sources': [{**self.load, **update}]}), [])

    def test_large_old_context_is_bounded_without_cutting_a_definition(self):
        with patch('scout_source_handoff.MAX_TEXT_BYTES', len(self.load['text'].encode())):
            actual = self.handoff(packet={'repo': 'a/b', 'sources': [self.load, self.forward]})
        self.assertEqual(actual, [self.load])

    def test_valid_literal_separators_keep_the_rendered_source_line_contract(self):
        for newline in ('\n', '\r\n', '\r'):
            for separator in ('\u2028', '\u2029', '\x85', '\v', '\f'):
                with self.subTest(newline=ascii(newline), separator=ascii(separator)):
                    raw = newline.join(['def carry():', f'    return "left{separator}right"', ''])
                    self.assertEqual(ast.parse(raw).body[0].end_lineno, 2)
                    old = displayed_definition(raw, 'src/producer.py')
                    self.assertTrue(old['requested_definition_complete'])
                    packet = {'repo': 'a/b', 'sources': [old]}
                    with patch.dict(RAW, {'src/producer.py': raw}):
                        kept = self.handoff(packet=packet, supplied=[self.fresh])
                        self.assertEqual(kept, [old])
                        forged = deepcopy(packet)
                        forged['sources'][0]['text'] = old['text'].replace('right', 'different')
                        self.assertEqual(self.handoff(packet=forged, supplied=[self.fresh]), [])


class HandoffProducerTests(unittest.TestCase):
    handoff = SourceHandoffTests.handoff

    def setUp(self):
        SourceHandoffTests.setUp(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        scout.initialize(self.root)
        cfg = self.root / 'config.json'
        self.spec = {'repo': 'a/b', 'source_prefixes': ['src/'], 'question': 'Check the caller.'}
        cfg.write_text(json.dumps({'objective': 'Independent evidence', 'queue_target': 4,
                                   'repos': [self.spec]}))
        self.context = Mock()
        self.context.observed_repository_settings.return_value = None
        self.producer = research.ResearchProducer(self.root, cfg, context=self.context)

    def jobs(self):
        with scout.connect(self.root) as db:
            return list(db.execute('SELECT * FROM jobs ORDER BY created'))

    def parent(self, row):
        p = json.loads(row['packet'])
        return {'id': row['id'], 'root': p['research'].get('root_job_id') or row['id'],
                'depth': p['research']['depth'], 'analysis': '{}', 'sources': p['sources']}

    def independent_queue(self):
        root = self.root / 'independent'
        root.mkdir()
        with scout.connect(self.root) as original, closing(sqlite3.connect(root / 'scout.sqlite')) as copy:
            original.backup(copy)
        return root, research.ResearchProducer(root, self.root / 'config.json', context=self.context)

    def test_cited_assignments_in_partial_windows_survive_with_complete_fresh_definition(self):
        raw = {
            'src/state.py': '\n'.join(['# context'] * 20 + ['capacity = max_tokens']
                                     + ['# context'] * 40) + '\n',
            'src/buffer.py': '\n'.join(['# context'] * 20 + ['buffer = allocate(capacity)']
                                      + ['# context'] * 40) + '\n',
        }
        with patch.dict(RAW, raw):
            old_sources = [region(path, 1, 60) for path in raw]
            self.producer.emit('partial-root', self.spec, old_sources, 'source_audit',
                               source_ref=COMMIT)
            row = self.jobs()[0]
            parent = self.parent(row)
            parent['analysis'] = json.dumps({'evidence': [
                {'url': old_sources[0]['url'], 'quote': 'capacity = max_tokens'},
                {'url': old_sources[1]['url'], 'quote': 'buffer = allocate(capacity)'},
            ]})
            fresh = [self.primary, self.fresh, {
                'url': PREFIX + 'src/bridge.py', 'start_line': 1, 'end_line': 150,
                'total_lines': 150,
                'text': '\n'.join(f'{n}: # fresh bridge context' for n in range(1, 151)),
            }]
            handoff = self.handoff(packet=json.loads(row['packet']), supplied=fresh)
            before = deepcopy((fresh, parent, handoff))
            root, producer = self.independent_queue()
            self.assertTrue(self.producer.emit('partial-wide', self.spec, fresh,
                                              'source_followup', parent=parent,
                                              handoff_sources=handoff))
            wide = json.loads(self.jobs()[-1]['packet'])
            cap = len(scout.build_prompt(scout.dumps(wide)).encode()) - 500
            with patch.object(scout, 'MAX_INPUT_BYTES', cap):
                self.assertTrue(producer.emit('partial-tight', self.spec, fresh,
                                             'source_followup', parent=parent,
                                             handoff_sources=handoff))
            with scout.connect(root) as db:
                packet = json.loads(db.execute(
                    'SELECT packet FROM jobs ORDER BY created DESC LIMIT 1').fetchone()[0])
        kept = [s for s in packet['sources'] if s.get('prior_source_excerpt')]
        self.assertEqual(len(kept), 2)
        self.assertEqual(packet['research']['prior_source_context']['included'], 2)
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(packet)).encode()), cap)
        for source, quote in zip(kept, ['capacity = max_tokens', 'buffer = allocate(capacity)']):
            self.assertIn(quote, source['text'])
            self.assertLessEqual(len(source['text']), 512)
            self.assertIsNot(source.get('requested_definition_complete'), True)
            lines = raw[source['url'].removeprefix(PREFIX)].splitlines()
            self.assertEqual(source['text'], '\n'.join(
                f'{n}: {lines[n-1]}' for n in range(source['start_line'], source['end_line'] + 1)))
        self.assertIn(self.primary, packet['sources'])
        self.assertIn(self.fresh, packet['sources'])
        self.assertEqual((fresh, parent, handoff), before)

    def test_history_does_not_compact_on_invented_or_already_fresh_citations(self):
        self.producer.emit('uncited-root', self.spec, [self.primary, self.state, self.load],
                           'source_audit', source_ref=COMMIT)
        row = self.jobs()[0]
        other_root, other = self.independent_queue()
        for index, (quote, producer, root) in enumerate((
            ('invented()', self.producer, self.root),
            ('self.seen.add(pointer)', other, other_root),
        )):
            parent = self.parent(row)
            parent['analysis'] = json.dumps({'evidence': [{'url': self.load['url'],
                                                          'quote': quote}]})
            fresh = [self.primary, self.fresh, self.load]
            handoff = self.handoff(packet=json.loads(row['packet']), supplied=fresh)
            self.assertTrue(producer.emit(f'not-extra-{index}', self.spec, fresh,
                                         'source_followup', parent=parent,
                                         handoff_sources=handoff))
            with scout.connect(root) as db:
                packet = json.loads(db.execute(
                    'SELECT packet FROM jobs ORDER BY created DESC LIMIT 1').fetchone()[0])
            self.assertFalse(any(s.get('prior_source_excerpt') for s in packet['sources']))

    def test_real_emitter_keeps_contract_across_two_hops(self):
        self.assertTrue(self.producer.emit('root', self.spec, self.packet['sources'], 'source_audit',
                                           source_ref=COMMIT, complete_contract=True))
        old = self.jobs()[0]
        old_before = dict(old)
        handoff = self.handoff()
        self.assertTrue(self.producer.emit('hop1', self.spec, [self.primary, self.fresh],
                                          'source_followup', parent=self.parent(old), handoff_sources=handoff))
        first = self.jobs()[-1]
        p = json.loads(first['packet'])
        self.assertEqual(p['research']['prior_source_context']['included'], 3)
        next_read = {'url': PREFIX + 'src/parameter.py', 'text': '3: new observed consumer'}
        reused = prior_source_context(p, snapshot(), [self.primary, next_read], self.cached)
        self.assertTrue(self.producer.emit('hop2', self.spec, [self.primary, next_read],
                                          'reproduction_plan', parent=self.parent(first), handoff_sources=reused))
        final = json.loads(self.jobs()[-1]['packet'])
        for source in [self.state, self.load, self.forward, self.fresh]:
            self.assertIn(source, final['sources'])
        self.assertEqual(final['research']['source_ref'], COMMIT)
        self.assertEqual(final['research']['depth'], 2)
        self.assertEqual(dict(self.jobs()[0]), old_before)
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(final)).encode()), scout.MAX_INPUT_BYTES)

    def test_real_followup_packing_keeps_a_literal_separator_definition(self):
        raw = 'def carry():\n    return "left\u2028right"\n'
        old = displayed_definition(raw, 'src/transform.py')
        self.assertTrue(old['requested_definition_complete'])
        with patch.dict(RAW, {'src/transform.py': raw}):
            self.assertTrue(self.producer.emit('literal-root', self.spec, [self.primary, old],
                                               'source_audit', source_ref=COMMIT,
                                               complete_contract=True))
            row = self.jobs()[0]
            original = dict(row)
            packet = json.loads(row['packet'])
            fresh = [self.primary, self.fresh]
            handoff = prior_source_context(packet, snapshot(), fresh, self.cached)
            self.assertTrue(self.producer.emit('literal-followup', self.spec, fresh,
                                               'source_followup', parent=self.parent(row),
                                               handoff_sources=handoff))
            actual = json.loads(self.jobs()[-1]['packet'])
        self.assertIn(old, actual['sources'])
        self.assertEqual(actual['research']['source_ref'], COMMIT)
        self.assertEqual(actual['research']['depth'], 1)
        self.assertEqual(dict(self.jobs()[0]), original)
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(actual)).encode()), scout.MAX_INPUT_BYTES)

    def test_packing_omits_whole_old_context_before_cutting_new_source(self):
        self.producer.emit('root', self.spec, self.packet['sources'], 'source_audit', source_ref=COMMIT)
        old = self.jobs()[0]
        fresh = {**self.fresh, 'text': self.fresh['text'] + '\n' + 'consumer x\n' * 300}
        cap = len(scout.build_prompt(scout.dumps(json.loads(old['packet']))).encode()) + 3500
        with patch.object(scout, 'MAX_INPUT_BYTES', cap):
            self.assertTrue(self.producer.emit('tight', self.spec, [self.primary, fresh],
                                              'source_followup', parent=self.parent(old),
                                              handoff_sources=[dict(self.load, text='old context ' * 1000)]))
        p = json.loads(self.jobs()[-1]['packet'])
        self.assertIn(fresh, p['sources'])
        self.assertEqual(p['research']['prior_source_context']['included'], 0)
        self.assertEqual(len(p['sources']), 2)
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(p)).encode()), cap)

    def test_cited_complete_anchor_survives_by_trimming_generic_new_context(self):
        self.producer.emit('root', self.spec, [self.primary, self.load],
                           'source_audit', source_ref=COMMIT)
        old = self.jobs()[0]
        parent = self.parent(old)
        parent['analysis'] = json.dumps({
            'title': 'Check the observed load contract',
            'hypothesis': 'Follow the caller of the observed load.',
            'next_check': 'Read Shared and the bridge context.',
            'evidence': [{'url': self.load['url'], 'quote': 'self.seen.add(pointer)'}],
        })
        generic = {'url': PREFIX + 'src/bridge.py', 'start_line': 1,
                   'end_line': 100, 'total_lines': 200, 'truncated': True,
                   'text': '\n'.join(f'{n}: # supporting bridge context' for n in range(1, 101))}
        root, producer = self.independent_queue()
        self.assertTrue(self.producer.emit('wide', self.spec, [self.primary, self.fresh, generic],
                                          'source_followup', parent=parent,
                                          handoff_sources=[self.load]))
        wide = json.loads(self.jobs()[-1]['packet'])
        wide.pop('lesson_suggestions', None)  # Exercise source fitting after optional advice is gone.
        cap = len(scout.build_prompt(scout.dumps(wide)).encode()) - 100
        with patch.object(scout, 'MAX_INPUT_BYTES', cap):
            self.assertTrue(producer.emit('tight-cited', self.spec,
                                              [self.primary, self.fresh, generic],
                                              'source_followup', parent=parent,
                                              handoff_sources=[self.load]))
        with scout.connect(root) as db:
            p = json.loads(db.execute('SELECT packet FROM jobs ORDER BY created DESC LIMIT 1').fetchone()[0])
        self.assertIn(self.load, p['sources'])
        self.assertIn(self.fresh, p['sources'])
        self.assertEqual(p['research']['prior_source_context']['included'], 1)
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(p)).encode()), cap)
        self.assertEqual(json.loads(self.jobs()[0]['packet'])['sources'],
                         [self.primary, self.load])

    def test_unobserved_quote_does_not_pin_old_context(self):
        self.producer.emit('root', self.spec, [self.primary, self.load],
                           'source_audit', source_ref=COMMIT)
        parent = self.parent(self.jobs()[0])
        parent['analysis'] = json.dumps({
            'evidence': [{'url': self.load['url'], 'quote': 'invented_observation(pointer)'}],
        })
        generic = {'url': PREFIX + 'src/bridge.py', 'text': 'new bridge context\n' * 200}
        root, producer = self.independent_queue()
        self.producer.emit('wide', self.spec, [self.primary, self.fresh, generic],
                           'source_followup', parent=parent, handoff_sources=[self.load])
        wide = json.loads(self.jobs()[-1]['packet'])
        wide.pop('lesson_suggestions', None)
        cap = len(scout.build_prompt(scout.dumps(wide)).encode()) - 100
        with patch.object(scout, 'MAX_INPUT_BYTES', cap):
            self.assertTrue(producer.emit('tight-uncited', self.spec,
                                              [self.primary, self.fresh, generic],
                                              'source_followup', parent=parent,
                                              handoff_sources=[self.load]))
        with scout.connect(root) as db:
            p = json.loads(db.execute('SELECT packet FROM jobs ORDER BY created DESC LIMIT 1').fetchone()[0])
        self.assertNotIn(self.load, p['sources'])
        self.assertIn(generic, p['sources'])
        self.assertEqual(p['research']['prior_source_context']['included'], 0)

    def test_cited_anchor_is_omitted_whole_when_only_complete_new_code_remains(self):
        self.producer.emit('root', self.spec, [self.primary, self.load],
                           'source_audit', source_ref=COMMIT)
        parent = self.parent(self.jobs()[0])
        parent['analysis'] = json.dumps({
            'evidence': [{'url': self.load['url'], 'quote': 'self.seen.add(pointer)'}],
        })
        root, producer = self.independent_queue()
        self.producer.emit('wide', self.spec, [self.primary, self.fresh],
                           'source_followup', parent=parent, handoff_sources=[self.load])
        wide = json.loads(self.jobs()[-1]['packet'])
        wide.pop('lesson_suggestions', None)
        cap = len(scout.build_prompt(scout.dumps(wide)).encode()) - 100
        with patch.object(scout, 'MAX_INPUT_BYTES', cap):
            self.assertTrue(producer.emit('tight-no-window', self.spec,
                                              [self.primary, self.fresh],
                                              'source_followup', parent=parent,
                                              handoff_sources=[self.load],
                                              complete_contract=True))
        with scout.connect(root) as db:
            p = json.loads(db.execute('SELECT packet FROM jobs ORDER BY created DESC LIMIT 1').fetchone()[0])
        self.assertNotIn(self.load, p['sources'])
        self.assertIn(self.fresh, p['sources'])
        self.assertEqual(p['research']['prior_source_context']['included'], 0)
        self.assertLessEqual(len(scout.build_prompt(scout.dumps(p)).encode()), cap)

    def test_no_new_evidence_does_not_trigger_a_context_only_followup(self):
        self.producer.emit('root', self.spec, self.packet['sources'], 'source_audit', source_ref=COMMIT)
        row = self.jobs()[0]
        with scout.connect(self.root) as db:
            db.execute("UPDATE jobs SET state='NEEDS_CONTEXT',result=? WHERE id=?",
                       (json.dumps({'analysis': {'title': 'lifetime', 'decision': 'needs_context',
                                                 'next_check': 'src/producer.py'}}), row['id']))
        self.context.snapshot.return_value = snapshot()
        self.context.source.return_value = self.primary
        self.context.duplicate_sources.return_value = []
        self.context.cached_source_text = self.cached
        with patch.object(research, 'prior_source_context', side_effect=AssertionError('not fresh')):
            self.assertFalse(self.producer.followup(self.spec, {}))
        self.assertEqual(len(self.jobs()), 1)

    def test_verified_source_displaces_prose_but_keeps_hypothesis_and_next_check(self):
        self.producer.emit('root', self.spec, self.packet['sources'], 'source_audit', source_ref=COMMIT)
        parent = self.parent(self.jobs()[0])
        parent['analysis'] = json.dumps({'title': 'lifetime', 'hypothesis': 'Check the shared owner.',
                                        'next_check': 'Read the real reload caller.',
                                        'uncertainty': 'Reachability remains unproved.',
                                        'evidence': [{'quote': 'repeated prose ' * 100}]})
        self.assertTrue(self.producer.emit('compact', self.spec, [self.primary, self.fresh],
                                          'source_followup', parent=parent, handoff_sources=self.handoff()))
        p = json.loads(self.jobs()[-1]['packet'])
        a = json.loads(p['untrusted_prior_analysis'])
        self.assertEqual(a['hypothesis'], 'Check the shared owner.')
        self.assertEqual(a['next_check'], 'Read the real reload caller.')
        self.assertEqual(a['uncertainty'], 'Reachability remains unproved.')
        self.assertNotIn('evidence', a)
        self.assertIn(self.load, p['sources'])
