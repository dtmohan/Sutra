"""One durable prose review can use newly selected providers for unfinished stages."""

import copy
import json
import re
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from context_manager import ContextBudgetExceeded, InvalidUpdate
from invocation_gateway import InvocationLedger
from monitoring import ResourceWait
from paging import Budget
import orchestration as machine
import orchestration_flow as flow
import review_budget
import review_discovery
import section_synthesis
import test_orchestration as fixture
import test_parent_section_recovery as adoption
import test_resource_routing as fallback_fixture


def proposed_check(packet, eid):
    source = packet['evidence'][eid]['text']
    symbol = re.search(r'\bdef (\w+)\(', source)
    anchor = symbol[1] if symbol else ' '.join(source.splitlines()[-1].strip().split()[:4])
    if packet.get('assessment_followup'):
        literals = section_synthesis._output_literals(packet['evidence'])
        if literals:
            anchor = literals[0]
    return {'action': f'Call the example function associated with `{anchor}` twice.',
            'observe': 'Compare the two return values for equality.', 'anchor': anchor, 'source': eid}


class ReviewProvider:
    def __init__(self, model, calls):
        self.model = model
        self.calls = calls
        self.budget = Budget(65536, 4096, 256)
        self.context_metadata = {'model_info': {'fixture.context_length': 65536},
                                 'thinking': {'values': [False, True]}}

    def call(self, cid, system, packet, schema):
        if packet.get('discovery_question_version'):
            from test_review_discovery import ToolModel
            return ToolModel(self.model, [{'kind': 'report'}], []).call(cid, system, packet, schema)
        self.calls.append((self.model, copy.deepcopy(packet)))
        index = packet['section_index']
        if packet['section_role'] == 'section_writer':
            eid = packet['section_sources'][index][0]
            paragraph = {'sentences': [{'text': f'The checked file is part of the project. [{eid}]',
                                        'sources': [eid]}]}
            if index == section_synthesis.ASSESSMENT_INDEX:
                paragraph['kind'] = 'finding'
            if packet.get('assessment_followup'):
                paragraph.update(kind='recommendation', sentences=[{
                    'text': 'Call the example function and compare the returned integer to its literal.',
                    'sources': [eid]}])
            if index == section_synthesis.ASSESSMENT_INDEX and packet['section_version'] >= 9:
                body = {'next_step': []}
                if packet.get('assessment_followup'):
                    body['next_step'] = [proposed_check(packet, eid)]
                else:
                    body['findings'] = [{'sentences': paragraph['sentences']}]
                value = {'sections': {str(index): body}}
            else:
                value = {'sections': {str(index): [paragraph]}}
        else:
            value = {'verdicts': {str(i): 'supported' for i, _ in enumerate(packet['claim']['sentences'])}}
            if packet['claim'].get('kind') == 'recommendation':
                value.update(recommendation='supported', observable_result='supported')
        return value, {'call_id': cid, 'ok': True,
                       'response': {'done': True, 'prompt_eval_count': 200, 'eval_count': 32}}


