"""Propose a check for a literal outcome directly guarded in an admitted source excerpt."""
import ast
import json
import os
from pathlib import Path
import textwrap

from context_manager import InvalidUpdate
from review_report import references


def _python_branch(text):
    text = textwrap.dedent(text)
    tree = ast.parse(text)
    for node in sorted((n for n in ast.walk(tree) if isinstance(n, ast.If)), key=lambda n: n.lineno):
        condition = ast.get_source_segment(text, node.test)
        first = node.body[0]
        if not condition or len(condition) > 140 or '\n' in condition:
            continue
        if isinstance(first, ast.Return) and isinstance(first.value, ast.Constant):
            value = ast.get_source_segment(text, first.value)
            return dict(condition=condition, effect='return', value=value, line=node.lineno-1)
        exc = getattr(first, 'exc', None)
        if (isinstance(first, ast.Raise) and isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name)
                and len(exc.args) == 1 and not exc.keywords and isinstance(exc.args[0], ast.Constant)):
            return dict(condition=condition, effect='throw', value=ast.get_source_segment(text, exc), line=node.lineno-1)


def source_check(unit):
    path = Path(unit['path'])
    text = unit['text']
    if not unit.get('start_line') or not text or len(text.encode()) > 16384:
        return None
    try:
        if path.suffix == '.py':
            result = _python_branch(text)
        elif path.suffix in {'.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx'} and os.environ.get('KARMA_NODE'):
            from sandbox_process import parser_output
            compiler = Path(__file__).resolve().parents[1] / 'vendor/typescript/typescript.js'
            status, output, _ = parser_output(os.environ['KARMA_NODE'], Path(__file__).with_suffix('.js'), compiler,
                                              {'name': path.name, 'text': text}, seconds=4, output_limit=4096)
            result = None if status else json.loads(output)
        else:
            return None
    except (ValueError, SyntaxError, InvalidUpdate, OSError, RecursionError):
        return None
    if not result or type(result.get('line')) is not int or not 0 <= result['line'] < len(text.splitlines()):
        return None
    if any(len(v) > 160 or any(ord(c) < 32 or ord(c) == 127 for c in v)
           for v in result.values() if isinstance(v, str)):
        return None
    def code(value):
        return references([value])
    site = ' at ' + code(result['site']) if result.get('site') else ''
    condition = code(result['condition'])
    outcome = code(result['value'])
    if result['effect'] == 'http_status':
        expected = 'the response has HTTP status ' + outcome
        if 'field' in result:
            expected += ' and JSON field ' + code(result['field']) + ' equals ' + code(result['field_value'])
    elif result['effect'] == 'return':
        expected = 'the branch returns ' + outcome
    elif result['effect'] == 'throw':
        expected = 'the branch raises ' + outcome
    else:
        return None
    return {'line': unit['start_line'] + result['line'],
            'observables': [result['value'], *([result['field_value']] if 'field_value' in result else [])],
            'text': f'Exercise the branch{site} with an input for which {condition} is true. Verify that {expected}.'}
