"""Test branch execution on the approval boundary of the native review state machine."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from context_manager import InvalidUpdate
import branch_review
import branch_ts_profile
import orchestration as machine
import orchestration_flow as flow
import review_budget
from test_branch_python import REQUEST, CALLER, LEAF
import test_task_stack_workflow as fixture


class BranchActionTests(unittest.TestCase):
    chat_key = fixture.OpenTaskWorkflowTests.chat_key
    review_ask = 'Review the workspace source. ' + REQUEST
    edit_ask = ''
    request = fixture.OpenTaskWorkflowTests.request
    advance_until = fixture.OpenTaskWorkflowTests.advance_until
    provider = fixture.OpenTaskWorkflowTests.provider

    def setUp(self):
        fixture.OpenTaskWorkflowTests.setUp(self)
        (self.workspace/'order_view.py').write_text(CALLER)
        (self.workspace/'rate_sheet.py').write_text(LEAF)

    def stage(self):
        initial = self.request('start', prompt=self.review_ask)
        for _ in range(30):
            if initial['state'] == 'BRANCHING':
                break
            if (initial.get('stop') or {}).get('evidence_bridge', {}).get('required') == 'workspace_selection':
                initial = self.request('supply_evidence', initial, evidence_text='Use this workspace')
            else:
                initial = self.request('step', initial)
        self.assertEqual(initial['state'], 'BRANCHING', initial.get('stop'))
        s, fid, sid = self.ledger, initial['flow_id'], initial['binding']['session']
        checkpoint = {'key':'test-discovery', 'complete':True}
        flow.move(s, fid, 'SYNTHESIS', 'FIXTURE_DISCOVERED', parent_evidence=checkpoint)
        meta = json.loads(flow.metadata_path(self.storage, fid).read_text())
        proposal = branch_review.plan(s, sid, fid, self.workspace, self.review_ask, meta)
        self.assertIsNotNone(proposal)
        flow.move(s, fid, 'NEED_TOOL_APPROVAL', 'BRANCH_CHECK_PROPOSED', branch_proposal=proposal)
        preview = flow.response(s, fid)
        req = {'event': 'branch_grant', **{k:preview[k] for k in ('flow_id','cursor','binding')},
               'plan_digest':proposal['plan_digest']}
        proof = dict(version=1, **{k:v for k,v in req.items() if k!='event'})
        return sid,fid,initial['execution_id'],proposal,req,proof

    def test_opt_out_does_not_offer_a_project_run(self):
        self.assertTrue(branch_review.wants(self.review_ask))
        for text in ('No tests.', "Don't run anything.", 'Static analysis only.'):
            self.assertFalse(branch_review.wants(self.review_ask + ' ' + text))
        self.assertIsNone(branch_ts_profile.candidate('Review what happens on a chart cache hit', {}))

    @unittest.skipUnless(sys.platform == 'darwin', 'real macOS process sandbox')
    def test_same_task_authorization_once_freshness_and_charge(self):
        sid,fid,owner,proposal,req,proof = self.stage()
        s = self.ledger
        parent = machine.node(s,owner)['parent_id']
        state = s.snapshot(sid)
        used = machine.spent(s,parent)
        args = s,sid,fid,self.workspace,self.storage,req,proposal
        with machine.scope(owner), patch.dict(os.environ, SUTRA_BRANCH_AUTHORIZATION='{}'):
            with self.assertRaisesRegex(InvalidUpdate,'originating VS Code chat'):
                branch_review.execute(*args)
        self.assertEqual(used,machine.spent(s,parent))
        with machine.scope(owner), patch.dict(os.environ, SUTRA_BRANCH_AUTHORIZATION=json.dumps(proof)), \
             patch('monitoring.require_resources', return_value={'decision':'ALLOW'}):
            branch_review.execute(*args)
            with self.assertRaisesRegex(InvalidUpdate,'matching approval'):
                branch_review.execute(*args)
        self.assertEqual(state,s.snapshot(sid))
        self.assertEqual(machine.state(s,fid),'SYNTHESIS')
        self.assertEqual(machine.spent(s,parent)['actions']-used['actions'],1)
        self.assertEqual(machine.spent(s,parent)['operations']-used['operations'],1)
        self.assertEqual(machine.spent(s,parent)['source_bytes']-used['source_bytes'],len(CALLER.encode())+len(LEAF.encode()))
        self.assertEqual(machine.spent(s,parent)['calls'],used['calls'])
        _, data = flow.info(s,fid)
        receipt = branch_review.checked_receipt(s,fid,data,workspace=self.workspace)
        self.assertEqual(receipt['evidence']['cases'],[{'calls':1, 'return':7},{'calls':1,'return':15}])
        (self.workspace/'rate_sheet.py').write_text(LEAF + '# source changed\n')
        stale = branch_review.checked_receipt(s,fid,data,workspace=self.workspace)
        self.assertEqual(stale['evidence']['status'],'stale')
        self.assertEqual(stale['evidence']['cases'],[])
        self.assertEqual(receipt['id'],stale['id'])

    @unittest.skipUnless(sys.platform == 'darwin', 'real macOS process sandbox')
    def test_changed_file_suppresses_execution_and_returns_to_review(self):
        s = self.ledger
        sid,fid,owner,proposal,req,proof = self.stage()
        (self.workspace/'order_view.py').write_text(CALLER.replace('units +','units -'))
        with machine.scope(owner), patch.dict(os.environ, SUTRA_BRANCH_AUTHORIZATION=json.dumps(proof)), \
             patch('monitoring.require_resources', return_value={'decision':'ALLOW'}), \
             patch('branch_python.run', side_effect=AssertionError('ran stale input')):
            branch_review.execute(s,sid,fid,self.workspace,self.storage,req,proposal)
        _, data = flow.info(s,fid)
        self.assertEqual(branch_review.checked_receipt(s,fid,data)['evidence']['status'],'failed')
        self.assertEqual(machine.state(s,fid),'SYNTHESIS')