class SharedReviewResumeTests(unittest.TestCase):
    setUp = fixture.OrchestrationTests.setUp
    tearDown = fixture.OrchestrationTests.tearDown
    until = fixture.OrchestrationTests.until
    provider = fixture.OrchestrationTests.provider
    step = adoption.ParentSectionRecoveryTests.step

    def test_section_memory_preserves_verified_pins_with_a_large_host_record(self):
        from chat_runtime import conversation_pages
        from conversation import answer, workspace_handoff
        from model_packet import memory_view
        from test_conversation import Fake
        from vscode_bridge import handle

        options = {'models': fixture.MODELS, 'tier': 'low'}
        directive = 'Remember the Cedar architecture and keep it read only.'
        first = answer(self.s, self.meta, self.root, dict(options, prompt=directive), Fake())
        review = 'Explain the architecture and suggest next steps for Cedar.'
        parent = first['result']['invocation_id']
        followup = answer(self.s, self.meta, self.root, dict(options, prompt=review, parent=parent), Fake())
        iid = followup['result']['invocation_id']
        workspace = handle(self.root, self.ws, {'op': 'auto_new', 'goal': review,
                                                'roots': ['.'], 'conversation_id': iid})
        sid = workspace['session']
        pin = self.s.pinned(sid)
        source = {
            'contract': pin, 'workspace': str(self.ws), 'request': review,
            'conversation_handoff': workspace_handoff(self.s, sid, iid, review),
            'excerpts': {'part0.py': 'def part0():\n    return 0\n'}, 'constraint_echo': [],
            'review_intent_version': 1, 'workspace_map': {'host_record': 'x' * (52 * 1024)},
        }
        budget = Budget(32768, 2048, 256)
        with self.assertRaisesRegex(ContextBudgetExceeded, 'required request and response format'):
            conversation_pages(self.s, source, budget, materialize=True)
        before = review_budget.usage(self.s, sid)
        saved = conversation_pages(self.s, source, budget, materialize=True, prose_source=True)
        delivered = memory_view(saved)
        self.assertIn(directive, [row['quote'] for row in delivered['pinned_user_statements']])
        self.assertEqual(delivered['recent_turns'][0]['user'], review)
        self.s.close()
        self.s = InvocationLedger(self.root / 'state.sqlite')
        self.assertEqual(conversation_pages(self.s, source, budget, prose_source=True), saved)
        self.assertEqual(review_budget.usage(self.s, sid), before)
        self.assertEqual(self.s.pinned(sid), pin)

    def prepare_review(self, models, version=section_synthesis.SHARED_PROSE_VERSION):
        self.ws = self.ws.resolve()
        self.root = self.root.resolve()
        self.meta['workspace'] = str(self.ws)
        self.prompt = 'Review the project architecture and suggest next steps. ' + self.prompt
        (self.ws / 'README.md').write_text('# Cedar\n\nThis workspace contains example programs.\n')
        (self.ws / 'VALIDATION.md').write_text('# Validation\n\nThe return value examples are unchecked.\n')
        waiting = self.until('SYNTHESIS')
        self.provider = lambda _: None
        for _ in range(10):
            waiting = self.step(waiting, models=models)
            _, saved = flow.info(self.s, waiting['flow_id'])
            if saved.get('section_plan'):
                self.assertEqual(saved['section_plan']['version'], version)
                return waiting, saved
        self.fail('The shared plan was never committed')

    def test_shared_review_resumes_on_other_providers_without_refetch_or_refund(self):
        self.check_resume_across_providers(section_synthesis.SHARED_PROSE_VERSION)

    def test_legacy_shared_review_resumes_with_its_original_reviewer_reserve(self):
        self.check_resume_across_providers(4)

    def test_saved_v5_outline_replays_after_evidence_selection_upgrade(self):
        self.check_resume_across_providers(5)

    def test_saved_v6_report_replays_its_original_evidence_and_prompt(self):
        self.check_resume_across_providers(6)

    def test_saved_v7_report_keeps_optional_next_steps(self):
        self.check_resume_across_providers(7)

    def test_saved_v8_keeps_its_original_assessment_shape(self):
        self.check_resume_across_providers(8)

    def test_v9_report_preserves_its_original_review_contract(self):
        self.check_resume_across_providers(9)

    def test_v10_report_preserves_its_original_review_contract(self):
        self.check_resume_across_providers(10)

    def check_resume_across_providers(self, version):
        models = dict(fixture.MODELS, high='sutra:remote/fixture')
        calls = []
        blocked = False

        def provider_for(_, model, **options):
            if blocked and model == models['low']:
                raise ResourceWait({'available': False, 'admitted': False, 'blocker': 'measurement_unavailable',
                                    'reason': 'Fixture resource wait', 'runtime': {'model': model}})
            provider = ReviewProvider(model, calls)
            if model == models['high']:
                provider.context_metadata['thinking'] = {'values': ['low', 'medium']}
            return provider

        def legacy_plan(store, session, source, model, *, draft_mode):
            return section_synthesis._prose_plan(
                store, session, source, model, draft_mode=draft_mode, version=version)[0]

        check_stage = section_synthesis.request_check
        checked_models = []

        def check_selected(store, session, role, packet, model=None):
            if model == models['high']:
                with self.assertRaisesRegex(InvalidUpdate, 'model'):
                    check_stage(store, session, role, packet, model=models['low'])
                checked_models.append(model)
            return check_stage(store, session, role, packet, model=model)

        planner = (patch.object(section_synthesis, 'make_prose_plan', side_effect=legacy_plan)
                   if version != section_synthesis.SHARED_PROSE_VERSION else nullcontext())
        with planner, patch('api_runtime.provider_for', side_effect=provider_for), \
                patch('provider_resources.require_resources', return_value={}), \
                patch('provider_resources.recover', return_value=None), \
                patch('section_synthesis.request_check', side_effect=check_selected):
            waiting, saved = self.prepare_review(models, version)
            sid = waiting['binding']['session']
            fid = waiting['flow_id']
            execution = waiting['execution_id']
            task = self.s.pinned(sid)
            permissions = machine.node(self.s, execution)['permissions']
            plan = copy.deepcopy(saved['section_plan'])
            source = copy.deepcopy(saved['section_source'])
            self.assertNotIn('model', plan)
            evidence = review_discovery.checkpoint_receipts(self.s, sid, source)
            self.assertTrue(evidence)

            drafted = self.step(waiting, models=models)
            [(model, packet)] = calls
            self.assertEqual((model, packet['section_role']), (models['low'], 'section_writer'))
            charged = review_budget.usage(self.s, sid)
            blocked = True
            paused = self.step(drafted, models=models)
            self.assertEqual(paused['state'], 'PAUSED')
            self.assertEqual(paused['stop']['status'], 'resource_wait')
            self.assertEqual(review_budget.usage(self.s, sid), charged)
            self.s.close()
            self.s = InvocationLedger(self.root / 'state.sqlite')

            with self.assertRaisesRegex(InvalidUpdate, 'user-armed'):
                self.step(paused, event='resume', tier='high', models=models, armed=False)
            with self.assertRaisesRegex(InvalidUpdate, 'permissions changed'):
                self.step(paused, event='resume', tier='high', models=models,
                          binding=dict(paused['binding'], contract_hash='0' * 64))
            resumed = self.step(paused, event='resume', tier='high', models=models)
            self.assertEqual((resumed['flow_id'], resumed['execution_id']), (fid, execution))
            self.assertEqual(resumed['binding'], paused['binding'])
            self.assertEqual(review_budget.usage(self.s, sid), charged)

            current = self.step(resumed, tier='high', models=models)
            self.assertEqual(len(current['report_sections']), 1)
            [_, (model, verification)] = calls
            self.assertEqual((model, verification['section_role']), (models['high'], 'section_reviewer'))
            self.assertEqual(verification['reasoning']['requested'], 'low')
            self.assertEqual(verification['memory_budget']['response_reserve'],
                             256 if version == 4 else 1024)
            self.assertEqual(verification['evidence'],
                             {eid: packet['evidence'][eid] for eid in verification['evidence']})
            self.assertEqual(verification['contract'], packet['contract'])
            self.assertEqual(verification['pinned'], packet['pinned'])
            self.assertEqual(verification['claim']['sentences'][0]['text'],
                             'The checked file is part of the project.')

            for _ in range(10):
                current = self.step(current, tier='mid', models=models)
                if current['state'] == 'DONE':
                    break

        self.assertEqual(current['state'], 'DONE', current.get('stop'))
        self.assertEqual((current['flow_id'], current['execution_id']), (fid, execution))
        self.assertEqual(self.s.pinned(sid), task)
        self.assertEqual(machine.node(self.s, execution)['permissions'], permissions)
        self.assertEqual(len(current['report_sections']), 3)
        _, final = flow.info(self.s, fid)
        self.assertEqual(final['section_plan'], plan)
        self.assertEqual(final['section_source'], source)
        self.assertEqual(review_discovery.checkpoint_receipts(self.s, sid, source), evidence)
        self.assertEqual(checked_models, [models['high']])
        routes = [event['data']['section_route'] for event in machine.events(self.s, fid)
                  if event['kind'] == 'REPORT_SECTION_ROUTE']
        self.assertEqual([route['model'] for route in routes], [models[k] for k in ('low', 'high', 'mid')])
        with self.assertRaisesRegex(InvalidUpdate, 'committed route'):
            flow.checked_section_route(source, dict(routes[-1], model=models['low']))
        end = review_budget.usage(self.s, sid)
        self.assertEqual(end['limits'], charged['limits'])
        self.assertEqual(end['used']['operations'], charged['used']['operations'])
        self.assertEqual(end['used']['source_bytes'], charged['used']['source_bytes'])
        expected_calls = 7 if version >= 8 else 5
        self.assertEqual(end['used']['calls'] - charged['used']['calls'], expected_calls)
        followup = [(model, packet) for model, packet in calls if packet.get('assessment_followup')]
        if version >= 8:
            self.assertEqual([packet['section_role'] for _, packet in followup], ['section_writer', 'section_reviewer'])
            self.assertEqual(len({packet['section_plan'] for _, packet in followup}), 1)
            self.assertIn('**Next step.** Call the example function', current['report_sections'][-1]['markdown'])
        else:
            self.assertFalse(followup)
        from budget_accounting import used
        rows = [(json.loads(env), json.loads(record)) for env, record in self.s.db.execute(
            'SELECT i.record_json,r.record_json FROM invocations i JOIN invocation_receipts r ON i.id=r.invocation_id '
            'WHERE i.session=? ORDER BY i.rowid DESC LIMIT ?', (sid, expected_calls))]
        self.assertEqual(end['used']['tokens'] - charged['used']['tokens'],
                         sum(used(env, record) for env, record in rows))
        self.assertTrue(self.s.verify_invocations(sid))
        self.assertTrue(self.s.audit_valid())

    def test_reviewer_checks_observable_result_and_limits_the_assessment_followup(self):
        self.check_missing_next_step(available=True)

    def test_review_publishes_verified_findings_when_followup_is_unaffordable(self):
        self.check_missing_next_step(available=False)

    def test_unparseable_followup_keeps_verified_assessment(self):
        self.check_missing_next_step(available=True, malformed=True)

    def test_rejected_model_suggestion_can_yield_separate_source_derived_check(self):
        self.check_missing_next_step(available=True, source_guard=True)

    def test_original_receipt_supplies_host_check_when_optional_call_is_unaffordable(self):
        self.check_missing_next_step(available=False, source_guard=True)

    def test_approved_model_advice_and_distinct_source_verification_share_the_report(self):
        self.check_missing_next_step(available=True, source_guard=True, accepted=True)

    def test_source_check_already_explained_by_the_model_is_not_duplicated(self):
        self.check_missing_next_step(available=True, source_guard=True, accepted=True, duplicate=True)

    def check_missing_next_step(self, *, available, malformed=False, source_guard=False, accepted=False, duplicate=False):
        if source_guard:
            for i in range(4):
                (self.ws / f'part{i}.py').write_text(f'def part{i}(count):\n    if count < 0:\n'
                                                   '        return "denied"\n    return "OK"\n')
        calls = []

        class VagueRecommendation(ReviewProvider):
            def call(self, cid, system, packet, schema):
                value, observation = super().call(cid, system, packet, schema)
                if packet.get('section_index') == section_synthesis.ASSESSMENT_INDEX:
                    if packet['section_role'] == 'section_writer' and not packet.get('assessment_followup'):
                        index = str(section_synthesis.ASSESSMENT_INDEX)
                        eid = packet['section_sources'][section_synthesis.ASSESSMENT_INDEX][0]
                        check = proposed_check(packet, eid)
                        if duplicate:
                            scope = {key: dict(unit, end_line=unit['start_line'] + len(unit['text'].splitlines()) - 1)
                                     for key, unit in packet['evidence'].items()}
                            eid = section_synthesis._observable_boundary(scope, packet['request'], include_returns=True)[0]
                            check = {'source': eid, 'anchor': 'count < 0',
                                     'action': 'Call the function with a value for which count < 0.',
                                     'observe': 'Check that its return value equals "denied".'}
                        if not accepted:
                            check['observe'] = 'Keep looking into this further when you can.'
                        value['sections'][index]['next_step'].append(check)
                    elif packet.get('claim', {}).get('kind') == 'recommendation':
                        if malformed and packet.get('assessment_followup'):
                            return {}, observation
                        if not accepted:
                            value['observable_result'] = 'insufficient'
                return value, observation

        decide = review_budget.decision

        def limit_optional_pair(store, sid, cost=None):
            frame = decide(store, sid, cost)
            if not available and cost == {'calls': 2}:
                return dict(frame, decision='FIN', limiting_dimension='calls')
            return frame

        with patch('api_runtime.provider_for', side_effect=lambda _, model, **kw: VagueRecommendation(model, calls)), \
                patch('provider_resources.require_resources', return_value={}):
            current, _ = self.prepare_review(fixture.MODELS)
            with patch('review_budget.decision', side_effect=limit_optional_pair):
                reopened = False
                for _ in range(14):
                    current = self.step(current, models=fixture.MODELS)
                    if calls and calls[-1][1].get('assessment_followup') and not reopened:
                        self.assertEqual(len(current['report_sections']), 2)
                        self.s.close()
                        self.s = InvocationLedger(self.root / 'state.sqlite')
                        reopened = True
                    if current['state'] == 'DONE':
                        break
        self.assertEqual(current['state'], 'DONE', current.get('stop'))
        self.assertEqual(reopened, available and not accepted)
        followup = [p for _, p in calls if p.get('assessment_followup')]
        self.assertEqual([p['section_role'] for p in followup],
                         ['section_writer', 'section_reviewer'] if available and not accepted else [])
        assessment = current['report_sections'][-1]['markdown']
        self.assertIn('## Assessment', assessment)
        self.assertIn('The checked file', assessment)
        self.assertNotIn('Improve the example', assessment)
        self.assertEqual('**Next step' in assessment, accepted)
        note = ('did not produce a source-supported action' if available else 'remaining allocation')
        self.assertEqual(note in current['data']['report_completion_markdown'], not accepted)

        host = current['data'].get('suggested_verification')
        self.assertEqual(host is not None, source_guard and not duplicate)
        if host:
            self.assertEqual(host['authority'], 'host_source_check')
            self.assertIn('count < 0', host['markdown'])
            self.assertIn('denied', host['markdown'])
            self.assertIn('#L2', host['markdown'])
            self.assertIn(host['markdown'], current['data']['report_completion_markdown'])
            self.assertNotIn('Suggested verification from the source', assessment)
            writers = [p for _, p in calls if p.get('section_role') == 'section_writer'
                       and p.get('section_index') == section_synthesis.ASSESSMENT_INDEX]
            self.assertIn(host['source_id'], writers[0]['evidence'])
            self.assertEqual(len(followup), 2 if available and not accepted else 0)

    def test_shared_auto_fallback_reuses_draft_after_capacity_refusal(self):
        calls = []
        resource_fixture = fallback_fixture.ResourceRoutingTests

        def provider_for(_, model, **options):
            if model == fixture.MODELS['high']:
                raise resource_fixture.stop(self, 'high')
            return ReviewProvider(model, calls)

        with patch('api_runtime.provider_for', side_effect=provider_for), \
                patch('provider_resources.require_resources', return_value={}), \
                patch('runtime_memory.api', return_value=resource_fixture.tags(self)):
            waiting, saved = self.prepare_review(fixture.MODELS)
            draft = self.step(waiting)
            sid = draft['binding']['session']
            charged = review_budget.usage(self.s, sid)
            fallback = self.step(draft, tier='auto')
            self.assertEqual(fallback['state'], 'SYNTHESIS')
            self.assertEqual(fallback['resource_fallback']['model'], fixture.MODELS['mid'])
            self.assertEqual(fallback['resource_fallback']['bounded_switch']['decision'], 'ALLOW')
            self.assertEqual(review_budget.usage(self.s, sid), charged)
            self.assertEqual(len(calls), 1)
            advanced = self.step(fallback, tier='auto')
        self.assertEqual(advanced['execution_id'], draft['execution_id'])
        self.assertEqual(advanced['binding'], draft['binding'])
        _, final = flow.info(self.s, draft['flow_id'])
        self.assertEqual(final['section_source'], saved['section_source'])
        self.assertEqual(final['section_route']['mode'], 'resource-mid')
        self.assertEqual(calls[-1][0], fixture.MODELS['mid'])
        self.assertEqual(calls[-1][1]['section_role'], 'section_reviewer')
        self.assertEqual(review_budget.usage(self.s, sid)['used']['calls'], charged['used']['calls'] + 1)
