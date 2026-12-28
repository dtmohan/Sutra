"""Publication uses the cited return's actual operands even when a reviewer approved a stronger claim."""
import json
import os
import shutil
import unittest
from unittest.mock import Mock, patch

from review_return_claims import ReturnClaimPublication
from section_synthesis import _packet, _publication


SOURCE = """function summarize(saved, live) {
  if (saved) {
    const calculated = inspect(live);
    return { summary: {
      ...saved,
      rating: saved.rating ?? calculated.rating,
      timestamp: calculated.timestamp,
    }};
  }
}"""
INCORRECT = ('When the cache hits, the service keeps the input record while updating the '
             'rating and current time values from the fresh calculation.')
CORRECT = ('The returned rating uses the stored value when present and falls back '
           'to the fresh calculation when that value is null or undefined.')


class ReturnClaims(unittest.TestCase):
    def setUp(self):
        self.unit = {'path': 'summary.ts', 'start_line': 10, 'text': SOURCE}
        self.evidence = {'call': self.unit, 'other': dict(self.unit, path='readme.md', text='Overview.')}
        self.check = ReturnClaimPublication(self.evidence)

    def test_sandboxed_return_overrides_a_confident_verdict_only_for_the_relevant_sentence(self):
        if not shutil.which('node'):
            self.skipTest('Node is required for the TypeScript parser')
        with patch.dict(os.environ, KARMA_NODE=shutil.which('node')):
            observations = []
            for text in (INCORRECT, CORRECT, 'The response always returns the saved rating.',
                         'It returns a new object that uses the saved summary but updates the rating and timestamp.',
                         'It keeps the input record while preserving the rating and timestamp from the saved object.',
                         'It carries the rating and timestamp from the saved calculation.',
                         'Fields including rating and timestamp are guaranteed to reflect the current request, '
                         'never stale saved values.',
                         'It returns `summary.rating` from the fresh data, even when the cached rating exists.'):
                with self.subTest(text=text):
                    sites = {}
                    note = self.check.project(text, ['call'], locations=sites)
                    self.assertIn('`summary.rating` uses `saved.rating` unless that value is null or undefined', note)
                    self.assertIn('cases it uses `calculated.rating`', note)
                    self.assertIn('`summary.timestamp` directly from `calculated.timestamp`', note)
                    self.assertEqual(sites, {'call': {15, 16}})
                    observations.append(note)
            self.assertEqual(len(set(observations)), 1)
            for text in ('The routine computes a fresh rating on every invocation.',
                         'The function takes rating as an argument to the calculation.',
                         'The saved rating is always recalculated during analysis.',
                         'The routine computes a new rating from the saved data.',
                         'The team heard about the rating from customer support.',
                         'The rating must always be clear to the maintainer.',
                         'The function reuses the session to compute the rating.',
                         'The routine computes rating and returns the timestamp.',
                         'It returns the timestamp after calculating the rating.',
                         'The response returns `other.rating` from a snapshot.',
                         'The timestamp comes from the new calculation.',
                         'The system returns a result. Another job updates rating during analysis.'):
                with self.subTest(text=text):
                    self.assertIsNone(self.check.project(text, ['call']))
            self.assertIsNone(self.check.project(INCORRECT, ['other']))

    def test_conflicting_sites_or_failed_extraction_cannot_certify_an_operand(self):
        if not shutil.which('node'):
            self.skipTest('Node is required for the TypeScript parser')
        other = dict(self.unit, text=SOURCE.replace('saved.rating ?? calculated.rating',
                                                    'calculated.rating ?? saved.rating'), path='alt.ts')
        with patch.dict(os.environ, KARMA_NODE=shutil.which('node')):
            checker = ReturnClaimPublication(dict(self.evidence, alt=other))
            self.assertIn('unresolved', checker.project(INCORRECT, ['call', 'alt']))
        with patch.dict(os.environ, KARMA_NODE=''):
            checker = ReturnClaimPublication(self.evidence)
            self.assertIn('could not be verified', checker.project(INCORRECT, ['call']))
            self.assertIsNone(checker.project('The caller recomputes the rating.', ['call']))

    def test_reviewed_paragraph_keeps_ordinary_prose_and_never_promotes_a_rejected_claim(self):
        self.check_published_paragraph(12, 'sectioned', self.unit, rating_line=15)

    def test_checked_return_after_a_clipped_neighbor_links_both_field_assignments(self):
        unit = dict(self.unit, start_line=31, text='  return queued;\n}\n\n' + SOURCE)
        self.check_published_paragraph(13, 'full', unit, rating_line=39)

    def test_standalone_return_in_mixed_paragraph_still_uses_exact_source_projection(self):
        if not shutil.which('node'):
            self.skipTest('Node is required for the TypeScript parser')
        source = {'workspace': '/workspace', 'request': 'Review the return behavior.',
                  'contract': {'constraints': {'edits_allowed': False}}}
        plan = {'version': 15, 'draft_mode': 'sectioned', 'sections': [['call'], [], []], 'request_relevance_check': 2}
        rows = [{'text': t, 'sources': ['call']} for t in (INCORRECT, 'Any result is also written to disk.')]
        draft = ('writer', 'wr', {'sections': {'0': [{'sentences': rows}]}})
        packet = _packet(source, self.evidence, plan, 0, 'section_reviewer', 0,
                         {'input_limit': 16384, 'response_reserve': 256, 'template_reserve': 256}, draft, claim_index=0)
        entries = {(0, 'section_writer', None): [('writer', 'wr', 'accepted')],
                   (0, 'section_reviewer', 0): [('reviewer', 'rr', 'accepted')]}
        ledger = Mock()
        ledger.load_result.side_effect = [draft[2], {'verdicts': {'0': 'supported_alone', '1': 'contradicted'},
                                                    'request_relevance': 'directly_answers'}]
        ledger.db.execute.return_value.fetchone.return_value = [json.dumps(packet)]
        with patch.dict(os.environ, KARMA_NODE=shutil.which('node')):
            part = _publication(ledger, 'sid', entries, 0, source, self.evidence, plan)
        self.assertNotIn(INCORRECT, part['markdown'])
        self.assertNotIn('written to disk', part['markdown'])
        self.assertIn('unless that value is null or undefined', part['markdown'])
        self.assertEqual(part['source_checks'][0]['sources'], {'call': [15, 16]})

    def check_published_paragraph(self, version, mode, unit, *, rating_line):
        if not shutil.which('node'):
            self.skipTest('Node is required for the TypeScript parser')
        evidence = dict(self.evidence, call=unit)
        source = {'workspace': '/workspace', 'request': 'Review the result cache.',
                  'contract': {'constraints': {'edits_allowed': False}}}
        plan = {'version': version, 'draft_mode': mode, 'sections': [['call'], [], []],
                'request_relevance_check': 1}
        unchanged = 'The function calls `inspect` before returning the result.'
        sentences = [{'text': t, 'sources': ['call']} for t in (unchanged, INCORRECT)]
        draft = ('writer', 'wr', {'sections': {'0': [{'sentences': sentences}]}})
        packet = _packet(source, evidence, plan, 0, 'section_reviewer', 0,
                         {'input_limit': 16384, 'response_reserve': 256, 'template_reserve': 256},
                         draft, claim_index=0)
        entries = {(0, 'section_writer', None): [('writer', 'wr', 'accepted')],
                   (0, 'section_reviewer', 0): [('reviewer', 'rr', 'accepted')]}
        for outcome in ('supported', 'contradicted', 'insufficient'):
            with self.subTest(outcome=outcome), patch.dict(os.environ, KARMA_NODE=shutil.which('node')):
                ledger = Mock()
                ledger.load_result.side_effect = [draft[2], {'verdicts': {'0': 'supported', '1': outcome},
                                                             'request_relevance': 'directly_answers'}]
                ledger.db.execute.return_value.fetchone.return_value = [json.dumps(packet)]
                part = _publication(ledger, 'sid', entries, 0, source, evidence, plan)
                if outcome == 'supported':
                    self.assertIn(unchanged, part['markdown'])
                    self.assertNotIn(INCORRECT, part['markdown'])
                    self.assertIn('if (saved)', part['markdown'])
                    self.assertIn('summary.ts#L' + str(unit['start_line']), part['markdown'])
                    self.assertIn('summary.ts#L' + str(rating_line) + ')', part['markdown'])
                    self.assertIn('`summary.rating` uses `saved.rating` unless that value is null or undefined',
                                  part['markdown'])
                    self.assertIn('cases it uses `calculated.rating`', part['markdown'])
                    self.assertIn('`summary.timestamp` directly from `calculated.timestamp`', part['markdown'])
                    if version >= 13:
                        self.assertIn('summary.ts#L' + str(rating_line + 1) + ')', part['markdown'])
                        self.assertEqual(part['source_checks'][0]['sources'], {'call': [rating_line, rating_line + 1]})
                else:
                    self.assertIsNone(part['markdown'])
                    self.assertNotIn('source_checks', part)

    def test_recommendation_loses_an_optimization_based_on_the_wrong_branch(self):
        if not shutil.which('node'):
            self.skipTest('Node is required for the TypeScript parser')
        source = {'workspace': '/workspace', 'request': 'What should we fix?',
                  'contract': {'constraints': {'edits_allowed': False}}}
        plan = {'version': 12, 'draft_mode': 'sectioned', 'sections': [[], [], ['call']]}
        check = {'source': 'call', 'anchor': 'rating',
                 'action': 'Delete the field from storage to save space.',
                 'observe': 'Assert that the returned rating is always fresh.'}
        draft = ('writer', 'wr', {'sections': {'2': {'findings': [], 'next_step': [check]}}})
        packet = _packet(source, self.evidence, plan, 2, 'section_reviewer', 0,
                         {'input_limit': 16384, 'response_reserve': 256, 'template_reserve': 256},
                         draft, claim_index=0)
        entries = {(2, 'section_writer', None): [('writer', 'wr', 'accepted')],
                   (2, 'section_reviewer', 0): [('reviewer', 'rr', 'accepted')]}
        ledger = Mock()
        ledger.load_result.side_effect = [draft[2], {'verdicts': {'0': 'supported', '1': 'supported'},
                                                     'recommendation': 'supported', 'observable_result': 'supported'}]
        ledger.db.execute.return_value.fetchone.return_value = [json.dumps(packet)]
        with patch.dict(os.environ, KARMA_NODE=shutil.which('node')):
            part = _publication(ledger, 'sid', entries, 2, source, self.evidence, plan)
        self.assertNotIn('Delete the field', part['markdown'])
        self.assertIn('Test the cited return', part['markdown'])
        self.assertEqual(part['recommendations'], 1)
        self.assertNotIn('always fresh', str(part['approved_actions']))
        self.assertEqual(part['source_checks'][0]['kind'], 'return_expression')

        # A proposed action and its observable outcome stay together in the new profile.
        plan.update(version=15, request_relevance_check=2)
        packet = _packet(source, self.evidence, plan, 2, 'section_reviewer', 0,
                         {'input_limit': 16384, 'response_reserve': 256, 'template_reserve': 256},
                         draft, claim_index=0)
        from section_synthesis import schema
        props = schema('section_reviewer', packet)['properties']
        self.assertNotIn('supported_alone', props['verdicts']['properties']['0']['enum'])
        for first, action, observable in (('insufficient', 'supported', 'supported'),
                                          ('supported', 'insufficient', 'supported'),
                                          ('supported', 'supported', 'contradicted')):
            ledger = Mock()
            ledger.load_result.side_effect = [draft[2], {'verdicts': {'0': first, '1': 'supported'},
                'recommendation': action, 'observable_result': observable, 'request_relevance': 'directly_answers'}]
            ledger.db.execute.return_value.fetchone.return_value = [json.dumps(packet)]
            held = _publication(ledger, 'sid', entries, 2, source, self.evidence, plan)
            self.assertIsNone(held['markdown'])
            self.assertEqual(held['recommendations'], 0)
        self.assertEqual(part['source_checks'][0]['sources'], {'call': [15]})
