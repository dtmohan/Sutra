"""Select a small set of source locations for a grounded architecture report."""
import re
from collections import Counter
from pathlib import PurePosixPath

from review_context import EvidenceFocus, explicit_symbol, ordered_sources, ranked_declarations


PURPOSE = ('readme', 'overview', 'architecture', 'design', 'about')
VALIDATION = ('validation', 'known-limitations', 'limitations', 'known-issues', 'testing', 'benchmarks')
REGISTRATION = {'requestanimationframe', 'addeventlistener', 'addroute', 'register', 'listen', 'serve'}


def _document(catalog, stems, entry, focus):
    matches = [PurePosixPath(name) for name in catalog]
    matches = [path for path in matches if path.suffix.lower() in ('.md', '.rst', '.txt', '.adoc')
               and path.stem.lower().replace('_', '-') in stems]
    if matches:
        return str(min(matches, key=lambda path: (
            not focus.mentions_module(str(path)), path.parent != PurePosixPath(entry).parent,
            len(path.parts), stems.index(path.stem.lower().replace('_', '-')), str(path))))
    return None


def _connected_address(graph, nodes, priority, path, symbol, weights):
    """Locate the other side of a mapped call or local import inside the snapshot."""
    choices = []
    def offer(other, line, kind):
        if other in priority and other != path:
            choices.append((kind, -weights.get(other, 0), priority[other], line, other))

    for call in graph['calls']:
        target = nodes.get(call.get('target'))
        if not target or call['path'] not in priority:
            continue
        if target['path'] == path:
            offer(call['path'], call['line'], 0 if target['id'] == symbol else 1)
        elif call['path'] == path:
            offer(target['path'], target['line'], 0 if call['source'] == symbol else 1)
    for edge in graph.get('module_dependencies', ()):
        if edge.get('target') == path:
            offer(edge['source'], edge['line'], 2)
        elif edge['source'] == path:
            offer(edge.get('target'), 1, 3)
    if choices:
        _, _, _, line, other = min(choices)
        return other, line


