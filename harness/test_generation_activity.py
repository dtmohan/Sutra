"""Literal repetition remains an observation, not a new inference or action."""
import contextlib
import copy
import io
import json
import unittest
from unittest.mock import patch

from context_manager import canonical
from generation_progress import Progress
from karma_adapter import KarmaAdapter
from model_activity import ACTIVE, Activity, call_outcome
from review_budget import usage
import test_chat


REPETITION = ('Consider whether this point needs another explanation before producing the final answer. ' * 100)


class CallOutcomeTests(unittest.TestCase):
    def outcome(self, role, accepted, payload=None):
        result = {'admission': {'admitted': True}, 'accepted_output': accepted,
                  'model_proposal': {'summary': 'PRIVATE'}}
        return call_outcome(role, payload or {}, result)

    def test_read_is_only_requested_and_paths_must_be_delivered_and_safe(self):
        catalog = ['src/体.py', '../outside.py', '/home/file', 'x\nlink', 'file://x', 'yes](link)']
        for path in catalog + ['not-offered.py']:
            tool = {'kind': 'read', 'target': path, 'line': 19, 'query': 'PRIVATE text'}
            out = self.outcome('architect', {'tool': tool}, {'repository': {'catalog': catalog}})
            expected = {'version': 1, 'kind': 'tool_requested', 'tool': 'read'}
            if path == catalog[0]:
                expected.update(path=path, line=19)
            self.assertEqual(out, expected)
        self.assertEqual(self.outcome('architect', {'tool': {'kind': 'search', 'query': 'PRIVATE'}}),
                         {'version': 1, 'kind': 'tool_requested', 'tool': 'search'})

    def test_writer_counts_paragraphs_checker_counts_primary_verdicts(self):
        p = {'evidence': {'e1': {'path': 'src/file.ts', 'start_line': 18, 'text': 'PRIVATE'}}}
        paragraph = {'sentences': [{'text': 'PRIVATE', 'sources': ['e1']}]}
        proposal = {'sections': {'0': [paragraph], '1': [paragraph, paragraph],
                                 '2': {'findings': [paragraph], 'next_step': [{'action': 'PRIVATE'}]}}}
        self.assertEqual(self.outcome('section_writer', proposal, p),
                         {'version': 1, 'kind': 'draft_prepared', 'paragraphs': 5, 'path': 'src/file.ts', 'line': 18})
        verdicts = {'0': 'supported', '1': 'supported_alone', '2': 'insufficient', '3': 'contradicted'}
        checked = {'verdicts': verdicts, 'inverse_verdicts': {'0': 'contradicted'}, 'request_relevance': 'off_topic'}
        self.assertEqual(self.outcome('section_reviewer', checked, dict(p, claim=paragraph)),
                         {'version': 1, 'kind': 'claims_checked', 'supported': 2, 'insufficient': 1,
                          'contradicted': 1, 'relevance': 'off_topic', 'path': 'src/file.ts', 'line': 18})
        older = {'claims': {'0': {'verdict': 'insufficient_evidence', 'reason': 'PRIVATE'}}}
        self.assertEqual(self.outcome('report_reviewer', older)['insufficient'], 1)

    def test_child_checkpoint_and_final_anchor_only_use_approved_quote(self):
        p = {'excerpts': {'src.py': 'first\nprivate source\nlast\n'}, 'excerpt_spans': {'src.py': {'start_line': 28}}}
        proposal = {'citations': [{'path': 'src.py', 'quote': 'private source'}], 'answer': 'PRIVATE draft'}
        self.assertEqual(self.outcome('subagent', dict(proposal, slice_status='continue'), p),
                         {'version': 1, 'kind': 'child_checkpoint', 'citations': 1, 'path': 'src.py','line':29})
        p['excerpts']['src.py'] += 'private source\n'
        self.assertEqual(self.outcome('subagent', proposal, p),
                         {'version': 1, 'kind': 'child_report', 'citations': 1, 'path': 'src.py'})

    def test_reader_counts_selected_sources_without_claiming_they_were_read(self):
        p = {'readable_files': ['src/test.py']}
        empty = self.outcome('review_reader', {'reads': []}, p)
        self.assertEqual(empty, {'version': 1, 'kind': 'source_reads_selected', 'reads': 0})
        for path in ('src/test.py', 'private.py'):
            observed = self.outcome('review_reader', {'reads': [{'path': path, 'line': 14}]}, p)
            expected = {'version': 1, 'kind': 'source_reads_selected', 'reads': 1}
            if path in p['readable_files']:
                expected.update(path=path, line=14)
            self.assertEqual(observed, expected)

    def test_rejection_never_uses_private_model_proposal_or_transport_error(self):
        r = {'admission': {'admitted': False, 'errors': ['PRIVATE withheld findings']},
             'accepted_output': None, 'model_proposal': {'intent': 'workspace', 'answer': 'PRIVATE'}}
        for cause in ('output_limit', 'timeout', 'resource_wait', 'invalid_response', 'provider_error', 'PRIVATE'):
            out = call_outcome('conversation', {}, r, cause)
            self.assertEqual(out, {'version': 1, 'kind': 'call_withheld',
                                   'reason': 'not_admitted' if cause == 'PRIVATE' else cause})
        self.assertEqual(self.outcome('conversation', {'intent': 'workspace', 'summary': 'PRIVATE'}),
                         {'version': 1, 'kind': 'route_selected', 'route': 'workspace'})

    def test_workspace_answer_is_labeled_as_report_only_when_one_was_returned(self):
        plain = {'answer': 'PRIVATE', 'summary': 'PRIVATE', 'citations': []}
        self.assertEqual(self.outcome('chat_reviewer', plain), {'version': 1, 'kind': 'call_completed'})
        self.assertEqual(self.outcome('chat_reviewer', dict(plain, report={'components': []})),
                         {'version': 1, 'kind': 'report_prepared'})


