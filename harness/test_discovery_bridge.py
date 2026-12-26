"""A source-acquisition BRIDGE can return one bounded reply through the architect gateway."""
import copy
import unittest
import uuid
from unittest.mock import patch

import architecture_role
import repository_tools as repo
import review_budget
import review_discovery as discovery
import test_discovery_selection as fixture
from context_manager import InvalidUpdate
from invocation_gateway import InvocationLedger


class DiscoveryBridgeTests(unittest.TestCase):
    tearDown = fixture.SelectionWireTests.tearDown
    step = fixture.SelectionWireTests.step
    until = fixture.SelectionWireTests.until
    provider = fixture.SelectionWireTests.provider

    def setUp(self):
        fixture.SelectionWireTests.setUp(self)
        self.prompt = ('Review how the worker handles a request when its cache hits. '
                       'Remember project Cedar, ticket CED724. Keep this read only. No network or new dependencies.')
        (self.ws / 'part0.py').write_text('from part3 import detail\ndef work(request):\n    return detail(request)\n')
        (self.ws / 'part3.py').write_text('def detail(request):\n    return request\n')
        self.reply = {'kind': 'read', 'target': 'part2.py', 'line': 1, 'query': ''}
        self.reply_questions = []
        self.after_reply = {'kind': 'report', 'target': '', 'line': 1, 'query': ''}
        self.actions = [dict(kind='read', target=f'part{i}.py') for i in (0, 1)] * 6
        self.fault = self.choose
        advance = discovery.advance

        def questions(*args, **kwargs):
            kwargs['targeted'] = 'questions'
            result = advance(*args, **kwargs)
            self.captured.append((copy.deepcopy(args[2]), result))
            return result
        active = patch.object(discovery, 'advance', side_effect=questions)
        active.start()
        self.addCleanup(active.stop)

    def choose(self, raw, packet):
        if 'discovery_bridge' in packet:
            raw['tool'] = copy.deepcopy(self.reply)
            raw['summary'] = 'I looked at the remaining evidence question.'
            raw['remaining'] = self.reply_questions.copy()
        elif any('discovery_bridge' in old for old, _, _ in self.calls):
            raw['tool'] = copy.deepcopy(self.after_reply)
            raw['summary'] = 'The returned tool data is available for the writer.'
            raw['remaining'] = ['Time the implementation separately.']

    def advance_to_bridge(self, switch=False):
        current = self.until('SYNTHESIS')
        sid = self.meta['active']
        pinned = self.s.pinned(sid)
        switched = False
        for _ in range(20):
            current = self.step(current)
            parent, result = self.captured[-1]
            self.assertEqual(current['state'], 'SYNTHESIS', current.get('stop'))
            if result['complete']:
                return current, parent, result
            if switch and not switched and len(self.calls) == 3:
                used = review_budget.usage(self.s, sid)
                self.s.close()
                self.s = InvocationLedger(self.root / 'state.sqlite')
                self.tier = 'high'
                self.assertEqual(self.s.pinned(sid), pinned)
                self.assertEqual(review_budget.usage(self.s, sid), used)
                switched = True
        self.fail('Discovery did not reach its checkpoint')

    def assert_bridge(self, parent, result, status, *, stop=None):
        sid = self.meta['active']
        expected_stop = stop or ('evidence_complete' if status == 'inspected' else 'governor_bridge_' + status)
        self.assertEqual(result['checkpoint']['stop_reason'], expected_stop)
        self.assertEqual(result['bridge_status'], status)
        exchange = parent['discovery_coverage']['bridge_exchange']
        self.assertEqual(exchange['status'], status)
        self.assertEqual(exchange['question'], self.prompt)
        records = discovery.history(self.s, sid, result['checkpoint']['key'])
        replies = [row for row in records if 'discovery_bridge' in row[1]]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0][1]['discovery_control']['kernel']['decision'], 'BRIDGE')
        self.assertEqual(exchange['invocation_id'], replies[0][0])
        self.assertTrue(self.s.verify_invocations(sid))
        return exchange

    def test_recovery_read_reaches_parent_and_retains_authority_across_model_switch(self):
        _, parent, result = self.advance_to_bridge(switch=True)
        exchange = self.assert_bridge(parent, result, 'inspected')
        self.assertEqual(exchange['operator'], 'read')
        self.assertEqual(exchange['remaining_unverified'], [])
        sid = self.meta['active']
        self.assertEqual(repo.record_by_id(self.s, sid, exchange['receipt_id'])['operation']['target'], 'part2.py')
        used = review_budget.usage(self.s, sid)
        pinned = self.s.pinned(sid)
        self.assertEqual(self.calls[0][0]['discovery_envelope'], self.calls[-1][0]['discovery_envelope'])
        self.assertEqual(self.calls[-1][0]['contract']['constraints'], pinned['constraints'])
        self.assertEqual(self.calls[-2][0]['discovery_bridge']['question'], self.prompt)
        feedback = self.calls[-1][0]
        self.assertNotIn('discovery_bridge', feedback)
        self.assertEqual(feedback['repository']['last_tool']['receipt'], exchange['receipt_id'])
        self.assertTrue(feedback['discovery_reply_result']['delivered'])
        self.assertTrue(any(unit['receipt'] == exchange['receipt_id'] and unit['text'] for unit in feedback['evidence']))
        self.assertEqual(exchange['after_tool_summary_unverified'], self.calls[-1][2]['summary'])
        self.assertEqual(exchange['after_tool_remaining_unverified'], self.calls[-1][2]['remaining'])
        self.assertEqual(pinned['constraints']['network_allowed'], False)
        self.s.close(); self.s = InvocationLedger(self.root / 'state.sqlite')
        receipts = discovery.checkpoint_receipts(self.s, sid, parent)
        self.assertIn(exchange['receipt_id'], [record['id'] for record in receipts])
        self.assertEqual(review_budget.usage(self.s, sid), used)

    def test_repeating_the_same_read_is_charged_once_for_reply_and_never_reexecutes(self):
        self.reply.update(target='part1.py')
        self.reply_questions = ['Does the cache bypass validation?', 'How is state refreshed?']
        _, parent, result = self.advance_to_bridge()
        exchange = self.assert_bridge(parent, result, 'rejected')
        self.assertIsNone(exchange['operator'])
        self.assertNotIn('receipt_id', exchange)
        sid = self.meta['active']
        records = repo.records(self.s, sid)
        self.assertFalse(any(r['operation'].get('invocation_id') == exchange['invocation_id'] for r in records))
        self.assertIn('repeats an existing', result['result']['admission']['errors'][0])
        detail = exchange['rejection']
        self.assertEqual((detail['code'], detail['operation'], detail['path'], detail['line']),
                         ('already_supplied', 'read', 'part1.py', 1))
        prior = repo.record_by_id(self.s, sid, detail['prior_receipt'])
        self.assertNotEqual(prior['operation']['invocation_id'], exchange['invocation_id'])
        self.assertIn(prior['result']['excerpts'][0]['id'], detail['supplied_page_ids'])
        self.assertEqual(exchange['rejected_questions_unverified'], self.reply_questions)
        self.assertNotIn('summary_unverified', exchange)
        self.assertNotIn('after_tool_summary_unverified', exchange)
        before = review_budget.usage(self.s, sid)
        self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        correct = discovery.checkpoint_receipts(self.s, sid, parent)
        old_projection = copy.deepcopy(parent)
        old_exchange = old_projection['discovery_coverage']['bridge_exchange']
        old_exchange.pop('rejection')
        old_exchange.pop('rejected_questions_unverified')
        self.assertEqual(discovery.checkpoint_receipts(self.s, sid, old_projection), correct)
        forged = copy.deepcopy(parent)
        forged['discovery_coverage']['bridge_exchange']['rejection']['path'] = 'part3.py'
        with self.assertRaisesRegex(InvalidUpdate, 'notes or coverage changed'):
            discovery.checkpoint_receipts(self.s, sid, forged)
        self.assertEqual(review_budget.usage(self.s, sid), before)

    def test_invalid_cursor_rejected_without_source_operation(self):
        self.reply.update(cursor={'line': 1, 'column': 3, 'sha256': '0' * 64})
        _, parent, result = self.advance_to_bridge()
        exchange = self.assert_bridge(parent, result, 'rejected')
        self.assertNotIn('receipt_id', exchange)
        self.assertNotIn('rejection', exchange)
        self.assertNotIn('rejected_questions_unverified', exchange)
        self.assertIn('Unknown read continuation', result['result']['admission']['errors'][0])

    def test_unrelated_rejections_and_unbound_model_fields_get_no_navigation_handoff(self):
        from chat_runtime import rejected_review_receipt
        self.reply.update(target='part1.py')
        _, parent, result = self.advance_to_bridge()
        sid = self.meta['active']
        exchange = self.assert_bridge(parent, result, 'rejected')
        env, packet, receipt, _ = rejected_review_receipt(self.s, sid, exchange['invocation_id'], 'architect')
        receipts = discovery.checkpoint_receipts(self.s, sid, parent)
        variants = [
            (env, dict(receipt, failure_kind='timeout')),
            (env, dict(receipt, transport_failure={'status': 'failed'})),
            (env, dict(receipt, admission={'admitted': False, 'errors': ['Workspace access denied']})),
            (env, dict(receipt, model_response_hash='other')),
            (dict(env, contract_hash='other-contract'), receipt),
        ]
        for checked_env, rejected in variants:
            self.assertEqual(discovery._rejected_acquisition(self.s, checked_env, packet, rejected, [], receipts), {})
        hidden = dict(packet, evidence=[])
        acquired = discovery._rejected_acquisition(self.s, env, hidden, receipt, [], receipts)['rejection']
        self.assertEqual(acquired['code'], 'already_acquired')
        self.assertNotIn('supplied_page_ids', acquired)

    def test_outside_catalog_recovery_does_not_relay_rejected_notes(self):
        self.reply.update(target='not-in-this-review.py')
        self.reply_questions = ['Could another project supply this file?']
        _, parent, result = self.advance_to_bridge()
        exchange = self.assert_bridge(parent, result, 'rejected')
        self.assertNotIn('rejection', exchange)
        self.assertNotIn('rejected_questions_unverified', exchange)
        self.assertNotIn('summary_unverified', exchange)

    def test_register_rejects_changed_and_concurrent_replies_without_new_spending(self):
        register = InvocationLedger.register
        duplicate_checked = []

        def checked(store, run_id, call_id, role, packet, *args, **kwargs):
            if not packet.get('discovery_bridge'):
                return register(store, run_id, call_id, role, packet, *args, **kwargs)
            session = self.meta['active']
            missing = dict(packet)
            missing.pop('discovery_bridge')
            changed = dict(packet, discovery_bridge=dict(packet['discovery_bridge'], question='different task'))
            for invalid in (missing, changed):
                with self.assertRaisesRegex(InvalidUpdate, 'Discovery bridge differs'):
                    architecture_role.request_check(store, session, invalid)
            result = register(store, run_id, call_id, role, packet, *args, **kwargs)
            spending = review_budget.usage(store, session)
            with self.assertRaisesRegex(InvalidUpdate, 'already has a registered reply'):
                register(store, run_id, uuid.uuid4().hex, role, packet, *args, **kwargs)
            self.assertEqual(review_budget.usage(store, session), spending)
            duplicate_checked.append(call_id)
            return result

        self.reply = {'kind': 'clarify', 'target': '', 'line': 1, 'query': ''}
        with patch.object(InvocationLedger, 'register', checked):
            _, parent, result = self.advance_to_bridge()
        self.assertEqual(len(duplicate_checked), 1)
        exchange = self.assert_bridge(parent, result, 'unresolved')
        self.assertEqual(exchange['operator'], 'clarify')
        self.assertNotIn('receipt_id', exchange)

    def test_joined_child_question_stays_bound_on_reload_and_selected_model_switch(self):
        self.prompt = ('Review the project architecture. Remember project Cedar, ticket CED724. '
                       'Keep this read only. No network or new dependencies.')
        provider = self.provider
        def with_question(role):
            candidate = provider(role)
            if role == 'subagent':
                candidate.fault = lambda out, _: out.update(remaining=['When does the worker call detail on a cache hit?'])
            return candidate
        self.provider = with_question
        self.reply = {'kind': 'read', 'target': 'part2.py', 'line': 1, 'query': ''}
        _, parent, result = self.advance_to_bridge(switch=True)
        exchange = self.assert_bridge(parent, result, 'inspected')
        sid = self.meta['active']
        plan = discovery._target_plan(self.s, sid, result['checkpoint']['key'])
        self.assertEqual(plan['version'], 8)
        children = {child['invocation_id']: child for child in parent['child_results']}
        self.assertEqual(set(plan['joined_invocations']), set(children))
        self.assertTrue(exchange['peer_questions'])
        for item in exchange['peer_questions']:
            child = children[item['invocation_id']]
            self.assertEqual(item['branch_id'], child['branch_id'])
            self.assertIn(item['question'], child['remaining_unverified'])
        self.assertEqual(self.calls[-2][0]['discovery_bridge']['peer_questions'], exchange['peer_questions'])
        self.assertEqual(self.calls[0][0]['discovery_envelope'], self.calls[-1][0]['discovery_envelope'])
        self.assertFalse(self.s.pinned(sid)['constraints']['edits_allowed'])
        import json
        import section_synthesis as stages
        from paging import Budget
        spent = review_budget.usage(self.s, sid)
        source = dict(parent, excerpts={})
        evidence = stages._inventory(self.s, sid, 'writer-packet', source, 12)
        groups = [stages._rank_prose(evidence, i, self.prompt, version=12) for i in range(3)]
        writer_plan = {'version': 12, 'sections': groups, 'draft_mode': 'sectioned'}
        outgoing = stages._packet(source, evidence, writer_plan, 1, 'section_writer', 0,
                                  vars(Budget(32768, 1024, 256)))
        view = json.loads(stages.messages('section_writer', outgoing)[1]['content'])
        reply = view['reader_reply']
        self.assertEqual(reply['questions_from_child_reviewers'], [q['question'] for q in exchange['peer_questions']])
        self.assertEqual(reply['after_tool_summary_unverified'], exchange['after_tool_summary_unverified'])
        self.assertTrue(reply['source_ids'])
        for eid in reply['source_ids']:
            self.assertEqual(view['evidence'][eid]['path'], self.reply['target'])
        self.assertEqual(review_budget.usage(self.s, sid), spent)

    def test_review_can_answer_from_existing_sources_without_new_operation(self):
        self.reply = {'kind': 'report', 'target': '', 'line': 1, 'query': ''}
        _, parent, result = self.advance_to_bridge()
        exchange = self.assert_bridge(parent, result, 'existing_evidence')
        self.assertNotIn('receipt_id', exchange)

    def test_recovering_an_accepted_reply_after_interruption_executes_it_once(self):
        execute = repo.execute

        class Detach(Exception):
            pass

        def disconnect_before_effect(*args, **kwargs):
            if kwargs.get('invocation_id') and self.calls and 'discovery_bridge' in self.calls[-1][0]:
                raise Detach
            return execute(*args, **kwargs)

        current = self.until('SYNTHESIS')
        sid = self.meta['active']
        with patch.object(repo, 'execute', side_effect=disconnect_before_effect):
            with self.assertRaises(Detach):
                for _ in range(16):
                    current = self.step(current)
        iid = discovery.history(self.s, sid, self.calls[-1][0]['discovery_key'])[-1][0]
        self.assertFalse(any(r['operation'].get('invocation_id') == iid for r in repo.records(self.s, sid)))
        before = copy.deepcopy(review_budget.usage(self.s, sid)['used'])
        paid_architect_calls = len(self.calls)
        self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        self.tier = 'high'
        for _ in range(3):
            current = self.step(current)
            parent, result = self.captured[-1]
            if result['complete']:
                break
        exchange = self.assert_bridge(parent, result, 'inspected')
        after = review_budget.usage(self.s, sid)['used']
        self.assertEqual(exchange['invocation_id'], iid)
        self.assertEqual(len(self.calls), paid_architect_calls + 1)
        self.assertEqual(self.calls[-1][0]['discovery_reply_result']['receipt'], exchange['receipt_id'])
        self.assertGreaterEqual(after['calls'], before['calls'])
        self.assertGreater(after['source_bytes'], before['source_bytes'])
        effects = [r for r in repo.records(self.s, sid) if r['operation'].get('invocation_id') == iid]
        self.assertEqual([record['id'] for record in effects], [exchange['receipt_id']])

    def test_interrupted_repository_effect_is_reported_with_its_spending_and_never_replayed(self):
        import lifecycle
        finish = repo.finish

        def disconnect_after_effect(store, op, digest, result, elapsed):
            if op.get('invocation_id') and self.calls and 'discovery_bridge' in self.calls[-1][0]:
                raise lifecycle.Interrupted
            return finish(store, op, digest, result, elapsed)

        current = self.until('SYNTHESIS')
        sid = self.meta['active']
        with patch.object(repo, 'finish', side_effect=disconnect_after_effect):
            with self.assertRaises(lifecycle.Interrupted):
                for _ in range(16):
                    current = self.step(current)
        iid = discovery.history(self.s, sid, self.calls[-1][0]['discovery_key'])[-1][0]
        self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        lifecycle.reconcile(self.s, self.ws)
        last = repo.records(self.s, sid)[-1]
        self.assertEqual(last['operation']['invocation_id'], iid)
        self.assertEqual(last['result']['status'], 'interrupted')
        before = review_budget.usage(self.s, sid)['used']
        self.tier = 'high'
        self.step(current)
        parent, result = self.captured[-1]
        exchange = self.assert_bridge(parent, result, 'unresolved')
        self.assertEqual(exchange['receipt_id'], last['id'])
        effects = [record['id'] for record in repo.records(self.s, sid) if record['operation'].get('invocation_id') == iid]
        self.assertEqual(effects, [last['id']])
        self.assertEqual(review_budget.usage(self.s, sid)['used']['source_bytes'], before['source_bytes'])
        self.assertEqual(parent['discovery_coverage']['governor']['counts']['unknown_operations'], 1)

    def test_unique_peer_question_is_bound_to_the_returned_definition(self):
        candidate = {'name': 'computeValue', 'path': 'lib.py', 'line': 25,
                     'caller_path': 'app.py', 'caller_line': 8}
        bridge = {'question': self.prompt, 'unread_calls': [candidate],
                  'peer_questions': [{'question': 'Does computeValue run on a stored result?'}]}
        packet = {'discovery_question_version': 1, 'visible_call_targets': [candidate], 'discovery_bridge': bridge,
                  'evidence': [{'id': 'caller', 'path': 'app.py', 'line': 8, 'text': 'return computeValue(x)'}]}
        reply = {'tool': {'kind': 'read', 'target': 'lib.py', 'line': 25, 'query': ''}, 'remaining': []}
        self.assertEqual(discovery._question_read(packet, reply, {'caller'})['question'],
                         bridge['peer_questions'][0]['question'])
        bridge['peer_questions'].append({'question': 'What does computeValue return?'})
        self.assertEqual(discovery._question_read(packet, reply, {'caller'})['question'], self.prompt)
        self.assertIsNone(discovery._question_read(packet, reply, set()))

    def test_direct_fin_does_not_offer_an_appeal(self):
        self.actions = [dict(kind='read', target='part1.py')]
        _, parent, result = self.advance_to_bridge()
        self.assertEqual(result['checkpoint']['governor_stop']['kernel']['decision'], 'FIN')
        self.assertFalse(any('discovery_bridge' in packet for packet, _, _ in self.calls))
        self.assertNotIn('bridge_exchange', parent['discovery_coverage'])

    def test_stagnation_after_observing_the_answer_does_not_grant_another_appeal(self):
        self.after_reply = dict(kind='read', target='part1.py', query='', line=1)
        _, parent, result = self.advance_to_bridge()
        exchange = self.assert_bridge(parent, result, 'inspected', stop='governor_repeated_acquisition')
        self.assertEqual(self.calls[-1][0]['discovery_reply_result']['receipt'], exchange['receipt_id'])
        self.assertEqual(exchange['after_tool_summary_unverified'], self.calls[-1][2]['summary'])

    def test_fresh_list_reaches_ordinary_discovery_without_becoming_a_source_read(self):
        self.reply = dict(kind='list', target='', query='', line=1)
        _, parent, result = self.advance_to_bridge()
        exchange = self.assert_bridge(parent, result, 'inspected')
        self.assertEqual(exchange['operator'], 'list')
        seen = self.calls[-1][0]
        self.assertTrue(seen['discovery_reply_result']['delivered'])
        self.assertTrue(seen['repository']['last_tool']['files'])
        self.assertEqual(exchange['after_tool_summary_unverified'], self.calls[-1][2]['summary'])

    def test_search_result_receipt_and_actual_snippet_are_checked_before_looking_again(self):
        self.reply = dict(kind='search', target='part2.py', query='def part2', line=1)
        register = InvocationLedger.register
        checked = []
        def capture(store, run_id, cid, role, packet, *args, **kwargs):
            if post_tool := packet.get('discovery_reply_result'):
                sid = self.meta['active']
                before = review_budget.usage(store, sid)
                invalid = copy.deepcopy(packet)
                invalid['discovery_reply_result']['matches'][0]['snippet'] = 'fabricated search hit'
                with self.assertRaisesRegex(InvalidUpdate, 'differs from the verified recovery tool'):
                    architecture_role.request_check(store, sid, invalid)
                self.assertEqual(review_budget.usage(store, sid), before)
                checked.append(post_tool['receipt'])
            return register(store, run_id, cid, role, packet, *args, **kwargs)
        with patch.object(InvocationLedger, 'register', capture):
            _, parent, result = self.advance_to_bridge()
        exchange = self.assert_bridge(parent, result, 'inspected')
        self.assertEqual(checked, [exchange['receipt_id']])
        post_tool = self.calls[-1][0]['discovery_reply_result']
        self.assertTrue(post_tool['delivered'])
        self.assertIn('def part2', post_tool['matches'][0]['snippet'])

    def test_report_holdback_can_stop_before_post_tool_commentary(self):
        import orchestration as machine
        from section_synthesis import REPORT_CALL_FLOOR
        gates = machine.gates
        def reserve(store, owner, cost, *args, **kwargs):
            frames = gates(store, owner, cost, *args, **kwargs)
            if (self.calls and 'discovery_bridge' in self.calls[-1][0]
                    and cost == {'calls': REPORT_CALL_FLOOR + 1, 'operations': 1}):
                frames.append({'decision': 'FIN', 'limiting_dimension': 'calls'})
            return frames
        with patch.object(machine, 'gates', reserve):
            _, parent, result = self.advance_to_bridge()
        exchange = self.assert_bridge(parent, result, 'inspected', stop='question_report_holdback')
        self.assertNotIn('after_tool_summary_unverified', exchange)
        self.assertFalse(any(packet.get('discovery_reply_result') for packet, _, _ in self.calls))

    def test_intervening_tool_is_never_attributed_to_the_recovery(self):
        exchange = {'invocation_id': 'recovery', 'receipt_id': 'original'}
        packet = {'discovery_previous': 'recovery', 'repository': {'last_tool': {'receipt': 'other'}}}
        self.assertIsNone(discovery._reply_result(exchange, [], packet))


if __name__ == '__main__':
    unittest.main()
