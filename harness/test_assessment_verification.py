import shutil
import unittest
from unittest.mock import patch

from assessment_verification import return_field_analysis, source_check

NODE = shutil.which('node')


class SourceCheckTests(unittest.TestCase):
    @unittest.skipUnless(NODE, 'TypeScript parser requires Node')
    def test_multiline_handler_return_and_condition_share_a_branch(self):
        source = '''
app.post("/api/compute", (req, res) => {
  const parsed = schema.safeParse(req.body);
  if (!parsed.success)
    return res
      .status(400)
      .json({message: "Invalid chart", issues: parsed.error.issues});
  res.json(compute(parsed.data));
});'''
        unit = {'path': 'routes.ts', 'start_line': 418, 'text': source}
        with patch.dict('os.environ', KARMA_NODE=NODE):
            check = source_check(unit)
            self.assertEqual(check['line'], 421)
            for phrase in ('POST /api/compute', '!parsed.success', '400', 'message', 'Invalid chart'):
                self.assertIn(phrase, check['text'])
            unrelated = source.replace('return res\n', 'recordEvent();\n    return res\n')
            self.assertIsNone(source_check(dict(unit, text=unrelated)))
            self.assertIsNone(source_check(dict(unit, text='const sample = `' + source + '`;')))
            different_receiver = source.replace('return res\n', 'return other\n')
            self.assertIsNone(source_check(dict(unit, text=different_receiver)))

    def test_python_guard_and_missing_or_ambiguous_outcomes(self):
        def check(code):
            return source_check({'path': 'cache.py', 'text': code, 'start_line': 101})
        hit = check('def f(key):\n    if not key:\n        raise ValueError("empty key")')
        self.assertEqual(hit['line'], 102)
        self.assertIn('not key', hit['text'])
        self.assertIn('ValueError("empty key")', hit['text'])
        self.assertIsNone(check('def f(key):\n    if key:\n        return g(key)'))
        self.assertIsNone(check('def f(x):\n    if x:\n        pass\n    return False'))

