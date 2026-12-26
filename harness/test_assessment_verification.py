import shutil
import unittest
from unittest.mock import patch

from assessment_verification import source_check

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
