"""Explicit names in new prose findings must occur in the same sentence's citations."""
import unittest
from unittest.mock import Mock

from section_synthesis import _publication, _review_indexes


def sentence(text, *sources):
    return {'text': text, 'sources': list(sources)}


def finding(*rows):
    return {'kind': 'finding', 'sentences': list(rows)}


class CitationChecks(unittest.TestCase):
    def setUp(self):
        self.evidence = {
            'route': {'path': 'server/routes.ts', 'text': 'const chart = parse(req.body);\nreturn res.json(chart);'},
            'schema': {'path': 'common/schema.ts', 'text': 'const lagna = z.string(); const signs = z.array(z.string());'},
            'cache': {'path': 'core/cache.ts', 'text': 'const hit = cache\n  ?.get(key); const wrong = other.get(key);'},
        }
        self.plan = {'version': 10, 'draft_mode': 'sectioned'}

    def test_nadi_receipt_comment_cannot_establish_a_schema_defect(self):
        # Nadi VS Code review-71ebb6ade6d5, server/routes.ts:418, receipt e50f408f684e5.
        source = """  app.post("/api/compute", async (req, res) => {
    const parsed = insertChartSchema.safeParse(req.body);
    if (!parsed.success)
      return res
        .status(400)
        .json({ message: "Invalid chart", issues: parsed.error.issues });
    try {
      res.json(computeChart({ id: 0, ...parsed.data } as Chart));
    } catch (e: any) {
      res.status(400).json({ message: e.message });
    }
  });

  // Card summary for the home page: natal signs, lagna, the running dasa and today's slow transits (nothing is stored)
"""
        evidence = {'e50f408f684e5': {'path': 'server/routes.ts', 'start_line': 418, 'text': source}}
        claims = [finding(sentence(
            'The `lagna` field in the chart schema requires a single sign, but the input provides multiple '
            'signs in the `signs` array. This causes a validation error when parsing the request body.',
            'e50f408f684e5')), finding(sentence(
            'The system processes a chart request by first validating the input using the `insertChartSchema` '
            'schema, then computing the chart result through the `computeChart` function.', 'e50f408f684e5'))]
        self.assertEqual(_review_indexes(claims, self.plan, evidence), (1,))

    def test_lexical_comments_and_strings_do_not_turn_prose_into_code(self):
        variants = {
            'app.ts': 'const url = "http://example"; /* lagna\n signs */\nconst x = {"real": 1}; // lagna',
            'page.tsx': ' * The lagna value.\n */\nconst x = {"real": 1};',
            'app.py': '"""lagna and signs"""\nx = {"real": "# background"}  # lagna',
            'schema.sql': "SELECT 'real'; -- lagna\n/* signs and lagna */",
            'page.html': '<!-- old lagna and signs -->\n<script>const x = {"real": 1}</script>',
            'config.yaml': '"real": "describes lagna in prose" # lagna',
        }
        for path, text in variants.items():
            with self.subTest(path=path):
                evidence = {'cited': {'path': path, 'text': text}}
                claims = [finding(sentence('The excerpt uses the `lagna` field.', 'cited')),
                          finding(sentence('The excerpt uses the `real` literal.', 'cited'))]
                self.assertEqual(_review_indexes(claims, self.plan, evidence), (1,))
        docs = {'doc': {'path': 'README.md', 'text': 'The documentation calls this value lagna.'}}
        self.assertEqual(_review_indexes([finding(sentence('The guide names the `lagna` value.', 'doc'))],
                                         self.plan, docs), (0,))

    def test_same_sentence_must_cite_each_explicit_name_even_when_sibling_cites_definition(self):
        allegation = sentence('The `lagna` field requires a single sign, but the input supplies `signs`.', 'route')
        valid = sentence('The `lagna` and `signs` fields use distinct validators.', 'schema')
        claims = [finding(allegation, valid), finding(valid),
                  finding(sentence('The `parse()` result is the value passed to `res.json(…)`.', 'route'))]
        self.assertEqual(_review_indexes(claims, self.plan, self.evidence), (1, 2))
        self.assertEqual(_review_indexes(claims, dict(self.plan, version=9), self.evidence), (0, 1, 2))
        self.assertEqual(_review_indexes([finding(dict(allegation, sources=['route', 'schema']))],
                                         self.plan, self.evidence), (0,))

    def test_qualified_references_stay_together_and_use_case_sensitive_identifier_boundaries(self):
        rows = [sentence('The code reads a key with `cache.get()`.', 'cache'),
                sentence('The code reads a key with `chart.get()`.', 'route', 'cache'),
                sentence('The code reads a key with `Cache.get()`.', 'cache'),
                sentence('The schema has a field called `sign`.', 'schema'),
                sentence('The schema invokes a function called `signs()`.', 'schema'),
                sentence('The chart handler lives in `routes.ts`.', 'route'),
                sentence('The chart handler lives in `other.ts`.', 'route'),
                sentence('The chart comes from `parse(req.body)` in this handler.', 'route'),
                sentence('The chart comes from `parse(req.other)` in this handler.', 'route'),
                sentence('The excerpt uses `lagna` and another excerpt calls `parse()`.', 'route', 'schema')]
        claims = [finding(row) for row in rows]
        self.assertEqual(_review_indexes(claims, self.plan, self.evidence), (0, 5, 7, 9))

    def test_proposed_new_name_does_not_have_to_exist_in_source(self):
        suggestion = {'kind': 'recommendation', 'anchor': 'res.json',
                      'sentences': [sentence('Add a `chartResponseSpec` test for the valid chart request.', 'route'),
                                    sentence('Assert that res.json receives the parsed chart.', 'route')]}
        self.assertEqual(_review_indexes([suggestion], self.plan, self.evidence), (0,))

    def test_unsupported_finding_cannot_publish_or_consume_a_semantic_reviewer_call(self):
        claim = finding(sentence('The schema has fields named `lagna` and `signs`.', 'route'))
        ledger = Mock()
        ledger.load_result.return_value = {'sections': {'0': [claim]}}
        entries = {(0, 'section_writer', None): [('writer', 'writer-receipt', 'accepted')],
                   (0, 'section_reviewer', 0): [('reviewer', 'approved-anyway', 'accepted')]}
        result = _publication(ledger, 'session', entries, 0, {}, self.evidence, self.plan)
        self.assertIsNone(result['markdown'])
        self.assertEqual(result['omitted'], 1)
        ledger.load_result.assert_called_once_with('session', 'writer')


if __name__ == '__main__':
    unittest.main()
