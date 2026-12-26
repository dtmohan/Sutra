import os
import unittest
from unittest.mock import patch

from context_manager import InvalidUpdate, sha
from review_source_targets import checked_address_maps, imported_address_receipts, visible_call_targets
from static_analysis import analyze
from test_support import ENV, requires_typescript


@requires_typescript
class ImportNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.caller = """import {
  measure as check
} from './lib';
import type { measuredType } from './lib';
export function start() { return check(); }
export function shadow(check: () => number) { return check(); }
export function invalid() { return measuredType(); }
"""
        cls.callee = 'export function measure() { return 4; }\nfunction hidden() {}\n'
        with patch.dict(os.environ, ENV):
            cls.a, cls.b = [dict(sources={path: body}, versions={path: sha(body)},
                                 graph=analyze({path: body}))
                            for path, body in [('src/app.ts', cls.caller), ('src/lib.ts', cls.callee)]]
        cls.catalog = {'src/app.ts', 'src/lib.ts'}
        cls.unit = {'path': 'src/app.ts', 'line': 5, 'text': cls.caller.splitlines()[4]}

    def test_unique_runtime_import_from_another_page_is_an_address_only(self):
        self.assertEqual([], visible_call_targets(self.a, [self.unit], self.catalog))
        self.assertEqual([{'caller_path': 'src/app.ts', 'caller_line': 5, 'name': 'measure',
                           'path': 'src/lib.ts', 'line': 1, 'target_sha256': sha(self.callee)}],
                         visible_call_targets(self.a, [self.unit], self.catalog, imported_maps=[self.b]))
        self.assertTrue(all(c['target'] is None for c in self.a['graph']['calls']))
        self.assertEqual(['measure'], [n['named_export'] for n in self.b['graph']['nodes'] if n.get('named_export')])

    def test_ambiguous_unavailable_and_invisible_targets_offer_no_import_address(self):
        for catalog in (self.catalog | {'src/lib/index.ts'}, {'src/app.ts'}, {'src/lib.ts'}):
            self.assertEqual([], visible_call_targets(self.a, [self.unit], catalog, imported_maps=[self.b]))
        for line in (3, 6, 7):
            unit = dict(self.unit, line=line, text=self.caller.splitlines()[line - 1])
            self.assertEqual([], visible_call_targets(self.a, [unit], self.catalog, imported_maps=[self.b]))
        changed = dict(self.b, versions={'src/lib.ts': sha('changed')})
        self.assertEqual([], visible_call_targets(self.a, [self.unit], self.catalog, imported_maps=[self.b, changed]))
        before_call = dict(self.unit, text='export function start() { ')
        self.assertEqual([], visible_call_targets(self.a, [before_call], self.catalog, imported_maps=[self.b]))

    def test_distinct_call_sites_are_retained_without_changing_legacy_addresses(self):
        graph = self.a['graph']
        caller = {k: v for k, v in graph['calls'][0].items() if k != 'named_import'}
        node = next(n for n in self.a['graph']['nodes'] if n['name'] == 'start')
        calls = [dict(caller, target=node['id'], line=line) for line in (5, 6)]
        data = dict(self.a, graph=dict(graph, calls=calls))
        units = [dict(self.unit, line=5, text='first()\nsecond()')]
        self.assertEqual([5], [a['caller_line'] for a in visible_call_targets(data, units, self.catalog)])
        self.assertEqual([5, 6], [a['caller_line'] for a in visible_call_targets(
            data, units, self.catalog, imported_maps=[])])

    def test_receipt_lookup_stays_on_visible_import_and_verifies_static_map(self):
        pages = [{'files': ['elsewhere.ts'], 'receipt': 'extra'},
                 {'files': ['src/lib.ts'], 'superseded': True, 'receipt': 'old'},
                 {'files': ['src/lib.ts'], 'receipt': 'current'}]
        self.assertEqual(['current'], imported_address_receipts(self.a, [self.unit], self.catalog, pages))
        self.assertEqual([], imported_address_receipts(self.a, [], self.catalog, pages))
        with patch('repository_tools.record_by_id', return_value={'operation': {'kind': 'read'},
                                                               'result': {'status': 'ok'}}) as record:
            with self.assertRaises(InvalidUpdate):
                checked_address_maps(object(), 'saved', ['current'])
            record.assert_called_once()
        from repository_tools import RepositoryReceiptStale
        with patch('repository_tools.record_by_id', side_effect=RepositoryReceiptStale('previous contract')):
            self.assertEqual({}, checked_address_maps(object(), 'saved', ['old'], skip_stale=True))
            with self.assertRaises(RepositoryReceiptStale):
                checked_address_maps(object(), 'saved', ['old'])
