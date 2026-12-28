"""Host-owned discovery feedback and a finite, uncharged stage allowance.

Progress is structural, not a semantic verdict. Every continued model call and
tool effect still uses the existing gateway, permissions and task allocations.
The initial planning allowance is anchored in the first invocation payload;
reloads, model changes and later grants cannot replenish it.
"""
import copy
import json

from context_manager import InvalidUpdate, canonical, sha
from discovery_governor import assess
from karma_adapter import KarmaAdapter

VERSION = 1
PHASE_MULTIPLIER = 2
ENVELOPE_VERSION = 2


def observe(sid, parent, key, receipts, catalog_files):
    return assess({'format': 1, 'binding': {
        'session': sid, 'task': parent['contract']['task_id'], 'stage': 'discovery',
        'contract_hash': parent['contract']['contract_hash']},
        'steps': [{'kind': 'repository', 'record': record} for record in receipts],
        'complexity': {'catalog_files': catalog_files}})


def feedback(observation, accepted):
    """One factual delta on entering yellow, without repeating policy prose."""
    previous = ((accepted[-1][1].get('discovery_control') or {}).get('progress') or {}) if accepted else {}
    if observation['status'] != 'yellow' or previous.get('status', 'green') != 'green':
        return None
    return {'source_acquisition': {
        'non_advancing_operations': observation['no_progress_streak'],
        'repeated_requests': observation['repeated_request_streak'],
        'recent_operations': observation['host_delta']['recent_operations']},
        'meaning': 'These are source-acquisition observations, not a judgment of understanding.',
        'next_step': 'Use the supplied bodies to prepare a supported draft, or identify the specific missing evidence needed. Preserve unresolved gaps.'}


def attach(sid, parent, packet, key, receipts, accepted):
    observation = observe(sid, parent, key, receipts, packet['repository']['total_files'])
    packet['discovery_control_version'] = VERSION
    packet['discovery_control'] = {'key': key, 'progress': observation,
        'kernel': KarmaAdapter().discovery(observation)}
    delta = feedback(observation, accepted)
    if delta is not None:
        packet['host_feedback'] = delta
    return observation


def check(sid, packet, key, receipts, accepted):
    if 'discovery_control_version' not in packet:
        if any(name in packet for name in ('discovery_control', 'host_feedback', 'discovery_envelope')):
            raise InvalidUpdate('Discovery feedback requires its versioned host profile')
        return
    if (type(packet['discovery_control_version']) is not int or packet['discovery_control_version'] != VERSION
            or packet.get('discovery_selection_version') != 3):
        raise InvalidUpdate('Unsupported discovery control profile')
    expected = observe(sid, packet, key, receipts, packet['repository']['total_files'])
    wanted = {'key': key, 'progress': expected, 'kernel': KarmaAdapter().discovery(expected)}
    if packet.get('discovery_control') != wanted or packet.get('host_feedback') != feedback(expected, accepted):
        raise InvalidUpdate('Discovery host feedback changed or belongs to another checkpoint')


def peer_questions(packet):
    """Select bounded child leads from the same note window that reaches this reader."""
    from review_context import _focus_terms
    ask = _focus_terms(packet['request'])
    groups = []
    for child in packet.get('child_results', ())[packet.get('discovery_child_start', 0):]:
        candidates = []
        subjects = ask | _focus_terms(' '.join(child['files']))
        for item in child['remaining_unverified']:
            for line in item.splitlines():
                question = line.strip()
                if not question or len(question) > 240:
                    continue
                terms = _focus_terms(question)
                anchored = bool(terms & subjects)
                explicit = question.endswith(('?', '？'))
                if anchored or (explicit and (len(terms) >= 2 or not question.isascii())):
                    candidates.append((not anchored, question))
        if candidates:
            # Prefer questions about the ask or a file from the child's partition.
            groups.append((child, sorted(candidates, key=lambda row: row[0])))
    selected, seen = [], set()
    for _ in range(2):
        # Give each child a voice before taking a second lead from the first.
        for child, candidates in groups:
            for _, question in candidates:
                identity = ' '.join(question.casefold().split())
                if identity in seen:
                    continue
                seen.add(identity)
                selected.append({'branch_id': child['branch_id'], 'invocation_id': child['invocation_id'],
                                 'question': question})
                if len(selected) == 2:
                    return selected
                break
    return selected


