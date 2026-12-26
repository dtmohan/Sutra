"""Exercise the two-input Python Auto profile using its production planning and sandbox paths."""
import ast
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import branch_python

REQUEST = ('Input A is `quote({"fixed": 0}, 7)`. Input B is `quote({}, 10)`. '
           'How many times is `estimate` called, and what does each call return?')
CALLER = 'from rate_sheet import estimate\n\ndef quote(values, units):\n    return units + values.get("fixed", estimate(units))\n'
LEAF = 'def estimate(units):\n    return (units + 2) // 3 + 1\n'


def files(**modules):
    return {name + '.py': {'text': source, 'nodes': [
        {'kind': 'function', 'name': n.name, 'line': n.lineno}
        for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)]}
        for name, source in modules.items()}


class PythonBranchProfileTests(unittest.TestCase):
    def test_requires_supported_source_and_concrete_inputs(self):
        modules = files(order_view=CALLER, rate_sheet=LEAF)
        with patch('branch_python.run_tests_snapshot', side_effect=AssertionError('preview ran project code')):
            self.assertIsNone(branch_python.candidate('Review the project', modules))
            self.assertIsNone(branch_python.candidate(REQUEST, files(order_view=CALLER)))
            self.assertIsNone(branch_python.candidate(REQUEST, dict(modules, **files(decoy=CALLER))))
            p = branch_python.candidate(REQUEST, modules)
            self.assertEqual(p['paths'], ['order_view.py', 'rate_sheet.py'])
            self.assertEqual(p['inputs'], [[{'fixed': 0}, 7], [{}, 10]])

    @unittest.skipUnless(sys.platform == 'darwin' and Path('/usr/bin/sandbox-exec').exists(), 'macOS Seatbelt')
    def test_eager_default_is_called_on_hit(self):
        modules = files(order_view=CALLER, rate_sheet=LEAF)
        p = branch_python.candidate(REQUEST, modules)
        result = branch_python.run(p, {k: f['text'].encode() for k, f in modules.items()})
        self.assertEqual(result['status'], 'observed')
        self.assertEqual(result['cases'], [{'calls': 1, 'return': 7}, {'calls': 1, 'return': 15}])
        self.assertFalse(result['process']['assertions_verified'])
