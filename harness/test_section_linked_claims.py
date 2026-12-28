"""A read that answers a caller question survives adjudication and publication."""
import json
import unittest
from unittest.mock import Mock

from context_manager import InvalidUpdate
from paging import Budget
from section_synthesis import _packet, _publication, _review_indexes, messages, schema


class LinkedClaims(unittest.TestCase):
    def setUp(self):
        def source(path, text):
            return {'path': path, 'start_line': 1, 'text': text}

        self.source = {'contract': {'constraints': {'edits_allowed': False}},
                       'request': 'Review how the cache works.', 'workspace': '/workspace'}
        self.evidence = {
            'route': source('app.ts', 'const fresh = calc();\nreturn cached ?? fresh;'),
            'impl': source('calc.ts', 'function calc() { return rebuild(); }'),
            'format': source('format.ts', 'return formatted.trim();'),
            'other': source('outside-section.ts', 'function irrelevant() {}'),
        }
        self.link = {'caller': 'route', 'callee': 'impl', 'symbol': 'calc',
                     'question': 'Does calc do work on a hit?'}
        self.plan = {'version': 12, 'draft_mode': 'sectioned', 'sections': [[], ['route', 'impl', 'format'], []],
                     'question_links': [self.link, dict(self.link, callee='other')]}
        self.claim = {'sentences': [
            {'text': 'The caller still executes `rebuild()` on a hit.', 'sources': ['route']},
            {'text': 'Formatting trims the generated text.', 'sources': ['format']}]}
        self.output = {'sections': {'1': [self.claim]}}
        self.draft = ('writer', 'wr', self.output)
        self.budget = vars(Budget(16384, 256, 256))

    def packet(self, plan=None):
        return _packet(self.source, self.evidence, plan or self.plan, 1, 'section_reviewer', 0,
                       self.budget, self.draft, claim_index=0)

    def test_review_reaches_uncited_callee_only_for_associated_sentences(self):
        for mode in ('full', 'sectioned'):
            with self.subTest(mode=mode):
                plan = dict(self.plan, draft_mode=mode)
                self.assertEqual(_review_indexes([self.claim], plan, self.evidence, index=1), (0,))
                packet = self.packet(plan)
                self.assertEqual(packet['question_links'], [self.link])
                self.assertEqual(set(packet['evidence']), {'impl', 'route', 'format'})
                self.assertEqual(packet['evidence']['impl'], self.evidence['impl'])
                self.assertEqual(packet['claim']['sentences'][0]['sources'], ['route'])
                view = json.loads(messages('section_reviewer', packet)[1]['content'])
                self.assertEqual(set(view['inverse_claims']), {'0'})
                group = view['question_links'][0]
                expected = {group['caller'], group['callee']}
                first, second = (view['sentences'][i] for i in ('0', '1'))
                self.assertEqual(set(first[1] if mode == 'sectioned' else first['sources']), expected)
                self.assertTrue(expected.isdisjoint(second[1] if mode == 'sectioned' else second['sources']))
                props = schema('section_reviewer', packet)['properties']
                self.assertEqual(set(props['inverse_verdicts']['required']), {'0'})

    def test_legacy_saved_packets_stay_cited_only(self):
        plan = dict(self.plan, version=11)
        self.assertEqual(_review_indexes([self.claim], plan, self.evidence, index=1), ())
        packet = self.packet(plan)
        self.assertEqual(set(packet['evidence']), {'route', 'format'})
        self.assertNotIn('question_links', packet)
        self.assertNotIn('inverse_verdicts', schema('section_reviewer', packet)['properties'])
        self.assertNotIn('inverse_claims', json.loads(messages('section_reviewer', packet)[1]['content']))

    def test_shared_caller_does_not_assign_an_unrelated_claim_to_either_question(self):
        self.plan['sections'][1].append('other')
        self.plan['question_links'][1] = dict(self.link, callee='other', symbol='irrelevant',
                                              question='Does irrelevant change the output?')
        self.claim['sentences'].append({'text': 'The caller accepts the input request.', 'sources': ['route']})
        packet = self.packet()
        view = json.loads(messages('section_reviewer', packet)[1]['content'])
        # Both pairs are available for inspection; only the named implementation
        # matters to sentence 0. The independent statement about the caller gets its own citation.
        labels = {link['symbol']: link for link in view['question_links']}
        self.assertEqual(set(view['sentences']['0'][1]), {labels['calc']['caller'], labels['calc']['callee']})
        self.assertEqual(view['sentences']['2'][1], [labels['calc']['caller']])
        self.assertEqual(set(view['inverse_claims']), {'0'})

    def publish(self, inverse, packet=None, *, verdicts=None):
        ledger = Mock()
        approval = {'verdicts': verdicts or {'0': 'supported', '1': 'supported'}, 'inverse_verdicts': {'0': inverse}}
        if self.plan.get('request_relevance_check'):
            approval['request_relevance'] = 'directly_answers'
        ledger.load_result.side_effect = [self.output, approval]
        ledger.db.execute.return_value.fetchone.return_value = [json.dumps(packet or self.packet())]
        entries = {(1, 'section_writer', None): [('writer', 'wr', 'accepted')],
                   (1, 'section_reviewer', 0): [('checker', 'vr', 'accepted')]}
        return _publication(ledger, 'sid', entries, 1, self.source, self.evidence, self.plan)

    def test_inconclusive_linked_claim_does_not_suppress_other_checked_sentences(self):
        for verdict in ('supported', 'insufficient'):
            with self.subTest(inverse=verdict):
                result = self.publish(verdict)
                self.assertNotIn('rebuild', result['markdown'])
                self.assertIn('Formatting trims', result['markdown'])
                self.assertEqual(result['cited_paths'], {'format.ts'})
                self.assertEqual(result['inconclusive_sentences'], 1)
                self.assertEqual(set(result['disputed_sources']), {self.link['caller'], self.link['callee']})
        settled = self.publish('contradicted')
        self.assertIn('rebuild', settled['markdown'])
        self.assertEqual(settled['cited_paths'], {'app.ts', 'calc.ts', 'format.ts'})

    def test_standalone_claim_needs_its_inverse_even_when_the_neighbor_fails(self):
        self.plan.update(version=15, request_relevance_check=2)
        verdicts = {'0': 'supported_alone', '1': 'insufficient'}
        for inverse in ('insufficient', 'supported'):
            rejected = self.publish(inverse, verdicts=verdicts)
            self.assertIsNone(rejected['markdown'])
            self.assertEqual(rejected['inconclusive_sentences'], 1)
        accepted = self.publish('contradicted', verdicts=verdicts)
        self.assertIn('rebuild', accepted['markdown'])
        self.assertEqual(accepted['cited_paths'], {'app.ts', 'calc.ts'})
        self.assertEqual(accepted['partial_paragraphs'], 1)
        dependent = self.publish('insufficient', verdicts={'0': 'supported_alone', '1': 'supported'})
        self.assertIsNone(dependent['markdown'])

    def test_substituted_evidence_or_question_fails_packet_replay(self):
        for tamper in ('evidence', 'question_links'):
            packet = self.packet()
            if tamper == 'evidence':
                packet['evidence']['impl']['text'] = 'An uncommitted replacement.'
            else:
                packet['question_links'] = [dict(self.link, question='Different question')]
            with self.subTest(tamper=tamper), self.assertRaises(InvalidUpdate):
                self.publish('contradicted', packet)


if __name__ == '__main__':
    unittest.main()
