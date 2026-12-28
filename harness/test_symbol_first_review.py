"""Named and inferred entry points use one host read, then the normal model tool proposal."""
import copy
import unittest
from unittest.mock import patch

from context_manager import sha
from evidence_admission import workspace_target
from invocation_gateway import InvocationLedger
import repository_tools as repo
import review_budget
import review_discovery as discovery
from review_report import intent_packet
from review_source_targets import symbol_seed
from static_analysis import analyze
import test_discovery_selection as fixture


def mapped(sources):
    return {'graph': analyze(sources), 'sources': sources, 'versions': {p: sha(t) for p, t in sources.items()}}


class EntryAddressTests(unittest.TestCase):
    def test_missing_return_page_requires_unique_unread_callee_of_the_seed(self):
        boot, entry, helper = 'entry.py', 'solve', 'helper.py'
        original = {'entry.py': 'def solve(x):\n    a = left(x)\n    b = right(x)\n    return a.value + b.value\n',
                    'helper.py': 'def left(x):\n    return x\n\ndef right(x):\n    return x\n'}
        data = mapped(original)
        seed = {'path': boot, 'line': 1, 'declaration_line': 1, 'symbol': entry,
                'source_sha256': data['versions'][boot], 'profile': {'version': 1, 'max_lines': 64, 'max_bytes': 16384}}
        plan = {'version': discovery.SYMBOL_PLAN, 'reads': [seed]}
        addresses = [{'path': helper, 'line': line, 'name': name, 'caller_path': boot, 'caller_line': caller,
                      'target_sha256': data['versions'][helper]} for name, line, caller in [('left', 1, 2), ('right', 4, 3)]]
        def record(path, line, text):
            return {'operation': {'kind': 'read'}, 'result': {'status': 'ok', 'excerpts': [
                {'path': path, 'line': line, 'text': text, 'sha256': data['versions'][path]}]}}
        caller = record(boot, 1, original[boot])
        first, second = record(helper, 1, 'def left(x):\n    return x'), record(helper, 4, 'def right(x):\n    return x')
        def select(supplied, mapped_addresses=addresses):
            return discovery._missing_return_read(data, plan, [(None, {'visible_call_targets': mapped_addresses}, None)], supplied)
        self.assertIsNone(select([caller]))  # Tied, independent dependencies.
        self.assertEqual(select([caller, first])['line'], 4)
        self.assertIsNone(select([caller, first, second]))
        self.assertIsNone(select([caller, first], [dict(addresses[1], target_sha256='0'*64)]))
        self.assertIsNone(select([caller], [dict(addresses[0], caller_line=91)]))

    def test_quoted_call_is_code_and_explicit_directory_still_needs_its_own_scope(self):
        whole = {'operation': 'read', 'scope': 'workspace', 'paths': []}
        self.assertEqual(workspace_target(whole, 'Trace the function `quote` in the workspace.')[1:],
                         ('resolved', ['.']))
        for request in ('Review directory `quote` first.', 'Review `amount.py`.',
                        'Which functions in `server` return paths?',
                        'Read the folder `quote` called out in this workspace.'):
            with self.subTest(request=request):
                self.assertEqual(workspace_target(whole, request)[1:], ('missing', []))

    def test_program_names_and_semantic_request_have_one_scoped_first_read(self):
        data = mapped({'u76.py': 'from u28 import reserve_units\n\ndef pick_target(settings, count):\n'
                                '    return settings.get("reserve", reserve_units(count))\n',
                       'u28.py': 'def reserve_units(count):\n    return count + 1\n',
                       'u14.py': 'def unrelated(count):\n    return count\n'})
        catalog = list(data['sources'])
        for prompt in ('What does pick_target return?', 'When does u76.pick_target({}, 5) call its dependency?',
                       'Input A is `pick_target({}, 5)`. Input B is `pick_target({}, 6)`. '
                       'How many times is `reserve_units` called and what does each input return?'):
            with self.subTest(prompt=prompt):
                seed = symbol_seed(data, catalog, prompt)
                self.assertEqual((seed['path'], seed['line'], seed['symbol'], seed['declaration_line']),
                                 ('u76.py', 1, 'pick_target', 3))
                self.assertEqual(seed['source_sha256'], sha(data['sources']['u76.py']))
                self.assertEqual(intent_packet({}, prompt)['review_intent_version'], 2)
        # Only an allowed declaration can supply an address, and explicit paths retain precedence.
        self.assertIsNone(symbol_seed(data, ['u14.py'], 'What does pick_target return?'))
        self.assertIsNone(symbol_seed(data, catalog, 'Review u14.py before pick_target().'))
        duplicate = mapped({**data['sources'], 'other.py': data['sources']['u76.py']})
        self.assertIsNone(symbol_seed(duplicate, duplicate['sources'], 'What does pick_target return?'))
        self.assertIsNone(symbol_seed(data, catalog, 'Compare `pick_target` and `unrelated`.'))

    def test_unique_topic_match_starts_at_implementation_without_readme_or_caller(self):
        src = ('def invoice_total(invoice):\n    return sum(invoice)\n'
               'def tax_total(invoice):\n    return invoice * 2\n'
               'def build_invoice(invoice):\n    return invoice_total(invoice) + tax_total(invoice)\n'
               'def start(event):\n    return build_invoice(event)\n')
        data = mapped({'service.py': src, 'app.py': 'VERSION = 12\n'})
        seed = symbol_seed(data, [*data['sources'], 'README.md'], 'How is invoice tax calculated?')
        self.assertEqual((seed['path'], seed['line'], seed['symbol']), ('service.py', 5, 'build_invoice'))


