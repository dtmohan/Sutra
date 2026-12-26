"""Runtime fixture for the reviewed Nadi chart-cache implementations."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from context_manager import InvalidUpdate

PROFILE = 'nadi-chart-cache-hit-v1'
DECLARATIONS = {
    'computeChart': '9307cac22c84422d6e93e85e262cec0730a143fd52a110da918f9b74bfab0409',
    'kpBase': '6d0e04dafaa6a4cd58c3b46aa6d68efc774f0f2697683fc7516c24f40806c6ed',
}
SCENARIOS = ['cached stability present', 'cached stability missing', 'cached stability null']
METHOD = ('Two TypeScript function bodies with a synthetic chart and cache hit. '
          'Spies replace ephemeris, time and other dependencies. Counts measure calls at those boundaries.')


def wants(prompt):
    return (isinstance(prompt, str) and bool(re.search(r'\bcach(?:e|ed|ing)\b', prompt, re.I))
            and bool(re.search(r'\b(?:chart|computeChart|kpBase|KP)\b', prompt, re.I)))


def candidate(prompt, files):
    if not wants(prompt) or sys.platform != 'darwin' or not os.environ.get('KARMA_NODE'):
        return None
    matched = {}
    for symbol, digest in DECLARATIONS.items():
        locations = {p for p, row in files.items() if p.endswith(('.ts', '.tsx')) and
                     any(n.get('name') == symbol and n.get('kind') == 'function' for n in row['nodes'])}
        if len(locations) != 1:
            return None
        path = locations.pop()
        # This fixture only supports the two reviewed bodies. ES module initialization
        # and other project definitions never run. The subprocess rechecks the AST spans.
        declaration = re.search(r'^export function ' + symbol + r'\(.*?^\}', files[path]['text'], re.M | re.S)
        if not declaration or hashlib.sha256(declaration[0].encode()).hexdigest() != digest:
            return None
        matched[symbol] = path
    if len(set(matched.values())) != 2:
        return None
    return {'profile': PROFILE, 'paths': list(matched.values()), 'caller': 'computeChart', 'callee': 'kpBase',
            'scenarios': SCENARIOS, 'method': METHOD, 'declarations': DECLARATIONS}


def run(proposal, sources):
    from sandbox_process import parser_output
    if sys.platform != 'darwin' or not Path('/usr/bin/sandbox-exec').is_file():
        raise InvalidUpdate('The chart cache check requires macOS Seatbelt')
    node = os.environ.get('KARMA_NODE')
    if not node:
        raise InvalidUpdate('The extension Node runtime is unavailable')
    compiler = Path(__file__).resolve().parents[1] / 'vendor/typescript/typescript.js'
    packet = {'paths': proposal['paths'], 'sources': {p: raw.decode() for p, raw in sources.items()},
              'declarations': DECLARATIONS}
    script = Path(__file__).with_name('branch_cache_probe.js')
    status, output, _ = parser_output(node, script,
                                     compiler, packet, seconds=5, output_limit=8192)
    if status:
        raise InvalidUpdate('The scoped cache fixture could not observe both functions and their import')
    cases = json.loads(output)
    if not isinstance(cases, list) or [c.get('cached_stability') for c in cases] != ['present', 'missing', 'null']:
        raise InvalidUpdate('Incomplete chart cache observations')
    count_names = ('computeChart.kpBase', 'kpBase.positionsAt', 'kpBase.sweph.houses_ex',
                   'kpBase.kpStability', 'kpBase.judgementNow', 'computeChart.evaluate')
    for c in cases:
        if (any(type(c['calls'].get(n)) is not int or not 0 <= c['calls'][n] <= 32 for n in count_names)
                or any(c['returned'].get(k) not in ('cached', 'fresh', 'request', 'other')
                       for k in ('stability', 'now', 'cusps', 'reading', 'chart'))):
            raise InvalidUpdate('Malformed chart cache observations')
    def values(fn):
        vals = [str(fn(c)) for c in cases]
        return vals[0] if len(set(vals)) == 1 else '/'.join(vals)
    def calls(key):
        return values(lambda c: c['calls'][key])
    def origin(key):
        return values(lambda c: c['returned'][key])
    summary = (f'On three synthetic cache hits, computeChart called kpBase {calls(count_names[0])} time(s) per hit. '
               f'Inside kpBase, positionsAt, houses_ex, kpStability and judgementNow were called '
               f'{", ".join(calls(n) for n in count_names[1:5])} time(s) respectively. '
               f'The full-reading evaluate call count was {calls(count_names[5])}. '
               f'The returned reading and KP cusps were {origin("reading")} and {origin("cusps")}, '
               f'and KP now was {origin("now")}. Returned stability was {origin("stability")} '
               '(cached stability present / missing / null).')
    return {'status': 'observed', 'summary': summary, 'method': METHOD, 'cases': cases,
            'process': {'returncode': status, 'output_sha256': hashlib.sha256(output.encode()).hexdigest(),
                        'probe_sha256': hashlib.sha256(script.read_bytes()).hexdigest(),
                        'network_allowed': False, 'workspace_writes_allowed': False, 'assertions_verified': False}}
