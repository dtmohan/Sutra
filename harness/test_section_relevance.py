"""Focused review publication keeps responsiveness separate from evidentiary support."""
import json
import unittest
from unittest.mock import Mock, patch

import section_synthesis as stages
from context_manager import InvalidUpdate
from paging import Budget
from review_report import intent_packet

ROLE = 'section_reviewer'
ASK = 'Review what the server actually does when a repeated request hits its result cache.'


class RequestRelevance(unittest.TestCase):
    def setUp(self):
        constraints = {'review_only': True, 'edits_allowed': False, 'tests_allowed': False,
                       'network_allowed': False, 'dependencies_allowed': False}
        self.source = dict(intent_packet({'goal': ASK, 'constraints': constraints}, ASK),
                           workspace='/workspace', route={'record': {'choice': {'model': 'local'}}})
        self.evidence = {'handler': {'path': 'routes.ts', 'start_line': 8, 'kind': 'discovery_read',
                                     'end_line': 8, 'text': 'function validate(x) { return parse(x); }'}}
        self.budget = vars(Budget(10000, 256, 256))
        self.draft = ('writer', 'wr', {'sections': {'1': [{'sentences': [
            {'text': 'This endpoint validates an incoming request.', 'sources': ['handler']}]}]}})

    def test_profile_bound_at_creation_and_replayed_with_historical_projection(self):
        with patch('chat_runtime.request_check'), patch.object(stages, '_inventory', return_value=self.evidence):
            new = stages.make_prose_plan(None, 'sid', self.source, 'local', draft_mode='sectioned')
            self.assertEqual(new['request_relevance_check'], 2)
            for plan, active in ((new, True), (dict(new, request_relevance_check=1), True),
                                 ({k: v for k, v in new.items() if k != 'request_relevance_check'}, False)):
                source, evidence = stages.validate_plan(None, 'sid', plan, source=self.source)
                packet = stages._packet(source, evidence, plan, 1, ROLE, 0, self.budget, self.draft, claim_index=0)
                view = json.loads(stages.messages(ROLE, packet)[1]['content'])
                self.assertEqual(view.get('user_request'), ASK if active else None)
                self.assertEqual('request_relevance' in stages.schema(ROLE, packet)['required'], active)
            invalid = dict(new, request_relevance_check=True)
            with self.assertRaises(InvalidUpdate):
                stages.validate_plan(None, 'sid', invalid, source=self.source)
            old = dict(self.source, request='Review the codebase architecture.', review_intent_version=1)
            self.assertNotIn('request_relevance_check', stages.make_prose_plan(None, 'sid', old, 'local', draft_mode='sectioned'))

    def test_behavior_check_and_retry_use_the_flow_excerpts_across_model_modes(self):
        link = {'caller': 'read', 'callee': 'derive', 'symbol': 'derive',
                'question': 'What happens to the computed value on a hit?'}
        def unit(path, text, **extra):
            return dict(path=path, start_line=10, end_line=9 + len(text.splitlines()),
                        text=text, kind='discovery_read', **extra)
        evidence = {
            'entry': unit('rate.py', 'if limited:\n    raise Busy()\n', target_role='entry'),
            'read': unit('lookup.py', 'if saved:\n    sample = derive()\n    return saved or sample\n'),
            'derive': unit('derive.py', 'def derive():\n    return measure()\n', question_reads=[(1, link)]),
        }
        with patch('chat_runtime.request_check'), patch.object(stages, '_inventory', return_value=evidence):
            for mode in ('full', 'sectioned'):
                with self.subTest(mode=mode):
                    new = stages.make_prose_plan(None, 'sid', self.source, 'local', draft_mode=mode)
                    self.assertEqual(new['sections'][2], ['read', 'derive'])
                    stages.validate_plan(None, 'sid', new, source=self.source)
                    followup = stages._assessment_plan(new, evidence, ASK)
                    packet = stages._packet(self.source, evidence, followup, 2, 'section_writer', 0, self.budget)
                    view = json.loads(stages.messages('section_writer', packet)[1]['content'])
                    self.assertEqual(set(view['evidence']), {'read', 'derive'})
                    self.assertEqual(view['question_links'], [link])
                    self.assertIn('return saved or sample', view['evidence']['read']['text'])
                    self.assertIn('return measure()', view['evidence']['derive']['text'])

                    old, _ = stages._prose_plan(None, 'sid', self.source, 'local', version=12,
                                                draft_mode=mode, check_request=True)
                    self.assertEqual(stages._assessment_plan(old, evidence, ASK)['sections'][2], ['entry'])
                    stages.validate_plan(None, 'sid', old, source=self.source)

    def test_unlinked_behavior_check_selects_only_from_the_requested_flow(self):
        evidence = dict(self.evidence, independent={'path': 'keepalive.py', 'start_line': 1, 'end_line': 2,
                        'text': 'if stale:\n    raise Expired()', 'target_role': 'entry'})
        selected = stages._implementation_assessment(evidence, ['handler'], [], ASK)
        self.assertEqual(selected, ['handler'])

    def test_acquired_return_producer_survives_a_question_about_another_helper(self):
        link = {'caller': 'route', 'callee': 'lookup', 'symbol': 'lookup',
                'question': 'Which record does lookup select?'}
        def unit(path, start, text, **extra):
            return dict(path=path, start_line=start, end_line=start + len(text.splitlines()) - 1,
                        text=text, kind='discovery_read', **extra)
        address = dict(caller_path='entry.ts', caller_line=12, path='measure.ts', line=30, name='measure')
        evidence = {
            'route': unit('entry.ts', 10, 'const stored = lookup(key);\nif (stored) {\n'
                          '  const sample = measure(input);\n  return {\n'
                          '    rating: stored.rating ?? sample.rating,\n    stamp: sample.stamp,\n  };\n}'),
            'lookup': unit('index.ts', 2, 'function lookup(k) { return index[k]; }', question_reads=[(1, link)]),
            'producer': unit('measure.ts', 30, 'function measure(v) { return {stamp: now(), rating: score(v)}; }',
                             mapped_calls=[address]),
            'other_measure': unit('ui.ts', 42, 'function measure(v) { return box(v); }'),
            'menu': unit('menu.ts', 1, 'if (missing) {\n  return false;\n}', target_role='entry'),
        }
        with patch('chat_runtime.request_check'), patch.object(stages, '_inventory', return_value=evidence):
            prior, _ = stages._prose_plan(None, 'sid', self.source, 'local', version=13,
                                          draft_mode='sectioned', check_request=True)
            self.assertNotIn('producer', prior['sections'][2])
            plan = stages.make_prose_plan(None, 'sid', self.source, 'local', draft_mode='sectioned')
            self.assertEqual(plan['question_links'], [link])
            self.assertEqual(plan['return_source_pairs'], [
                {'caller': 'route', 'callee': 'producer', 'symbol': 'measure', 'call_line': 12}])
            self.assertEqual(set(plan['sections'][2]), {'route', 'lookup', 'producer'})
            self.assertLessEqual(len(plan['sections'][1]), 4)
            followup = stages._assessment_plan(plan, evidence, ASK)
            packet = stages._packet(self.source, evidence, followup, 2, 'section_writer', 0, self.budget)
            view = json.loads(stages.messages('section_writer', packet)[1]['content'])
            self.assertEqual(view['mapped_calls_for_inspection'], plan['return_source_pairs'])
            self.assertEqual(view['question_links'], [link])
            self.assertIn('sample.rating', view['evidence']['route']['text'])
            self.assertIn('score(v)', view['evidence']['producer']['text'])
            self.assertNotIn('other_measure', view['evidence'])
            stages.validate_plan(None, 'sid', plan, source=self.source)

        for unused in ('  const sample = measure(input);\n  return stored;',
                       '  const sample = lookalike(input);\n  return sample.rating;',
                       '  const sample = measure(input);\n  sample = fallback;\n  return sample.rating;'):
            with self.subTest(unused=unused):
                candidate = dict(evidence, route=unit('entry.ts', 12, unused))
                self.assertEqual(stages._return_sources(candidate, ['route']), [])

    def test_return_pair_discovery_precedes_section_truncation_and_follows_the_request(self):
        def caller(path, name, call):
            return {'path': path, 'kind': 'discovery_read', 'start_line': 8, 'end_line': 11,
                    'text': f'function {name}() {{\n  const value = {call}();\n  return value.rating;\n}}'}
        def callee(path, call, origin):
            return {'path': path, 'kind': 'discovery_read', 'start_line': 24, 'end_line': 24,
                    'text': f'function {call}() {{ return scan(); }}', 'mapped_calls': [
                        dict(name=call, caller_path=origin, caller_line=9, path=path, line=24)]}
        evidence = {
            'clock': caller('service-a.ts', 'resetClock', 'measureTimeout'),
            'timer': callee('operator-a.ts', 'measureTimeout', 'service-a.ts'),
            'palette': caller('service-b.ts', 'renderPalette', 'measureContrast'),
            'contrast': callee('operator-b.ts', 'measureContrast', 'service-b.ts'),
            **{str(i): dict(path=f'other{i}.py', kind='discovery_read', start_line=1, end_line=1,
                            text='def ping(): return 7') for i in range(4)}}
        ranked = ['0', '1', '2', '3']
        with patch('chat_runtime.request_check'), patch.object(stages, '_inventory', return_value=evidence), \
                patch.object(stages, '_rank_prose', side_effect=lambda *args, **kwargs: list(ranked)):
            for request, expected in (('Review how the server handles a clock reset and returns the timeout rating.', ['clock', 'timer']),
                                      ('Review how the server handles the palette and returns its contrast rating.', ['palette', 'contrast'])):
                source = dict(self.source, **intent_packet(dict(self.source['contract'], goal=request), request))
                for version, first in ((14, ranked[:2]), (15, expected)):
                    plan, _ = stages._prose_plan(None, 'sid', source, 'local', version=version,
                                                 draft_mode='sectioned', check_request=True)
                    self.assertEqual(plan['sections'][1][:2], first)
                    self.assertLessEqual(len(plan['sections'][1]), 4)
                    stages.validate_plan(None, 'sid', plan, source=source)
                    if version == 15:
                        self.assertEqual(plan['sections'][2][:2], expected)

    def test_factually_supported_paragraph_can_be_off_topic_and_rejected(self):
        plan = {'version': 12, 'sections': [['handler']] * 3, 'request_relevance_check': 1, 'draft_mode': 'sectioned'}
        packet = stages._packet(self.source, self.evidence, plan, 1, ROLE, 0, self.budget, self.draft, claim_index=0)
        entries = {(1, 'section_writer', None): [('writer', 'wr', 'accepted')],
                   (1, ROLE, 0): [('reviewer', 'vr', 'accepted')]}


        def publish(relevance):
            ledger = Mock()
            ledger.load_result.side_effect = [self.draft[2], dict(verdicts={'0': 'supported'},
                                                                  request_relevance=relevance)]
            ledger.db.execute.return_value.fetchone.return_value = [json.dumps(packet)]
            return stages._publication(ledger, 'sid', entries, 1, self.source, self.evidence, plan)

        held = publish('off_topic')
        self.assertEqual((held['markdown'], held['off_topic']), (None, 1))
        self.assertIn('This endpoint', publish('directly_answers')['markdown'])

    def test_mixed_findings_keep_only_independently_supported_responsive_sentences(self):
        evidence = dict(self.evidence,
            ignored={'path': 'worker.ts', 'start_line': 70, 'text': 'function work() { return 2; }'})
        rows = [{'text': 'The endpoint validates the incoming request.', 'sources': ['handler']},
                {'text': 'That value also identifies the request.', 'sources': ['ignored']},
                {'text': 'All results are saved to disk.', 'sources': ['ignored']}]
        draft = ('writer', 'wr', {'sections': {'1': [{'sentences': rows}]}})
        entries = {(1, 'section_writer', None): [('writer', 'wr', 'accepted')],
                   (1, ROLE, 0): [('reviewer', 'vr', 'accepted')]}
        def publish(outcomes, *, relevance='directly_answers', profile=2):
            plan = {'version': 15, 'draft_mode': 'sectioned', 'request_relevance_check': profile,
                    'sections': [[], ['handler', 'ignored'], []]}
            packet = stages._packet(self.source, evidence, plan, 1, ROLE, 0, self.budget, draft, claim_index=0)
            allowed = stages.schema(ROLE, packet)['properties']['verdicts']['properties']['0']['enum']
            self.assertEqual('supported_alone' in allowed, profile == 2)
            self.assertEqual('supported_alone' in stages.messages(ROLE, packet)[0]['content'], profile == 2)
            ledger = Mock()
            ledger.load_result.side_effect = [draft[2], {'request_relevance': relevance,
                'verdicts': dict(zip(('0', '1', '2'), outcomes))}]
            ledger.db.execute.return_value.fetchone.return_value = [json.dumps(packet)]
            return stages._publication(ledger, 'sid', entries, 1, self.source, evidence, plan)
        partial = publish(['supported_alone', 'supported', 'insufficient'])
        self.assertIn(rows[0]['text'], partial['markdown'])
        self.assertNotIn(rows[1]['text'], partial['markdown'])
        self.assertNotIn(rows[2]['text'], partial['markdown'])
        self.assertEqual(partial['cited_paths'], {'routes.ts'})
        self.assertEqual((partial['partial_paragraphs'], partial['omitted']), (1, 0))
        full = publish(['supported_alone', 'supported', 'supported'])
        self.assertIn(rows[1]['text'], full['markdown'])
        self.assertNotIn('partial_paragraphs', full)
        self.assertIsNone(publish(['supported_alone', 'contradicted', 'insufficient'], relevance='off_topic')['markdown'])
        self.assertIsNone(publish(['supported', 'supported', 'contradicted'])['markdown'])
        self.assertIsNone(publish(['supported', 'supported', 'insufficient'], profile=1)['markdown'])

    def test_zero_section_response_accounts_for_rejected_followup_without_disclosing_private_details(self):
        cases = [(dict(off_topic=1), 'Withheld 4 paragraphs', 'Withheld 1 sentence', 'one draft paragraph'),
                 (dict(off_topic=0, inconclusive_sentences=1, disputed_sources=['handler']),
                  'Withheld 3 paragraphs', 'Withheld 2 sentences', 'Withheld 2 of the draft paragraphs')]
        for followup, *expected in cases:
            with self.subTest(followup=followup):
                self.check_withheld_followup(followup, expected)

    def test_recovery_sources_are_delivered_current_and_scoped(self):
        units = {eid: {'path': path, 'start_line': line, 'text': 'private source ' + eid}
                 for eid, path, line in (('trimmed', 'src/never-sent.ts', 10), ('revoked', 'ui/view.ts', 9),
                    ('outside', '../src/outside.ts', 3), ('scope', 'src/unauthorized.ts', 1),
                    ('changed', 'src/old.ts', 4), ('first', 'src/first.ts', 8), ('dup', 'src/first.ts', 22),
                    ('second', 'src/second.ts', 34), ('third', 'src/third.ts', 5), ('extra', 'src/extra.ts', 7))}
        sent = {k: dict(v) for k, v in units.items() if k != 'trimmed'}
        sent['changed']['text'] = 'changed since dispatch'
        packs = {'one': {k: sent[k] for k in ('revoked','outside','scope','changed','first','dup')},
                 'two': {k: sent[k] for k in ('second','third','extra')}}
        ledger = Mock()
        def fetch(sql, args):
            result = Mock()
            result.fetchone.return_value = [json.dumps({'evidence': packs[args[0]]}), 'exec']
            return result
        ledger.db.execute.side_effect = fetch
        entries = [{(0, 'section_writer', None): [('held', None, 'quarantined'), ('one','r1','accepted')],
                    (0, ROLE, 0): [('checker','r2','accepted')]}, {(2,'section_writer',None): [('two','r3','accepted')]}]
        allowed = {'permissions': {'read_paths': ['src/first.ts','src/old.ts','src/second.ts',
                                                  'src/third.ts','src/extra.ts','ui/view.ts']}}
        with patch('native_access.read_scope', return_value=['src']), patch.object(stages.machine, 'node', return_value=allowed):
            anchors = stages._recovery_sources(ledger, 'sid', entries, units)
        self.assertEqual(anchors, [{'path': 'src/first.ts', 'line': 8}, {'path': 'src/second.ts', 'line': 34},
                                   {'path': 'src/third.ts', 'line': 5}])
        self.assertEqual(ledger.db.execute.call_count, 2)

    def check_withheld_followup(self, followup, expected):
        plan = {'version': 12, 'draft_mode': 'sectioned', 'request_relevance_check': 1}
        source = dict(self.source, discovery_coverage={'skipped_targets': [{'path': 'private-name.ts'}]})
        rejected = {'markdown': None, 'receipt_id': 'r', 'invocation_id': 'i', 'omitted': 1,
                    'recommendations': 0, 'off_topic': 1}
        results = [rejected.copy() for _ in range(4)]
        results[0].update(omitted=2, inconclusive_sentences=1, disputed_sources=['handler'])
        results[-1].update(followup)
        ledger = Mock()
        ledger.db.execute.return_value.fetchone.return_value = ['local']
        with patch.object(stages, 'validate_plan', return_value=(source, self.evidence)), \
                patch.object(stages, '_stage_rows', return_value={}), \
                patch.object(stages, '_assessment_plan', return_value=dict(plan, assessment_followup=True)), \
                patch.object(stages, '_publication', side_effect=results), \
                patch('orchestration_flow.workflow_usage', return_value={}), \
                patch.object(stages, '_source_verification') as unchecked:
            out = stages.step(ledger, 'sid', 'flow', None, plan, source=source, model='local')
        unchecked.assert_not_called()
        admission = out['result']['admission']
        self.assertFalse(admission['admitted'])
        self.assertIsNone(out['result']['accepted_output'])
        self.assertEqual(out['report_sections'], [])
        self.assertEqual(out['section_recovery'], {
            'authority': 'host_section_review', 'invocation_id': out['result']['invocation_id'],
            'planned_sections': 3, 'off_topic_paragraphs': 3 + followup['off_topic'],
            'unsupported_paragraphs': 2 - followup['off_topic'],
            'inconclusive_sentences': 1 + followup.get('inconclusive_sentences', 0), 'sources': []})
        [chat] = admission['errors']
        self.assertIn('Published 0 of 3', chat)
        for reason in expected:
            self.assertIn(reason, chat)
        self.assertNotIn('private-name', chat)
        self.assertNotIn('routes.ts', chat)
        self.assertNotIn('file://', chat)
        self.assertIn('private-name', out['report_completion_markdown'])
        self.assertIn('routes.ts', out['report_completion_markdown'])


if __name__ == '__main__':
    unittest.main()
