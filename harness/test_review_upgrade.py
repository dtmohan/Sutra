"""An opted-in release handoff preserves an already joined read-only review."""
import json
import unittest
from unittest.mock import patch

import conversation_memory
import orchestration as machine
import orchestration_flow as flow
import retained_context as retained
import review_budget
import review_upgrade as upgrade
import test_orchestration as fixture
import test_retained_context as retained_fixture
import test_terminal_review_recovery as saved_fixture
from context_manager import InvalidUpdate
from invocation_gateway import InvocationLedger
from monitoring import ResourceWait
from paging import PageFault
from vscode_bridge import handle, state


class ReviewUpgradeTests(unittest.TestCase):
    setUp = fixture.OrchestrationTests.setUp
    tearDown = fixture.OrchestrationTests.tearDown
    step = fixture.OrchestrationTests.step
    until = fixture.OrchestrationTests.until
    provider = fixture.OrchestrationTests.provider

    def paused_join(self):
        self.prompt = 'Explain the project architecture and tools logic with diagrams. ' + self.prompt
        with patch('governance.policy_hash', return_value=upgrade.PREDECESSOR):
            self.s.close()
            self.s = InvocationLedger(self.root / 'state.sqlite')
            handle(self.root, self.ws, {'op': 'auto_new', 'goal': self.prompt, 'roots': ['.']})
            self.meta = json.loads((self.root / 'workspace.json').read_text())
            sid = self.meta['active']
            started = self.step(event='start_review', binding=flow.identity(self.s, sid))
            joined = self.until('SYNTHESIS', started)
            fid = joined['flow_id']
            _, data = flow.info(self.s, fid)
            self.assertTrue(data['child_results'])
            flow.move(self.s, fid, 'PAUSED', 'RESOURCE_STOPPED', workflow_stop={
                'status': 'resource_wait', 'resume_phase': 'SYNTHESIS', 'error': 'Fixture probe timed out',
            })
            paused = flow.response(self.s, fid)
            self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        self.meta = json.loads((self.root / 'workspace.json').read_text())
        return paused, sid, data

    def test_confirmed_handoff_preserves_join_context_and_spending(self):
        paused, sid, original = self.paused_join()
        fid = paused['flow_id']
        root = original['root_node']
        before_usage = review_budget.usage(self.s, sid)
        before_receipts = self.s.db.execute(
            'SELECT id,record_json FROM invocation_receipts WHERE session=? ORDER BY seq', (sid,)).fetchall()
        before_contract = self.s.validation_contract(sid)
        owner = machine.node(self.s, root)
        candidates = original['child_results']
        with self.assertRaisesRegex(PageFault, 'stale contract or validator'):
            self.s.load_result(sid, candidates[0])

        with patch('review_upgrade.release_pair', return_value=True):
            notice = flow.response(self.s, fid)
            self.assertEqual(notice['recovery']['kind'], 'compatible_review_upgrade')
            with self.assertRaisesRegex(InvalidUpdate, 'requires confirmation'):
                self.step(notice, event='restart_review')
            handed_off = self.step(notice, event='restart_review', confirmed=True)
            self.assertEqual(handed_off['flow_id'], fid)
            self.assertEqual(handed_off['execution_id'], root)
            self.assertEqual(handed_off['state'], 'PAUSED')
            self.assertIsNone(handed_off['recovery'])
            self.assertEqual(review_budget.usage(self.s, sid), before_usage)
            self.assertEqual(machine.node(self.s, root), owner)
            self.assertEqual(self.s.validation_contract(sid), before_contract)
            self.assertEqual(state(self.s, self.meta, self.ws)['auto']['mapped_files'], 4)
            with self.assertRaisesRegex(PageFault, 'stale contract or validator'):
                self.s.load_result(sid, candidates[0])

            with patch('provider_resources.recover', return_value=None), patch('provider_resources.require_resources'):
                resumed = self.step(handed_off, event='resume')
            done = self.until('DONE', resumed)
            self.assertTrue(done['data']['result']['admission']['admitted'])
            self.assertTrue(done['data']['report_markdown'])
            self.assertEqual(done['flow_id'], fid)
            self.assertEqual(flow.info(self.s, fid)[1]['child_results'], candidates)
            after = self.s.db.execute(
                'SELECT id,record_json FROM invocation_receipts WHERE session=? ORDER BY seq', (sid,)).fetchall()
            self.assertEqual(after[:len(before_receipts)], before_receipts)
            self.assertTrue(all(json.loads(raw)['logic_hash'] == self.s.logic_hash
                                for _, raw in after[len(before_receipts):]))
            final_usage = review_budget.usage(self.s, sid)
            self.assertEqual(final_usage['limits'], before_usage['limits'])
            self.assertGreater(final_usage['used']['calls'], before_usage['used']['calls'])
            self.assertTrue(self.s.verify_invocations(sid))

    def test_source_change_prevents_handoff_under_approved_pair(self):
        paused, sid, original = self.paused_join()
        before_usage = review_budget.usage(self.s, sid)
        (self.ws / 'part0.py').write_text('def part0():\n    return 57\n')
        with patch('review_upgrade.release_pair', return_value=True):
            with self.assertRaisesRegex(InvalidUpdate, 'Static snapshot source changed'):
                self.step(paused, event='restart_review', confirmed=True)
            self.assertIsNone(upgrade.recorded(self.s, paused['flow_id']))
        self.assertEqual(flow.info(self.s, paused['flow_id'])[1]['child_results'], original['child_results'])
        self.assertEqual(review_budget.usage(self.s, sid), before_usage)


