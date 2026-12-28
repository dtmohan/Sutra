"""Section evidence preserves earlier scoped reads across disjoint windows."""
import json
import copy
import unittest
from unittest.mock import patch

from paging import Budget, PageFault
from context_manager import InvalidUpdate
from invocation_gateway import InvocationLedger
import review_budget
import review_discovery
import section_synthesis
import test_review_discovery as fixture


class SectionDiscoveryEvidenceTests(unittest.TestCase):
    setUp = fixture.DiscoveryToolTests.setUp
    tearDown = fixture.DiscoveryToolTests.tearDown
    provider = fixture.DiscoveryToolTests.provider
    step = fixture.DiscoveryToolTests.step
    until = fixture.DiscoveryToolTests.until
    discover = fixture.DiscoveryToolTests.discover

    def test_accepted_question_follows_its_read_across_reload_into_flow_writer(self):
        (self.ws / 'part0.py').write_text(
            "def launch():\n    return enrich(2)\n" + "\n" * 80
            + "def enrich(value):\n    return value*3\n\nlaunch()\n")
        self.actions = [{'kind': 'read', 'target': 'part0.py', 'line': 83}, {'kind': 'report'}]
        current = self.until('SYNTHESIS')
        advance = review_discovery.advance
        def questions(*args, **kwargs):
            kwargs['targeted'] = 'questions'
            result = advance(*args, **kwargs)
            self.captured.append((copy.deepcopy(args[2]), result))
            return result
        with patch.object(review_discovery, 'advance', side_effect=questions):
            for _ in range(12):
                current = self.step(current)
                source, result = self.captured[-1]
                if result['complete']:
                    break
                if len(self.calls) == 1 and self.tier == 'low':
                    self.s.close()
                    self.s = InvocationLedger(self.root / 'state.sqlite')
                    self.tier = 'high'
        self.assertEqual(result['checkpoint']['stop_reason'], 'evidence_complete')
        sid = self.meta['active']
        before = review_budget.usage(self.s, sid)
        source = dict(source, excerpts={})
        evidence = section_synthesis._inventory(self.s, sid, 'writer', source, 12)
        links = section_synthesis._question_links(evidence)
        [link] = links
        self.assertEqual(link['symbol'], 'enrich')
        self.assertIn('caller and callee', link['question'])
        self.assertIn('return enrich(2)', evidence[link['caller']]['text'])
        self.assertIn('return value*3', evidence[link['callee']]['text'])
        groups = [section_synthesis._rank_prose(evidence, i, source['request'], version=12) for i in range(3)]
        plan = {'version': 12, 'draft_mode': 'sectioned', 'sections': groups, 'question_links': links}
        packet = section_synthesis._packet(source, evidence, plan, 1, 'section_writer', 0,
                                           vars(Budget(16384, 1536, 256)))
        view = json.loads(section_synthesis.messages('section_writer', packet)[1]['content'])
        self.assertEqual(view['question_links'], links)
        self.assertEqual(groups[1][:2], [link['caller'], link['callee']])
        self.assertTrue({link['caller'], link['callee']} <= view['evidence'].keys())
        self.assertLessEqual(len(view['evidence']), 4)
        self.assertFalse(section_synthesis._question_links(
            section_synthesis._inventory(self.s, sid, 'writer', source, 11)))
        records = review_discovery.checkpoint_receipts(self.s, sid, source, include_questions=True)
        [followup] = [record for record in records if 'question_read' in record]
        followup['question_read']['target_sha256'] = '0' * 64
        with patch('review_discovery.checkpoint_receipts', return_value=records):
            self.assertFalse(section_synthesis._question_links(
                section_synthesis._inventory(self.s, sid, 'writer', source, 12)))
        records = review_discovery.checkpoint_receipts(
            self.s, sid, source, include_questions=True, include_call_targets=True)
        with patch('review_discovery.checkpoint_receipts', return_value=records):
            mapped = section_synthesis._inventory(self.s, sid, 'writer', source, 14)
            returns = section_synthesis._return_sources(mapped, groups[1])
            self.assertEqual([row['symbol'] for row in returns], ['enrich'])
            for record in records:
                for address in record.get('mapped_calls', ()):
                    address['target_sha256'] = '0' * 64
            mismatched = section_synthesis._inventory(self.s, sid, 'writer', source, 14)
            self.assertEqual(section_synthesis._return_sources(mismatched, groups[1]), [])
        self.assertEqual(before, review_budget.usage(self.s, sid))
        self.assertTrue(self.s.audit_valid())

    def test_flow_section_recalls_earlier_implementation_from_same_file(self):
        source = self.ws / 'part0.py'
        source.write_text(
            'def request_loop(request):\n'
            '    response = dispatch_request(request)\n'
            '    update_controls(response)\n'
            '    render_frame(response)\n'
            '    return response\n'
            + '\n' * 35
            + 'CONFIG_VERSION = 724\n'
        )
        self.actions = [
            {'kind': 'read', 'target': 'part0.py', 'line': 1},
            {'kind': 'read', 'target': 'part0.py', 'line': 41},
            {'kind': 'search', 'query': 'render_frame'},
            {'kind': 'clarify'},
        ]
        _, packet = self.discover()
        packet = dict(packet, excerpts={})
        sid = self.meta['active']
        before = review_budget.usage(self.s, sid)
        self.assertNotIn('def request_loop', review_discovery.load(self.s, sid, packet)['part0.py']['text'])
        evidence = section_synthesis._inventory(self.s, sid, 'writer', packet, 2)
        discovered = [item for item in evidence.values() if item.get('kind') == 'discovery_read']
        [earlier] = [item for item in discovered if 'def request_loop' in item['text']]
        self.assertEqual((earlier['path'], earlier['start_line']), ('part0.py', 1))
        self.assertTrue(any('CONFIG_VERSION = 724' in item['text'] for item in discovered))
        flow = section_synthesis._rank_section(evidence, 1, packet['request'])
        self.assertIn(earlier, [evidence[eid] for eid in flow])
        self.assertEqual(review_budget.usage(self.s, sid), before)
        self.assertFalse(any(item.get('kind') == 'discovery_read' for item in
                             section_synthesis._inventory(self.s, sid, 'writer', packet, 1).values()))
        source.write_text(source.read_text().replace('724', '725'))
        with self.assertRaises((PageFault, InvalidUpdate)):
            review_discovery.load(self.s, sid, packet)


