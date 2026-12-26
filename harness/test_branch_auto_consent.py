"""Sutra Auto pauses for an optional one-shot process check after source discovery."""
import json
import os
import sys
import unittest
from unittest.mock import patch

import chat_runtime
import orchestration as machine
from context_manager import InvalidUpdate
import test_discovery_selection as fixture


@unittest.skipUnless(sys.platform == 'darwin', 'native branch sandbox is macOS Seatbelt')
class AutoBranchConsentTests(unittest.TestCase):
    tearDown = fixture.SelectionWireTests.tearDown
    step = fixture.SelectionWireTests.step
    until = fixture.SelectionWireTests.until
    provider = fixture.SelectionWireTests.provider

    def setUp(self):
        fixture.SelectionWireTests.setUp(self)
        self.ws = self.ws.resolve()
        self.meta['workspace'] = str(self.ws)
        self.prompt = ("Review the workspace codebase and explain what `pick_target` returns. Input A is `pick_target({'reserve': 0}, 7)`. "
                       "Input B is `pick_target({}, 10)`. For each input, how many times is `reserve_units` "
                       "called, and what integer does `pick_target` return? Remember project Cedar, ticket CED724.")
        (self.ws/'part0.py').write_text('from part1 import reserve_units\n\ndef pick_target(cfg, n):\n'
                                       '    return n + cfg.get("reserve", reserve_units(n))\n')
        (self.ws/'part1.py').write_text('def reserve_units(n):\n    return (n + 2) // 3 + 1\n')

    def proposed(self, *, expects_calls=True):
        current = self.step()
        for _ in range(40):
            if current['state'] == 'NEED_TOOL_APPROVAL':
                break
            if current['state'] == 'PAUSED' and current.get('stop', {}).get('status') == 'evidence_bridge':
                current = self.step(current, event='supply_evidence', evidence_text='Use this workspace')
            else:
                current = self.step(current)
        self.assertEqual(current['state'], 'NEED_TOOL_APPROVAL', (current.get('stop'), current.get('progress')))
        ready = current
        self.assertEqual(bool(self.calls), expects_calls)
        _, data = __import__('orchestration_flow').info(self.s, ready['flow_id'])
        self.assertTrue(data['parent_evidence']['complete'])
        self.assertEqual(ready['branch_proposal']['paths'], ['part0.py','part1.py'])
        self.assertEqual(ready['branch_proposal']['discovery_key'],data['parent_evidence']['key'])
        return ready

    def test_approved_review_keeps_measured_counts_and_read_only_contract(self):
        ready = self.proposed()
        sid = ready['binding']['session']
        constraints = self.s.snapshot(sid)['constraints']
        self.assertTrue(constraints['review_only'])
        self.assertFalse(constraints['tests_allowed'])
        proof = dict(version=1, plan_digest=ready['branch_proposal']['plan_digest'],
                     flow_id=ready['flow_id'], binding=ready['binding'], cursor=ready['cursor'])
        with self.assertRaises(InvalidUpdate):
            self.step(ready, event='branch_grant', plan_digest=proof['plan_digest'])
        with patch.dict(os.environ,SUTRA_BRANCH_AUTHORIZATION=json.dumps(proof)), \
                patch('monitoring.require_resources',return_value={'decision':'ALLOW','admitted':True}):
            measured = self.step(ready, event='branch_grant', plan_digest=proof['plan_digest'])
        self.assertEqual(measured['state'],'SYNTHESIS')
        self.assertEqual(measured['binding'],ready['binding'])
        self.assertEqual(self.s.snapshot(sid)['constraints'],constraints)
        obs = measured['branch_observation']
        self.assertEqual(obs['status'],'observed',obs)
        self.assertEqual(chat_runtime._branch_measurement(self.s,sid,ready['flow_id'],self.ws,self.prompt)
                         ['receipt_id'], obs['receipt_id'])
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM orchestration_charges WHERE kind='branch_check'").fetchone()[0],1)
        with self.assertRaisesRegex(InvalidUpdate,'stale or replayed'):
            self.step(ready,event='branch_grant',plan_digest=proof['plan_digest'])
        # The writer must still see a checked receipt after the model changes.
        self.tier='high'
        packets=[]
        original=chat_runtime.request_check
        def verify(s,sid,p,**kwargs):
            packets.append(p.get('branch_measurement'))
            return original(s,sid,p,**kwargs)
        with patch.object(chat_runtime,'request_check',side_effect=verify):
            completed=self.until('DONE',measured)
        self.assertEqual(completed['binding'],ready['binding'])
        self.assertTrue(any(p and p['receipt_id']==obs['receipt_id'] for p in packets))

    def test_already_complete_discovery_can_offer_the_optional_check_without_another_model_call(self):
        # A governed stop can return complete on this step, with no new dispatch or delivered second file.
        completion = {'complete': True, 'checkpoint': {
            'key': 'f' * 64, 'complete': True, 'receipts': [], 'stop_reason': 'governor_evidence_limit'},
            'followups': [], 'token_usage': None}
        with patch('review_discovery.advance', return_value=completion):
            ready = self.proposed(expects_calls=False)
        self.assertEqual(ready['branch_proposal']['discovery_key'],completion['checkpoint']['key'])
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM orchestration_charges WHERE kind='branch_check'").fetchone()[0],0)

    def test_decline_after_reader_stops_before_second_file_continues_source_review(self):
        self.actions=[{'kind':'read','target':'part0.py'}, {'kind':'clarify'}]
        ready=self.proposed()
        declined=self.step(ready,event='branch_decline',plan_digest=ready['branch_proposal']['plan_digest'])
        self.assertEqual(declined['state'],'SYNTHESIS')
        completed=self.until('DONE',declined)
        self.assertEqual(completed['binding'],ready['binding'])
        self.assertNotIn('branch_observation',completed)
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM orchestration_charges WHERE kind='branch_check'").fetchone()[0],0)
        self.assertEqual(sum(e['kind']=='BRANCH_CHECK_PROPOSED' for e in machine.events(self.s,ready['flow_id'])),1)