def select(data, catalog, request, *, version=4):
    """Map task focus and graph references to read addresses, never source claims."""
    graph = data['graph']
    catalog = set(catalog)
    sources = {path: value for path, value in data['sources'].items() if path in catalog}
    paths = ordered_sources(sources, graph, request, version=3)
    if not paths:
        return []
    focus = EvidenceFocus(request)
    priority = {path: index for index, path in enumerate(paths)}
    nodes = {node['id']: node for node in graph['nodes'] if node['path'] in priority}
    roots = [call for call in graph['calls'] if call['path'] in priority
             and nodes.get(call['source'], {}).get('name') == '<module>']

    def expression(call):
        return call['expression'].rsplit('.', 1)[-1].lower()

    def registration_priority(call):
        name = expression(call)
        return 0 if name == 'requestanimationframe' else 1 if name in REGISTRATION else 2

    entry_calls = [call for call in roots if call.get('target') in nodes or expression(call) in REGISTRATION]
    entry = min(entry_calls, default=None, key=lambda call: (
        not focus.mentions_module(call['path']), registration_priority(call),
        priority[call['path']], call['line'], call['id']))
    boundary = None
    boundary_sites = ()
    weights = {}
    if version >= 4 and len(paths) > 1:
        from review_context import MappedFocus, select_boundary
        profile = MappedFocus(request)
        profile.observe(sources, graph)
        weights = profile.weights(sources, profile.incoming(sources))
        if profile.broad_review():
            production = [path for path in paths if not profile.auxiliary(path)]
            subject = max(weights, key=lambda p: (weights[p], -priority[p])) if weights else None
            boundary_sites = profile.boundaries
            boundary = select_boundary(boundary_sites, production, subject, weights)
            if boundary:
                entry = boundary
    elif version == 3 and len(paths) > 1:
        from review_context import mapped_focus_weights
        weights = mapped_focus_weights(request, sources, graph)
    entry_path = entry['path'] if entry else paths[0]
    entry_line = boundary['line'] if boundary else max(1, entry['line'] - 8) if entry else 1
    targets = []

    def add(role, path, line, lines):
        if path and not any(row['path'] == path and abs(row['line'] - line) < 12 for row in targets):
            targets.append({'role': role, 'path': path, 'line': line,
                            'profile': {'version': 1, 'max_bytes': 16384, 'max_lines': lines}})

    entry_lines = 32
    handler_target = None
    if version >= 5 and boundary:
        # Stop the source window at the next registered handler. Adjacent routes
        # can have entirely different effects, even when in the same module.
        entry_lines = min([entry_lines] + [site[0]['line'] - entry_line for site in boundary_sites
                         if site[0]['path'] == entry_path and site[0]['line'] > entry_line])
        handlers = {n['id'] for n in nodes.values() if n['path'] == entry_path
                    and n['line'] == entry_line and '<anonymous' in n['name']}
        calls = graph['calls']
        targets_in_handler = [nodes[c['target']] for c in calls
                              if c['source'] in handlers and c.get('target') in nodes]
        # A callback with both validation and delegation often enters the
        # substantive implementation via the callee with the most mapped work.
        if targets_in_handler:
            activity = Counter(c['source'] for c in calls)
            handler_target = max(targets_in_handler, key=lambda n: activity[n['id']])
    purpose = _document(catalog, PURPOSE, entry_path, focus)
    add('purpose', purpose, 1, 256)
    if version >= 3 and len(paths) > 1:
        if weights:
            path = min(weights, key=lambda name: (-weights[name], priority[name]))
            declarations = ranked_declarations(graph, path, request)
            anchor = max(declarations, key=lambda n: (
                explicit_symbol(focus, path, n['name']), focus.strength(n['name'])), default=None)
            add('requested_implementation', path, anchor['line'] if anchor else 1, 64)
            other = _connected_address(graph, nodes, priority, path,
                                       anchor['id'] if anchor else None, weights)
            if boundary:
                add('entry', entry_path, entry_line, entry_lines)
            if handler_target:
                add('handler_callee', handler_target['path'], handler_target['line'], 64)
            if other:
                add('dependency', *other, 64)
            if not boundary:
                add('entry', entry_path, entry_line, entry_lines)
            if not other and len(paths) > 1:
                alternatives = [p for p in paths if not any(row['path'] == p for row in targets)]
                if alternatives:
                    add('alternate_source', max(alternatives, key=lambda p: weights.get(p, 0)), 1, 64)
            add('validation', _document(catalog, VALIDATION, entry_path, focus), 1, 256)
            return targets
    add('entry', entry_path, entry_line, entry_lines)
    if handler_target:
        add('handler_callee', handler_target['path'], handler_target['line'], 64)
    declarations = ranked_declarations(graph, entry_path, request)
    callee = nodes.get(entry.get('target')) if entry else None
    if entry and expression(entry) == 'requestanimationframe':
        callback = re.search(r'\brequestAnimationFrame\(\s*([A-Za-z_$][\w$]*)\s*\)', entry['text'])
        if callback:
            callee = next((node for node in declarations if node['name'] == callback[1]), callee)
    explicit = next((node for node in declarations if explicit_symbol(focus, entry_path, node['name'])), None)
    callee = explicit or callee or (declarations[0] if declarations else None)
    if callee:
        add('implementation', callee['path'], callee['line'], 64)
    add('validation', _document(catalog, VALIDATION, entry_path, focus), 1, 256)

    # Prefer a real, independent callback with local work over adjacent text.
    callbacks = {(node['path'], node['line']): node['id'] for node in nodes.values()
                 if '<anonymous' in node['name']}
    outgoing = Counter(call['source'] for call in graph['calls'] if call.get('target') in nodes)
    event_calls = [call for call in roots if call is not entry and expression(call) == 'addeventlistener'
                   and outgoing[callbacks.get((call['path'], call['line']))]]
    if event_calls:
        event = min(event_calls, key=lambda call: (-outgoing[callbacks[(call['path'], call['line'])]],
                    priority[call['path']], call['line'], call['id']))
        add('event_path', event['path'], event['line'], 64)
    else:
        related = next((nodes[call['target']] for node in [callee] if node for call in graph['calls']
                        if call['source'] == node['id'] and call.get('target') in nodes
                        and nodes[call['target']]['path'] != node['path']), None)
        if related:
            add('dependency', related['path'], related['line'], 64)
        elif len(paths) > 1:
            add('alternate_source', next(path for path in paths if path != entry_path), 1, 64)
    return targets



def visible_call_targets(data, evidence, catalog, limit=16):
    """Navigation addresses for resolved calls in the actual delivered units."""
    catalog = set(catalog)
    spans = {}
    for unit in evidence:
        first = unit['line']
        spans.setdefault(unit['path'], []).append((first, first + len(unit['text'].splitlines()) - 1))
    nodes = {n['id']: n for n in data['graph']['nodes'] if n['path'] in catalog}
    addresses = []
    seen = set()
    for call in data['graph']['calls']:
        if not any(lo <= call['line'] <= hi for lo, hi in spans.get(call['path'], ())):
            continue
        target = nodes.get(call.get('target'))
        if target is None or target['id'] in seen:
            continue
        seen.add(target['id'])
        addresses.append({'caller_path': call['path'], 'caller_line': call['line'],
                          'name': target['name'], 'path': target['path'], 'line': target['line']})
        if len(addresses) >= limit:
            break
    return addresses