class MappingProgressUpgradeTests(unittest.TestCase):
    setUp = fixture.OrchestrationTests.setUp
    tearDown = fixture.OrchestrationTests.tearDown
    provider = fixture.OrchestrationTests.provider

    def step(self, previous=None, **options):
        options.setdefault('chat_key', 'c' * 64)
        return fixture.OrchestrationTests.step(self, previous, **options)

    def stranded(self, *, run_page=True, runner=True):
        import auto_review
        import task_continuation
        self.ws = self.ws.resolve()
        self.meta['workspace'] = str(self.ws)
        with patch('governance.policy_hash', return_value=upgrade.MAPPING_PREDECESSOR):
            self.s.close()
            self.s = InvocationLedger(self.root / 'state.sqlite')
            current = fixture.OrchestrationTests.until(self, 'MAPPING')
            self.fid = current['flow_id']
            self.meta = flow.flow_metadata(self.root, self.ws, self.fid)
            self.sid = current['binding']['session']
            self.owner = current['execution_id']
            if runner:
                request = {'event': 'step', 'task_runner': {
                    'version': 1, 'request_id': 'a' * 32, 'request_digest': 'b' * 64}}
                task_continuation.attach(self.s, self.root, request, current)
            if run_page:
                with machine.scope(self.owner):
                    result = auto_review.step(self.s, self.meta, self.ws, self.root,
                                              {'explain': False}, provider=self.provider('mapping'))
                self.assertEqual(result['auto']['mapped_files'], 4)
                flow.save(self.root, self.meta)
            self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        return flow.response(self.s, self.fid)

    @patch('review_upgrade.release_pair', return_value=True)
    def test_same_flow_after_reload_through_fork_join_and_report(self, _):
        import repository_tools
        notice = self.stranded()
        self.assertEqual(notice['recovery']['kind'], 'compatible_review_upgrade')
        before = review_budget.usage(self.s, self.sid)
        old_rows = repository_tools.records(self.s, self.sid)
        old_root = machine.node(self.s, self.owner)
        with self.assertRaisesRegex(InvalidUpdate, 'requires confirmation'):
            self.step(notice, event='restart_review')
        admitted = self.step(notice, event='restart_review', confirmed=True)
        self.assertEqual((admitted['flow_id'], admitted['execution_id'], admitted['state']),
                         (self.fid, self.owner, 'MAPPING'))
        self.assertIsNone(admitted['recovery'])
        self.assertEqual(before, review_budget.usage(self.s, self.sid))
        self.assertEqual(old_root, machine.node(self.s, self.owner))
        self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        stamp = upgrade.recorded(self.s, self.fid)
        self.assertEqual(set(stamp['mapping_operations'].values()), {r['id'] for r in old_rows})
        with upgrade.use(self.s, stamp):
            old_op = old_rows[-1]['operation']
            self.assertTrue(upgrade.repository_policy(self.s, self.sid, old_op))
            self.assertFalse(upgrade.repository_policy(self.s, self.sid, dict(old_op, id='another')))
            self.assertFalse(upgrade.result_policy(self.s, self.sid, {'logic_hash': upgrade.MAPPING_PREDECESSOR},
                {'logic_hash': upgrade.MAPPING_PREDECESSOR, 'role': 'architect', 'orchestration': {'node_id': self.owner}}))
        self.tier = 'high'
        done = fixture.OrchestrationTests.until(self, 'DONE', admitted)
        self.assertEqual(upgrade.recorded(self.s, self.fid), stamp)
        self.assertTrue(flow.info(self.s, self.fid)[1]['child_results'])
        for child in machine.fork_children(self.s, self.owner):
            self.assertEqual(machine.node(self.s, child)['binding'], stamp['current'])
        self.assertTrue(done['data']['result']['admission']['admitted'])
        self.assertEqual(machine.node(self.s, self.owner), old_root)
        after = review_budget.usage(self.s, self.sid)
        self.assertEqual(before['limits'], after['limits'])
        self.assertTrue(all(after['used'][k] >= v for k, v in before['used'].items()))
        self.assertEqual(repository_tools.records(self.s, self.sid)[:len(old_rows)], old_rows)

    @patch('review_upgrade.release_pair', return_value=True)
    def test_child_grant_replays_on_previous_root_after_reload_and_join(self, _):
        import copy
        import os
        import allocation_recovery as allocation
        import workspace_allocation
        notice = self.stranded()
        adopted = self.step(notice, event='restart_review', confirmed=True)
        fork = machine.fork
        def bounded(s, nid, proposals, *args, **kwargs):
            proposals = copy.deepcopy(proposals)
            proposals[0]['limits']['calls'] = 0.5
            return fork(s, nid, proposals, *args, **kwargs)
        with patch.object(machine, 'fork', side_effect=bounded):
            out = fixture.OrchestrationTests.until(self, 'CHILDREN', adopted)
        child, sibling = [r['id'] for r in out['children']]
        ids = (self.owner, child, sibling)
        with patch.dict(os.environ, {workspace_allocation.ENVIRONMENT_KEY: '{"enabled":false}'}):
            stopped = self.step(out)
        self.assertEqual(stopped['state'], 'PAUSED')
        self.assertEqual(stopped['stop']['frame']['limiting_dimension'], 'calls')
        nodes = {nid: machine.node(self.s, nid) for nid in ids}
        before = {nid: machine.effective_limits(self.s, nodes[nid]) for nid in ids}
        spent = {nid: machine.spent(self.s, nid) for nid in ids}
        quoted = self.step(stopped, event='allocation_preview', armed=False)
        proposal = quoted['allocation_proposal']
        granted = self.step(quoted, event='allocation_grant', armed=False, confirmed=True, proposal=proposal)
        self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        amount = proposal['additions']['calls']
        for nid in ids:
            expected = dict(before[nid])
            if nid != sibling:
                expected['calls'] += amount
            self.assertEqual(machine.effective_limits(self.s, nodes[nid]), expected)
            self.assertEqual(machine.spent(self.s, nid), spent[nid])
        event = machine.events(self.s, self.owner)[-1]
        self.assertEqual(allocation.quantitative_event_additions(self.s, nodes[self.owner], event), {'calls': amount})
        with self.assertRaises(InvalidUpdate):
            allocation.quantitative_event_additions(self.s, nodes[child], event)
        for key in ('contract_hash', 'logic_hash', 'calibration_hash', 'session'):
            changed = copy.deepcopy(proposal)
            changed['binding'][key] = 'different'
            self.assertFalse(upgrade.quantitative_parent_binding(self.s, nodes[self.owner], changed))
        for changed in (dict(proposal, flow_id='unrelated'), dict(proposal, child_allocation=dict(
                proposal['child_allocation'], branch=self.owner))):
            self.assertFalse(upgrade.quantitative_parent_binding(self.s, nodes[self.owner], changed))
        self.tier = 'high'
        resumed = self.step(granted, event='resume')
        first = self.step(resumed)
        self.assertTrue(first['child']['result']['admission']['admitted'])
        done = fixture.OrchestrationTests.until(self, 'DONE', first)
        self.assertTrue(done['data']['result']['admission']['admitted'])
        self.assertEqual(len(flow.info(self.s, self.fid)[1]['child_results']), 2)
        self.assertEqual(machine.effective_limits(self.s, nodes[self.owner])['calls'],
                         before[self.owner]['calls'] + amount)
        self.assertEqual(machine.node(self.s, self.owner), nodes[self.owner])

    @patch('review_upgrade.release_pair', return_value=True)
    def test_replacement_child_preserves_policy_and_remaining_share(self, _):
        from test_child_repair import ChildRepairTests
        notice = self.stranded()
        adopted = self.step(notice, event='restart_review', confirmed=True)
        children = fixture.OrchestrationTests.until(self, 'CHILDREN', adopted)
        stopped = ChildRepairTests.reject(self, children)
        rejected = machine.node(self.s, children['children'][0]['id'])
        charged = machine.spent(self.s, rejected['id'])
        self.tier = 'mid'
        resumed = self.step(stopped, event='resume')
        replacement = machine.node(self.s, resumed['children'][0]['id'])
        self.assertEqual(replacement['binding']['logic_hash'], self.s.logic_hash)
        self.assertEqual(replacement['replacement_of'], rejected['id'])
        self.assertEqual(replacement['permissions'], rejected['permissions'])
        self.assertEqual(replacement['limits'], {k: v - charged[k] for k, v in
                                               machine.effective_limits(self.s, rejected).items()})
        done = fixture.OrchestrationTests.until(self, 'DONE', resumed)
        self.assertTrue(done['data']['result']['admission']['admitted'])

    @patch('review_upgrade.release_pair', return_value=True)
    def test_changed_source_prevents_handoff(self, _):
        notice = self.stranded()
        (self.ws / 'part0.py').write_text('def part0(): return 100')
        before = review_budget.usage(self.s, self.sid)
        with self.assertRaisesRegex(InvalidUpdate, 'Static snapshot source changed'):
            self.step(notice, event='restart_review', confirmed=True)
        self.assertEqual(review_budget.usage(self.s, self.sid), before)
        self.assertIsNone(upgrade.recorded(self.s, self.fid))

    @patch('review_upgrade.release_pair', return_value=True)
    def test_work_selected_alone_is_ineligible(self, _):
        self.assertNotEqual(self.stranded(run_page=False)['recovery']['kind'], 'compatible_review_upgrade')

    @patch('review_upgrade.release_pair', return_value=True)
    def test_unattested_runner_is_ineligible(self, _):
        self.assertNotEqual(self.stranded(runner=False)['recovery']['kind'], 'compatible_review_upgrade')