def recovery_feedback(packet, receipts, *, include_peers=False):
    """Bind one recovery offer to the inspected source and the original question."""
    reads = [record for record in receipts
             if record['operation']['kind'] == 'read' and record['result']['status'] == 'ok']
    covered = {}
    for record in reads:
        for unit in record['result'].get('excerpts', ()):
            if unit['text']:
                # The declaration address is a line, so a mid-line fragment alone
                # cannot establish that its start was read.
                first = unit['line'] + int(bool(unit.get('column')))
                end = unit['line'] + len(unit['text'].splitlines())
                covered.setdefault(unit['path'], []).append((first, end))
    unread = []
    for address in packet['visible_call_targets']:
        if not any(first <= address['line'] < end for first, end in covered.get(address['path'], ())):
            unread.append({k: address[k] for k in ('name', 'path', 'line', 'caller_path', 'caller_line')})
    last_read = None
    if reads and receipts[-1] is reads[-1]:
        record = reads[-1]
        op = record['operation']
        end_line = max((u['line'] + len(u['text'].splitlines()) - 1
                        for u in record['result'].get('excerpts', ()) if u['text']), default=op['line'])
        last_read = {'path': op['target'], 'line': op['line'], 'end_line': end_line, 'receipt': record['id']}
    result = {'version': 1, 'question': packet['request'], 'last_read': last_read,
              'unchanged_reads': packet['discovery_control']['progress']['no_progress_streak'], 'unread_calls': unread}
    if include_peers:
        peers = peer_questions(packet)
        if peers:
            result['peer_questions'] = peers
    return result


def reply_result(exchange, receipts, packet):
    """Summarize the checked effect for the reader who requested it."""
    receipt = exchange.get('receipt_id')
    if not receipt:
        return None
    record = next((r for r in receipts if r['id'] == receipt), None)
    kind = exchange.get('operator')
    if (not record or kind not in ('read', 'search', 'list')
            or record['operation']['kind'] != kind
            or record['operation'].get('invocation_id') != exchange['invocation_id']):
        raise InvalidUpdate('Reader result does not belong to the bridge operation')
    outcome = record['result']
    result = {'version': 1, 'receipt': receipt, 'operation': kind,
              'status': outcome['status'], 'delivered': False}
    if outcome['status'] != 'ok':
        return result
    allowed = set(packet['repository']['catalog'])
    if kind == 'list':
        rows = outcome['files']
        visible = [path for path in rows if path in allowed][:20]
        result['files'] = visible
        result['truncated'] = outcome.get('next_line') is not None
    elif kind == 'search':
        rows = outcome['excerpts']
        visible = [{'path': row['path'], 'line': row['line'], 'snippet': row['text'][:240]}
                   for row in rows if row['path'] in allowed][:5]
        result['matches'] = visible
        result['truncated'] = bool(outcome.get('truncated'))
    else:
        rows = outcome['excerpts']
        supplied = {row['id']: row for row in packet['evidence'] if row.get('receipt') == receipt}
        visible = [row['id'] for row in rows if row['path'] in allowed and row['text']
                   and row['id'] in supplied and all(supplied[row['id']].get(key) == row.get(key)
                   for key in ('path', 'line', 'column', 'sha256', 'text'))]
        result['source_ids_in_evidence'] = visible
    result['delivered'] = bool(visible) or (not rows and kind in ('list', 'search'))
    if len(rows) != len(visible):
        result['omitted'] = len(rows) - len(visible)
    return result


