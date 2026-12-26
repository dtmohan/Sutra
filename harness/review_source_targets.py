"""Select a small set of source locations for a grounded architecture report."""
import posixpath
import re
from collections import Counter
from pathlib import PurePosixPath

from review_context import EvidenceFocus, MappedFocus, _focus_terms, explicit_symbol, ordered_sources, ranked_declarations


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


def _focused_entry(data, catalog, profile):
    """Look for one implementation whose own interface and local calls explain a specific request."""
    terms = profile.terms
    if len(terms) < 2 or profile.file_mentions:
        return None
    graph = data['graph']
    nodes = {node['id']: node for node in graph['nodes'] if node['path'] in catalog}
    if any(explicit_symbol(profile.focus, node['path'], node['name']) for node in nodes.values()):
        return None
    calls = {}
    for call in graph['calls']:
        target = call.get('target')
        if target in nodes and call['source'] in nodes and target != call['source']:
            calls.setdefault(call['source'], set()).add(target)
    labels = {i: terms & _focus_terms(node['name'].rsplit('.', 1)[-1]) for i, node in nodes.items()}
    scores = {}
    for i, targets in calls.items():
        node = nodes[i]
        if node['name'] == '<module>' or profile.auxiliary(node['path']):
            continue
        own = labels[i] | (terms & _focus_terms(node.get('text', '')))
        matched = [labels[t] for t in targets if labels[t]]
        if not own or not matched:
            continue
        callee_terms = set.union(*matched)
        if len(callee_terms) >= 2:
            scores[i] = (len(own | callee_terms), len(callee_terms), len(matched), len(own))
    if not scores:
        return None
    best = max(scores.values())
    winners = [i for i, score in scores.items() if score == best]
    if len(winners) != 1:
        return None
    return nodes[winners[0]]


def _focused_seeds(data, catalog, request, original):
    profile = MappedFocus(request, track_boundaries=False)
    winner = _focused_entry(data, catalog, profile)
    if not winner:
        return original
    # Reuse already available code-read slots and their exact size profiles.
    # Weak or ambiguous topic signals keep the complete structural recipe.
    slots = [r for r in original if r['role'] not in ('purpose', 'validation')]
    if not slots:
        return original
    slots.sort(key=lambda r: -r['profile']['max_lines'])
    selected = [dict(slots[0], role='requested_implementation', path=winner['path'], line=winner['line'])]
    nodes = {node['id']: node for node in data['graph']['nodes'] if node['path'] in catalog}
    callers = [c for c in data['graph']['calls'] if c.get('target') == winner['id'] and c['source'] in nodes
               and not profile.auxiliary(c['path']) and c['source'] != winner['id']]
    if len(slots) > 1 and callers:
        caller = min(callers, key=lambda c: (c['line'] - nodes[c['source']]['line'], c['path'], c['line']))
        if (caller['path'], caller['line']) != (winner['path'], winner['line']):
            selected.append(dict(slots[1], role='entry', path=caller['path'], line=caller['line']))
    return ([r for r in original if r['role'] == 'purpose'] + selected
            + [r for r in original if r['role'] == 'validation'])


_IDENTIFIER = r'(?:[^\W\d]|\$)[\w$]*'
_QUALIFIED = rf'{_IDENTIFIER}(?:\.{_IDENTIFIER})*'
_CALL_NAME = re.compile(rf'(?<![\w$.])({_QUALIFIED})\s*\(')
_CODE_NAME = re.compile(rf'`({_QUALIFIED})`')
_PROSE_NAME = re.compile(rf'(?<![\w$.])({_QUALIFIED})(?![\w$.])')
_SUBJECT_NAME = re.compile(rf'\b(?:function|method|does|trace|review|explain)\s+({_QUALIFIED})', re.I)


def symbol_seed(data, catalog, request):
    """Open a uniquely located caller. Leave selection of its dependencies to the reviewer."""
    profile = MappedFocus(request, track_boundaries=False)
    if any(PurePosixPath(p).suffix in ('.py', '.js', '.jsx', '.ts', '.tsx', '.html', '.md')
           or '/' in p for p in profile.file_mentions):
        return None  # An explicit source path keeps the existing path-directed workflow.
    catalog = set(catalog)
    nodes = [n for n in data['graph']['nodes'] if n['path'] in catalog
             and n.get('kind') in ('function', 'class')]
    names = set(_CALL_NAME.findall(request)) or set(_CODE_NAME.findall(request))
    if not names:
        # Code-shaped names can also occur in ordinary prose, e.g. "what does computeChart return?".
        names = {word for word in _PROSE_NAME.findall(request)
                 if '_' in word or (word[:1].islower() and not word.islower())}
        declared = {n['name'] for n in nodes}
        names.update(declared.intersection(_SUBJECT_NAME.findall(request)))
    if names:
        matches = [n for n in nodes if names.intersection(
            (n['name'], n['name'].rsplit('.', 1)[-1], PurePosixPath(n['path']).stem + '.' + n['name']))]
        if len(matches) != 1 or len(names) != 1:
            return None
        entry = matches[0]
    else:
        entry = _focused_entry(data, catalog, profile)
    if not entry:
        return None
    path, line = entry['path'], entry['line']
    # Include short file headers/imports without displacing the declaration.
    start = line
    if line <= 8 and not any(n['path'] == path and n['line'] < line for n in nodes):
        preamble = ''.join(data['sources'][path].splitlines(keepends=True)[:line])
        if len(preamble.encode()) <= 16384:
            start = 1
    return {'role': 'requested_implementation', 'symbol': entry['name'], 'declaration_line': line,
            'selection_basis': 'requested_symbol' if names else 'mapped_behavior',
            'path': path, 'line': start, 'source_sha256': data['versions'][path],
            'profile': {'version': 1, 'max_bytes': 16384, 'max_lines': 64}}


