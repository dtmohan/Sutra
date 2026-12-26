"""Host-planned reads use the normal scoped repository effects on resume."""
import copy
import os
import unittest
from unittest.mock import patch

from context_manager import InvalidUpdate
from invocation_gateway import InvocationLedger
from paging import PageFault
import orchestration as machine
import repository_tools as repo
import review_budget
import review_discovery as discovery
from review_source_targets import select
import test_review_discovery as fixture


class FocusedCallTargets(unittest.TestCase):
    def test_different_questions_select_different_implementations_and_preserve_slots(self):
        from static_analysis import analyze
        sources = {'service.py': """def invoice_total(invoice):
    return sum(invoice)
def tax_total(invoice):
    return invoice * 2
def build_invoice(invoice):
    return invoice_total(invoice) + tax_total(invoice)

def read_upload(upload):
    return bytes(upload)
def encrypt_archive(data):
    return list(data)
def archive_upload(upload):
    return encrypt_archive(read_upload(upload))

def start(event):
    return build_invoice(event) if event else archive_upload(event)
""", 'cli.py': 'VERSION = 12\n'}
        data = {'sources': sources, 'graph': analyze(sources)}
        for request, expected in [('How is invoice tax calculated?', 5),
                                  ('How does upload encryption handle an archive?', 12)]:
            old = select(data, sources, request, version=5)
            new = select(data, sources, request, version=6)
            self.assertEqual([(r['role'], r['path'], r['line']) for r in new],
                             [('requested_implementation', 'service.py', expected), ('entry', 'service.py', 16)])
            self.assertLessEqual(len(new), len(old))
            self.assertTrue(all(r['profile'] in [o['profile'] for o in old] for r in new))
            # The paid map may contain files excluded from the readable catalog.
            restricted = select(data, ['cli.py'], request, version=6)
            self.assertTrue(all(row['path'] == 'cli.py' for row in restricted))
        for request in ('Explain the architecture and what it does.', 'What happens with a pipe?',
                        'Review service.py and describe invoice tax'):
            self.assertEqual(select(data, sources, request, version=6),
                             select(data, sources, request, version=5))
        # Two equally good copies cannot identify a unique implementation.
        sources['other.py'] = sources['service.py']
        ambiguous = {'sources': sources, 'graph': analyze(sources)}
        self.assertEqual(select(ambiguous, sources, 'How is invoice tax calculated?', version=6),
                         select(ambiguous, sources, 'How is invoice tax calculated?', version=5))