class ContextProfileUpgradeTests(unittest.TestCase):
    tearDown = retained_fixture.RetainedRecoveryTests.tearDown
    provider = retained_fixture.RetainedRecoveryTests.provider
    until = retained_fixture.RetainedRecoveryTests.until
    discover = retained_fixture.RetainedRecoveryTests.discover
    invoke_writer = retained_fixture.RetainedRecoveryTests.invoke_writer
    crashed_writer = retained_fixture.RetainedRecoveryTests.crashed_writer

    def setUp(self):
        retained_fixture.RetainedRecoveryTests.setUp(self)
        self.ws = self.ws.resolve()
        self.meta['workspace'] = str(self.ws)

    def step(self, out=None, **kwargs):
        kwargs.setdefault('chat_key', '1' * 64)
        result = fixture.OrchestrationTests.step(self, out, **kwargs)
        if result.get('binding'):
            self.meta['active'] = result['binding']['session']
        return result

    def paused_review(self, *, policy=upgrade.CONTEXT_PROFILE_PREDECESSOR):
        with patch('governance.policy_hash', return_value=policy):
            self.s.close()
            self.s = InvocationLedger(self.root / 'state.sqlite')
            packet, request, recall = self.crashed_writer()
            fid = machine.node(self.s, self.owner)['flow_id']
            flow.move(self.s, fid, 'SYNTHESIS', 'RETAINED_CONTEXT_REQUESTED', context_recall=recall)
            flow.move(self.s, fid, 'PAUSED', 'CONTEXT_STOPPED', workflow_stop={
                'status': 'context_budget', 'stage': 'SYNTHESIS', 'error': 'Fixture context allocation exceeded',
            })
            self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        self.meta = flow.flow_metadata(self.root, self.ws, fid)
        return fid, packet, request, recall

    def test_resume_native_review_preserves_handoff_pages_children_grants_and_spending(self):
        fid, packet, request, recall = self.paused_review()
        sid = self.sid
        original = machine.node(self.s, self.owner)
        before = review_budget.usage(self.s, sid)
        pins = self.s.pinned(sid)
        children = flow.info(self.s, fid)[1]['child_results']
        self.assertTrue(children)
        self.assertTrue(before['used']['calls'])
        self.assertTrue(before['used']['operations'])
        self.assertNotIn(recall['refs'][0], {page['ref'] for page in packet['retained_context']['pages']})
        handoff = request['conversation_id']
        conversation_sid = self.s.db.execute('SELECT session FROM invocations WHERE id=?', (handoff,)).fetchone()[0]
        with self.assertRaisesRegex(PageFault, 'unsupported historical policy'):
            conversation_memory.history(self.s, conversation_sid, handoff)
        repo_receipts = self.s.db.execute('SELECT id,record_json FROM repository_receipts ORDER BY seq').fetchall()
        before_receipts = self.s.db.execute(
            'SELECT id,record_json FROM invocation_receipts WHERE session=? ORDER BY seq', (sid,)).fetchall()
        with patch('review_upgrade.release_pair', return_value=True):
            paused = flow.response(self.s, fid)
            self.assertEqual(paused['recovery']['kind'], 'compatible_review_upgrade')
            with self.assertRaisesRegex(InvalidUpdate, 'requires confirmation'):
                self.step(paused, event='restart_review')
            accepted = self.step(paused, event='restart_review', confirmed=True)
            self.assertEqual(accepted['execution_id'], self.owner)
            stamp = upgrade.recorded(self.s, fid)
            with upgrade.use(self.s, stamp), machine.scope(self.owner):
                page = retained.lookup(self.s, sid, packet, recall['refs'][0])
                self.assertEqual(conversation_memory.history(self.s, conversation_sid, handoff)[0]['user'], self.prompt)
            resumed = self.step(accepted, event='resume')
            self.assertEqual(resumed['state'], 'SYNTHESIS')
            self.assertEqual(review_budget.usage(self.s, sid), before)
            self.assertEqual(self.s.pinned(sid), pins)
            self.assertEqual(machine.node(self.s, self.owner), original)
            self.tier = 'high'
            self.models.clear()
            done = self.until('DONE', resumed)
            self.assertEqual(done['execution_id'], self.owner)
            self.assertEqual(flow.info(self.s, fid)[1]['child_results'], children)
            self.assertTrue(done['data']['result']['admission']['admitted'])
            writer = next(p for stage, model in self.models if stage == 'synthesis'
                          for p in model.payloads if p.get('retained_context'))
            self.assertEqual(writer['route']['record']['choice']['model'], fixture.MODELS['high'])
            self.assertEqual(writer['request'], self.prompt)
            self.assertEqual(writer['contract']['constraints'], self.s.snapshot(sid)['constraints'])
            self.assertIn(page, writer['retained_context']['pages'])
            self.assertEqual(self.s.db.execute('SELECT id,record_json FROM repository_receipts ORDER BY seq').fetchall(), repo_receipts)
            receipts = self.s.db.execute(
                'SELECT id,record_json FROM invocation_receipts WHERE session=? ORDER BY seq', (sid,)).fetchall()
            self.assertEqual(receipts[:len(before_receipts)], before_receipts)
            self.assertTrue(all(json.loads(raw)['logic_hash'] == self.s.logic_hash
                                for _, raw in receipts[len(before_receipts):]))
            after = review_budget.usage(self.s, sid)
            self.assertEqual(after['limits'], before['limits'])
            self.assertGreater(after['used']['calls'], before['used']['calls'])
            self.assertTrue(self.s.verify_invocations(sid))
        with self.assertRaisesRegex(PageFault, 'unsupported historical policy'):
            conversation_memory.history(self.s, conversation_sid, handoff)

    def test_other_policy_does_not_admit_handoff_even_at_same_pause(self):
        fid, _, _, _ = self.paused_review(policy='2' * 64)
        with patch('review_upgrade.release_pair', return_value=True):
            self.assertIsNone(upgrade.offer(self.s, fid, flow.info(self.s, fid)[1]))


