"""Two-input Python call observations for explicitly approved Sutra Auto checks."""
import ast
import hashlib
import importlib.machinery
import io
import json
from pathlib import Path
import re
import sys
import sysconfig
import tempfile
import tokenize

from context_manager import InvalidUpdate, canonical
from branch_python_bounds import check_input_bounds
from host_actions import run_tests_snapshot

IDENTIFIER = re.compile(r'[A-Za-z][A-Za-z_0-9]*\Z')
SOURCE_LIMIT = 8192
PROBE = Path(__file__).with_name('branch_python_probe.py')
TARGET = 'sutra_branch_tests/test_observe.py'
PACKET = 'branch_packet.py'
FIELDS = ('calls_a', 'calls_b', 'return_a', 'return_b')


def _require(condition, message):
    if not condition:
        raise InvalidUpdate(message)


def _literal(node):
    if isinstance(node, ast.Constant):
        value = node.value
        if value is None or type(value) is bool or type(value) is int and value.bit_length() <= 63:
            return value
        if type(value) is str and len(value) <= 256:
            return value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _literal(node.operand)
        if type(value) is int:
            return -value
    if isinstance(node, ast.List):
        return [_literal(element) for element in node.elts]
    if isinstance(node, ast.Dict):
        result = {}
        for key, item in zip(node.keys, node.values):
            key = _literal(key)
            _require(type(key) is str and key not in result, 'Expected unique string mapping keys')
            result[key] = _literal(item)
        return result
    raise InvalidUpdate('Inputs must be bounded JSON-compatible Python literals')


def _question(question):
    _require(isinstance(question, str) and 0 < len(question) <= 1800, 'Question exceeds input bounds')
    calls = re.findall(r'\bInput\s+([AB])\s+is\s+`([^`]+)`', question, re.I)
    leaves = re.findall(r'`([A-Za-z][\w]*)`\s+(?:is\s+)?called\b', question)
    _require([label.upper() for label, _ in calls] == ['A', 'B'] and len(leaves) == 1,
             'Expected Input A is `caller(...)`, Input B is `caller(...)`, and one named leaf called')
    names, inputs = [], []
    for _, expression in calls:
        try:
            node = ast.parse(expression, mode='eval').body
        except (SyntaxError, RecursionError, ValueError):
            raise InvalidUpdate('Invalid literal call syntax') from None
        _require(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                 and IDENTIFIER.fullmatch(node.func.id) and not node.keywords
                 and len(node.args) <= 16 and sum(1 for _ in ast.walk(node)) <= 128,
                 'Expected a named positional call with bounded literal inputs')
        names.append(node.func.id)
        inputs.append([_literal(arg) for arg in node.args])
    _require(names[0] == names[1] and names[0] != leaves[0], 'Expected one caller and a distinct leaf')
    return names[0], leaves[0], inputs


