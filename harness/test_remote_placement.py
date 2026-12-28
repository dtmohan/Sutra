"""A placement hint cannot admit a model or create a second budget."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from context_manager import InvalidUpdate, canonical
import remote_memory
import remote_placement as placement
from remote_profiles import normalize
from test_remote_memory import observation, profile

MIB = placement.MIB


class RemotePlacementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        base = profile()
        base.pop('profile_hash')
        self.profile = normalize(dict(base, cold_gpu_bytes=22784*MIB, cold_host_bytes=19529*MIB,
                                      context_tokens=65536, cold_context_tokens=65536))
        env = patch.dict(os.environ, SUTRA_REMOTE_REGISTRY=str(self.root / 'models.json'),
                         SUTRA_REMOTE_MODELS=json.dumps([self.profile['name']]))
        env.start()
        self.addCleanup(env.stop)
        self.policy = {'version': 1, 'profile_hash': self.profile['profile_hash'],
                       'helper_path': r'C:\Sutra\owner.ps1', 'helper_sha256': 'f' * 64}
        self.sample = observation(self.profile)
        self.sample['process']['gpu_layers'] = '61'
        self.receipt = dict(version=1, status='ready', monitored=True, episode='a'*64,
            pid=1234, started_at=self.sample['process']['started_at'], gpu_layers=61, context_tokens=65536,
            gpu_reserve_bytes=1024*MIB, host_reserve_bytes=2048*MIB,
            gpu_free_bytes=1620*MIB, host_free_bytes=5050*MIB,
            plan=dict(before_gpu_free_bytes=22940*MIB, before_host_free_bytes=25100*MIB,
                      full_gpu_bytes=22646*MIB, selected_gpu_bytes=21284*MIB,
                      launch_gpu_free_bytes=22880*MIB, launch_host_free_bytes=24600*MIB, attempts=1))
        self.sample['placement'] = {'helper_sha256': 'f' * 64, 'receipt': self.receipt}
        self.stop = remote_memory._blocked('no listener')
        self.stop['observation_failure'] = {'stage': 'identity_preflight', 'listener_absent': True}

    def enable(self):
        path = self.root / 'placement.json'
        path.write_text(json.dumps(self.policy))
        path.chmod(0o600)

    def evaluate(self, sample=None):
        return remote_memory.evaluate(self.profile, sample or self.sample, 4096, now=101)

    def test_disabled_by_default_and_requires_pinned_opt_in_even_on_replay(self):
        self.assertFalse(self.evaluate()['admitted'])
        self.enable()
        before = canonical(self.sample)
        result = self.evaluate()
        self.assertTrue(result['admitted'], result.get('reason'))
        self.assertEqual(result['instance']['gpu_layers'], 61)
        self.assertEqual(before, canonical(self.sample))
        self.assertTrue(self.evaluate(result['hardware']['sample'])['admitted'])
        (self.root/'placement.json').unlink()
        self.assertFalse(self.evaluate(result['hardware']['sample'])['admitted'])

    def test_monitor_and_identity_probe_only_read_even_with_opt_in(self):
        self.enable()
        script = remote_memory._probe_script(self.profile, 'a'*32)
        self.assertIn('-Action Receipt', script)
        self.assertNotIn('-Action Recover', script)
        plan = self.evaluate()
        with patch('remote_control.run_ps', side_effect=AssertionError('Monitor must not contact owner')):
            remote_memory._save(self.root, plan)
            self.assertTrue(remote_memory.snapshot(self.root, now=101)['available'])
        self.policy['profile_hash'] = '0'*64
        self.enable()
        self.assertFalse(self.evaluate()['admitted'])
        fixed = copy.deepcopy(self.sample)
        fixed['process']['gpu_layers'] = 'all'
        self.assertTrue(self.evaluate(fixed)['admitted'])

    def test_negotiated_worker_cannot_borrow_stale_custody_or_a_different_model_or_device(self):
        self.enable()
        changes = (('pid', 1233), ('episode', 'unbound'), ('monitored', False), ('started_at', 'different'),
                   ('gpu_layers', '61'), ('context_tokens', 32768), ('gpu_reserve_bytes', 1),
                   ('gpu_free_bytes', 1024*MIB-1), ('host_free_bytes', 2048*MIB-1))
        for key, value in changes:
            sample = copy.deepcopy(self.sample)
            sample['placement']['receipt'][key] = value
            with self.subTest(key=key):
                self.assertFalse(self.evaluate(sample)['admitted'])
        self.sample['gpu']['process_pids'] = []
        self.assertFalse(self.evaluate()['admitted'])

    def test_original_bridge_host_floor_cpu_offload_cost_and_gpu_launch_floor_are_independent(self):
        self.enable()
        changes = (('before_gpu_free_bytes', 23936*MIB), ('before_gpu_free_bytes', 22399*MIB),
                   ('before_host_free_bytes', 21705*MIB-1), ('launch_host_free_bytes', 23067*MIB-1),
                   ('launch_gpu_free_bytes', 22436*MIB-1), ('attempts', 2), ('attempts', True))
        for key, value in changes:
            sample = copy.deepcopy(self.sample)
            sample['placement']['receipt']['plan'][key] = value
            with self.subTest(key=key):
                self.assertFalse(self.evaluate(sample)['admitted'])
        self.sample['ram']['free_bytes'] = 2048*MIB + 127*MIB
        self.assertFalse(self.evaluate()['admitted'])

    def test_missing_listener_proof_is_positive_nonce_and_port_evidence(self):
        with self.assertRaises(InvalidUpdate) as error:
            remote_memory._preflight_binding(self.profile,
                {'version':1,'nonce':'n','status':'listener_absent','port':self.profile['remote_port']},'n')
        self.assertTrue(error.exception.listener_absent)
        with self.assertRaises(InvalidUpdate) as error:
            remote_memory._preflight_binding(self.profile,
                {'version':1,'nonce':'wrong','status':'listener_absent','port':self.profile['remote_port']},'n')
        self.assertFalse(hasattr(error.exception,'listener_absent'))

    def test_recovery_status_is_never_an_inference_grant_and_repeated_polls_key_same_episode(self):
        self.enable()
        calls = []
        def reply(profile, script, **kwargs):
            import re
            episode = re.search(r"-Episode '([a-f0-9]{64})'", script)[1]
            self.assertIn('Get-FileHash -InputStream', script)
            calls.append(episode)
            return {'version': 1,'status':'ready','reason':'ready for verification','episode':episode}
        with patch('remote_control.run_ps', side_effect=reply):
            for flow in ('b'*32,'b'*32,'c'*32):
                hint = placement.recover_missing(self.profile, flow, self.stop)
                self.assertFalse(hint['automatic_inference'])
                self.assertNotIn('admitted', hint)
            for stop in ({}, dict(self.stop, decision='FIN'), dict(self.stop, observation_failure={'stage':'timeout'})):
                self.assertIsNone(placement.recover_missing(self.profile, 'b'*32, stop))
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], calls[1])
        self.assertNotEqual(calls[0], calls[2])


class SavedReviewPlacementTests(unittest.TestCase):
    def test_recovery_hint_preserves_saved_task_and_waits_for_independent_admission(self):
        from invocation_gateway import InvocationLedger
        import orchestration_flow as flow
        from monitoring import ResourceWait
        import review_budget
        import task_continuation as continuation
        from test_task_continuation import ContinuationRecoveryTests, saved

        fixture = ContinuationRecoveryTests()
        fixture.setUp()
        try:
            before = fixture.until('CHILDREN')
            stop = saved(blocker='measurement_unavailable')['stop']
            model = profile()['name']
            stop['measurement']['runtime'] = {'model':model,'kind':'remote_observation','inference_started':False}
            flow.move(fixture.s, before['flow_id'], 'PAUSED', 'RESOURCE_STOPPED', workflow_stop=stop)
            paused = flow.response(fixture.s, before['flow_id'])
            sid = fixture.meta['active']
            spent, contract = review_budget.usage(fixture.s, sid), fixture.s.pinned(sid)
            calls = len(fixture.models)
            fixture.s.close()
            fixture.s = InvocationLedger(fixture.root / 'state.sqlite')
            absent = remote_memory._blocked('No listener')
            absent['observation_failure'] = {'stage':'identity_preflight','listener_absent':True}
            hint = {'status':'ready','reason':'ready for independent check','episode':'e'*64,
                    'profile_hash':profile()['profile_hash'],'automatic_inference':False}
            healthy = {'admitted': True,'decision':'ALLOW','available':True,'sample':{}}
            with patch('provider_resources.require_resources', side_effect=[ResourceWait(absent), healthy]), \
                    patch('remote_profiles.load', return_value=profile()), \
                    patch('remote_placement.recover_missing', return_value=hint) as owner:
                first = continuation.probe(fixture.s, fixture.root, paused)
                self.assertFalse(first['ready'])
                self.assertEqual(first['observation']['placement'], hint)
                self.assertEqual(continuation.describe(paused,first)['disposition'], 'wait')
                second = continuation.probe(fixture.s, fixture.root, paused)
                self.assertTrue(second['ready'])
                self.assertEqual(continuation.describe(paused,second)['next_event'], 'resume')
                owner.assert_called_once_with(profile(), paused['flow_id'], absent)
            after = flow.response(fixture.s, before['flow_id'])
            for key in ('flow_id','cursor','state','children','binding'):
                self.assertEqual(after[key], paused[key])
            self.assertEqual((fixture.s.pinned(sid),review_budget.usage(fixture.s,sid)), (contract,spent))
            self.assertEqual(len(fixture.models), calls)
        finally:
            fixture.tearDown()