class ReviewerAdmissionUpgradeTests(unittest.TestCase):
    setUp = saved_fixture.TerminalReviewRecoveryTests.setUp
    tearDown = saved_fixture.TerminalReviewRecoveryTests.tearDown
    provider = saved_fixture.TerminalReviewRecoveryTests.provider
    step = saved_fixture.TerminalReviewRecoveryTests.step
    until = saved_fixture.TerminalReviewRecoveryTests.until
    checkpoint = saved_fixture.TerminalReviewRecoveryTests.checkpoint
    rows = saved_fixture.TerminalReviewRecoveryTests.rows
    chat = '4' * 64

    def test_paused_admitted_writer_hand_off_preserves_draft_and_ledger(self):
        self.s.close()
        with patch('governance.policy_hash', return_value=upgrade.REVIEWER_ADMISSION_PREDECESSOR):
            self.s = InvocationLedger(self.root / 'state.sqlite')
            saved, checkpoint = self.checkpoint()
            block = ResourceWait({'decision': 'BRIDGE', 'runtime': {
                'kind': 'model_capacity', 'inference_started': False}})
            with patch('report_review.run', side_effect=block), patch('provider_resources.recover', return_value=None):
                stopped = self.step(saved)
            sid = stopped['binding']['session']; fid = stopped['flow_id']
            rows, before = self.rows(sid), review_budget.usage(self.s, sid)
            self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        with patch('review_upgrade.release_pair', return_value=False):
            self.assertIsNone(upgrade.offer(self.s, fid, flow.info(self.s, fid)[1]))
        with patch('review_upgrade.release_pair', return_value=True):
            offered = self.step(stopped, event='inspect')
            self.assertEqual(offered['recovery']['kind'], 'compatible_review_upgrade')
            adopted = self.step(offered, event='restart_review', confirmed=True)
            self.assertEqual(adopted['flow_id'], fid)
            self.assertEqual(adopted['binding'], stopped['binding'])
            self.assertEqual(flow.info(self.s, fid)[1]['parent_checkpoint'], checkpoint)
            self.assertEqual(review_budget.usage(self.s, sid), before)
            self.assertEqual(self.rows(sid), rows)
            with patch('provider_resources.recover', return_value=None), patch('provider_resources.require_resources'):
                resumed = self.step(adopted, event='resume')
            with patch('chat_runtime.answer', side_effect=AssertionError('Admitted draft must not replay')):
                done = self.until('DONE', resumed)
            self.assertTrue(done['data']['result']['admission']['admitted'])
            self.assertEqual(done['data']['result']['invocation_id'], checkpoint['candidate_id'])
            self.assertEqual(self.rows(sid)[:len(rows)], rows)
            self.assertEqual(review_budget.usage(self.s, sid)['limits'], before['limits'])
            self.assertTrue(self.s.verify_invocations(sid))