class ProseEvidenceRankingTests(unittest.TestCase):
    def test_read_attribution_needs_an_unambiguous_caller_and_question(self):
        address = {'caller_path': 'c.py', 'caller_line': 1, 'path': 'f.py', 'line': 4, 'name': 'fetch'}
        packet = {'discovery_question_version': 1, 'visible_call_targets': [address],
                  'evidence': [{'path': 'c.py', 'id': 'p', 'line': 1, 'text': 'a = fetch()\nb = fetch()'}]}
        proposal = {'tool': {'kind': 'read', 'target': 'f.py', 'line': 4},
                    'remaining': ['How is the key built?', 'When does fetch run?']}
        self.assertEqual(review_discovery._question_read(packet, proposal)['question'], 'When does fetch run?')
        self.assertIsNone(review_discovery._question_read(packet, dict(proposal, remaining=['Why?', 'Which?'])))
        self.assertIsNone(review_discovery._question_read(packet, dict(proposal, remaining=['fetch?', 'fetch why?'])))
        packet['visible_call_targets'].append(dict(address, caller_line=2))
        self.assertIsNone(review_discovery._question_read(packet, proposal))

    def test_pair_too_large_skips_both_ends_and_keeps_independent_evidence(self):
        evidence = {eid: {'path': eid + '.ts', 'start_line': 1, 'text': text}
                    for eid, text in [('caller', 'return process();'), ('callee', 'long line\n' * 1500),
                                      ('unrelated', 'return 7;')]}
        link = {'question': 'What runs?', 'caller': 'caller', 'callee': 'callee', 'symbol': 'process'}
        source = {'contract': {'constraints': {}}, 'workspace': '/workspace', 'request': 'Review this program.'}
        plan = {'version': 12, 'draft_mode': 'sectioned', 'sections': [list(evidence)] * 3,
                'question_links': [link]}
        packet = section_synthesis._packet(source, evidence, plan, 1, 'section_writer', 0,
                                           vars(Budget(6000, 1536, 256)))
        self.assertEqual(list(packet['evidence']), ['unrelated'])
        self.assertNotIn('question_links', packet)
        self.assertEqual(plan['sections'][1], list(evidence))
    def test_earned_purpose_and_event_paths_survive_lexical_ranking(self):
        def span(path, line, text, target_role):
            return {'path': path, 'text': text, 'kind': 'discovery_read',
                    'start_line': line, 'end_line': line + len(text.splitlines()) - 1,
                    'target_role': target_role}

        evidence = {
            'intro': span('README.md', 1, '# Watch demo\n\nA browser simulation for planetary phase.', 'purpose'),
            'theory': span('README.md', 60, '## The core argument\n\nPosition and interference answer distinct questions.', 'purpose'),
            'manual': span('README.md', 24, '## Controls\n\nPress the request button to trigger an animation.', 'purpose'),
            'boot': span('watch.html', 240, 'installListeners();\nrequestAnimationFrame(loop);', 'entry'),
            'loop': span('watch.html', 100, 'function loop(ts) {\n  updateFrame(ts);\n}', 'implementation'),
            'event': span('watch.html', 200, 'button.addEventListener("click", () => {\n  const days = readBirthDate();', 'event_path'),
            'event-effect': span('watch.html', 202, '  showPhase(calculatePhase(days));\n});', 'event_path'),
            'validation': span('VALIDATION.md', 1, '# Validation\nThe date guard needs a boundary case.', 'validation'),
        }
        for line in range(110, 170, 8):
            evidence[f'controls-{line}'] = span(
                'watch.html', line, 'function requestUpdate() {\n  dispatch(renderLoop(event));\n'
                '  requestAnimationFrame(updateControl);\n}', 'implementation')
        request = 'Review the architecture and request flow and give practical next steps.'
        overview, flow, assessment = (section_synthesis._rank_prose(evidence, i, request) for i in range(3))
        self.assertTrue({'intro', 'theory'} <= set(overview))
        self.assertEqual(flow, ['boot', 'loop', 'event', 'event-effect'])
        self.assertIn('validation', assessment)
        for i, ranked in enumerate((overview, flow, assessment)):
            self.assertEqual(len(ranked), len(set(ranked)))
            self.assertEqual(ranked, section_synthesis._rank_prose(dict(reversed(tuple(evidence.items()))), i, request))

    def test_subsystem_receipts_stay_in_each_section_without_changing_saved_plans(self):
        def span(path, role, body):
            return {'path': path, 'start_line': 1, 'end_line': 3,
                    'target_role': role, 'kind': 'discovery_read', 'text': body}
        evidence = {
            'entry': span('client/App.tsx', 'entry', 'function render() {\n  return loadUI();\n}'),
            'ui': span('client/ui.ts', 'implementation', 'function render() {\n  return startFrame();\n}'),
            'boot': span('client/start.ts', 'event_path', 'function main() {\n  return render();\n}'),
            'core': span('core/basis.ts', 'requested_implementation',
                         'function calculateBasis(t) {\n  return solve(t);\n}'),
            'dep': span('core/solver.ts', 'dependency', 'function solve(t) {\n  return evaluate(t);\n}'),
            'readme': span('README.md', 'purpose', '# Example\n\nAn application.'),
        }
        request = 'Review the app code base with a focus on its engine.'
        for index in range(3):
            for table in (evidence, dict(reversed(list(evidence.items())))):
                self.assertEqual(section_synthesis._rank_prose(table, index, request)[0], 'core')
        flow = section_synthesis._rank_prose(evidence, 1, request)
        self.assertEqual(flow[:2], ['core', 'dep'])
        plan = {'version': section_synthesis.SHARED_PROSE_VERSION, 'draft_mode': 'sectioned',
                'sections': [flow] * 3}
        source = {'contract': {'constraints': {}}, 'request': request, 'workspace': '/workspace'}
        packet = section_synthesis._packet(source, evidence, plan, 1, 'section_writer', 0,
                                           vars(Budget(8192, 1536, 256)))
        view = json.loads(section_synthesis.messages('section_writer', packet)[1]['content'])
        self.assertIn('selected_for', view['evidence']['core'])
        self.assertEqual(view['evidence']['core']['text'], evidence['core']['text'])
        self.assertNotIn('selected_for', view['evidence']['entry'])
        self.assertEqual(section_synthesis._rank_prose(evidence, 1, request, version=5)[:3],
                         ['entry', 'ui', 'boot'])

    def test_section_evidence_addresses_purpose_flow_and_a_measurable_boundary(self):
        def span(path, start, text, role=None):
            return dict(path=path, start_line=start, end_line=start + len(text.splitlines()) - 1,
                        text=text, target_role=role)
        evidence = {
            'impl': span('engine/core.ts', 4, 'export function measure(x) {\n  return normalize(x);\n}',
                         'requested_implementation'),
            'caller': span('app/start.ts', 3, 'const v = measure(raw);\nshow(v);', 'dependency'),
            'angle': span('engine/units.ts', 10, 'function normalize(x) {\n  return x % 360;\n}'),
            'unrelated': span('ui/log.ts', 1, 'function log(x) {\n  return console.log(x);\n}'),
            'guard': span('engine/core.ts', 28, 'if (!samples.length) throw Empty();\nreturn samples[0];'),
        }
        modules = [{'path': 'engine/core.ts', 'imports': ['./units']},
                   {'path': 'app/start.ts', 'imports': ['../engine/core']},
                   {'path': 'ui/form.ts', 'imports': ['./log']},
                   {'path': 'ui/buttons.ts', 'imports': ['./log']}]
        def pick(section, units=evidence):
            return section_synthesis._rank_prose(units, section, 'Review the measurement engine.', modules=modules)
        self.assertEqual(pick(0)[:2], ['impl', 'angle'])
        self.assertEqual(pick(1)[:2], ['caller', 'impl'])
        self.assertEqual(pick(2)[0], 'guard')
        for section in range(3):
            self.assertEqual(pick(section, {'impl': evidence['impl']}), ['impl'])

    def test_new_writer_and_reviewer_keep_acronyms_bound_to_the_cited_text(self):
        evidence = {'source0': {'path': 'kernel.ts', 'text': 'const flag = ABC;', 'start_line': 1}}
        for version in (6, 7):
            packet = {'section_version': version, 'section_mode': 'sectioned', 'attempt': 0,
                      'section_index': 1, 'section_sources': [['source0']] * 3, 'evidence': evidence,
                      'request': 'Explain it.', 'requirements': {}, 'pinned': [],
                      'claim': {'sentences': [{'text': 'It uses ABC.', 'sources': ['source0']}]}}
            writer, view = section_synthesis.messages('section_writer', packet)
            reviewer, _ = section_synthesis.messages('section_reviewer', packet)
            if version == 7:
                self.assertIn('Expand an acronym only', writer['content'])
                self.assertIn('acronym expansion', reviewer['content'])
                self.assertIn('Reserve recommendations for the assessment', writer['content'])
                self.assertIn('concrete call', json.loads(view['content'])['outline']['1']['focus'])
            else:
                self.assertNotIn('acronym', writer['content'])
                self.assertNotIn('acronym', reviewer['content'])

    def test_new_section_packing_skips_an_oversize_middle_window(self):
        evidence = {eid: {'path': eid + '.py', 'start_line': 1, 'text': body}
                    for eid, body in [('core', 'def compute(): return 1'),
                                      ('big', 'long line\n' * 1400), ('dependency', 'def dep(): return 2')]}
        groups = [list(evidence)] * 3
        source = {'contract': {'constraints': {}}, 'request': 'Review the engine.', 'workspace': '/workspace'}
        for version, expected in ((5, ['core']), (section_synthesis.SHARED_PROSE_VERSION, ['core', 'dependency'])):
            with self.subTest(version=version):
                plan = {'version': version, 'draft_mode': 'sectioned', 'sections': groups}
                packet = section_synthesis._packet(source, evidence, plan, 0, 'section_writer', 0,
                                                   vars(Budget(6000, 1536, 256)))
                self.assertEqual(packet['section_sources'][0], expected)
                self.assertEqual(packet['evidence'], {eid: evidence[eid] for eid in expected})
                self.assertEqual(groups[0], list(evidence))

    def test_sectioned_writer_only_drops_unfitted_whole_source_windows(self):
        evidence = {eid: {'path': eid + '.py', 'start_line': 1,
                          'text': 'def step():\n    return "départ"\n' * 38}
                    for eid in ('entry', 'handler', 'result')}
        source = {'contract': {'constraints': {}}, 'request': 'Explain this application.',
                  'workspace': '/workspace'}
        groups = [list(evidence)] * 3
        plan = {'version': section_synthesis.SHARED_PROSE_VERSION, 'draft_mode': 'sectioned',
                'sections': groups}
        budget = Budget(6000, 1536, 256)
        role = 'section_writer'
        packet = section_synthesis._packet(source, evidence, plan, 0, role, 0, vars(budget))
        supplied = packet['section_sources'][0]
        self.assertTrue(0 < len(supplied) < len(evidence))
        self.assertEqual(supplied, list(evidence)[:len(supplied)])
        self.assertEqual(plan['sections'][0], list(evidence))
        self.assertEqual(packet['evidence'], {eid: evidence[eid] for eid in supplied})
        budget.check(section_synthesis.system(role), packet, section_synthesis.schema(role, packet))

    def test_sectioned_verifier_counts_unicode_without_changing_cited_text(self):
        from model_packet import build, descriptor

        role = 'section_reviewer'
        excerpt = '// ──────────────────────\nconst label = "départ";'
        packet = {'section_role': role, 'section_version': section_synthesis.SHARED_PROSE_VERSION,
                  'section_mode': 'sectioned', 'attempt': 0,
                  'claim': {'sentences': [{'text': 'The label is départ.', 'sources': ['signed-source-id']}]},
                  'evidence': {'signed-source-id': {'path': 'entry.js', 'start_line': 12, 'text': excerpt}}}
        wire = build(section_synthesis.system(role), packet, section_synthesis.schema(role, packet))
        view = json.loads(wire['messages'][-1]['content'])
        self.assertEqual(view['evidence'], {'0': excerpt})
        self.assertEqual(view['sentences']['0'][1], ['0'])
        self.assertIn(excerpt.splitlines()[0], wire['messages'][-1]['content'])
        measure = descriptor(wire, 256)
        self.assertEqual(measure['prompt_utf8_bytes'],
                         len(json.dumps(wire['messages'], sort_keys=True, separators=(',', ':'),
                                        ensure_ascii=False).encode()))
        self.assertEqual(measure['input_reservation'], measure['prompt_utf8_bytes'] + measure['schema_allowance'] + 256)


if __name__ == '__main__':
    unittest.main()
