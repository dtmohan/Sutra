import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from context_manager import canonical, ContextBudgetExceeded, InvalidUpdate
from karma_adapter import KarmaAdapter
from local_model import LocalModel
from model_context import allocation
from monitoring import ResourceWait
from paging import Budget
import runtime_memory as rm


class RuntimeMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.env=patch.dict(os.environ,{'SUTRA_RUNTIME_DIR':str(self.root/'shared'), 'SUTRA_MEMORY_OWNERSHIP':'shared'})
        self.env.start()
        self.healthy={'available':True,'admitted':True,'decision':'ALLOW','sample':{'wall_time':1,'free_bytes':20*rm.GIB,'inactive_bytes':0}}
        self.blocked=dict(self.healthy,admitted=False,decision='BRIDGE',reason='memory pressure')
        self.row={'name':'large','digest':'weights1','size':10*rm.GIB,'context_length':65536,'runner':'ggml','expires_at':'9999-01-01T00:00:00Z'}
        self.metadata={'details':{'format':'gguf','runner':'ggml'},'model_info':{'general.architecture':'llama','llama.context_length':65536,'llama.block_count':32,'llama.attention.head_count_kv':8,'llama.embedding_length':4096,'llama.attention.head_count':32}}
    def tearDown(self):
        self.env.stop();self.tmp.cleanup()
    def provider(self):
        p=LocalModel(self.root/'calls',port=11434,model='large',budget=Budget(65536,4096))
        p.context_metadata=self.metadata;p.memory_weights=10*rm.GIB
        return p
    def owned(self,**extra):
        data={'owned':{'name':'large','digest':'weights1','completed_at':1},'active':None,**extra}
        rm.write_state(data)

    def mac_sample(self, available, *, age=0, pressure=1):
        return {'wall_time': rm.time.time() - age, 'thermal_state': 0,
                'memory_pressure_raw': pressure, 'free_bytes': available, 'inactive_bytes': 0}

    def cache_mac_sample(self, available, *, pressure=1):
        sample = self.mac_sample(available, age=1, pressure=pressure)
        (self.root / 'telemetry.json').write_text(json.dumps(sample))
        return sample

    def test_mac_minimum_context_rechecks_capacity_then_sizes_from_reclaimed_memory(self):
        p = self.provider()
        first = self.cache_mac_sample(14 * rm.GIB)
        with patch.object(sys, 'platform', 'darwin'), \
                patch('monitoring._collect_hardware',
                      side_effect=lambda _: (self.mac_sample(20 * rm.GIB), 'native-telemetry')) as refresh, \
                patch.object(rm, 'running', side_effect=[[], []]) as inventory:
            rm.configure(p, self.root, self.metadata, p.memory_weights)
        refresh.assert_called_once()
        self.assertEqual(inventory.call_count, 2)
        plan = p.memory_cap_plan
        self.assertEqual(plan['decision'], 'ALLOW')
        self.assertEqual(plan['available_bytes'], 20 * rm.GIB)
        self.assertGreater(p.context_metadata['_sutra_runtime_cap'], 4096)
        receipt = plan['capacity_recheck']
        self.assertEqual(receipt['first']['decision'], 'BRIDGE')
        self.assertEqual(receipt['first']['sample_at'], first['wall_time'])
        self.assertEqual(receipt['second']['decision'], 'ALLOW')
        self.assertGreater(receipt['second']['sample_at'], first['wall_time'])
        self.assertEqual(rm.read_state()['plan']['capacity_recheck'], receipt)

    def test_mac_mandatory_context_refit_uses_one_new_sample_preserving_reserves(self):
        p = self.provider()
        p.budget = Budget(8192, 1024, 256)
        p.context_metadata = dict(self.metadata, _sutra_runtime_cap=8192)
        observed = {'required_context': 14024, 'required_input': 13000, 'output_reserve': 1024}
        self.cache_mac_sample(14 * rm.GIB)
        with patch.object(sys, 'platform', 'darwin'), \
                patch('monitoring._collect_hardware',
                      side_effect=lambda _: (self.mac_sample(20 * rm.GIB), 'native-telemetry')) as refresh, \
                patch.object(rm, 'running', side_effect=[[], []]):
            rm.refit_required_context(p, self.root, observed)
        refresh.assert_called_once()
        self.assertGreaterEqual(p.budget.context_limit, observed['required_context'])
        self.assertEqual((p.budget.response_reserve, p.budget.template_reserve), (1024, 256))
        plan = rm.read_state()['plan']
        self.assertEqual(plan['context_observation'], observed)
        self.assertEqual(plan['capacity_recheck']['second']['decision'], 'ALLOW')

    def test_mac_dispatch_rechecks_residency_before_transport_preserving_task(self):
        p = self.provider()
        p.manifest_digest = self.row['digest']
        self.cache_mac_sample(14 * rm.GIB)
        payload = {'task': 'resume', 'context': ['prior result'], 'permissions': {'read': True},
                   'spent': {'calls': 3, 'source_bytes': 128}}
        original, budget = copy.deepcopy(payload), p.budget
        with patch.object(sys, 'platform', 'darwin'), \
                patch('monitoring._collect_hardware',
                      side_effect=lambda _: (self.mac_sample(14 * rm.GIB), 'native-telemetry')) as refresh, \
                patch.object(rm, 'api', return_value={'models': [self.row]}), \
                patch.object(rm, 'running', side_effect=[[], [self.row]]) as inventory:
            with rm.dispatch(p, self.root, 'saved-call', 'system', payload, {}) as plan:
                self.assertEqual(plan['decision'], 'ALLOW')
                self.assertEqual(plan['resident_weight_credit_bytes'], p.memory_weights)
                self.assertEqual(plan['capacity_recheck']['first']['decision'], 'BRIDGE')
                self.assertIsNone(rm.read_state().get('active'))
        refresh.assert_called_once()
        self.assertEqual(inventory.call_count, 2)
        self.assertEqual(payload, original)
        self.assertEqual(p.budget, budget)

    def test_mac_dispatch_has_no_refresh_tax_inside_reserve(self):
        p = self.provider()
        context = rm.dispatch_context(p, 'system', {}, {})
        minimum = p.memory_weights + context * rm.kv_bytes_per_token(self.metadata) + rm.HEADROOM
        self.cache_mac_sample(minimum + 1024**2)
        with patch.object(sys, 'platform', 'darwin'), \
                patch('monitoring._collect_hardware', side_effect=AssertionError('unexpected refresh')), \
                patch.object(rm, 'running', side_effect=[[]]):
            with rm.dispatch(p, self.root, 'fits', 'system', {}, {}) as plan:
                self.assertEqual(plan['decision'], 'ALLOW')
                self.assertFalse(plan.get('capacity_recheck'))

    def test_mac_dispatch_revalidates_model_identity_after_capacity_confirmation(self):
        p = self.provider()
        p.manifest_digest = self.row['digest']
        self.cache_mac_sample(14 * rm.GIB)
        installed = dict(self.row)

        def collect(_):
            installed['digest'] = 'replacement'
            return self.mac_sample(20 * rm.GIB), 'native-telemetry'

        with patch.object(sys, 'platform', 'darwin'), \
                patch('monitoring._collect_hardware', side_effect=collect) as refresh, \
                patch.object(rm, 'api', side_effect=lambda _: {'models': [dict(installed)]}), \
                patch.object(rm, 'running', return_value=[]):
            with self.assertRaises(ResourceWait) as stopped:
                with rm.dispatch(p, self.root, 'saved-call', 'system', {}, {}):
                    self.fail('the replacement model must not be dispatched')
        refresh.assert_called_once()
        self.assertEqual(stopped.exception.state['runtime']['kind'], 'identity_changed')
        self.assertIsNone(rm.read_state().get('active'))

    def test_mac_recheck_stops_on_persistent_shortfall_or_invalid_new_evidence(self):
        p = self.provider()
        budget = p.budget
        categories = {'shortfall': 'model_admission', 'pressure': 'hardware_pressure',
                      'duplicate': 'measurement_unavailable', 'unavailable': 'measurement_unavailable'}
        for outcome, expected_category in categories.items():
            first = self.cache_mac_sample(14 * rm.GIB)
            def collect(_):
                if outcome == 'unavailable':
                    raise OSError('collector unavailable')
                if outcome == 'duplicate':
                    return dict(first, free_bytes=20 * rm.GIB), 'native-telemetry'
                if outcome == 'pressure':
                    return self.mac_sample(20 * rm.GIB, pressure=2), 'native-telemetry'
                return self.mac_sample(14 * rm.GIB), 'native-telemetry'
            with self.subTest(outcome=outcome), patch.object(sys, 'platform', 'darwin'), \
                    patch('monitoring._collect_hardware', side_effect=collect) as refresh, \
                    patch.object(rm, 'running', return_value=[]):
                with self.assertRaises(ResourceWait) as stopped:
                    with rm.dispatch(p, self.root, 'saved-call', 'system', {}, {}):
                        self.fail('a blocked second observation must not admit transport')
                self.assertEqual(stopped.exception.category, expected_category)
                refresh.assert_called_once()
                self.assertIsNone(rm.read_state().get('active'))
                self.assertEqual(p.budget, budget)

    def test_first_hardware_pressure_never_triggers_a_capacity_retry(self):
        p = self.provider()
        self.cache_mac_sample(20 * rm.GIB, pressure=2)
        with patch.object(sys, 'platform', 'darwin'), patch('monitoring._collect_hardware') as refresh, \
                patch.object(rm, 'running') as inventory:
            with self.assertRaises(ResourceWait):
                rm.configure(p, self.root, self.metadata, p.memory_weights)
        refresh.assert_not_called()
        inventory.assert_not_called()

    def test_terminal_capacity_decision_blocks_without_recheck(self):
        p = self.provider()
        self.cache_mac_sample(7 * rm.GIB)
        with patch.object(sys, 'platform', 'darwin'), patch('monitoring._collect_hardware') as refresh, \
                patch.object(rm, 'running', return_value=[]):
            with self.assertRaises(ResourceWait) as stopped:
                rm.configure(p, self.root, self.metadata, p.memory_weights)
        self.assertIn(stopped.exception.state['runtime']['plan']['decision'], ('FIN', 'COMPOUND_FIN'))
        refresh.assert_not_called()

    def test_context_fits_packet_without_mutating_prompt_or_budget(self):
        p=self.provider();payload={'contract':{'goal':'review','constraints':{'network_allowed':False}},'recent_turns':['Keep X unchanged'],'pages':[{'value':'code'}]}
        original=canonical(payload);budget=p.budget
        context=rm.dispatch_context(p,'system',payload,{})
        self.assertGreaterEqual(context,budget.charge('system',payload,{})+4096)
        self.assertLess(context,65536);self.assertEqual(canonical(payload),original);self.assertEqual(p.budget,budget)
        p.budget=Budget(4096,1024)
        with self.assertRaises(ContextBudgetExceeded):rm.dispatch_context(p,'system',{'required':'x'*10000},{})

    def test_memory_adapter_uses_kernel_with_nondefault_k(self):
        from kernel_boundary import KernelBoundary
        a=KarmaAdapter(KernelBoundary(.3))
        for cost,expected in ((6,'ALLOW'),(9,'BRIDGE'),(20,'FIN')):
            self.assertEqual(a.memory_allocation(cost,10,4)['decision'],expected)
        self.assertEqual(a.memory_allocation(0,4,4)['decision'],'BRIDGE')

    def test_owned_engine_monitoring_and_recovery_never_contact_foreign_runtimes(self):
        self.owned()
        worker = {'ok': True, 'running': True, 'profile': 'sutra:engine/small',
                  'context_tokens': 16384, 'instance_id': 'a' * 32}
        with patch.dict(os.environ, SUTRA_ENGINE_ONLY='1', SUTRA_STRATA_ONLY='0'), \
                patch('engine_client.status', return_value=worker), \
                patch.object(rm, 'api', side_effect=AssertionError('Ollama access')), \
                patch.object(rm, 'native_inventory', side_effect=AssertionError('Strata access')), \
                patch.object(rm, 'running', side_effect=AssertionError('Ollama inventory')), \
                patch('monitoring.resource_state', return_value=self.blocked), \
                patch.object(rm, 'stable_resources', return_value=self.healthy):
            snapshot = rm.snapshot()
            recovered = rm.recover(self.root)
        self.assertEqual(snapshot['backend'], 'sutra_engine')
        self.assertEqual(snapshot['ownership'], 'sutra_owned')
        self.assertIsNone(snapshot['resident_models'][0]['size'])
        self.assertEqual(snapshot['resident_models'][0]['name'], worker['profile'])
        self.assertTrue(recovered['admitted'])
        self.assertEqual(recovered['max_release_actions'], 0)
        self.assertFalse(recovered['automatic_inference'])
        self.assertEqual(rm.read_state()['owned']['digest'], 'weights1')

    def test_configure_reduces_optional_context_cap_before_paging(self):
        p=self.provider();hardware=dict(self.healthy,sample={'free_bytes':16*rm.GIB,'inactive_bytes':0})
        with patch('monitoring.require_resources',return_value=hardware),patch.object(rm,'running',return_value=[]):
            rm.configure(p,self.root,self.metadata,10*rm.GIB)
        budget,diagnostics=allocation(p.context_metadata)
        self.assertGreater(budget.context_limit,4096);self.assertLess(budget.context_limit,65536)
        self.assertEqual(budget.context_limit,diagnostics['memory_context_cap'])
        self.assertEqual(rm.read_state()['plan']['context_tokens'], budget.context_limit)
        self.assertEqual(rm.read_state()['events'][-1]['event'], 'context_planned')

    def test_required_context_preflight_expands_only_under_fresh_memory_admission(self):
        p = self.provider(); p.budget = Budget(8192, 1024, 256)
        p.context_metadata = dict(self.metadata, _sutra_runtime_cap=8192)
        original = p.budget
        observed = {'required_input': 13000, 'output_reserve': 1024,
                    'required_context': 14024, 'context_limit': 8192,
                    'pinned_statements': 0, 'stored_turns': 2}
        with patch.object(rm, 'fresh_resources', return_value=self.healthy), \
                patch.object(rm, 'running', return_value=[]), patch.object(rm, 'api') as api:
            info = rm.refit_required_context(p, self.root, observed)
        api.assert_not_called()
        self.assertGreaterEqual(p.budget.context_limit, observed['required_context'])
        self.assertEqual(p.budget.response_reserve, original.response_reserve)
        self.assertEqual(p.budget.template_reserve, original.template_reserve)
        self.assertEqual(info['effective_context_tokens'], p.budget.context_limit)
        self.assertEqual(rm.read_state()['plan']['context_observation'], observed)
        self.assertEqual(rm.read_state()['events'][-1]['event'], 'mandatory_context_planned')

    def test_required_context_shortage_stays_resource_wait_without_budget_mutation(self):
        p = self.provider(); p.budget = Budget(8192, 1024, 256)
        p.context_metadata = dict(self.metadata, _sutra_runtime_cap=8192)
        original = p.budget
        hardware = dict(self.healthy, sample={'free_bytes': 14 * rm.GIB, 'inactive_bytes': 0})
        observed = {'required_input': 13000, 'output_reserve': 1024,
                    'required_context': 14024, 'context_limit': 8192,
                    'pinned_statements': 0, 'stored_turns': 2}
        with patch.object(rm, 'fresh_resources', return_value=hardware), \
                patch.object(rm, 'running', return_value=[]), patch.object(rm, 'api') as api:
            with self.assertRaisesRegex(ResourceWait, 'mandatory conversation packet') as stopped:
                rm.refit_required_context(p, self.root, observed)
        api.assert_not_called()
        self.assertEqual(p.budget, original)
        self.assertEqual(stopped.exception.state['runtime']['stage'], 'context_preflight')
        self.assertFalse(stopped.exception.state['runtime']['inference_started'])
        self.assertEqual(rm.read_state()['events'][-1]['event'], 'mandatory_context_paused')

    def test_context_refit_never_exceeds_architecture_or_bypasses_os_pressure(self):
        p = self.provider(); p.budget = Budget(8192, 1024, 256)
        p.context_metadata = dict(self.metadata, _sutra_runtime_cap=8192)
        with patch.object(rm, 'fresh_resources', side_effect=ResourceWait(self.blocked)), \
                patch.object(rm, 'running') as inventory:
            self.assertIsNone(rm.refit_required_context(p, self.root, {'required_context': 70000}))
            with self.assertRaises(ResourceWait):
                rm.refit_required_context(p, self.root, {'required_context': 14000})
        inventory.assert_not_called()
        self.assertEqual(p.budget.context_limit, 8192)

    def test_unknown_mlx_kv_is_not_reported_as_a_verified_bound(self):
        meta=dict(self.metadata,details={'format':'safetensors'})
        p=rm.estimate('large',meta,10*rm.GIB,[],8192,self.healthy)
        self.assertIsNone(p['kv_bytes_per_token']);self.assertFalse(p['peak_memory_verified'])
        self.assertIn('unknown',p['estimate_scope'])

    def test_resident_same_model_is_not_charged_full_weights_twice(self):
        p=rm.estimate('large',self.metadata,10*rm.GIB,[self.row],8192,self.healthy,manifest_digest='weights1')
        self.assertEqual(p['resident_weight_credit_bytes'],10*rm.GIB)
        self.assertEqual(p['estimated_increment_bytes'],8192*rm.kv_bytes_per_token(self.metadata))
        p=rm.estimate('other-alias',self.metadata,10*rm.GIB,[self.row],8192,self.healthy)
        self.assertGreaterEqual(p['estimated_increment_bytes'],10*rm.GIB)

    def test_memory_shortage_blocks_before_model_dispatch(self):
        p=self.provider();hardware=dict(self.healthy,sample={'free_bytes':5*rm.GIB,'inactive_bytes':0})
        with patch('monitoring.require_resources',return_value=hardware),patch.object(rm,'running',return_value=[]):
            with self.assertRaises(ResourceWait):
                with rm.dispatch(p,self.root,'id','system',{},{}):self.fail('must not dispatch')
        self.assertEqual(rm.read_state()['events'][-1]['event'],'allocation_paused')

    def test_shared_recovery_never_unloads_even_with_old_exclusive_ownership(self):
        self.owned()
        with patch.object(rm,'running',return_value=[self.row]),patch.object(rm,'api') as api,patch('monitoring.resource_state',return_value=self.blocked):
            result=rm.recover(self.root)
        api.assert_not_called();self.assertFalse(result['admitted']);self.assertEqual(result['action'],'observe_only_shared_server')

    def test_exclusive_release_is_bounded_verified_and_audited(self):
        self.owned();audits=[]
        with patch.dict(os.environ,{'SUTRA_MEMORY_OWNERSHIP':'exclusive'}),patch.object(rm,'running',side_effect=[[self.row],[]]),patch.object(rm,'api') as api,patch('monitoring.resource_state',return_value=self.blocked),patch.object(rm,'stable_resources',return_value=self.healthy):
            result=rm.recover(self.root,lambda kind,value:audits.append((kind,value)))
        api.assert_called_once_with('/api/generate',{'model':'large','keep_alive':0,'stream':False})
        self.assertTrue(result['admitted']);self.assertEqual(result['action'],'released_owned_model');self.assertFalse(result['automatic_inference'])
        self.assertEqual([a[0] for a in audits],['MEMORY_RELEASE_PLANNED','MEMORY_RECOVERY_OBSERVED'])
        self.assertEqual(result['release_kernel']['decision'],'ALLOW');self.assertIsNone(rm.read_state()['owned'])
        with patch.dict(os.environ,{'SUTRA_MEMORY_OWNERSHIP':'exclusive'}),patch.object(rm,'running',return_value=[]),patch.object(rm,'api') as api,patch('monitoring.resource_state',return_value=self.blocked):rm.recover(self.root)
        api.assert_not_called()

    def test_release_refuses_replaced_model_or_interrupted_owner(self):
        for replacement,active in ((dict(self.row,digest='new'),None),(self.row,{'call_id':'interrupted'})):
            self.owned(active=active)
            with patch.dict(os.environ,{'SUTRA_MEMORY_OWNERSHIP':'exclusive'}),patch.object(rm,'running',return_value=[replacement]),patch.object(rm,'api') as api,patch('monitoring.resource_state',return_value=self.blocked):rm.recover(self.root)
            api.assert_not_called()

    def test_failed_release_is_not_replayed(self):
        self.owned()
        with patch.dict(os.environ,{'SUTRA_MEMORY_OWNERSHIP':'exclusive'}),patch.object(rm,'running',return_value=[self.row]),patch.object(rm,'api',side_effect=ResourceWait(self.blocked)),patch('monitoring.resource_state',return_value=self.blocked):
            with self.assertRaises(ResourceWait):rm.recover(self.root)
        self.assertIsNone(rm.read_state()['owned'])

    def test_stability_requires_distinct_fresh_healthy_measurements(self):
        second=dict(self.healthy,sample=dict(self.healthy['sample'],wall_time=2))
        with patch('monitoring.resource_state',side_effect=[self.healthy,second]),patch.object(rm.time,'sleep'):
            self.assertTrue(rm.stable_resources(self.root)['admitted'])
        with patch('monitoring.resource_state',return_value=self.healthy),patch.object(rm.time,'sleep'),patch.object(rm.time,'monotonic',side_effect=[0,0,4]):
            result=rm.stable_resources(self.root)
        self.assertFalse(result['admitted']);self.assertEqual(result['decision'],'BRIDGE')

    def test_completed_call_release_observation_and_interruption(self):
        p=self.provider()
        with patch('monitoring.require_resources',return_value=self.healthy),patch.object(rm,'running',side_effect=[[],[]]):
            with rm.dispatch(p,self.root,'id','system',{},{}):
                rm.mark_transport_started(p, 'id')
                p.runtime_completed=True
        self.assertEqual(rm.read_state()['events'][-1]['status'],'unloaded');self.assertEqual(p.keep_alive,0)
        with patch.dict(os.environ,{'SUTRA_MEMORY_OWNERSHIP':'exclusive'}),patch.object(rm,'fresh_resources',return_value=self.healthy),patch.object(rm,'running',return_value=[self.row]):
            with self.assertRaises(KeyboardInterrupt):
                with rm.dispatch(p,self.root,'next','system',{},{}):
                    rm.mark_transport_started(p, 'next')
                    raise KeyboardInterrupt()
        self.assertIsNone(rm.read_state()['owned']);self.assertTrue(rm.read_state()['active']['uncertain'])

    def test_low_chat_bounded_warmth_and_reuse_preserve_the_admitted_packet(self):
        from conversation import SYSTEM, schema
        p = self.provider()
        p.model = 'small'
        p.memory_weights = 2 * rm.GIB
        p.manifest_digest = 'small-weights'
        # /api/show omits the runner while /api/ps identifies llama.cpp.
        p.context_metadata = dict(self.metadata, details={'format': 'gguf'})
        installed = {'name': p.model, 'digest': p.manifest_digest, 'size': p.memory_weights}
        resident = dict(self.row, **installed, runner='llamacpp', format='gguf', context_length=32768,
                        expires_at='9999-01-01T00:00:00.123456789Z')
        payload = {'route': {'mode': 'auto', 'tier': 'low', 'model': p.model, 'models': {'low': p.model}},
                   'constraints': {'network_allowed': False}, 'request': 'Explain a binary search',
                   'context_binding': 'test', 'memory_allocation': {'summary_max_chars': 800}}
        fmt = schema(payload)
        original = copy.deepcopy(payload)
        budget = p.budget
        minimum = rm.dispatch_context(p, SYSTEM, payload, fmt)
        self.assertLess(minimum, 32768)
        with patch.object(rm, 'fresh_resources', return_value=self.healthy), \
                patch.object(rm, 'api', return_value={'models': [installed]}) as api, \
                patch.object(rm, 'running', side_effect=[[], [resident], [resident], [resident]]):
            with rm.dispatch(p, self.root, 'cold', SYSTEM, payload, fmt) as plan:
                self.assertEqual(plan['context_tokens'], minimum)
                self.assertEqual(p.keep_alive, 60)
                self.assertFalse(plan['resident_context_reused'])
                rm.mark_transport_started(p, 'cold')
                p.runtime_completed = True
            with rm.dispatch(p, self.root, 'warm', SYSTEM, payload, fmt) as plan:
                self.assertTrue(plan['resident_context_reused'])
                self.assertEqual(p.runtime_context_tokens, 32768)
                self.assertEqual(p.keep_alive, 60)
                self.assertEqual(plan['resident_weight_credit_bytes'], 0)
                rm.mark_transport_started(p, 'warm')
                p.runtime_completed = True
        self.assertEqual([item.args for item in api.call_args_list], [('/api/tags',), ('/api/tags',)])
        saved = rm.read_state()
        self.assertEqual(saved['events'][-1]['status'], 'still_resident')
        self.assertIsNone(saved['owned'])
        self.assertEqual(payload, original)
        self.assertIs(p.budget, budget)

    def test_low_chat_reuse_requires_identity_context_and_memory_admission(self):
        from conversation import SYSTEM, schema
        p = self.provider()
        p.memory_weights = 2 * rm.GIB
        p.manifest_digest = 'weights1'
        installed = {'name': p.model, 'digest': p.manifest_digest, 'size': p.memory_weights}
        row = dict(self.row, context_length=32768)
        route = {'mode': 'auto', 'tier': 'low', 'model': p.model, 'models': {'low': p.model}}
        moderate = dict(self.healthy, sample={'free_bytes': 7 * rm.GIB, 'inactive_bytes': 0})
        for label, resident, payload, hardware, keep in (
            ('manifest', dict(row, digest='old'), {'route': route}, self.healthy, 60),
            ('expiry', dict(row, expires_at='2000-01-01T00:00:00Z'), {'route': route}, self.healthy, 60),
            ('backend', dict(row, runner='mlx'), {'route': route}, self.healthy, 60),
            ('context', dict(row, context_length=65536), {'route': route}, self.healthy, 60),
            ('memory', row, {'route': route}, moderate, 60),
            ('tier', row, {'route': dict(route, tier='high')}, self.healthy, 0),
            ('document', row, {'route': route, 'document_evidence': {}}, self.healthy, 0),
        ):
            with self.subTest(label=label), \
                    patch.object(rm, 'fresh_resources', return_value=hardware), \
                    patch.object(rm, 'api', return_value={'models': [installed]}), \
                    patch.object(rm, 'running', return_value=[resident]):
                payload.update(request='Explain a binary search', context_binding='test',
                               memory_allocation={'summary_max_chars': 800})
                fmt = schema(payload)
                minimum = rm.dispatch_context(p, SYSTEM, payload, fmt)
                with rm.dispatch(p, self.root, label, SYSTEM, payload, fmt) as plan:
                    self.assertFalse(plan['resident_context_reused'])
                    self.assertEqual(plan['context_tokens'], minimum)
                    self.assertEqual(p.keep_alive, keep)
                    rm.mark_transport_started(p, label)
                    p.runtime_completed = True

    def test_cross_process_slot_and_crash_releases_os_lock(self):
        child_env=dict(os.environ,PYTHONPATH=str(Path(__file__).parent))
        script="import runtime_memory as m\nwith m.lease(): print('acquired',flush=True)\n"
        with rm.lease():
            result=subprocess.run([sys.executable,'-B','-c',script],env=child_env,capture_output=True,text=True)
        self.assertNotEqual(result.returncode,0);self.assertIn('Another Sutra call',result.stderr)
        child=subprocess.Popen([sys.executable,'-B','-c',"import time,runtime_memory as m\nwith m.lease():\n print('held',flush=True)\n time.sleep(30)"],env=child_env,stdout=subprocess.PIPE,text=True)
        try:self.assertEqual(child.stdout.readline().strip(),'held')
        finally:child.kill();child.wait();child.stdout.close()
        with rm.lease():pass

    def test_shared_orphan_residency_does_not_block_explicit_dispatch(self):
        self.owned(active={'model':'large','call_id':'old'})
        payload = {'constraints': {'network_allowed': False}, 'request': 'hello'}
        original = copy.deepcopy(payload)
        p = self.provider(); budget = p.budget
        with patch.object(rm,'fresh_resources',return_value=self.healthy) as fresh, \
                patch.object(rm,'running',return_value=[self.row]), patch.object(rm,'api') as api:
            with rm.dispatch(p,self.root,'new','system',payload,{}) as plan:
                self.assertEqual(plan['decision'],'ALLOW')
                rm.mark_transport_started(p, 'new')
                self.assertEqual(rm.read_state()['active']['call_id'],'new')
                p.runtime_completed = True
        fresh.assert_called_once_with(self.root)
        api.assert_not_called()
        saved = rm.read_state()
        self.assertIsNone(saved['active']); self.assertIsNone(saved['owned'])
        self.assertEqual(saved['interrupted']['latest_call_id'],'old')
        self.assertFalse(saved['interrupted']['backend_completion_verified'])
        self.assertIn('interrupted_dispatch_detached',[row['event'] for row in saved['events']])
        self.assertEqual(payload,original); self.assertEqual(p.budget,budget)

    def test_shared_orphan_does_not_bypass_hardware_or_model_admission(self):
        self.owned(active={'model':'large','call_id':'old','uncertain':True})
        before = rm.read_state()
        with patch.object(rm,'fresh_resources',side_effect=ResourceWait(self.blocked)):
            with self.assertRaises(ResourceWait):
                with rm.dispatch(self.provider(),self.root,'new','system',{},{}):
                    self.fail('hardware pressure must still block')
        self.assertEqual(rm.read_state(),before)
        low_memory = dict(self.healthy,sample={'free_bytes':rm.GIB,'inactive_bytes':0})
        with patch.object(rm,'fresh_resources',return_value=low_memory), \
                patch.object(rm,'running',return_value=[self.row]):
            with self.assertRaises(ResourceWait) as stopped:
                with rm.dispatch(self.provider(),self.root,'new','system',{},{}):
                    self.fail('memory allocation must still block')
        self.assertEqual(stopped.exception.category,'model_admission')
        saved = rm.read_state()
        self.assertEqual(saved['active'],before['active'])
        self.assertEqual(saved['interrupted']['latest_call_id'],'old')
        self.assertNotIn('dispatch',[row['event'] for row in saved['events']])

    def test_shared_orphan_still_requires_fresh_manifest_identity(self):
        self.owned(active={'model':'large','call_id':'old','uncertain':True})
        p = self.provider(); p.manifest_digest = 'weights1'
        with patch.object(rm,'fresh_resources',return_value=self.healthy), \
                patch.object(rm,'running',return_value=[self.row]), \
                patch.object(rm,'api',return_value={'models':[dict(self.row,digest='replaced')]}):
            with self.assertRaises(ResourceWait) as stopped:
                with rm.dispatch(p,self.root,'new','system',{},{}):
                    self.fail('changed manifest must still block')
        self.assertEqual(stopped.exception.category,'runtime_uncertain')
        self.assertEqual(rm.read_state()['active']['call_id'],'old')

    def test_exclusive_orphan_still_requires_confirmed_ownership(self):
        self.owned(active={'model':'large','call_id':'old','uncertain':True})
        with patch.dict(os.environ, SUTRA_MEMORY_OWNERSHIP='exclusive'), \
                patch.object(rm,'fresh_resources',return_value=self.healthy), \
                patch.object(rm,'running',return_value=[self.row]):
            with self.assertRaises(ResourceWait) as stopped:
                with rm.dispatch(self.provider(),self.root,'new','system',{},{}):
                    self.fail('exclusive ownership is not established')
        self.assertEqual(stopped.exception.category,'runtime_uncertain')

    def test_interrupted_empty_inventory_and_new_success_never_grant_unload(self):
        p = self.provider()
        with patch.object(rm,'fresh_resources',return_value=self.healthy), \
                patch.object(rm,'running',return_value=[]):
            with self.assertRaises(TimeoutError):
                with rm.dispatch(p,self.root,'old','system',{},{}):
                    rm.mark_transport_started(p, 'old')
                    raise TimeoutError('no completion receipt')
        saved = rm.read_state()
        self.assertTrue(saved['active']['uncertain'])
        self.assertFalse(saved['interrupted']['backend_completion_verified'])
        # Empty inventory does not prove a request is not queued. A new explicit
        # dispatch can finish, but cannot authorize unloading that older work.
        with patch.dict(os.environ, SUTRA_MEMORY_OWNERSHIP='exclusive'), \
                patch.object(rm,'fresh_resources',return_value=self.healthy), \
                patch.object(rm,'running',side_effect=[[],[self.row]]):
            with rm.dispatch(p,self.root,'new','system',{},{}):
                rm.mark_transport_started(p, 'new')
                p.runtime_completed = True
        self.assertIsNone(rm.read_state()['owned'])
        with patch.dict(os.environ, SUTRA_MEMORY_OWNERSHIP='exclusive'), \
                patch.object(rm,'running',return_value=[self.row]), patch.object(rm,'api') as api, \
                patch('monitoring.resource_state',return_value=self.healthy), \
                patch.object(rm,'stable_resources',return_value=self.healthy):
            result = rm.recover(self.root)
        api.assert_not_called()
        self.assertEqual(result['action'],'no_confirmed_idle_owned_model')
        self.assertEqual(rm.read_state()['interrupted']['latest_call_id'],'old')

    def test_gateway_preflight_rejection_preserves_existing_backend_ownership(self):
        from invocation_gateway import InvocationGateway

        self.owned()
        provider = self.provider()
        gateway = InvocationGateway(self.root / 'state.sqlite', 'fixture-run', provider)
        with patch.dict(os.environ, SUTRA_MEMORY_OWNERSHIP='exclusive'), \
                patch.object(rm, 'fresh_resources', return_value=self.healthy), \
                patch.object(rm, 'running', return_value=[self.row]), \
                patch('storage_policy.require_space', side_effect=InvalidUpdate('storage preflight rejected')), \
                patch.object(provider, 'call') as send:
            with self.assertRaisesRegex(InvalidUpdate, 'storage preflight rejected'):
                gateway.invoke('reviewer', 'preflight', 'system', {}, {}, 'fixture-delivery')
            send.assert_not_called()
        saved = rm.read_state()
        self.assertIsNone(saved['active'])
        self.assertNotIn('interrupted', saved)
        self.assertEqual(saved['owned']['digest'], self.row['digest'])
        self.assertEqual(saved['events'][-1]['event'], 'transport_not_started')
        self.assertFalse((self.root / 'state.sqlite').exists())

    def test_connect_failure_never_marks_transport_started(self):
        provider = self.provider()
        with patch.object(rm, 'fresh_resources', return_value=self.healthy), \
                patch.object(rm, 'running', return_value=[]), \
                patch('invocation_gateway.consume_dispatch'), \
                patch('local_model.http.client.HTTPConnection') as connect:
            connection = connect.return_value
            connection.connect.side_effect = ConnectionRefusedError('fixture disconnected')
            with self.assertRaises(ConnectionRefusedError) as stopped:
                with rm.dispatch(provider, self.root, 'connection', 'system', {}, {}):
                    provider.call('connection', 'system', {}, {})
            connection.request.assert_not_called()
        self.assertEqual(stopped.exception.call_record['transport']['phase'], 'connect')
        self.assertIsNone(rm.read_state().get('active'))
        self.assertNotIn('interrupted', rm.read_state())

    def test_recovery_independently_refuses_owned_model_with_sticky_uncertainty(self):
        self.owned(interrupted={'latest_call_id':'old','backend_completion_verified':False})
        with patch.dict(os.environ, SUTRA_MEMORY_OWNERSHIP='exclusive'), \
                patch.object(rm,'running',return_value=[self.row]), patch.object(rm,'api') as api, \
                patch('monitoring.resource_state',return_value=self.healthy), \
                patch.object(rm,'stable_resources',return_value=self.healthy):
            rm.recover(self.root)
        api.assert_not_called()

    def test_transport_and_inventory_failures_are_recoverable(self):
        with patch.object(rm.http.client.HTTPConnection,'request',side_effect=OSError('offline')):
            with self.assertRaisesRegex(ResourceWait,'unavailable'):rm.running()
        with patch.object(rm,'running',side_effect=ResourceWait(self.blocked)):
            self.assertFalse(rm.snapshot()['inventory_available'])

    def test_all_native_monitor_and_recovery_never_query_ollama(self):
        rows = [{'name': 'strata:profile/native', 'size': None,
                 'context_length': 8192, 'runner': 'strata'}]
        with patch.dict(os.environ, {'SUTRA_STRATA_ONLY': '1'}), \
                patch.object(rm, 'running', side_effect=AssertionError('Ollama dependency')), \
                patch.object(rm, 'native_inventory', return_value=rows), \
                patch('monitoring.resource_state', return_value=self.healthy), \
                patch.object(rm, 'stable_resources', return_value=self.healthy):
            observed = rm.snapshot()
            self.assertEqual(observed['backend'], 'strata')
            self.assertEqual(observed['ownership'], 'native_owner')
            self.assertEqual(observed['resident_models'], rows)
            recovery = rm.recover(self.root)
            self.assertTrue(recovery['admitted'])
            self.assertEqual(recovery['action'], 'observe_native_runtime')
            self.assertEqual(recovery['max_release_actions'], 0)

    def test_native_plan_retains_existing_runtime_evidence(self):
        rm.write_state({'owned': {'name': 'previous-ollama'}, 'events': []})
        rm.note_native_plan({'model': 'strata:profile/native', 'decision': 'ALLOW'})
        saved = rm.read_state()
        self.assertEqual(saved['plan']['provider'], 'strata')
        self.assertEqual(saved['owned']['name'], 'previous-ollama')
        with patch.dict(os.environ, {'SUTRA_STRATA_ONLY': '1'}), \
                patch.object(rm, 'native_inventory', side_effect=OSError('unavailable')):
            self.assertFalse(rm.snapshot()['inventory_available'])


if __name__=='__main__':unittest.main()