class RemoteCapacityUpgradeTests(unittest.TestCase):
    setUp = fixture.OrchestrationTests.setUp
    tearDown = fixture.OrchestrationTests.tearDown
    provider = fixture.OrchestrationTests.provider
    step = fixture.OrchestrationTests.step
    until = fixture.OrchestrationTests.until

    def paused_review(self, *, inference_started=False, prepared_only=False, placement=False):
        self.ws = self.ws.resolve()
        self.meta['workspace'] = str(self.ws)
        for path in sorted(self.ws.glob('part*.py'))[1:]:
            path.unlink()
        self.prompt = 'Explain the project architecture with source references. ' + self.prompt
        high = 'sutra:remote/fixture-64k'
        self.s.close()
        predecessor = upgrade.PLACEMENT_PREDECESSOR if placement else upgrade.REMOTE_CAPACITY_PREDECESSOR
        with patch('governance.policy_hash', return_value=predecessor):
            self.s = InvocationLedger(self.root / 'state.sqlite')
            handle(self.root, self.ws, {'op': 'auto_new', 'goal': self.prompt, 'roots': ['.']})
            self.meta = json.loads((self.root / 'workspace.json').read_text())
            sid = self.meta['active']
            started = self.step(event='start_review', binding=flow.identity(self.s, sid))
            ready = self.until('SYNTHESIS', started)
            self.assertEqual(ready['children'], [])
            if prepared_only:
                from review_source_receipts import acquire
                with machine.scope(ready['execution_id']):
                    acquire(self.s, self.meta, self.ws, self.root,
                            {'prompt': self.prompt, 'conversation_id': ready.get('conversation_id')},
                            ['part0.py'], real=False)
                flow.move(self.s, ready['flow_id'], 'SYNTHESIS', 'FIXTURE_SNAPSHOT_WITHOUT_GIT', git_provenance=None)
                ready = flow.response(self.s, ready['flow_id'])
            block = ResourceWait({'profile': 'remote-nvidia-v1', 'provider': 'remote_llama',
                'available': True, 'admitted': False, 'decision': 'FIN', 'blocker': 'model_admission',
                'runtime': {'kind': 'model_capacity', 'stage': 'remote_dispatch',
                            'model': high, 'inference_started': inference_started,
                            'plan': {'model': high, 'instance': {'pid': 42}, 'decision': 'FIN'}}})
            if placement:
                plan = {'profile': 'remote-nvidia-v1', 'provider': 'remote_llama', 'model': high,
                        'decision': 'BRIDGE', 'blocker': 'measurement_unavailable', 'admitted': False,
                        'available': False, 'sample': None, 'observation_failure': {'stage': 'identity_preflight'}}
                block = ResourceWait(dict(plan, runtime={'kind': 'model_capacity', 'stage': 'remote_dispatch',
                    'model': high, 'inference_started': inference_started, 'plan': dict(plan)}))
            with patch('chat_runtime.answer', side_effect=block), patch('provider_resources.recover', return_value=None):
                stopped = self.step(ready, tier='high', models=dict(fixture.MODELS, high=high))
            self.assertEqual(stopped['state'], 'PAUSED')
            self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        return stopped, sid

    def test_can_adopt_pre_dispatch_remote_stop_and_resume_same_saved_review(self):
        stopped, sid = self.paused_review(prepared_only=True)
        before = review_budget.usage(self.s, sid)
        self.assertGreater(before['used']['operations'], 0)
        self.assertEqual(before['used']['calls'], 0)
        pins = self.s.pinned(sid)
        receipts = self.s.db.execute('SELECT id,record_json FROM repository_receipts ORDER BY seq').fetchall()
        fid, owner = stopped['flow_id'], stopped['execution_id']
        with patch('review_upgrade.release_pair', return_value=True):
            notice = flow.response(self.s, fid)
            self.assertEqual(notice['recovery']['kind'], 'compatible_review_upgrade')
            with self.assertRaisesRegex(InvalidUpdate, 'requires confirmation'):
                self.step(notice, event='restart_review')
            adopted = self.step(notice, event='restart_review', confirmed=True)
            self.assertEqual(adopted['execution_id'], owner)
            stamp = upgrade.recorded(self.s, fid)
            self.assertTrue(stamp['remote_capacity_stop_receipt'])
            self.assertTrue(stamp['remote_capacity_source_receipt'])
            with patch('provider_resources.recover', return_value=None), patch('provider_resources.require_resources') as probe:
                resumed = self.step(adopted, event='resume', tier='low')
                self.assertEqual(probe.call_args.kwargs['model'], fixture.MODELS['low'])
            self.assertEqual(review_budget.usage(self.s, sid), before)
            done = self.until('DONE', resumed)
            self.assertEqual(done['flow_id'], fid)
            self.assertEqual(done['execution_id'], owner)
            self.assertTrue(done['data']['report_markdown'])
            self.assertEqual(self.s.pinned(sid), pins)
            self.assertEqual(review_budget.usage(self.s, sid)['limits'], before['limits'])
            self.assertGreater(review_budget.usage(self.s, sid)['used']['calls'], before['used']['calls'])
            self.assertEqual(self.s.db.execute('SELECT id,record_json FROM repository_receipts ORDER BY seq')
                             .fetchall()[:len(receipts)], receipts)
            self.assertTrue(self.s.verify_invocations(sid))

    def test_placement_upgrade_preserves_paid_preflight_and_requires_fresh_admission(self):
        stopped, sid = self.paused_review(placement=True, prepared_only=True)
        fid, owner = stopped['flow_id'], stopped['execution_id']
        before = review_budget.usage(self.s, sid)
        pins = self.s.pinned(sid)
        with patch('review_upgrade.release_pair', return_value=False):
            self.assertIsNone(upgrade.offer(self.s, fid, flow.info(self.s, fid)[1]))
        with patch('review_upgrade.release_pair', return_value=True):
            notice = flow.response(self.s, fid)
            self.assertEqual(notice['recovery']['kind'], 'compatible_review_upgrade')
            adopted = self.step(notice, event='restart_review', confirmed=True)
            self.assertEqual(adopted['execution_id'], owner)
            self.assertEqual(stopped['binding'], adopted['binding'])
            self.assertEqual(self.s.pinned(sid), pins)
            self.assertEqual(review_budget.usage(self.s, sid), before)
            self.assertTrue(upgrade.recorded(self.s, fid)['remote_capacity_source_receipt'])
            with patch('provider_resources.require_resources') as probe:
                resumed = self.step(adopted, event='resume', tier='high')
                probe.assert_called_once()
            self.assertEqual(resumed['flow_id'], fid)
            self.assertEqual(resumed['execution_id'], owner)

    def test_placement_upgrade_rejects_unresolved_inference(self):
        paused, _ = self.paused_review(placement=True, prepared_only=True, inference_started=True)
        fid = paused['flow_id']
        with patch('review_upgrade.release_pair', return_value=True):
            self.assertIsNone(upgrade.offer(self.s, fid, flow.info(self.s, fid)[1]))

    def test_changed_prepared_source_refuses_upgrade_without_git_provenance(self):
        stopped, sid = self.paused_review(prepared_only=True)
        fid = stopped['flow_id']
        before = review_budget.usage(self.s, sid)
        (self.ws / 'part0.py').write_text('def part0():\n    return 7\n')
        with patch('review_upgrade.release_pair', return_value=True):
            notice = flow.response(self.s, fid)
            self.assertEqual(notice['recovery']['kind'], 'compatible_review_upgrade')
            with self.assertRaisesRegex(InvalidUpdate, 'Static snapshot source changed'):
                self.step(notice, event='restart_review', confirmed=True)
            self.assertIsNone(upgrade.recorded(self.s, fid))
        self.assertEqual(review_budget.usage(self.s, sid), before)

    def test_remote_stop_with_unresolved_inference_gets_no_upgrade(self):
        stopped, _ = self.paused_review(inference_started=True)
        fid = stopped['flow_id']
        with patch('review_upgrade.release_pair', return_value=True):
            self.assertIsNone(upgrade.offer(self.s, fid, flow.info(self.s, fid)[1]))


