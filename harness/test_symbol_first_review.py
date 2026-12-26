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