def check_recovery_tool(packet, tool, receipts):
    """A paid bridge reply can reuse the existing evidence without repeating the same IO."""
    kind = tool['kind']
    if kind not in ('read', 'list', 'search'):
        return
    for record in receipts:
        op = record['operation']
        if (record['result']['status'] != 'ok' or op['kind'] != kind
                or op['target'] != tool['target'] or op['line'] != tool['line']
                or op['query'] != tool['query'] or op.get('cursor') != tool.get('cursor')):
            continue
        if kind == 'read' and record['result'].get('next_cursor') is not None:
            old = op.get('read_profile') or {}
            new = packet['read_profile']
            if any(old.get(k, 0) < new[k] for k in ('max_lines', 'max_bytes')):
                continue
        raise InvalidUpdate('The recovery operation repeats an existing source receipt. '
                            'Choose unread evidence, report from existing evidence, or name the unresolved question.')


def _envelope_record(sid, key, plan, capacity_anchor):
    basis = plan.get('stage_allowance_cost', plan.get('holdback'))
    if not basis:
        return None
    record = {'version': ENVELOPE_VERSION, 'session': sid, 'key': key,
        'capacity_digest': plan['digest'], 'multiplier': PHASE_MULTIPLIER,
        'capacity_plan_anchor': capacity_anchor,
        'token_ceiling': PHASE_MULTIPLIER * basis['tokens'],
        'basis': 'initial_writer_and_declared_reviewer_allowance',
        'durable_reservation': False, 'semantic_completion': False}
    record['digest'] = sha('discovery-envelope-v1:' + canonical(record))
    return record


def envelope(s, sid, key, records, plan):
    for _, packet, _ in records:
        if packet.get('discovery_control_version') == VERSION and packet.get('discovery_envelope'):
            value = copy.deepcopy(packet['discovery_envelope'])
            validate_envelope(value, sid, key, s=s)
            return value
    if plan.get('holdback') is not None:
        from discovery_capacity import validate
        validate(plan)
        with s.db:
            s._audit('DISCOVERY_CAPACITY_PLAN', {'session': sid, 'key': key, 'plan': plan})
            seq, digest = s.db.execute('SELECT seq,event_hash FROM page_audit ORDER BY seq DESC LIMIT 1').fetchone()
            value = _envelope_record(sid, key, plan, {'seq': seq, 'hash': digest})
            s._audit('DISCOVERY_STAGE_ALLOWANCE', value)
            seq, digest = s.db.execute('SELECT seq,event_hash FROM page_audit ORDER BY seq DESC LIMIT 1').fetchone()
        value.update(anchor_seq=seq, anchor_hash=digest)
        return value
    return None


def validate_envelope(value, sid, key, *, s=None):
    if (not isinstance(value, dict) or value.get('version') not in (1, ENVELOPE_VERSION)
            or type(value.get('version')) is not int or value.get('session') != sid or value.get('key') != key
            or value.get('multiplier') != PHASE_MULTIPLIER
            or type(value.get('token_ceiling')) is not int or not 0 < value['token_ceiling'] <= 2**53-1
            or value.get('durable_reservation') is not False or value.get('semantic_completion') is not False):
        raise InvalidUpdate('Invalid discovery stage allowance')
    raw = {key: data for key, data in value.items() if key not in ('digest', 'anchor_seq', 'anchor_hash')}
    if value.get('digest') != sha('discovery-envelope-v1:' + canonical(raw)):
        raise InvalidUpdate('Discovery stage allowance changed')
    if s is not None:
        if type(value.get('anchor_seq')) is not int or value['anchor_seq'] < 1:
            raise InvalidUpdate('Discovery allowance needs its original audit anchor')
        row = s.db.execute('SELECT event,payload_json,previous_hash,event_hash FROM page_audit WHERE seq=?',
                           (value['anchor_seq'],)).fetchone()
        record = {key: data for key, data in value.items() if key not in ('anchor_seq', 'anchor_hash')}
        if (not row or row[0] != 'DISCOVERY_STAGE_ALLOWANCE' or row[1] != canonical(record)
                or row[3] != value.get('anchor_hash')
                or sha(canonical([value['anchor_seq'], row[0], row[1], row[2]])) != row[3]):
            raise InvalidUpdate('Discovery allowance differs from its original audit anchor')
        if value['version'] == ENVELOPE_VERSION:
            validated_capacity_plan(s, sid, value)
    return value