class ClosedParentOutputUpgradeTests(unittest.TestCase):
    tearDown = fixture.OrchestrationTests.tearDown
    provider = fixture.OrchestrationTests.provider
    until = fixture.OrchestrationTests.until

    def setUp(self):
        fixture.OrchestrationTests.setUp(self)
        self.ws = self.ws.resolve()
        self.meta['workspace'] = str(self.ws)
        self.chat_key = 'b' * 64
        self.prompt = 'Explain the project architecture with diagrams. ' + self.prompt

    def step(self, out=None, **kwargs):
        return fixture.OrchestrationTests.step(self, out, chat_key=self.chat_key, **kwargs)

    def closed(self, prior):
        with patch('governance.policy_hash', return_value=prior):
            self.s.close()
            self.s = InvocationLedger(self.root / 'state.sqlite')
            joined = self.until('SYNTHESIS')
            fid = joined['flow_id']
            flow.move(self.s, fid, 'DONE', 'WORKFLOW_FINISHED',
                      invocation_id='f' * 32, observation_delivery='withheld')
            self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        _, data = flow.info(self.s, fid)
        self.assertTrue(data['child_results'])
        return fid, data

    def test_exact_closed_writer_upgrade_checks_the_report_and_preserves_original_memory(self):
        prior = conversation_memory.RELEASE_POLICIES['0.57.3']
        fid, data = self.closed(prior)
        owner = machine.node(self.s, data['root_node'])
        sid = owner['session']
        conversation = owner['context']['conversation_id']
        conversation_sid = self.s.db.execute(
            'SELECT session FROM invocations WHERE id=?', (conversation,)).fetchone()[0]
        before = review_budget.usage(self.s, sid)
        before_receipts = self.s.db.execute(
            'SELECT id,record_json FROM invocation_receipts WHERE session=? ORDER BY seq', (sid,)).fetchall()
        envelope = {'logic_hash': prior, 'orchestration': {'node_id': owner['id']}}
        self.assertTrue(conversation_memory.history(self.s, conversation_sid, conversation)[0]['legacy'])
        # The old writer's transport qualification is tested in the remote
        # transport suite. Here use a qualified receipt at that boundary.
        with patch('chat_runtime._parent_output_failure', return_value=(envelope, {}, '')) as failure:
            with patch('review_upgrade.release_pair', return_value=False):
                self.assertIsNone(upgrade.parent_origin(self.s, fid, data))
                self.assertIsNone(upgrade.offer(self.s, fid, data))
            failure.assert_not_called()
            with patch('review_upgrade.release_pair', return_value=True):
                scope = upgrade.parent_origin(self.s, fid, data)
                failure.assert_called_once_with(self.s, sid, 'f' * 32)
                self.assertEqual(scope['artifact_policies'], [prior])
                with upgrade.use(self.s, scope):
                    self.assertFalse(conversation_memory.history(self.s, conversation_sid, conversation)[0]['legacy'])
                    self.assertIsNone(upgrade.conversation_policy(self.s, 'other-chat-handoff'))
                    upgrade.confirm(self.s, scope, data, closed=True)
                self.assertTrue(conversation_memory.history(self.s, conversation_sid, conversation)[0]['legacy'])

                failure.return_value = (dict(envelope, orchestration={'node_id': 'another-owner'}), {}, '')
                self.assertIsNone(upgrade.parent_origin(self.s, fid, data))
                failure.side_effect = InvalidUpdate('Unattested writer transport')
                self.assertIsNone(upgrade.parent_origin(self.s, fid, data))
                with self.s.db:
                    self.s.db.execute('INSERT INTO invocation_quarantine VALUES (?, ?, ?)',
                                      ('f' * 32, 'Fixture revoked writer', 0))
                failure.reset_mock(side_effect=True)
                self.assertIsNone(upgrade.parent_origin(self.s, fid, data))
                failure.assert_not_called()
        self.assertEqual(machine.state(self.s, fid), 'DONE')
        self.assertEqual(review_budget.usage(self.s, sid), before)
        self.assertEqual(self.s.db.execute(
            'SELECT id,record_json FROM invocation_receipts WHERE session=? ORDER BY seq', (sid,)).fetchall(), before_receipts)

    def test_unknown_closed_policy_is_not_a_recovery_origin(self):
        fid, data = self.closed('3' * 64)
        with patch('review_upgrade.release_pair', return_value=True), \
                patch('chat_runtime._parent_output_failure') as failure:
            self.assertIsNone(upgrade.parent_origin(self.s, fid, data))
            failure.assert_not_called()


if __name__ == '__main__':
    unittest.main()