def select(data, catalog, request, *, version=4):
    catalog = set(catalog)
    targets = _structural_targets(data, catalog, request, version=version)
    return _focused_seeds(data, catalog, request, targets) if version >= 6 else targets


def _structural_targets(data, catalog, request, *, version):
    """Map task focus and graph references to read addresses, never source claims."""
    graph = data['graph']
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



def _visible_calls(data, evidence, *, check_columns=False):
    spans = {}
    for unit in evidence:
        first = unit['line']
        lines = unit['text'].splitlines()
        spans.setdefault(unit['path'], []).append((first, unit.get('column', 0), lines))
    for call in data['graph']['calls']:
        for first, column, lines in spans.get(call['path'], ()):
            index = call['line'] - first
            if not 0 <= index < len(lines):
                continue
            if check_columns and call.get('named_import'):
                # JS columns count UTF-16 units, whereas read cursors count characters.
                line = lines[index]
                if index == 0 and column:
                    full = data['sources'][call['path']].splitlines()[first - 1]
                    offset = len(full[:column].encode('utf-16-le')) // 2
                else:
                    offset = 0
                start = call['column'] - offset
                if not 0 <= start < len(line.encode('utf-16-le')) // 2:
                    continue
            yield call
            break


def _import_file(call, catalog):
    binding = call.get('named_import')
    if (not binding or call['path'] not in catalog or
            PurePosixPath(call['path']).suffix not in ('.ts', '.tsx', '.js', '.jsx')):
        return None
    specifier = binding['specifier']
    if not specifier.startswith(('./', '../')) or '\\' in specifier:
        return None
    path = posixpath.normpath(posixpath.join(posixpath.dirname(call['path']), specifier))
    suffix = PurePosixPath(path).suffix
    if suffix:
        candidates = [path]
        if suffix in ('.js', '.jsx'):
            stem = path[:-len(suffix)]
            candidates += [stem + ext for ext in ('.ts', '.tsx', '.d.ts')]
    else:
        candidates = [stem + ext for stem in (path, path + '/index')
                      for ext in ('.ts', '.tsx', '.js', '.jsx', '.d.ts', '.json')]
    matches = catalog.intersection(candidates)
    return next(iter(matches)) if len(matches) == 1 else None


def imported_address_receipts(data, evidence, catalog, pages):
    """Select existing map receipts for the visible imports omitted from the parent page."""
    catalog = set(catalog)
    missing = {p for c in _visible_calls(data, evidence, check_columns=True) if (p := _import_file(c, catalog))
               and p not in data['sources']}
    receipts = []
    for page in pages:
        if missing.intersection(page['files']) and not page.get('superseded') and page['receipt'] not in receipts:
            receipts.append(page['receipt'])
            if len(receipts) == 16:
                break
    return receipts


def checked_address_maps(s, sid, receipts, *, skip_stale=False):
    """Load only committed task maps. The later governed read must match the target hash."""
    from context_manager import InvalidUpdate
    from repository_tools import RepositoryReceiptStale, record_by_id
    if (not isinstance(receipts, list) or len(receipts) > 16
            or not all(isinstance(rid, str) for rid in receipts) or len(set(receipts)) != len(receipts)):
        raise InvalidUpdate('Invalid import address map receipts')
    maps = {}
    for rid in receipts:
        try:
            row = record_by_id(s, sid, rid)
        except RepositoryReceiptStale:
            if skip_stale:
                continue
            raise
        if row['operation']['kind'] != 'static_map' or row['result']['status'] != 'ok':
            raise InvalidUpdate('Import address requires a successful static map')
        result = row['result']
        exports = [n for n in result['graph']['nodes'] if n.get('named_export')]
        maps[rid] = {'graph': {'nodes': exports}, 'versions': result['versions']}
    return maps


def visible_call_targets(data, evidence, catalog, limit=16, *, imported_maps=None):
    """Navigation addresses only. An unresolved graph edge always remains unresolved."""
    catalog = set(catalog)
    nodes = {n['id']: n for n in data['graph']['nodes'] if n['path'] in catalog}
    exports = {}
    if imported_maps is not None:
        for mapping in [data, *imported_maps]:
            for node in mapping['graph']['nodes']:
                path, name = node['path'], node.get('named_export')
                if name and path in catalog:
                    exports.setdefault((path, name), set()).add((node['id'], node['line'], mapping['versions'][path]))
    addresses = []
    seen = set()
    for call in _visible_calls(data, evidence, check_columns=imported_maps is not None):
        target = nodes.get(call.get('target'))
        if target is not None:
            address = {'name': target['name'], 'path': target['path'], 'line': target['line']}
        else:
            path = _import_file(call, catalog) if exports else None
            options = exports.get((path, call['named_import']['name'])) if path else None
            if not options or len(options) != 1:
                continue
            _, line, digest = next(iter(options))
            address = {'name': call['named_import']['name'], 'path': path, 'line': line,
                       'target_sha256': digest}
        key = (target['id'] if imported_maps is None else
               (call['path'], call['line'], address['path'], address['line'], address['name']))
        if key in seen:
            continue
        seen.add(key)
        addresses.append(dict(caller_path=call['path'], caller_line=call['line'], **address))
        if len(addresses) >= limit:
            break
    return addresses