class TargetedDiscoveryTests(unittest.TestCase):
    setUp = fixture.DiscoveryToolTests.setUp
    tearDown = fixture.DiscoveryToolTests.tearDown
    step = fixture.DiscoveryToolTests.step
    until = fixture.DiscoveryToolTests.until
    provider = fixture.DiscoveryToolTests.provider

    def oversized_first_target(self):
        readme = '# Project overview\n' + 'A long readme line with project context.\n' * 14000
        (self.ws / 'README.md').write_text(readme)
        (self.ws / 'VALIDATION.md').write_text('# Validation\n\nThe launch path needs a test.\n')
        (self.ws / 'main.py').write_text('def launch():\n    return 42\n\nlaunch()\n')
        for index in range(12):
            (self.ws / f'component{index:02}.py').write_text(f'VALUE = {index}\n')
        current = self.until('SYNTHESIS')
        limit = repo.settings(self.s, self.meta['active'])['review_page_kib'] * 1024
        self.assertGreater(len(readme.encode()), limit)
        return current, len(readme.encode()), limit

    def capture_targeted(self):
        original = discovery.advance

        def capture(*args, **kwargs):
            kwargs['targeted'] = not self.captured
            result = original(*args, **kwargs)
            self.captured.append((copy.deepcopy(args[2]), result))
            return result

        return patch.object(discovery, 'advance', side_effect=capture)

    def test_oversized_first_target_is_skipped_once_and_later_reads_survive_switch(self):
        current, required, limit = self.oversized_first_target()
        sid = self.meta['active']
        target_advance = discovery._advance_targets
        skipped_spending = []

        def track_skip(*args, **kwargs):
            before = review_budget.usage(self.s, sid)
            result = target_advance(*args, **kwargs)
            checkpoint = result['checkpoint']
            if checkpoint.get('skipped_targets') and not checkpoint['receipts']:
                skipped_spending.append((before, review_budget.usage(self.s, sid)))
            return result

        with self.capture_targeted(), patch.object(discovery, '_advance_targets', side_effect=track_skip):
            current = self.step(current)
            _, result = self.captured[-1]
            self.assertFalse(result['complete'])
            [skipped] = result['checkpoint']['skipped_targets']
            self.assertEqual((skipped['path'], skipped['index'], skipped['reason']),
                             ('README.md', 0, 'source_page_limit'))
            self.assertEqual((skipped['required_bytes'], skipped['page_limit_bytes']), (required, limit))
            self.assertEqual(result['checkpoint']['receipts'], [])
            self.assertIsNone(self.s.db.execute(
                'SELECT id FROM repository_ops WHERE request_id=?', (skipped['request_id'],)).fetchone())
            [before, after] = skipped_spending[0]
            self.assertEqual(before, after)
            self.assertTrue(self.s.db.execute(
                'SELECT 1 FROM page_audit WHERE event_hash=?', (skipped['receipt'],)).fetchone())
            self.s.close()
            self.s = InvocationLedger(self.root / 'state.sqlite')
            self.tier = 'high'
            for _ in range(8):
                current = self.step(current)
                if self.captured[-1][1]['complete']:
                    break

        packet, result = self.captured[-1]
        self.assertTrue(result['complete'], current)
        self.assertEqual(len(skipped_spending), 1)
        self.assertEqual(result['checkpoint']['skipped_targets'], [skipped])
        self.assertEqual(result['checkpoint']['key'], skipped['key'])
        self.assertEqual(result['checkpoint']['stop_reason'], 'targeted_sources_with_skips')
        self.assertEqual(self.calls, [])
        self.assertEqual(packet['discovery_coverage']['skipped_targets'], [
            {'path': 'README.md', 'line': 1, 'reason': 'source_page_limit',
             'required_bytes': required, 'page_limit_bytes': limit}])
        files = packet['discovery_coverage']['read_files']
        self.assertIn('main.py', files)
        self.assertIn('VALIDATION.md', files)
        self.assertNotIn('README.md', files)
        receipts = discovery.checkpoint_receipts(self.s, sid, packet)
        self.assertGreaterEqual(len(receipts), 2)
        self.assertTrue(all(row['operation']['request_id'] != skipped['request_id'] for row in receipts))
        self.assertTrue(self.s.audit_valid())

        # A skip proves why no bytes were admitted at the time. It pins no source version.
        (self.ws / 'README.md').write_text('Now small enough for a new discovery plan.\n')
        self.assertEqual(discovery.checkpoint_receipts(self.s, sid, packet), receipts)
        plan = discovery._target_plan(self.s, sid, skipped['key'])
        with machine.scope(packet['discovery_owner']), self.assertRaisesRegex(InvalidUpdate, 'already skipped'):
            repo.execute(self.s, sid, self.ws, self.root, 'read', target='README.md', line=1,
                         request_id=skipped['request_id'], resource_check=False,
                         read_profile=plan['reads'][0]['profile'], host_discovery=skipped['key'])
        changed = copy.deepcopy(packet)
        changed['evidence_discovery']['skipped_targets'][0]['path'] = 'other.md'
        with self.assertRaisesRegex(InvalidUpdate, 'checkpoint changed'):
            discovery.checkpoint_receipts(self.s, sid, changed)

    def test_question_read_follows_seed_and_recovers_across_model_switch(self):
        self.actions = [{'kind': 'read', 'target': 'part3.py'}, {'kind': 'report'}]
        current = self.until('SYNTHESIS')
        sid = self.meta['active']
        original = discovery.advance
        def questions(*args, **kwargs):
            kwargs['targeted'] = 'questions'
            result = original(*args, **kwargs)
            self.captured.append((copy.deepcopy(args[2]), result))
            return result
        with patch.object(discovery, 'advance', side_effect=questions):
            for _ in range(12):
                current = self.step(current)
                _, result = self.captured[-1]
                if len(self.calls) == 1:
                    before = result['checkpoint']
                    break
            self.assertEqual(len(self.calls), 1, result)
            self.assertTrue(before['receipts'])
            seed_paths = {e['path'] for e in self.calls[0]['evidence']}
            self.assertTrue(seed_paths)
            self.s.close()
            self.s = InvocationLedger(self.root / 'state.sqlite')
            self.tier = 'high'
            for _ in range(8):
                current = self.step(current)
                packet, result = self.captured[-1]
                if result['complete']:
                    break
        self.assertEqual([p['discovery_question_version'] for p in self.calls], [1, 1])
        self.assertEqual(discovery._target_plan(self.s, sid, before['key'])['version'], 5)
        self.assertEqual(result['checkpoint']['stop_reason'], 'evidence_complete')
        self.assertEqual(before['key'], result['checkpoint']['key'])
        self.assertEqual(before['receipts'], result['checkpoint']['receipts'])
        records = discovery.checkpoint_receipts(self.s, sid, packet)
        self.assertEqual([r['operation']['target'] for r in records if r['operation'].get('invocation_id')], ['part3.py'])
        self.assertEqual(self.calls[0]['contract'], self.calls[1]['contract'])
        self.assertTrue(self.s.audit_valid())

    def test_question_checkpoint_keeps_oversized_skips_when_report_budget_is_protected(self):
        current, required, limit = self.oversized_first_target()
        sid = self.meta['active']
        original = discovery.advance
        def questions(*args, **kwargs):
            kwargs['targeted'] = 'questions'
            result = original(*args, **kwargs)
            self.captured.append((copy.deepcopy(args[2]), result))
            return result
        original_gates = machine.gates
        def limited(store, owner, cost, *args, **kwargs):
            frames = original_gates(store, owner, cost, *args, **kwargs)
            if cost == {'calls': 7, 'operations': 1}:
                frames.append({'decision': 'FIN', 'limiting_dimension': 'calls'})
            return frames
        with patch.object(discovery, 'advance', side_effect=questions), patch.object(machine, 'gates', side_effect=limited):
            for _ in range(12):
                current = self.step(current)
                packet, result = self.captured[-1]
                if result['complete']:
                    break
        self.assertEqual(result['checkpoint']['stop_reason'], 'question_report_holdback')
        [skip] = result['checkpoint']['skipped_targets']
        self.assertEqual((skip['path'], skip['required_bytes'], skip['page_limit_bytes']), ('README.md', required, limit))
        self.assertEqual(self.calls, [])
        self.assertTrue(discovery.checkpoint_receipts(self.s, sid, packet))
        self.assertIn('VALIDATION.md', result['followups'])
        self.assertTrue(self.s.audit_valid())

    def check_output_repair(self, preference, measured=2048, switch=False):
        from local_model import OutputLimitExceeded
        from invocation_gateway import consume_dispatch
        from reasoning_policy import check_provider
        import architecture_role
        self.actions = [{'kind': 'report'}]
        frontier = self.until('SYNTHESIS')
        sid = self.meta['active']
        original_provider, original_step = self.provider, discovery.advance
        attempts = []
        def provider(stage):
            model = original_provider(stage)
            if stage != 'synthesis':
                return model
            worker = model.discovery_provider
            worker.context_metadata = {'thinking': {'values': [True], 'default': True}}
            normal = worker.call
            def timeout_once(cid, system, packet, schema):
                attempts.append(copy.deepcopy(packet))
                if len(attempts) == 1:
                    consume_dispatch(cid, worker.model, system, packet, schema)
                    error = OutputLimitExceeded('Fixture exhausted its output allowance')
                    error.call_record = {'call_id': cid, 'ok': False,
                                         'response': {'eval_count': measured, 'prompt_eval_count': 412}}
                    raise error
                repair = packet.get('discovery_reasoning_repair')
                if repair:
                    forged = copy.deepcopy(packet)
                    forged['discovery_reasoning_repair']['receipt'] = '0' * 64
                    with self.assertRaisesRegex(InvalidUpdate, 'own measured output-limit'):
                        architecture_role.request_check(self.s, sid, forged)
                    forged['discovery_reasoning_repair']['model'] = 'other-model'
                    with self.assertRaisesRegex(InvalidUpdate, 'another model'):
                        check_provider(worker, forged)
                return normal(cid, system, packet, schema)
            worker.call = timeout_once
            return model
        def questions(*args, **kwargs):
            kwargs['targeted'] = 'questions'
            return original_step(*args, **kwargs)
        self.provider = provider
        with patch.dict(os.environ, SUTRA_THINKING=preference), patch.object(discovery, 'advance', side_effect=questions):
            for _ in range(10):
                frontier = self.step(frontier)
                if len(attempts) == 1:
                    spent = review_budget.usage(self.s, sid)
                    self.s.close()
                    self.s = InvocationLedger(self.root / 'state.sqlite')
                    if switch:
                        self.tier = 'high'
                if len(attempts) >= 2:
                    break
        first, retry = attempts
        lowered = preference == 'adaptive' and measured == 2048 and not switch
        self.assertEqual(first['reasoning']['requested'], True)
        self.assertEqual(retry['reasoning']['requested'], not lowered)
        self.assertEqual('discovery_reasoning_repair' in retry, lowered)
        self.assertEqual(first['contract'], retry['contract'])
        self.assertEqual(first['evidence'], retry['evidence'])
        self.assertEqual(first['memory_budget']['response_reserve'], retry['memory_budget']['response_reserve'])
        final = review_budget.usage(self.s, sid)
        self.assertEqual(spent['limits'], final['limits'])
        self.assertEqual(final['used']['calls'], spent['used']['calls'] + 1)
        self.assertGreater(final['used']['tokens'], spent['used']['tokens'])

    def test_measured_question_output_limit_lowers_adaptive_on_existing_retry(self):
        self.check_output_repair('adaptive')

    def test_explicit_on_stays_on_after_output_limit(self):
        self.check_output_repair('on')

    def test_unmeasured_limit_leaves_adaptive_unchanged(self):
        self.check_output_repair('adaptive', measured=None)

    def test_different_model_does_not_inherit_effort_repair(self):
        self.check_output_repair('adaptive', switch=True)

    def test_entry_seed_and_same_file_callee_do_not_include_neighboring_handler(self):
        sources = {'app.ts': 'function mount(app: Express) {\n'
                   'app.post("/chart", (req, res) => { compute(req.body); });\n'
                   'app.get("/unrelated", (req, res) => { scanEverything(); });\n}\n' + '\n' * 20
                   + 'function compute(input) { if (cached(input)) return stored; return calculate(input); }',
                   'lib.ts': 'export const helper = 1;'}
        nodes = [{'id': 'root', 'name': '<module>', 'path': 'app.ts', 'line': 1},
                 {'id': 'handler', 'name': '<anonymous@2>', 'path': 'app.ts', 'line': 2},
                 {'id': 'compute', 'name': 'compute', 'path': 'app.ts', 'line': 25}]
        def call(line, source, expression, target=None):
            return {'id': expression, 'line': line, 'source': source, 'path': 'app.ts', 'expression': expression,
                    'target': target, 'text': sources['app.ts'].splitlines()[line - 1]}
        graph = {'nodes': nodes, 'calls': [call(2, 'root', 'app.post'), call(2, 'handler', 'compute', 'compute'),
                                           call(3, 'root', 'app.get')]}
        data = {'sources': sources, 'graph': graph}
        targets = select(data, list(sources), 'Review this codebase', version=5)
        entry = next(t for t in targets if t['role'] == 'entry')
        impl = next(t for t in targets if t['role'] == 'handler_callee')
        self.assertEqual((entry['path'], entry['line'], entry['profile']['max_lines']), ('app.ts', 2, 1))
        self.assertEqual((impl['path'], impl['line']), ('app.ts', 25))
        from review_source_targets import visible_call_targets
        visible = [{'path': 'app.ts', 'line': 2, 'text': sources['app.ts'].splitlines()[1]}]
        self.assertEqual([r['name'] for r in visible_call_targets(data, visible, list(sources))], ['compute'])
        self.assertEqual(visible_call_targets(data, visible, ['lib.ts']), [])

    def test_legacy_oversized_target_checkpoints_keep_original_stop_semantics(self):
        current, _, _ = self.oversized_first_target()
        sid = self.meta['active']
        with self.capture_targeted():
            with patch.object(discovery, 'TARGET_PLAN_VERSION', 1):
                current = self.step(current)
            original, result = self.captured[-1]
            checkpoint = result['checkpoint']
            self.assertTrue(checkpoint['complete'])
            self.assertEqual(checkpoint['stop_reason'], 'targeted_source_limit')
            self.assertNotIn('skipped_targets', checkpoint)
            self.assertEqual(discovery._target_plan(self.s, sid, checkpoint['key'])['version'], 1)
            self.s.close()
            self.s = InvocationLedger(self.root / 'state.sqlite')
            current = self.step(current)
        replayed, result = self.captured[-1]
        self.assertEqual(result['checkpoint'], checkpoint)
        self.assertEqual(discovery.checkpoint_receipts(self.s, sid, original), [])
        self.assertEqual(discovery.checkpoint_receipts(self.s, sid, replayed), [])
        self.assertEqual(self.calls, [])

    def test_targeted_reads_persist_after_reload_and_model_switch(self):
        (self.ws / 'README.md').write_text('Project purpose and audience.\n')
        (self.ws / 'VALIDATION.md').write_text('Known validation gap.\n')
        body = 'def launch():\n    return 42\n' + '# long source comment\n' * 3300 + 'launch()\n'
        (self.ws / 'main.py').write_text(body)
        self.assertGreater(len(body.encode()), repo.MAX_FILE)
        current = self.until('SYNTHESIS')
        original = discovery.advance

        def capture(*args, **kwargs):
            kwargs['targeted'] = not self.captured
            result = original(*args, **kwargs)
            self.captured.append((copy.deepcopy(args[2]), result))
            return result

        with patch.object(discovery, 'advance', side_effect=capture):
            current = self.step(current)
            first, result = self.captured[0]
            self.assertFalse(result['complete'])
            key = result['checkpoint']['key']
            first_receipt = result['checkpoint']['receipts'][0]
            sid = self.meta['active']
            plan = discovery._target_plan(self.s, sid, key)
            with machine.scope(first['discovery_owner']):
                with self.assertRaisesRegex(InvalidUpdate, 'differs from its host plan'):
                    repo.execute(self.s, sid, self.ws, self.root, 'read', target='README.md', line=2,
                                 request_id='uncommitted-host-request', resource_check=False,
                                 read_profile=plan['reads'][0]['profile'], host_discovery=key)
            self.s.close()
            self.s = InvocationLedger(self.root / 'state.sqlite')
            self.tier = 'high'
            for _ in range(8):
                current = self.step(current)
                if self.captured[-1][1]['complete']:
                    break
        packet, result = self.captured[-1]
        self.assertTrue(result['complete'], current)
        self.assertEqual(self.calls, [])
        self.assertEqual(result['checkpoint']['key'], key)
        receipts = discovery.checkpoint_receipts(self.s, sid, packet)
        self.assertEqual(first_receipt, receipts[0]['id'])
        self.assertEqual(len(receipts), len(set(result['checkpoint']['receipts'])))
        self.assertIn('VALIDATION.md', packet['discovery_coverage']['read_files'])
        self.assertIn('README.md', packet['discovery_coverage']['read_files'])
        main_reads = [r for r in receipts if r['operation']['target'] == 'main.py']
        self.assertTrue(main_reads)
        self.assertTrue(all(r['operation']['actor'] == 'host_tool' for r in receipts))
        self.assertTrue(all(r['operation']['task_cost']['source_bytes'] == len(body.encode()) for r in main_reads))
        self.assertTrue(any('launch()' in e['text'] and e['line'] > 3000
                            for r in main_reads for e in r['result']['excerpts']))
        (self.ws / 'README.md').write_text('Changed after the committed read.\n')
        with self.assertRaisesRegex(PageFault, 'Discovery source changed: README.md'):
            discovery.checkpoint_receipts(self.s, sid, packet)

    def test_selects_boot_callback_and_validation_in_scope(self):
        nodes = [{'id': 'root', 'name': '<module>', 'path': 'index.html', 'line': 1},
                 {'id': 'loop', 'name': 'frame', 'path': 'index.html', 'line': 70},
                 {'id': 'event', 'name': '<anonymous@110>', 'path': 'index.html', 'line': 110},
                 {'id': 'render', 'name': 'render', 'path': 'index.html', 'line': 12}]
        calls = [{'id': 'boot', 'source': 'root', 'target': None, 'line': 150,
                  'path': 'index.html', 'expression': 'requestAnimationFrame', 'text': 'requestAnimationFrame(frame)'},
                 {'id': 'hook', 'source': 'root', 'target': None, 'line': 110, 'path': 'index.html',
                  'expression': 'onChange.addEventListener', 'text': 'onChange.addEventListener("change", () => render())'},
                 {'id': 'draw', 'source': 'event', 'target': 'render', 'line': 111, 'path': 'index.html',
                  'expression': 'render', 'text': 'render()'}]
        data = {'sources': {'index.html': '', 'outside.py': ''}, 'graph': {'nodes': nodes, 'calls': calls}}
        plan = select(data, ['index.html', 'README.md', 'VALIDATION.md'], 'Review architecture and suggest next steps')
        self.assertEqual([(p['role'], p['path'], p['line']) for p in plan], [
            ('purpose', 'README.md', 1), ('entry', 'index.html', 142),
            ('implementation', 'index.html', 70), ('validation', 'VALIDATION.md', 1),
            ('event_path', 'index.html', 110)])

    def test_registered_request_boundary_uses_actual_calls_and_handler_links(self):
        import review_context as context
        sources = {
            'ui/app.ts': 'const cache = new Map();\ncache.get("/lookup", namedHandler);\nfetch("/lookup");',
            'api/client.ts': 'import axios from "axios";\naxios.post("/query", payload);',
            'api/router.ts': 'function mount(receiver: Express) {\n'
                             'receiver.post("/first", (req, res) => { audit(); });\n'
                             'receiver.get("/b", (req, res) => { evaluate(); });\n}',
            'core/unit.ts': '// Spectroscopy rules.\nexport function evaluate() { return 1; }',
            'outside.ts': 'const api = express();\napi.get("/private", handle);',
        }
        paths = set(sources) - {'outside.ts'}
        calls, nodes = [], []
        def site(path, line, name, source='root', target=None):
            calls.append({'id': str(len(calls)), 'path': path, 'line': line, 'expression': name,
                          'source': source, 'target': target, 'text': sources[path].splitlines()[line - 1]})
        for path in sources:
            nodes.append({'path': path, 'id': path, 'name': '<module>', 'line': 1})
        for line in (2, 3):
            nodes.append({'path': 'api/router.ts', 'id': str(line),
                          'name': '<anonymous@' + str(line) + '>', 'line': line})
        nodes.append({'path': 'core/unit.ts', 'id': 'eval', 'name': 'evaluate', 'line': 2})
        site('ui/app.ts', 2, 'cache.get')
        site('ui/app.ts', 3, 'fetch')
        site('api/client.ts', 2, 'axios.post')
        site('outside.ts', 2, 'api.get')
        site('api/router.ts', 2, 'receiver.post')
        site('api/router.ts', 3, 'receiver.get')
        site('api/router.ts', 3, 'evaluate', '3', 'eval')
        graph = {'nodes': nodes, 'calls': calls}
        prompt = 'Review this spectroscopy application'
        profile = context.MappedFocus(prompt)
        profile.observe(sources, graph)
        self.assertEqual(context.mapped_source_order(paths, profile, prompt)[:2], ['core/unit.ts', 'api/router.ts'])
        observed = context.registered_boundaries({p: sources[p] for p in paths}, graph)
        self.assertEqual([(row[0]['path'], row[0]['line']) for row in observed],
                         [('api/router.ts', 2), ('api/router.ts', 3)])
        targets = select({'sources': sources, 'graph': graph}, paths, prompt)
        # One read can cover both the entry and its call into the requested
        # domain. Their discovery target must address the registered handler.
        self.assertIn(('entry', 'api/router.ts', 3), [(r['role'], r['path'], r['line']) for r in targets])
        self.assertLessEqual(len(targets), 5)
        self.assertNotIn('outside.ts', [t['path'] for t in targets])
        focused = context.MappedFocus('Review only ui/app.ts')
        focused.observe(sources, graph)
        self.assertEqual(context.mapped_source_order(paths, focused, 'Review only ui/app.ts')[0], 'ui/app.ts')

    def test_named_subsystem_and_its_caller_beat_an_unrelated_boot_hook(self):
        paths = ['ui/main.ts', 'service/jobs.ts', 'lib/ledger.py', 'private/ledger.py']
        nodes = [
            {'id': 'root', 'name': '<module>', 'path': paths[0], 'line': 1},
            {'id': 'dispatch', 'name': 'process', 'path': paths[1], 'line': 30},
            {'id': 'settle', 'name': 'ledger.settle', 'path': paths[2], 'line': 91},
            {'id': 'hidden', 'name': 'ledger.settle', 'path': paths[3], 'line': 16},
        ]
        calls = [
            {'id': 'boot', 'source': 'root', 'target': None, 'line': 27,
             'path': paths[0], 'expression': 'listen', 'text': 'listen()'},
            {'id': 'effect', 'source': 'dispatch', 'target': 'settle', 'line': 47,
             'path': paths[1], 'expression': 'ledger.settle', 'text': 'ledger.settle(job)'},
            {'id': 'ungranted', 'source': 'hidden', 'target': 'settle', 'line': 17,
             'path': paths[3], 'expression': 'ledger.settle', 'text': 'ledger.settle(job)'},
        ]
        data = {'sources': dict.fromkeys(paths, ''), 'graph': {'nodes': nodes, 'calls': calls}}
        prompt = 'Review how ledger.settle processes a job'
        targets = select(data, paths[:3], prompt)
        by_role = {r['role']: (r['path'], r['line']) for r in targets}
        self.assertEqual(by_role['requested_implementation'], (paths[2], 91))
        self.assertEqual(by_role['dependency'], (paths[1], 47))
        self.assertNotIn(paths[3], [row['path'] for row in targets])
        self.assertLessEqual(len(targets), 5)
        self.assertNotIn('requested_implementation', {
            row['role'] for row in select(data, paths[:3], prompt, version=2)})