@unittest.skipUnless(NODE, 'TypeScript parser requires Node')
class ReturnFieldAnalysisTests(unittest.TestCase):
    def parse(self, source):
        with patch.dict('os.environ', KARMA_NODE=NODE):
            return return_field_analysis({'path': 'example.ts', 'start_line': 101, 'text': source})

    def test_complete_hit_return_in_excerpt_with_partial_later_code(self):
        result = self.parse("""function snapshot(): Snapshot {
  if (stored) {
    const result = calculate();
    return {
      ...stored,
      data: {
        ...stored.data,
        rank: (stored.data.rank ?? result.rank),
        time: result.time
      }
    };
  }
  const next = incomplete(""")
        self.assertEqual(result['status'], 'incomplete')
        self.assertEqual(result['facts'], [{'function':'snapshot', 'guards':['stored'],
            'field':'data.rank', 'preferred':'stored.data.rank', 'fallback':'result.rank',
            'line':108, 'return_line':104, 'direct':{'data.time':'result.time'},
            'direct_lines':{'data.time':109}}])
        self.assertFalse(result['unresolved'])
        clipped_after_semicolon = self.parse('function get(){ return {rank: a.rank ?? b.rank};')
        self.assertEqual(clipped_after_semicolon['facts'][0]['field'], 'rank')

    def test_only_returned_final_fields_are_observed(self):
        result = self.parse("""function pick(stored, fresh) {
  const ignored = { rank: stored.rank ?? fresh.rank };
  const text = "return { rank: stored.rank ?? fresh.rank };";
  // return { rank: stored.rank ?? fresh.rank };
  if (stored) return {
    data: { old: stored.old ?? fresh.old }, ...extra, direct: stored.direct ?? fresh.direct,
    removed: stored.removed ?? fresh.removed, removed: fresh.removed
  };
  return { nested: { rank: stored.rank ?? fresh.rank, [which]: other }, mode: fresh.mode };
}""")
        self.assertEqual(result['status'], 'parsed')
        self.assertEqual([(f['field'], f['direct']) for f in result['facts']],
                         [('direct', {'removed':'fresh.removed'})])
        self.assertEqual(set(result['unresolved']), {'data.old', 'nested.rank'})

    def test_clipped_neighbor_does_not_hide_a_later_locally_valid_return(self):
        source = """    return previous;
  });
}
export function assemble(saved) {
  if (saved) {
    const live = collect();
    return { detail: { ...saved, rank: saved.rank ?? live.rank,
                       time: live.time } };
  }
  const next = compute("""
        result = self.parse(source)
        self.assertEqual(result['status'], 'incomplete')
        fact, = result['facts']
        self.assertEqual((fact['function'], fact['guards'], fact['preferred'], fact['fallback']),
                         ('assemble', ['saved'], 'saved.rank', 'live.rank'))
        self.assertEqual((fact['line'], fact['direct_lines']['detail.time']), (107, 108))
        self.assertFalse(self.parse(source.replace('const live = collect()', 'const live = '))['facts'])
        with patch.dict('os.environ', KARMA_NODE=NODE):
            legacy = return_field_analysis({'text': source, 'path': 'x.ts', 'start_line': 101}, scoped=False)
        self.assertFalse(legacy['facts'])

    def test_clipped_property_quotes_asi_and_uncertain_control_flow_cannot_supply_fact(self):
        for source in (
                'function x(){ return { rank: recorded.rank ??',
                'function x(){ return { rank: recorded.rank ?? current.rank',
                'function x(){ return\n { rank: recorded.rank ?? current.rank }; }',
                'function x(){ return "return { rank: recorded.rank ?? current.rank };"; }',
                'function x(){ try { return { rank: left.rank ?? right.rank }; } finally { return other; } }'):
            self.assertEqual(self.parse(source)['facts'], [], source)
        result = self.parse('function x(){ return { rank: stored.rank ?? calculate() }; }')
        self.assertFalse(result['facts'])
        self.assertEqual(result['unresolved'], ['rank'])

    def test_orphan_return_retains_unresolved_fields_without_inferring_enclosing_control_flow(self):
        old_quote = self.parse('return { data: { level: stored.level ?? fresh.level }, now: fresh.now };')
        self.assertEqual(old_quote, {'status':'parsed', 'facts':[], 'unresolved':['data.level']})
        nested = self.parse('if (hit) { return { level: cached.level ?? newLevel }; }')
        self.assertEqual(nested['facts'], [])
        self.assertEqual(nested['unresolved'], ['level'])
        as_text = self.parse('const note = "return {level: old.level ?? newLevel};";')
        self.assertEqual(as_text['unresolved'], [])

    def test_branches_have_separate_scope_and_line_references(self):
        result = self.parse("""
function first(stored) {
  if (stored) { return { value: stored.v ?? current.v, time: current.t }; }
  else { return { value: current.v ?? config.v, time: config.t }; }
}
function second() { return { value: process.v ?? defaultValue }; }
""")
        self.assertEqual([(f['function'], f['guards'], f['preferred'], f['direct']) for f in result['facts']], [
            ('first', ['stored'], 'stored.v', {'time':'current.t'}),
            ('first', ['!(stored)'], 'current.v', {'time':'config.t'}),
            ('second', [], 'process.v', {})])

    def test_missing_parser_and_unsupported_language_are_distinct(self):
        unit = {'path':'a.ts', 'text':'function f(){return { id: a.id ?? b.id };}', 'start_line':1}
        with patch.dict('os.environ', KARMA_NODE=''):
            self.assertEqual(return_field_analysis(unit)['status'], 'unavailable')
            self.assertEqual(return_field_analysis(dict(unit, path='a.md'))['status'], 'not_applicable')
