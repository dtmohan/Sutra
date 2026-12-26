"""Exercise the repository reader's reply at the provider's actual wire boundary."""
import json
import unittest

import architecture_role
from context_manager import InvalidUpdate, canonical, sha
from discovery_control import recovery_feedback, reply_result
from model_packet import ARCHITECT_STABLE_FIRST, build, descriptor
from paging import Budget


class DiscoveryBridgeWireTests(unittest.TestCase):
    def setUp(self):
        request = 'Which parts of an existing order are recomputed on a second lookup?'
        self.address = {'path': 'invoice.ts', 'name': 'reprice', 'line': 18,
                        'caller_path': 'orders.ts', 'caller_line': 9}
        self.payload = {
            'contract': {'goal': request, 'task_id': 'review', 'constraints': {'edits_allowed': False}},
            'request': request, 'phase': 'explore', 'evidence_discovery_version': 4,
            'discovery_selection_version': 3, 'discovery_tool_prompt_version': 1,
            'discovery_question_version': 1, 'discovery_control_version': 1,
            'discovery_search_version': 1, 'catalog_window': ['orders.ts', 'invoice.ts'],
            'visible_call_targets': [dict(self.address, target_sha256='private-source-hash')],
            'evidence': [{'id': 'source-1', 'path': 'orders.ts', 'line': 9,
                          'text': 'return reprice(cached);'}],
            'repository': {'budget': {'decision': 'ALLOW'}, 'catalog': ['orders.ts', 'invoice.ts'],
                           'total_files': 2, 'operations_remaining': 3,
                           'last_tool': {'kind': 'read', 'target': 'orders.ts', 'status': 'ok'}}}
        self.bridge = {'version': 1, 'question': request, 'unchanged_reads': 4,
                       'last_read': {'path': 'orders.ts', 'line': 8, 'end_line': 14, 'receipt': 'private-receipt'},
                       'unread_calls': [self.address]}

    def wire(self, payload, packing=None):
        return build(architecture_role.SYSTEM, payload, architecture_role.schema(payload), packing=packing)

    def test_active_reply_preserves_source_permissions_question_and_tool_choices_on_both_packings(self):
        for packing in (None, ARCHITECT_STABLE_FIRST):
            with self.subTest(packing=packing):
                previous = self.wire(self.payload, packing)
                active = self.wire(dict(self.payload, discovery_bridge=self.bridge), packing)
                self.assertEqual(active['schema'], previous['schema'])
                self.assertEqual([m['role'] for m in active['messages']], ['system', 'user'])
                body = json.loads(active['messages'][1]['content'])
                reply = body['repository'].pop('reply')
                self.assertEqual(body, json.loads(previous['messages'][1]['content']))
                self.assertEqual(reply, {'previously_read': {'path': 'orders.ts', 'line': 8, 'end_line': 14},
                                         'operations_without_new_source': 4, 'unread_definitions': [self.address]})
                self.assertNotIn('private-', active['messages'][1]['content'])
                self.assertNotIn('invoice.ts', active['messages'][0]['content'])
                self.assertNotIn('Find where it dispatches work.', active['messages'][0]['content'])

    def test_reply_is_measured_during_admission_and_supports_a_search_only_history(self):
        empty = dict(self.bridge, unread_calls=[], last_read=None)
        p = dict(self.payload, discovery_bridge=empty)
        q = dict(self.payload, discovery_bridge=dict(empty, unread_calls=[self.address]))
        base, with_address = self.wire(p), self.wire(q)
        self.assertNotIn('previously_read', json.loads(base['messages'][1]['content'])['repository']['reply'])
        budget = Budget(32768, 256, 256)
        kwargs = (architecture_role.SYSTEM, q, architecture_role.schema(q))
        self.assertEqual(budget.check(*kwargs), descriptor(with_address, 256)['input_reservation'])
        self.assertGreater(budget.charge(*kwargs), descriptor(base, 256)['input_reservation'])

    def test_two_call_sites_offer_one_read_while_distinct_definitions_share_a_line(self):
        calls = [self.address, dict(self.address, caller_line=17), dict(self.address, name='discount')]
        p = dict(self.payload, visible_call_targets=calls, discovery_bridge=dict(self.bridge, unread_calls=calls))
        body = json.loads(self.wire(p)['messages'][1]['content'])
        self.assertEqual(body['visible_call_targets'], calls)
        self.assertEqual(body['repository']['reply']['unread_definitions'], [calls[0], calls[2]])

    def test_joined_peer_questions_are_bounded_scoped_and_unverified(self):
        shared = 'Is the invoice total returned from the stored order?'
        first = {'branch_id': 'private-first-branch', 'invocation_id': 'private-first-invocation',
                 'files': ['orders.ts'], 'remaining_unverified': [shared, 'Can the order contain a stale total?']}
        second = {'branch_id': 'private-second-branch', 'invocation_id': 'private-second-invocation',
                  'files': ['invoice.ts'], 'remaining_unverified': [shared.upper(), 'Inspect the currency in invoice.ts.']}
        p = dict(self.payload, child_results=[first, second], discovery_child_start=0, parent_context_version=3,
                 discovery_control={'progress': {'no_progress_streak': 4}})
        historical = recovery_feedback(p, [])
        self.assertNotIn('peer_questions', historical)
        bridge = recovery_feedback(p, [], include_peers=True)
        leads = bridge['peer_questions']
        self.assertEqual([r['branch_id'] for r in leads], [first['branch_id'], second['branch_id']])
        self.assertEqual([r['invocation_id'] for r in leads], [first['invocation_id'], second['invocation_id']])
        expected = [shared, second['remaining_unverified'][1]]
        self.assertEqual([r['question'] for r in leads], expected)
        for packed in (None, ARCHITECT_STABLE_FIRST):
            wire = self.wire(dict(p, discovery_bridge=bridge), packed)
            body = json.loads(wire['messages'][1]['content'])
            self.assertEqual(body['repository']['reply']['peer_questions_unverified'], expected)
            self.assertEqual(body['request'], self.payload['request'])
            self.assertEqual(body['task']['requirements'], {'edits_allowed': False})
            self.assertNotIn('private-first', canonical(wire))
            self.assertNotIn('private-second', canonical(wire))
            self.assertNotIn(shared, wire['messages'][0]['content'])
        p['discovery_child_start'] = 1
        self.assertTrue(all(r['branch_id'] == second['branch_id']
                            for r in recovery_feedback(p, [], include_peers=True)['peer_questions']))
        p['discovery_child_start'] = 2
        self.assertEqual(recovery_feedback(p, [], include_peers=True), historical)

    def test_no_usable_peer_question_leaves_legacy_bridge_and_its_prompt_intact(self):
        child = {'branch_id': 'unit', 'invocation_id': 'attempt', 'files': ['orders.ts'],
                 'remaining_unverified': ['', 'What now?', 'More work', 'Is the order total ' + 'x' * 300 + '?']}
        p = dict(self.payload, child_results=[child], discovery_child_start=0,
                 discovery_control={'progress': {'no_progress_streak': 4}})
        bridge = recovery_feedback(p, [], include_peers=True)
        self.assertEqual(bridge, recovery_feedback(p, []))
        self.assertNotIn('peer_questions_unverified', self.wire(dict(p, discovery_bridge=bridge))['messages'][0]['content'])

    def post_tool(self, kind, outcome, evidence=(), last=None):
        iid, rid = 'private-bridge-id', 'private-result-id'
        record = {'id': rid, 'operation': {'invocation_id': iid, 'kind': kind}, 'result': outcome}
        exchange = {'invocation_id': iid, 'operator': kind, 'receipt_id': rid}
        feedback = {'receipt': rid, 'kind': kind, 'status': outcome['status'],
                    'target': '' if kind != 'read' else 'orders.ts', 'truncated': False}
        feedback.update(last or {})
        p = dict(self.payload, evidence=list(evidence),
                 repository=dict(self.payload['repository'], last_tool=feedback))
        p['discovery_reply_result'] = reply_result(exchange, [record], p)
        wire = self.wire(p)
        body = json.loads(wire['messages'][1]['content'])
        self.assertNotIn('private-bridge-id', canonical(wire))
        self.assertNotIn('private-result-id', canonical(wire))
        self.assertEqual(body['request'], p['request'])
        self.assertEqual(wire['schema'], self.wire(self.payload)['schema'])
        return body['repository']['last_tool'], body['evidence'] if 'evidence' in body else []

    def test_post_search_delivers_actual_bounded_navigation_after_generic_evidence_is_retired(self):
        rows = [{'path': 'orders.ts', 'line': i + 2, 'text': 'const found = ' + str(i),
                 'id': 'private-result-id-' + str(i), 'sha256': 'private-sha'} for i in range(5)]
        outcome = {'status': 'ok', 'excerpts': rows, 'truncated': True}
        result, evidence = self.post_tool('search', outcome, last={'query': 'found', 'scanned_files': 1})
        self.assertEqual(evidence, [])
        self.assertEqual(result['matches'], [{'path': 'orders.ts', 'line': r['line'], 'snippet': r['text']} for r in rows])
        self.assertTrue(result['delivered'])
        self.assertTrue(result['truncated'])
        self.assertEqual(result['query'], 'found')
        self.assertNotIn('source_ids_in_evidence', result)
        empty, _ = self.post_tool('search', dict(outcome, excerpts=[]))
        self.assertEqual((empty['matches'], empty['truncated'], empty['delivered']), ([], True, True))
        filtered, _ = self.post_tool('search', dict(outcome, excerpts=[dict(rows[0], path='outside.ts')]))
        self.assertEqual((filtered['matches'], filtered['omitted'], filtered['delivered']), ([], 1, False))

    def test_post_list_exposes_only_permitted_matches_and_true_pagination(self):
        result, _ = self.post_tool('list', {'status': 'ok', 'files': ['orders.ts', 'outside.ts'], 'next_line': 21},
                                   last={'files': ['orders.ts', 'outside.ts'], 'next_line': 21})
        self.assertEqual((result['files'], result['truncated'], result['omitted']), (['orders.ts'], True, 1))
        self.assertTrue(result['delivered'])
        self.assertNotIn('source_ids_in_evidence', result)
        failed, _ = self.post_tool('search', {'status': 'failed'}, last={'error': 'Timeout'})
        self.assertEqual((failed['status'], failed['delivered'], failed['error']), ('failed', False, 'Timeout'))
        self.assertNotIn('matches', failed)

    def test_post_read_points_only_to_exact_conveyed_units_and_binds_effect_identity(self):
        unit = {'id': 'e77', 'path': 'orders.ts', 'line': 9, 'sha256': 's', 'text': 'return price();'}
        outcome = {'status': 'ok', 'excerpts': [unit]}
        result, evidence = self.post_tool('read', outcome, [dict(unit, receipt='private-result-id')])
        self.assertEqual(result['source_ids_in_evidence'], ['e77'])
        self.assertTrue(result['delivered'])
        self.assertEqual(evidence[0]['text'], unit['text'])
        for rows in ([], [dict(unit, receipt='unrelated')], [dict(unit, receipt='private-result-id', text='different')]):
            missing, _ = self.post_tool('read', outcome, rows)
            self.assertEqual((missing['source_ids_in_evidence'], missing['delivered'], missing['omitted']), ([], False, 1))
        record = {'id': 'op1', 'operation': {'kind': 'read', 'invocation_id': 'another'}, 'result': outcome}
        with self.assertRaises(InvalidUpdate):
            reply_result({'operator': 'read', 'receipt_id': 'op1', 'invocation_id': 'architect'}, [record], self.payload)
        with self.assertRaises(InvalidUpdate):
            self.post_tool('read', outcome, last={'receipt': 'other'})

    def test_historical_wire_identity_and_scoping(self):
        self.assertEqual(sha(canonical(self.wire(self.payload))), '4136f7d890a2d46ce7ac18bbef5773df3755f1744d803e85265873c4f0d11df2')
        for changes in ({'discovery_selection_version': 2}, {'discovery_question_version': 0},
                        {'discovery_control_version': 0},
                        {'discovery_bridge': dict(self.bridge, question='A different question')},
                        {'discovery_bridge': dict(self.bridge, version=True)}):
            with self.subTest(changes=changes), self.assertRaises(InvalidUpdate):
                self.wire(dict(dict(self.payload, discovery_bridge=self.bridge), **changes))


if __name__ == '__main__':
    unittest.main()
