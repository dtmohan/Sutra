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
            self.assertEqual(new['request_relevance_check'], 1)
            for plan, active in ((new, True), ({k: v for k, v in new.items() if k != 'request_relevance_check'}, False)):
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

    def test_zero_section_response_accounts_for_rejected_followup_without_disclosing_private_details(self):
        cases = [(dict(off_topic=1), 'Withheld 4 paragraphs', 'Withheld 1 sentence', 'one draft paragraph'),
                 (dict(off_topic=0, inconclusive_sentences=1, disputed_sources=['handler']),
                  'Withheld 3 paragraphs', 'Withheld 2 sentences', 'Withheld 2 of the draft paragraphs')]
        for followup, *expected in cases:
            with self.subTest(followup=followup):
                self.check_withheld_followup(followup, expected)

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