class GenerationActivityTests(unittest.TestCase):
    def test_live_notice_survives_display_cap_and_finishes_without_changing_usage(self):
        output = io.StringIO()
        with patch.dict('os.environ', {'SUTRA_ACTIVITY': '1'}), contextlib.redirect_stderr(output):
            activity = Activity({'id': 'a'*32, 'role': 'architect', 'model': 'fixture'})
            activity.emit('start')
            for _ in range(4):
                for index in range(0, len(REPETITION), 91): activity.thinking(REPETITION[index:index+91])
            progress = activity.progress_snapshot(finish=True)
            activity.finish(True, {'input_tokens': 31, 'output_tokens': 250})
        events = [json.loads(line[12:]) for line in output.getvalue().splitlines()]
        notices = [event for event in events if event['kind'] == 'progress']
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['kernel']['decision'], 'BRIDGE')
        self.assertTrue(notices[0]['kernel']['observation_only'])
        self.assertTrue(progress['repetition_indicator'])
        self.assertEqual(events[-1]['generation_progress'], progress)
        self.assertEqual(events[-1]['usage'], {'input_tokens': 31, 'output_tokens': 250})
        self.assertTrue(events[-1]['display_truncated'])
        self.assertEqual(sum(len(event.get('text', '')) for event in events), 16000)
        self.assertNotIn('Consider whether', canonical(notices[0]['generation_progress']))

    def test_malformed_snapshot_never_becomes_kernel_observation(self):
        observer = Progress(); observer.feed(REPETITION)
        valid = observer.snapshot()
        self.assertEqual(KarmaAdapter().generation_progress(valid)['decision'], 'BRIDGE')
        for key, value in (('received_chars', True), ('recent_duplicate_fraction', float('nan')),
                           ('repetition_indicator', 1), ('permissions', {'write': True})):
            invalid = dict(valid); invalid[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                KarmaAdapter().generation_progress(invalid)

    def test_observer_failure_does_not_truncate_the_original_stream(self):
        output = io.StringIO()
        with patch.dict('os.environ', {'SUTRA_ACTIVITY': '1'}), contextlib.redirect_stderr(output):
            activity = Activity({'id': 'b'*32})
            with patch.object(Progress, 'feed', side_effect=RuntimeError('diagnostic only')):
                activity.thinking('Original reasoning remains visible.')
            activity.finish(True, {})
        events = [json.loads(line[12:]) for line in output.getvalue().splitlines()]
        self.assertEqual(''.join(event.get('text', '') for event in events), 'Original reasoning remains visible.')
        self.assertNotIn('generation_progress', events[-1])
        self.assertEqual(events[-1]['status'], 'accepted')

    def test_intentional_cancellation_is_not_an_ordinary_diagnostic_error(self):
        from lifecycle import Interrupted
        activity = Activity({'id': 'c'*32})
        with patch.object(Progress, 'feed', side_effect=Interrupted('cancelled')):
            with self.assertRaises(Interrupted): activity.thinking('A cancelled stream.')
        with patch.object(Progress, 'finish', side_effect=Interrupted('cancelled')):
            with self.assertRaises(Interrupted): activity.progress_snapshot(finish=True)


class GenerationGatewayTests(unittest.TestCase):
    setUp = test_chat.ChatTests.setUp
    tearDown = test_chat.ChatTests.tearDown
    ask = test_chat.ChatTests.ask

    def test_settled_gateway_emits_one_outcome_per_invocation(self):
        stream = io.StringIO()
        with patch.dict('os.environ', {'SUTRA_ACTIVITY': '1'}), contextlib.redirect_stderr(stream):
            self.ask(provider=test_chat.Fake())
        events = [json.loads(line[12:]) for line in stream.getvalue().splitlines()
                  if line.startswith('SUTRA_EVENT ')]
        finishes = [item for item in events if item['kind'] == 'finish']
        self.assertTrue(finishes)
        self.assertEqual(len({item['id'] for item in finishes}), len(finishes))
        for item in finishes:
            raw = self.s.db.execute('SELECT record_json FROM invocation_receipts WHERE invocation_id=?',
                                    (item['id'],)).fetchone()
            receipt = json.loads(raw[0])
            self.assertEqual(item['status'], receipt['status'])
            if item['role'] == 'chat_reviewer':
                expected = 'report_prepared' if 'report' in receipt['proposal'] else 'call_completed'
            else:
                expected = 'claims_checked'
            self.assertEqual(item['outcome']['kind'], expected)
            self.assertNotIn('reasoning', item['outcome'])

    def test_rejected_gateway_emits_only_a_bounded_reason(self):
        def reject(proposal, packet):
            proposal['task_id'] = 'private rejected model text'
        stream = io.StringIO()
        with patch.dict('os.environ', {'SUTRA_ACTIVITY': '1'}), contextlib.redirect_stderr(stream):
            result = self.ask(provider=test_chat.Fake(fault=reject))['result']
        self.assertFalse(result['admission']['admitted'])
        finishes = [json.loads(line[12:]) for line in stream.getvalue().splitlines()
                    if line.startswith('SUTRA_EVENT ') and '"kind": "finish"' in line]
        self.assertTrue(finishes)
        self.assertEqual(finishes[-1]['id'], result['invocation_id'])
        self.assertEqual(finishes[-1]['outcome'],
                         {'version': 1, 'kind': 'call_withheld', 'reason': 'not_admitted'})
        self.assertNotIn('private rejected model text', stream.getvalue())

    def test_completed_reply_json_error_is_not_a_transport_json_error(self):
        from invocation_gateway import consume_dispatch

        class InvalidJSON(test_chat.Fake):
            def __init__(self, phase):
                super().__init__()
                self.phase = phase

            def call(self, cid, system, payload, schema):
                consume_dispatch(cid, self.model, system, payload, schema)
                try:
                    return json.loads('private malformed JSON')
                except json.JSONDecodeError as exc:
                    exc.call_record = {'call_id': cid, 'ok': False, 'transport': {
                        'version': 1, 'phase': self.phase, 'headers_received': True,
                        'frames_received': 1, 'content_bytes': 22, 'reasoning_bytes': 0}}
                    raise

        for phase, reason in [('decode', 'invalid_response'), ('stream', 'provider_error')]:
            with self.subTest(phase=phase):
                stream = io.StringIO()
                with patch.dict('os.environ', {'SUTRA_ACTIVITY': '1'}), contextlib.redirect_stderr(stream):
                    result = self.ask(provider=InvalidJSON(phase))['result']
                finish = next(json.loads(row[12:]) for row in stream.getvalue().splitlines()
                              if '"kind": "finish"' in row)
                self.assertEqual(finish['outcome'], {'version': 1, 'kind': 'call_withheld', 'reason': reason})
                self.assertFalse(result['admission']['admitted'])
                self.assertIn('JSONDecodeError', result['blocked'])
                self.assertNotIn('failure_kind', result)

    def test_repetition_record_is_immutable_and_does_not_retry_or_grant(self):
        class Repeating(test_chat.Fake):
            def call(self, *args):
                activity = ACTIVE.get()
                for index in range(0, len(REPETITION), 100): activity.thinking(REPETITION[index:index+100])
                return super().call(*args)
        before = usage(self.s, self.sid)
        contract = copy.deepcopy(self.s.current_contract(self.sid))
        model = Repeating()
        result = self.ask(provider=model)['result']
        self.assertTrue(result['admission']['admitted'])
        self.assertEqual(len(model.payloads), 1)
        observation = result['generation_progress_observation']
        self.assertEqual(observation['mode'], 'observe_only')
        self.assertTrue(observation['snapshot']['repetition_indicator'])
        self.assertEqual(observation['kernel']['decision'], 'BRIDGE')
        self.assertTrue(observation['kernel']['observation_only'])
        self.assertNotIn('generation_progress_observation', result['accepted_output'])
        after = usage(self.s, self.sid)
        self.assertEqual(after['used']['calls'], before['used']['calls'] + 1)
        self.assertEqual(after['limits'], before['limits'])
        self.assertEqual(self.s.current_contract(self.sid), contract)
        raw = self.s.db.execute('SELECT record_json FROM invocation_receipts WHERE invocation_id=?',
                               (result['invocation_id'],)).fetchone()[0]
        self.assertEqual(json.loads(raw)['generation_progress_observation'], observation)
        self.assertTrue(self.s.verify_invocations(self.sid))
        self.assertEqual(self.s.db.execute('SELECT count(*) FROM host_actions').fetchone()[0], 0)


if __name__ == '__main__': unittest.main()