def validated_capacity_plan(s, sid, value):
    """Resolve the checked, immutable downstream holdback for a discovery allowance."""
    from discovery_capacity import MAX_PLAN_BYTES, validate
    anchor = value.get('capacity_plan_anchor')
    if (not isinstance(anchor, dict) or set(anchor) != {'seq', 'hash'}
            or type(anchor['seq']) is not int or not 0 < anchor['seq'] < value['anchor_seq']):
        raise InvalidUpdate('Discovery allowance needs its initial capacity observation')
    row = s.db.execute('SELECT event,payload_json,previous_hash,event_hash FROM page_audit WHERE seq=?',
                       (anchor['seq'],)).fetchone()
    if (not row or row[0] != 'DISCOVERY_CAPACITY_PLAN' or len(row[1].encode()) > MAX_PLAN_BYTES + 1024
            or row[3] != anchor['hash'] or sha(canonical([anchor['seq'], row[0], row[1], row[2]])) != row[3]):
        raise InvalidUpdate('Initial discovery capacity observation changed')
    try:
        record = json.loads(row[1])
    except ValueError as exc:
        raise InvalidUpdate('Invalid initial discovery capacity record') from exc
    if (not isinstance(record, dict) or set(record) != {'session', 'key', 'plan'}
            or record.get('session') != sid or record.get('key') != value['key']):
        raise InvalidUpdate('Initial discovery capacity observation belongs to another task')
    plan = validate(record.get('plan'))
    if (plan.get('binding') or {}).get('session') != sid:
        raise InvalidUpdate('Initial discovery capacity plan belongs to another session')
    basis = plan.get('stage_allowance_cost', plan.get('holdback'))
    if (plan.get('digest') != value.get('capacity_digest') or not basis
            or value['token_ceiling'] != PHASE_MULTIPLIER * basis['tokens']):
        raise InvalidUpdate('Discovery allowance differs from its initial capacity measurements')
    return plan


def spending(s, sid, records):
    """Use actual immutable settlements, including rejected model attempts."""
    from budget_accounting import used
    tokens = 0
    for iid, _, receipt in records:
        row = s.db.execute('SELECT i.record_json,i.digest,r.id,r.record_json FROM invocations i '
            'JOIN invocation_receipts r ON r.invocation_id=i.id AND r.session=i.session '
            'WHERE i.id=? AND i.session=?', (iid, sid)).fetchone()
        if not row or sha('invocation-v1:' + row[0]) != row[1] or receipt['invocation_hash'] != row[1]:
            raise InvalidUpdate('Discovery spending envelope changed')
        if (row[3] != canonical(receipt) or sha('invocation-receipt-v1:' + row[3]) != row[2]
                or receipt.get('invocation_id') != iid or receipt.get('session') != sid):
            raise InvalidUpdate('Discovery spending receipt changed')
        tokens += used(json.loads(row[0]), receipt)
    return {'calls': len(records), 'tokens': tokens}


def stage_gate(s, sid, owner, value, records, next_cost):
    if value is None:
        return None
    validate_envelope(value, sid, value['key'], s=s)
    spent = spending(s, sid, records)
    # The first bounded call may exceed the planning allowance. In that case
    # dispatching it is not required merely to establish a model checkpoint.
    frame = KarmaAdapter().allocations({'tokens': spent['tokens']},
        {'tokens': value['token_ceiling']}, {'tokens': next_cost['tokens']})
    return {'profile': 'discovery-stage-capacity-v1', 'used': spent,
        'token_ceiling': value['token_ceiling'], 'proposed_tokens': next_cost['tokens'],
        'kernel': frame, 'fits': frame['decision'] == 'ALLOW',
        'meaning': 'Finite discovery planning allowance; all original task spending remains charged.'}