def _validate_module(raw, path, name, leaf_path, leaf_name, caller):
    # A deliberately small language of pure, top-level, two-module computations.
    # This prevents test discovery output, dynamic imports, profiler replacement and external effects.
    allowed_nodes = (
        ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.Name, ast.Load, ast.Store, ast.Constant,
        ast.Assign, ast.AugAssign, ast.If, ast.For, ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.FloorDiv,
        ast.Mod, ast.Compare, ast.Is, ast.IsNot, ast.Eq, ast.NotEq, ast.Gt, ast.GtE, ast.Lt, ast.LtE,
        ast.UnaryOp, ast.USub, ast.Not, ast.BoolOp, ast.And, ast.Or, ast.IfExp, ast.Subscript, ast.Slice,
        ast.List, ast.Tuple, ast.Dict, ast.Call, ast.keyword, ast.Attribute, ast.GeneratorExp, ast.ListComp,
        ast.comprehension,
    )
    _require(tokenize.detect_encoding(io.BytesIO(raw).readline)[0] == 'utf-8',
             'Branch checking requires UTF-8 source')
    tree = ast.parse(raw.decode('utf-8'), filename=path)
    module = Path(leaf_path).stem
    definitions = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    _require(len(definitions) == 1 and definitions[0].name == name, 'Expected one top-level named function per module')
    fn = definitions[0]
    _require(not fn.decorator_list and not fn.returns and not (fn.args.defaults or fn.args.kwonlyargs
             or fn.args.vararg or fn.args.kwarg), 'Unsupported decorated, annotated or non-positional function')
    imports = [n for n in tree.body if n is not fn]
    _require(len(imports) == int(caller), 'Only the caller may import its named leaf')
    names = {'sum', 'len', 'min', 'max', 'zip', 'abs'}
    attrs = {'get'}
    if imports:
        imp = imports[0]
        _require(isinstance(imp, (ast.Import, ast.ImportFrom)) and len(imp.names) == 1
                 and imp.names[0].asname is None, 'Only a direct leaf import is supported')
        if isinstance(imp, ast.Import):
            _require(imp.names[0].name == module, 'Unscoped module import')
            attrs.add(leaf_name)
        else:
            _require(not imp.level and imp.module == module and imp.names[0].name == leaf_name,
                     'Unscoped function import')
            names.add(leaf_name)
    nodes = list(ast.walk(fn))
    protected = names | {module, leaf_name, name}
    locals_ = {n.arg for n in ast.walk(fn.args) if isinstance(n, ast.arg)}
    locals_.update(n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
    _require(not locals_.intersection(protected), 'Local binding shadows a checked function or module')
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.For, ast.comprehension)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                _require(all(isinstance(part, (ast.Name, ast.Store, ast.Tuple, ast.List))
                             for part in ast.walk(target)), 'Only local assignment targets are supported')
    _require(len(nodes) <= 256, 'Function exceeds branch-check syntax bound')
    for node in nodes:
        _require(isinstance(node, allowed_nodes) and not (isinstance(node, ast.FunctionDef) and node is not fn),
                 'Unsupported syntax in branch-check source: ' + type(node).__name__)
        if isinstance(node, ast.Name):
            _require(IDENTIFIER.fullmatch(node.id) and node.id in locals_ | names | {module},
                     'Name outside the supported local variables, functions and leaf import')
        if isinstance(node, ast.arg):
            _require(node.annotation is None and IDENTIFIER.fullmatch(node.arg), 'Unsupported function argument')
        if isinstance(node, ast.Call):
            f = node.func
            _require(isinstance(f, ast.Name) and f.id in names or isinstance(f, ast.Attribute)
                     and f.attr in attrs, 'Unsupported function call in branch-check source')
        if isinstance(node, ast.Attribute):
            _require(node.attr == 'get' or node.attr in attrs and isinstance(node.value, ast.Name)
                     and node.value.id == module, 'Unsupported attribute in branch-check source')
        if isinstance(node, ast.Constant):
            _literal(node)
    return fn


def _parse_observations(output, packet_digest):
    marker = 'SUTRA_BRANCH_OBSERVATION '
    lines = [line[len(marker):] for line in output.splitlines() if line.startswith(marker)]
    _require(len(lines) == 1, 'Missing or ambiguous branch observation')
    value = json.loads(lines[0])
    rows = value['inputs_observed']
    _require(value['packet_sha256'] == packet_digest and isinstance(rows, list) and len(rows) == 2
             and all(isinstance(row, dict) and set(row) == {'return','calls'}
                     and type(row['calls']) is int and row['calls'] >= 0 and type(row['return']) is int
                     for row in rows), 'Malformed or unbound branch observation')
    fields = dict(zip(FIELDS, (rows[0]['calls'], rows[1]['calls'], rows[0]['return'], rows[1]['return'])))
    return rows, fields


def wants(prompt):
    try:
        _question(prompt)
    except InvalidUpdate:
        return False
    return True


