"""Partition grants leave capacity for the same review's writer and claim checks."""
import unittest
from unittest.mock import patch

from invocation_gateway import InvocationLedger
import orchestration as machine
import orchestration_flow as flow
import review_budget
from section_synthesis import REPORT_CALL_FLOOR
import test_orchestration as fixture


class ReportPartitionBudgetTests(unittest.TestCase):
    setUp = fixture.OrchestrationTests.setUp
    tearDown = fixture.OrchestrationTests.tearDown
    provider = fixture.OrchestrationTests.provider
    step = fixture.OrchestrationTests.step
    until = fixture.OrchestrationTests.until

    def branching(self, calls):
        with patch.dict('os.environ', SUTRA_WORKSPACE_ALLOCATION='{"calls":%s}' % calls):
            return self.until('BRANCHING')

    def test_auto_keeps_writer_and_checker_calls_when_partitions_are_affordable(self):
        branching = self.branching(REPORT_CALL_FLOOR + 6)
        session = branching['binding']['session']
        contract = self.s.pinned(session)
        budget = review_budget.usage(self.s, session)
        self.assertGreater(budget['used']['operations'], 0)
        outcome = self.step(branching, tier='auto')
        self.assertEqual(outcome['state'], 'CHILDREN')
        _, saved = flow.info(self.s, outcome['flow_id'])
        children = saved['children']
        self.assertEqual(len(children), 2)
        self.assertEqual(saved['signals']['parent_report_call_floor'], REPORT_CALL_FLOOR)
        frame = machine.gates(self.s, saved['root_node'], {'calls': REPORT_CALL_FLOOR})[0]
        self.assertEqual(frame['decision'], 'ALLOW')
        self.assertEqual(frame['reserved_for_other_children']['calls'], 6)
        self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        _, reused, signals = flow.plan(self.s, self.meta, self.ws, self.prompt,
            saved['conversation_id'], saved['root_node'], tier='high')
        self.assertEqual([node['id'] for node in reused], children)
        self.assertEqual(signals, saved['signals'])
        self.assertEqual(self.s.pinned(session), contract)
        self.assertEqual(review_budget.usage(self.s, session), budget)

    def test_tight_auto_budget_goes_directly_to_synthesis(self):
        branching = self.branching(REPORT_CALL_FLOOR + 5)
        outcome = self.step(branching, tier='auto')
        self.assertEqual(outcome['state'], 'SYNTHESIS')
        self.assertEqual(outcome['children'], [])
        self.assertEqual(review_budget.usage(self.s, branching['binding']['session'])['used']['calls'], 0)

    def test_focused_behavior_spends_on_discovery_even_when_a_fork_is_affordable(self):
        self.prompt = ('Review how the worker handles requests when a job is interrupted. '
                       'Remember project Cedar, ticket CED724. Keep this read only. No network or new dependencies.')
        branching = self.branching(REPORT_CALL_FLOOR + 8)
        sid = branching['binding']['session']
        before = review_budget.usage(self.s, sid)
        result = self.step(branching, tier='low')
        self.assertEqual(result['state'], 'SYNTHESIS')
        self.assertEqual(result['children'], [])
        self.assertEqual(flow.info(self.s, result['flow_id'])[1]['signals']['policy'], 'focused-source-discovery')
        self.assertEqual(review_budget.usage(self.s, sid), before)

    def test_fixed_tier_keeps_its_original_split(self):
        outcome = self.step(self.branching(REPORT_CALL_FLOOR + 5), tier='low')
        self.assertEqual(outcome['state'], 'CHILDREN')
        _, saved = flow.info(self.s, outcome['flow_id'])
        self.assertEqual(saved['signals']['policy'], 'source-partition-v1')


if __name__ == '__main__':
    unittest.main()
