"""A reader's bridge reply accompanies earned source when the writer model changes."""
import json
import unittest
from unittest.mock import patch

import chat_runtime
import section_synthesis as stages
from context_manager import InvalidUpdate
from paging import Budget


class ReaderReplyTests(unittest.TestCase):
    def setUp(self):
        self.exchange = {'status': 'inspected', 'operator': 'read', 'invocation_id': 'architect-call',
                         'question': 'Which value is returned?', 'receipt_id': 'read-receipt',
                         'peer_questions': [{'invocation_id': 'child-private-id',
                                             'question': 'Is the stored value used when it is zero?'}],
                         'summary_unverified': 'The return may depend on the flag.',
                         'remaining_unverified': ['Which flag wins?']}
        self.source = {'request': 'Trace the handler.', 'workspace': '/workspace',
                       'contract': {'constraints': {'edits_allowed': False}},
                       'discovery_coverage': {'bridge_exchange': self.exchange}}
        self.evidence = {'p': {'path': 'app.ts', 'start_line': 1, 'text': 'return read(flag);'},
                         'q': {'path': 'reader.ts', 'start_line': 6, 'text': 'return flag ?? fallback;',
                               'from_reader_reply': True}}
        self.plan = {'version': 12, 'draft_mode': 'sectioned', 'sections': [['p'], ['p', 'q'], ['q']]}
        self.budget = Budget(20000, 1024, 256)

    def packet(self, role='section_writer', *, index=1, draft=None, budget=None):
        return stages._packet(self.source, self.evidence, self.plan, index, role, 0,
                              vars(budget or self.budget), draft, claim_index=0 if draft else None)

    def test_reply_is_a_lead_for_writer_and_never_a_source_for_checker(self):
        writer = self.packet()
        view = json.loads(stages.messages('section_writer', writer)[1]['content'])
        reply = view['reader_reply']
        self.assertEqual(reply['source_ids'], ['q'])
        self.assertEqual(reply['open_question'], self.exchange['question'])
        self.assertEqual(reply['summary_unverified'], self.exchange['summary_unverified'])
        self.assertEqual(reply['questions_from_child_reviewers'], ['Is the stored value used when it is zero?'])
        self.assertNotIn('child-private-id', str(view))
        self.assertNotIn('invocation_id', reply)
        self.assertNotIn('receipt_id', reply)
        self.assertNotIn('source_ids', self.packet(index=0)['reader_reply'])
        self.assertEqual(set(view['evidence']), {'p', 'q'})
        draft = ('writer-call', 'draft-receipt', {'sections': {'1': [{'sentences': [
            {'text': 'The reader returns the flag when present.', 'sources': ['q']}]}]}})
        checker = self.packet('section_reviewer', draft=draft)
        wire = stages.messages('section_reviewer', checker)
        self.assertNotIn('reader_reply', checker)
        self.assertNotIn(self.exchange['summary_unverified'], wire[1]['content'])
        self.assertIn(self.evidence['q']['text'], wire[1]['content'])

    def test_notes_yield_to_source_at_the_allocation_boundary(self):
        self.source.pop('discovery_coverage')
        baseline = self.packet()
        charge = self.budget.charge(stages.system('section_writer'), baseline, stages.schema('section_writer', baseline))
        exact = Budget(charge + self.budget.response_reserve, self.budget.response_reserve, self.budget.template_reserve)
        without = self.packet(budget=exact)
        self.source['discovery_coverage'] = {'bridge_exchange': self.exchange}
        with_reply = self.packet(budget=exact)
        self.assertEqual(with_reply, without)
        self.assertEqual(set(with_reply['evidence']), set(self.evidence))

    def test_post_tool_reply_supersedes_the_earlier_intention(self):
        self.exchange.update(after_tool_summary_unverified='The implementation returns the stored flag.',
                             after_tool_remaining_unverified=['Does a missing flag take the fallback?'])
        reply = self.packet()['reader_reply']
        self.assertEqual(reply['after_tool_summary_unverified'], self.exchange['after_tool_summary_unverified'])
        self.assertNotIn('summary_unverified', reply)
        self.assertNotIn('remaining_unverified', reply)
        self.assertEqual(reply['source_ids'], ['q'])

    def test_rejected_repeat_explains_prior_delivery_and_shares_only_open_questions(self):
        self.exchange.update(status='rejected', operator=None,
                             rejection={'code': 'already_supplied', 'operation': 'read',
                                        'path': 'reader.ts', 'line': 6, 'prior_receipt': 'private-old-receipt',
                                        'supplied_page_ids': ['private-address']},
                             rejected_questions_unverified=['Does a zero flag take the fallback?'])
        writer = self.packet()
        wire = stages.messages('section_writer', writer)
        view = json.loads(wire[1]['content'])
        reply = view['reader_reply']
        self.assertIn('earlier result for this operation reached the reader', reply['outcome'])
        self.assertEqual(reply['operation'], 'read')
        self.assertEqual(reply['previous_location'], {'path': 'reader.ts', 'line': 6})
        self.assertEqual(reply['reader_questions_unverified'], self.exchange['rejected_questions_unverified'])
        self.assertNotIn('source_ids', reply)
        self.assertNotIn('summary_unverified', reply)
        self.assertNotIn('remaining_unverified', reply)
        self.assertNotIn('private-old-receipt', str(wire))
        self.assertNotIn('private-address', str(wire))
        self.assertEqual(set(view['evidence']), {'p', 'q'})
        draft = ('writer-call', 'draft-receipt', {'sections': {'1': [{'sentences': [
            {'text': 'A zero flag is returned.', 'sources': ['q']}]}]}})
        wire = stages.messages('section_reviewer', self.packet('section_reviewer', draft=draft))
        self.assertNotIn('reader_questions_unverified', wire[1]['content'])
        self.assertNotIn('previous_location', wire[1]['content'])

    def test_rejected_search_does_not_claim_delivery_or_an_inspected_line(self):
        self.exchange.update(status='rejected', operator=None,
                             rejection={'code': 'already_acquired', 'operation': 'search',
                                        'path': 'app.ts', 'prior_receipt': 'private-old-receipt'})
        reply = self.packet()['reader_reply']
        self.assertIn('Delivery to the reader is unconfirmed', reply['outcome'])
        self.assertEqual(reply['operation'], 'search')
        self.assertEqual(reply['previous_location'], {'path': 'app.ts'})
        self.assertNotIn('reader_questions_unverified', reply)

    def test_historical_or_unrelated_rejection_keeps_generic_result(self):
        self.exchange.clear()
        self.exchange.update(status='rejected', question=self.source['request'], operator=None)
        self.assertEqual(self.packet()['reader_reply'], {'outcome': 'The follow-up proposal was not admitted.'})
        self.exchange.update(rejection={'code': 'bad_permission', 'operation': 'read', 'path': 'secret'},
                             rejected_questions_unverified=['Secret path?'], summary_unverified='raw denied output')
        self.assertEqual(self.packet()['reader_reply'], {'outcome': 'The follow-up proposal was not admitted.'})

    def test_rejected_questions_yield_to_reason_and_location_before_dropping_evidence(self):
        self.exchange.clear()
        self.exchange.update(status='rejected', question=self.source['request'], operator=None,
                             rejection={'code': 'already_supplied', 'operation': 'read',
                                        'path': 'reader.ts', 'line': 6, 'prior_receipt': 'private'})
        base = self.packet()
        reserved = self.budget.response_reserve
        charge = self.budget.charge(stages.system('section_writer'), base, stages.schema('section_writer', base))
        budget = Budget(charge + reserved, reserved, self.budget.template_reserve)
        self.exchange['rejected_questions_unverified'] = ['Why would a zero flag be preserved?']
        result = self.packet(budget=budget)
        self.assertEqual(result['reader_reply'], base['reader_reply'])
        self.assertEqual(result['evidence'], base['evidence'])

    def test_reply_requires_its_own_completed_checkpoint(self):
        with patch('review_reasoning.check'), self.assertRaisesRegex(InvalidUpdate, 'completed evidence discovery'):
            chat_runtime.request_check(None, 'unrelated-task', self.source)


if __name__ == '__main__':
    unittest.main()