def _validate_sources(proposal, sources):
    caller_path, leaf_path = proposal['paths']
    functions = []
    for path, name, is_caller in ((caller_path, proposal['caller'], True),
                                  (leaf_path, proposal['callee'], False)):
        raw = sources[path]
        _require(re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*\.py', path) and len(raw) <= SOURCE_LIMIT,
                 'Expected a small top-level Python module')
        mod = Path(path).stem
        _require(mod not in {'branch_packet', 'sutra_branch_tests', *sys.builtin_module_names, *sys.modules}
                 and importlib.machinery.FrozenImporter.find_spec(mod) is None
                 and importlib.machinery.PathFinder.find_spec(mod, [sysconfig.get_path('stdlib'),
                     sysconfig.get_config_var('DESTSHARED')]) is None,
                 'The proposed module name collides with the Python runtime')
        functions.append(_validate_module(raw, path, name, leaf_path, proposal['callee'], is_caller))
    check_input_bounds(*functions, proposal['inputs'])


def candidate(prompt, files):
    if not wants(prompt):
        return None
    caller, callee, inputs = _question(prompt)
    paths = []
    for name in (caller, callee):
        addresses = [(path, n.get('line')) for path, f in files.items() if path.endswith('.py')
                     for n in f['nodes'] if n.get('kind') == 'function' and n['name'] == name]
        if len(addresses) != 1:
            return None
        paths.append(addresses[0][0])
    if paths[0] == paths[1]:
        return None
    proposal = {'profile': 'python-literal-calls', 'caller': caller, 'callee': callee, 'paths': paths,
                'inputs': inputs, 'scenarios': [f'Input {label}: {caller}({", ".join(map(repr, args))})'
                                                for label, args in zip('AB', inputs)]}
    try:
        raw = {p: files[p]['text'].encode('utf-8') for p in paths}
        _validate_sources(proposal, raw)
    except (InvalidUpdate, UnicodeError, SyntaxError, ValueError, RecursionError):
        return None
    return proposal


def run(proposal, sources):
    method = 'Two literal inputs to the staged Python caller. A profile hook counts entries into the leaf.'
    if sys.platform != 'darwin' or not Path('/usr/bin/sandbox-exec').is_file():
        return {'status': 'unsupported', 'cases': [], 'summary': 'The Python branch check requires macOS Seatbelt.', 'method': method}
    _validate_sources(proposal, sources)
    caller, callee = proposal['caller'], proposal['callee']
    p, q = proposal['paths']
    packet = {'caller': [p, caller], 'leaf': [q, callee], 'inputs': proposal['inputs'],
              'source_sha256': {f: hashlib.sha256(sources[f]).hexdigest() for f in (p, q)}}
    packet_text = '#' + canonical(packet) + '\n'
    staged = {p: {'text': sources[p].decode()}, q: {'text': sources[q].decode()},
              TARGET: {'text': PROBE.read_text(encoding='utf-8')}, PACKET: {'text': packet_text}}
    with tempfile.TemporaryDirectory(prefix='sutra-python-branch-') as directory:
        process = run_tests_snapshot(Path(directory).resolve(), staged, TARGET, 5000)
    proof = {k: process[k] for k in ('output_sha256','sandbox_profile_sha256','runner_sha256',
                                      'elapsed_seconds','returncode','assertions_verified')}
    if process['status'] != 'process_exited_zero':
        return {'status':'failed', 'summary': 'The approved Python check ended without a measurement.',
                'cases': [], 'method': method, 'process': proof}
    try:
        rows, _ = _parse_observations(process['output_tail'], hashlib.sha256(packet_text.encode()).hexdigest())
    except (InvalidUpdate, ValueError, TypeError, KeyError):
        return {'status':'failed', 'summary':'The approved check returned an unreadable measurement.',
                'cases': [], 'method': method, 'process': proof}
    summary = ' '.join(f'Input {label} called {callee} {row["calls"]} time(s) and {caller} returned {row["return"]}.'
                       for label, row in zip('AB', rows))
    return {'status': 'observed', 'cases': rows, 'summary': summary, 'method': method, 'process': proof}