class ReviewThroughBridge(unittest.TestCase):
    setUp = fixture.SelectionWireTests.setUp
    tearDown = fixture.SelectionWireTests.tearDown
    step = fixture.SelectionWireTests.step
    until = fixture.SelectionWireTests.until
    provider = fixture.SelectionWireTests.provider

    def test_missing_return_page_is_governed_and_recovery_does_not_charge_again(self):
        self.prompt = ('Review what the worker in this workspace does when `pick_target` returns. '
                       'Remember project Cedar, ticket CED724. Keep this read only. No network or new dependencies.')
        (self.ws/'part0.py').write_text('def pick_target(x):\n    return select_value(x)\n' + '\n'*72
                                        + 'def select_value(x):\n    return x + 1\n')
        self.actions = [{'kind': 'read', 'target': 'part1.py'}, {'kind': 'report'}]
        current = self.until('SYNTHESIS')
        native = discovery.advance
        completed = {}
        def step(*args, **kwargs):
            kwargs['targeted'] = 'questions'
            result = native(*args, **kwargs)
            if result['complete']:
                completed.update(packet=copy.deepcopy(args[2]), result=result, args=args, kwargs=kwargs)
            return result
        with patch.object(discovery, 'advance', side_effect=step):
            for _ in range(7):
                current = self.step(current)
                if completed: break
        self.assertTrue(completed)
        s, sid, packet = self.s, self.meta['active'], completed['packet']
        reads = [r for r in discovery.checkpoint_receipts(s, sid, packet) if r['operation']['kind'] == 'read']
        self.assertEqual([(r['operation']['target'], r['operation']['line']) for r in reads],
                         [('part0.py', 1), ('part1.py', 1), ('part0.py', 75)])
        self.assertEqual(reads[-1]['operation']['actor'], 'host_tool')
        self.assertEqual(completed['result']['checkpoint']['stop_reason'], 'evidence_complete')
        key = completed['result']['checkpoint']['key']
        target = discovery._target_plan(s, sid, discovery._return_key(key))
        self.assertEqual(target['reads'][0]['source_sha256'], sha((self.ws/'part0.py').read_text()))
        # A charged read that returned different source bytes cannot enter the checkpoint.
        stale = copy.deepcopy(reads[-1])
        stale['result']['versions']['part0.py'] = sha('different file contents')
        with patch.object(discovery, '_target_progress', return_value=([stale], [], None)):
            self.assertEqual(discovery._return_receipts(s, sid, None, key), [])
        before, pinned = review_budget.usage(s, sid), s.pinned(sid)
        self.tier = 'high'
        with discovery.machine.scope(packet['discovery_owner']):
            replay = native(*completed['args'], **completed['kwargs'])
        self.assertEqual(replay['checkpoint'], completed['result']['checkpoint'])
        self.assertEqual((review_budget.usage(s, sid), s.pinned(sid)), (before, pinned))
        self.assertTrue(s.audit_valid())

    def test_rejects_then_reads_once_and_recovers_before_checkpoint(self):
        self.prompt = ('Review what the worker in this workspace does when `pick_target` returns. '
                       'Remember project Cedar, ticket CED724. Keep this read only. No network or new dependencies.')
        (self.ws/'part0.py').write_text('def pick_target(x):\n    return select_value(x)\n' + '\n'*72
                                        + 'def select_value(x):\n    return x + 1\n')
        self.actions = [{'kind': 'read', 'target': 'part1.py'}, {'kind': 'report'}]
        self.fault = lambda raw, _: raw.update(unexpected='field') if raw['tool']['kind']=='report' else None
        current = self.until('SYNTHESIS')
        native, finish = discovery.advance, discovery._finish
        def stop_after_read(*args, **kwargs):
            if args[6] == 'proposal_rejected':
                raise KeyboardInterrupt('after page, before checkpoint')
            return finish(*args, **kwargs)
        def step(*args, **kwargs):
            kwargs['targeted'] = 'questions'
            result = native(*args, **kwargs)
            self.captured.append((copy.deepcopy(args[2]), result))
            return result
        with patch.object(discovery, 'advance', side_effect=step):
            with patch.object(discovery, '_finish', side_effect=stop_after_read), self.assertRaises(KeyboardInterrupt):
                for _ in range(8):
                    current = self.step(current)
            sid = self.meta['active']
            before = review_budget.usage(self.s, sid)
            count = len(repo.records(self.s, sid))
            discovery_calls = len(self.calls)
            pinned = self.s.pinned(sid)
            self.s.close()
            self.s = InvocationLedger(self.root/'state.sqlite')
            self.tier = 'high'
            self.assertEqual(review_budget.usage(self.s, sid), before)
            self.step(current)
        end, result = self.captured[-1]
        self.assertEqual(result['checkpoint']['stop_reason'], 'proposal_rejected')
        self.assertEqual(discovery.checkpoint_receipts(self.s, sid, end)[-1]['operation']['line'], 75)
        after = review_budget.usage(self.s, sid)
        self.assertEqual(after['used']['source_bytes'], before['used']['source_bytes'])
        self.assertTrue(all(after['used'][k] >= v for k, v in before['used'].items()))
        self.assertEqual(len(self.calls), discovery_calls)
        self.assertEqual(len(repo.records(self.s, sid)), count)
        self.assertEqual(self.s.pinned(sid), pinned)
        self.assertTrue(self.s.audit_valid())

    def test_missing_return_page_skips_revoked_read_and_exhausted_budget(self):
        self.prompt = ('Review what the worker in this workspace does when `pick_target` returns. '
                       'Remember project Cedar, ticket CED724. Keep this read only. No network or new dependencies.')
        (self.ws/'part0.py').write_text('def pick_target(x):\n    return select_value(x)\n' + '\n'*72
                                        + 'def select_value(x):\n    return x + 1\n')
        self.actions = [{'kind': 'read', 'target': 'part1.py'}, {'kind': 'report'}]
        current = self.until('SYNTHESIS')
        native, try_read = discovery.advance, discovery._page_return
        end = {}
        def decline(*args):
            store, sid = args[:2]
            before = review_budget.usage(store, sid)
            with patch.object(repo, 'execute', side_effect=AssertionError('Unapproved read')) as dispatch:
                with patch.object(discovery.machine, 'permissions', return_value={'read_paths': ['part1.py']}):
                    try_read(*args)
                with patch.object(review_budget, 'decision', return_value={'decision': 'FIN'}):
                    try_read(*args)
                with patch.object(repo, 'usage', return_value={'decision': 'FIN'}):
                    try_read(*args)
                dispatch.assert_not_called()
            self.assertEqual(review_budget.usage(store, sid), before)
        def step(*args, **kwargs):
            kwargs['targeted'] = 'questions'
            result = native(*args, **kwargs)
            if result['complete']:
                end.update(packet=copy.deepcopy(args[2]), result=result)
            return result
        with patch.object(discovery, 'advance', side_effect=step), patch.object(discovery, '_page_return', side_effect=decline) as check:
            for _ in range(7):
                current = self.step(current)
                if end: break
        check.assert_called_once()
        self.assertEqual(end['result']['checkpoint']['stop_reason'], 'evidence_complete')
        rows = discovery.checkpoint_receipts(self.s, self.meta['active'], end['packet'])
        self.assertEqual([(r['operation']['target'], r['operation']['line']) for r in rows], [('part0.py', 1), ('part1.py', 1)])

    def test_single_seed_then_selected_second_file_across_saved_model_switch(self):
        self.prompt = ('Review what the worker in this workspace does when `pick_target` returns. '
                       'Remember project Cedar, ticket CED724. Keep this read only. No network or new dependencies.')
        (self.ws/'part0.py').write_text('from part3 import calculate\n\ndef pick_target(x):\n    return calculate(x)\n')
        (self.ws/'part3.py').write_text('def calculate(x):\n    return x + 1\n')
        self.actions = [{'kind': 'read', 'target': 'part3.py'}, {'kind': 'report'}]
        current = self.until('SYNTHESIS')
        original = discovery.advance
        def questions(*args, **kwargs):
            kwargs['targeted'] = 'questions'  # Model stand-in for the source-only prose flow.
            result = original(*args, **kwargs)
            self.captured.append((copy.deepcopy(args[2]), result))
            return result

        with patch.object(discovery, 'advance', side_effect=questions):
            current = self.step(current)
            sid = self.meta['active']
            key = self.captured[-1][1]['checkpoint']['key']
            plan = discovery._target_plan(self.s, sid, key)
            self.assertEqual(plan['version'], discovery.SYMBOL_PLAN)
            self.assertEqual([('part0.py', 'pick_target')], [(r['path'],r['symbol']) for r in plan['reads']])
            used, pinned = review_budget.usage(self.s, sid), self.s.pinned(sid)
            self.s.close()
            self.s = InvocationLedger(self.root/'state.sqlite')
            self.tier = 'high'
            self.assertEqual((review_budget.usage(self.s, sid), self.s.pinned(sid)), (used, pinned))
            for _ in range(8):
                current = self.step(current)
                if self.captured[-1][1]['complete']:
                    break
        first, wire, _ = self.calls[0]
        self.assertIn('Choose the next file and line', wire['messages'][0]['content'])
        self.assertEqual(first['initial_excerpts'], {})
        self.assertEqual({e['path'] for e in first['evidence']}, {'part0.py'})
        reads = [r for r in repo.records(self.s, sid) if r['operation']['kind'] == 'read']
        self.assertEqual([r['operation']['target'] for r in reads], ['part0.py', 'part3.py'])
        self.assertIsNone(reads[0]['operation'].get('invocation_id'))
        self.assertTrue(reads[1]['operation']['invocation_id'])
        self.assertEqual(self.captured[-1][1]['checkpoint']['stop_reason'], 'evidence_complete')
        self.assertTrue(self.s.audit_valid())
