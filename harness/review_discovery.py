"""Resumable parent discovery using the existing architect/tool protocol.

The ledger owns every model decision and repository effect. Discovery notes are
unverified; only current repository receipts supply source text to synthesis.
"""
import copy
import json
import re
import uuid
from pathlib import Path

from context_manager import ContextBudgetExceeded, InvalidUpdate, canonical, sha
from paging import PageFault
from paging import Budget
import architecture_role as role
import orchestration as machine
import repository_tools as repo
from review_source_receipts import review_catalog

VERSION = 4
SELECTION_VERSION = 3
SEARCH_VERSION = 1
MEMORY_VERSION = 1
REASONING_VERSION = 1
SOURCE_RECALL_VERSION = 1
GOVERNOR_VERSION = 1
TARGET_PLAN_VERSION = 4
SYMBOL_PLAN = 9
BRIDGE_PLANS = (7, 8, SYMBOL_PLAN)


def _lineage(s, owner):
    result = []; seen = set(); current = owner
    keys = ('kind', 'session', 'flow_id', 'binding', 'context_hash', 'permissions')
    while current['id'] not in seen:
        seen.add(current['id']); result.append(current)
        previous = current.get('previous')
        if not previous: return result
        current = machine.node(s, previous)
        if (any(current.get(k) != owner.get(k) for k in keys)
                or machine.state(s, previous) != 'DONE'):
            raise InvalidUpdate('Evidence discovery execution predecessor changed')
    raise InvalidUpdate('Evidence discovery execution lineage contains a cycle')


def scope(s, sid, p):
    owner = machine.node(s, p.get('discovery_owner', p['snapshot_owner']))
    handoff = p.get('conversation_handoff') or {}
    if (owner['kind'] != 'execution' or owner['session'] != sid
            or owner['context']['request'] != p['request']
            or owner['context'].get('conversation_id') != handoff.get('invocation_id')
            or not machine.binding_matches(s, owner)):
        raise InvalidUpdate('Evidence discovery lost its execution binding')
    lineage = _lineage(s, owner)
    if p['snapshot_owner'] not in {n['id'] for n in lineage}:
        raise InvalidUpdate('Evidence discovery source owner is outside its execution lineage')
    value = {'owner': lineage[-1]['id'], 'context_hash': owner['context_hash'],
             'workspace': p['workspace'], 'request': p['request'],
             'conversation_id': handoff.get('invocation_id'), 'binding': owner['binding'],
             'snapshots': p['snapshot_receipts'], 'logic_hash': owner['binding']['logic_hash']}
    return owner, sha(canonical(value))


def history(s, sid, key):
    result = []
    rows = s.db.execute('''SELECT i.id,d.payload_json,r.record_json FROM invocations i
        JOIN deliveries d ON d.id=i.delivery_id JOIN invocation_receipts r ON r.invocation_id=i.id
        WHERE i.session=? AND json_extract(i.record_json,'$.role')='architect'
        AND json_extract(d.payload_json,'$.discovery_key')=? ORDER BY i.rowid''', (sid, key))
    for iid, raw, receipt in rows:
        result.append((iid, json.loads(raw), json.loads(receipt)))
    return result


def _reasoning_repair(s, sid, failed, model, reasoning, reserve):
    """Lower Adaptive on the same frontier only after a measured exhausted generation."""
    if reasoning['preference'] != 'adaptive' or len(reasoning['capabilities']['values']) == 0:
        return None
    from chat_runtime import rejected_review_receipt
    for iid, prior, failure in reversed(failed):
        if (failure.get('failure_kind') != 'output_limit' or failure.get('proposal') is not None
                or (failure.get('token_usage') or {}).get('output_tokens') != reserve
                or prior.get('discovery_question_version') != 1):
            continue
        control = prior.get('reasoning') or {}
        if (control.get('preference') != 'adaptive' or control.get('step') != 1
                or control.get('capabilities') != reasoning['capabilities']):
            continue
        env, delivered, record, digest = rejected_review_receipt(s, sid, iid, 'architect')
        if delivered != prior or record != failure:
            raise InvalidUpdate('Discovery reasoning repair differs from its checked outcome')
        if env['model'] == model and env['budget_profile']['response_reserve'] == reserve:
            return {'invocation': iid, 'receipt': digest, 'model': model}
    return None


def _accepted(s, sid, records):
    accepted = []; previous = None
    for iid, packet, receipt in records:
        if receipt['status'] != 'accepted': continue
        if packet.get('discovery_previous') != previous:
            raise InvalidUpdate('Evidence discovery checkpoint chain changed')
        accepted.append((iid, packet))
        previous = iid
    proposals = s.load_architect_results(sid, [iid for iid, _ in accepted])
    return [(iid, packet, proposal) for (iid, packet), proposal in zip(accepted, proposals)]


def _request_id(iid):
    return sha(canonical(['parent-evidence-discovery', VERSION, iid]))


def authorize_tool(s, sid, packet):
    decision_owner, _ = scope(s, sid, packet)
    active = machine.checked(s, machine.ACTIVE.get())
    if decision_owner['id'] not in {n['id'] for n in _lineage(s, active)}:
        raise InvalidUpdate('Evidence discovery tool belongs to another execution')


def _tool_receipts(s, sid, accepted):
    receipts = []
    for iid, packet, proposal in accepted:
        tool = proposal['tool']
        if tool['kind'] not in ('read', 'search', 'list'): continue
        row = s.db.execute('SELECT r.id FROM repository_ops o JOIN repository_receipts r '
                           'ON r.operation_id=o.id WHERE o.session=? AND o.request_id=?',
                           (sid, _request_id(iid))).fetchone()
        if not row: continue
        record = repo.record_by_id(s, sid, row[0])
        op = record['operation']
        expected = (tool['kind'], tool['target'], tool['query'], tool['line'], tool.get('cursor'))
        if ((op['kind'], op['target'], op['query'], op['line'], op.get('cursor')) != expected
                or op.get('invocation_id') != iid):
            raise InvalidUpdate('Evidence discovery tool differs from its accepted proposal')
        read_profile = packet.get('read_profile') if tool['kind'] == 'read' else None
        if op.get('read_profile') != read_profile:
            raise InvalidUpdate('Evidence discovery read page differs from its admitted profile')
        search_version = packet.get('discovery_search_version') if tool['kind'] == 'search' else None
        if op.get('search_version') != search_version:
            raise InvalidUpdate('Evidence discovery search differs from its admitted profile')
        effect_owner = machine.node(s, op['orchestration']['node_id'])
        if packet.get('discovery_owner', packet['snapshot_owner']) not in {n['id'] for n in _lineage(s, effect_owner)}:
            raise InvalidUpdate('Evidence discovery tool belongs to another execution')
        receipts.append(record)
    return receipts


def _target_plan(s, sid, key):
    row = s.db.execute("SELECT seq,event,payload_json,previous_hash,event_hash FROM page_audit "
                       "WHERE event='PARENT_DISCOVERY_TARGETS' "
                       "AND json_extract(payload_json,'$.session')=? AND json_extract(payload_json,'$.key')=?",
                       (sid, key)).fetchone()
    if not row:
        return None
    if row[4] != sha(canonical(list(row[:4]))):
        raise InvalidUpdate('Targeted discovery plan receipt changed')
    plan = json.loads(row[2])
    if type(plan.get('version')) is not int or plan['version'] not in (1, 2, 3, 4, 5, 6, *BRIDGE_PLANS):
        raise InvalidUpdate('Unsupported targeted discovery plan version')
    return plan


def _target_request_id(key, index):
    return sha(canonical(['parent-discovery-target-v1', key, index]))


def _skip_binding(plan, index):
    read = plan['reads'][index]
    return {'version': 1, 'session': plan['session'], 'key': plan['key'], 'owner': plan['owner'],
            'index': index, 'request_id': _target_request_id(plan['key'], index),
            'path': read['path'], 'line': read['line'], 'reason': 'source_page_limit'}


def _source_page_limit(s, sid, record):
    required = record.get('required_bytes')
    limit = record.get('page_limit_bytes')
    return (type(required) is int and type(limit) is int
            and limit == repo.settings(s, sid)['review_page_kib'] * 1024 and required > limit)


def _skipped_target(s, sid, plan, index):
    if plan['version'] == 1:
        return None
    expected = _skip_binding(plan, index)
    rows = s.db.execute("SELECT seq,event,payload_json,previous_hash,event_hash FROM page_audit "
                        "WHERE event='PARENT_DISCOVERY_TARGET_SKIPPED' "
                        "AND json_extract(payload_json,'$.session')=? "
                        "AND json_extract(payload_json,'$.request_id')=?",
                        (sid, expected['request_id'])).fetchall()
    if not rows:
        return None
    row = rows[0]
    if len(rows) != 1 or row[4] != sha(canonical(list(row[:4]))):
        raise InvalidUpdate('Targeted discovery skip receipt changed')
    record = json.loads(row[2])
    if (not _source_page_limit(s, sid, record) or
            record != dict(expected, required_bytes=record['required_bytes'],
                           page_limit_bytes=record['page_limit_bytes'])):
        raise InvalidUpdate('Targeted discovery skip differs from its host plan')
    return dict(record, receipt=row[4])


def authorize_targeted_read(s, sid, plan_key, target, line, request_id, read_profile):
    plan = _target_plan(s, sid, plan_key)
    active = machine.checked(s, machine.ACTIVE.get())
    if (not plan or active['session'] != sid or active['kind'] != 'execution'
            or plan['owner'] not in {n['id'] for n in _lineage(s, active)}):
        raise InvalidUpdate('Targeted discovery read differs from its host plan')
    for index, read in enumerate(plan['reads']):
        if (target, line, request_id, read_profile) == (read['path'], read['line'],
                _target_request_id(plan_key, index), read['profile']):
            if _skipped_target(s, sid, plan, index):
                raise InvalidUpdate('Targeted discovery read was already skipped')
            return
    raise InvalidUpdate('Targeted discovery read differs from its host plan')


def _target_progress(s, sid, owner, plan):
    if not plan:
        return [], [], None
    lineage = {n['id'] for n in _lineage(s, owner)}
    if plan['owner'] not in lineage:
        raise InvalidUpdate('Targeted discovery plan belongs to another execution')
    receipts, skipped = [], []
    for index, read in enumerate(plan['reads']):
        row = s.db.execute('SELECT r.id FROM repository_ops o LEFT JOIN repository_receipts r '
                           'ON r.operation_id=o.id WHERE o.session=? AND o.request_id=?',
                           (sid, _target_request_id(plan['key'], index))).fetchone()
        skip = _skipped_target(s, sid, plan, index)
        if skip:
            if row:
                raise InvalidUpdate('Targeted discovery read was both skipped and issued')
            skipped.append(skip)
            continue
        if not row or not row[0]:
            return receipts, skipped, index
        record = repo.record_by_id(s, sid, row[0])
        op = record['operation']
        if ((op['kind'], op['target'], op['line'], op.get('cursor'), op.get('invocation_id'),
             op.get('read_profile'), op['actor']) !=
                ('read', read['path'], read['line'], None, None, read['profile'], 'host_tool')
                or op['orchestration']['node_id'] not in lineage):
            raise InvalidUpdate('Targeted discovery receipt differs from its host plan')
        if (plan['version'] == SYMBOL_PLAN and record['result']['status'] == 'ok'
                and record['result']['versions'].get(read['path']) != read['source_sha256']):
            raise PageFault('Source changed since symbol mapping: ' + read['path'],
                            code='source_changed', key=read['path'])
        receipts.append(record)
    return receipts, skipped, None


def _target_receipts(s, sid, owner, key):
    receipts, _, _ = _target_progress(s, sid, owner, _target_plan(s, sid, key))
    return receipts


def _target_reason(skipped):
    return 'targeted_sources_with_skips' if skipped else 'targeted_sources_ready'


def _completed_target_reads(s, sid, owner, key, reason):
    plan = _target_plan(s, sid, key)
    receipts, skipped, remaining = _target_progress(s, sid, owner, plan)
    if plan and plan['version'] >= 2 and (remaining is not None or
            (plan['version'] < 5 and reason != _target_reason(skipped))):
        raise InvalidUpdate('Completed targeted discovery lost its read or skip receipts')
    return receipts, skipped


def _return_key(key):
    return sha(canonical(['parent-discovery-return-page-v1', key]))


def _return_receipts(s, sid, owner, key):
    plan = _target_plan(s, sid, _return_key(key))
    if not plan:
        return []
    rows, _, _ = _target_progress(s, sid, owner, plan)
    read = plan['reads'][0]
    return [r for r in rows if r['result']['status'] == 'ok'
            and r['result']['versions'].get(read['path']) == read['source_sha256']]


def _missing_return_read(data, plan, accepted, receipts):
    """One unambiguous, unread implementation used by the requested entry's return."""
    from section_synthesis import _returned_call_use
    if not plan or plan['version'] != SYMBOL_PLAN or not accepted or not receipts:
        return None
    seed = plan['reads'][0]
    entry = [n['id'] for n in data['graph']['nodes'] if (n['path'], n['line'], n['name']) ==
             (seed['path'], seed['declaration_line'], seed['symbol'])]
    if len(entry) != 1:
        return None
    calls = {(c['line'], c.get('expression')) for c in data['graph']['calls'] if c['source'] == entry[0]}
    known = {}
    for record in receipts:
        if record['operation']['kind'] == 'read' and record['result']['status'] == 'ok':
            for page in record['result'].get('excerpts', ()):
                if not page.get('column', 0):
                    known.setdefault((page['path'], page['sha256']), []).append(
                        (page['line'], page['line'] + len(page['text'].splitlines())))
    ranks = {}
    addresses = {canonical(a): a for _, packet, _ in accepted for a in packet.get('visible_call_targets', ())}
    for address in addresses.values():
        path, line, name = address['path'], address['line'], address['name']
        if ((path, line) == (seed['path'], seed['declaration_line']) or address['caller_path'] != seed['path']
                or (address['caller_line'], name) not in calls):
            continue
        digest = address.get('target_sha256') or data['versions'].get(path)
        if (not digest or data['versions'].get(path, digest) != digest
                or any(start <= line < end for start, end in known.get((path, digest), ()))):
            continue
        for page in receipts[0]['result'].get('excerpts', ()):
            if (page['path'] != seed['path'] or page.get('column', 0) or
                    not page['line'] <= address['caller_line'] < page['line'] + len(page['text'].splitlines())):
                continue
            uses = _returned_call_use(dict(page, start_line=page['line']), address)
            if uses:
                target = path, line, digest
                ranks[target] = max(ranks.get(target, 0), uses)
    if not ranks:
        return None
    best = max(ranks.values())
    matches = [key for key, score in ranks.items() if score == best]
    if len(matches) != 1:
        return None
    path, line, digest = matches[0]
    return {'role': 'returned_dependency', 'path': path, 'line': line,
            'source_sha256': digest, 'profile': seed['profile']}


def _page_return(s, sid, p, data, root, real, owner, plan, accepted, receipts):
    """Use the ordinary one-read grant at discovery close, after the reviewer's own reads."""
    from review_budget import BudgetStop, decision
    read = _missing_return_read(data, plan, accepted, receipts)
    if not read:
        return
    key = _return_key(plan['key'])
    existing = _target_plan(s, sid, key)
    if existing:
        if existing['reads'] != [read]:
            raise InvalidUpdate('Saved return page differs from its checked source address')
        if _target_progress(s, sid, owner, existing)[2] is None:
            return
    path = read['path']
    if (path not in review_catalog(s, sid, p) or not repo.scoped(path, owner['permissions']['read_paths'])
            or not repo.scoped(path, machine.permissions(s, sid)['read_paths'])
            or repo.usage(s, sid)['decision'] != 'ALLOW'):
        return
    try:
        size = repo.source_size(p['workspace'], path, allow_missing=True)
    except InvalidUpdate:
        return  # The mapped path can become unreadable or be replaced by a link.
    if size is None or size > repo.settings(s, sid)['review_page_kib'] * 1024:
        return
    from section_synthesis import REPORT_CALL_FLOOR
    cost = {'operations': 1, 'source_bytes': max(1, size), 'seconds': 20, 'calls': REPORT_CALL_FLOOR}
    from discovery_control import validated_capacity_plan
    envelope = accepted[-1][1].get('discovery_envelope')
    if envelope and envelope.get('capacity_plan_anchor'):
        holdback = validated_capacity_plan(s, sid, envelope)['holdback']
        for dimension, amount in holdback.items():
            if dimension != 'calls':
                cost[dimension] = cost.get(dimension, 0) + amount
        cost['calls'] = max(cost['calls'], holdback.get('calls', 0))
    task = decision(s, sid, cost)
    if any(frame['decision'] != 'ALLOW' for frame in machine.gates(s, owner['id'], cost) + ([task] if task else [])):
        return
    if not existing:
        with s.db:
            s._audit('PARENT_DISCOVERY_TARGETS', {'version': 5, 'session': sid, 'key': key,
                     'owner': owner['id'], 'reads': [read]})
    try:
        repo.execute(s, sid, p['workspace'], root, 'read', target=path, line=read['line'],
                     read_profile=read['profile'], request_id=_target_request_id(key, 0),
                     resource_check=real, host_discovery=key)
    except (BudgetStop, machine.OrchestrationStop, repo.SourceReadLimitExceeded):
        return  # A concurrent reservation or source growth can consume the last available capacity.


def _finish_focus(s, sid, p, key, accepted, receipts, reason, *, data, root, real):
    if reason in ('evidence_complete', 'proposal_rejected'):
        owner = machine.node(s, p['discovery_owner'])
        _page_return(s, sid, p, data, root, real, owner, _target_plan(s, sid, key), accepted, receipts)
        receipts = receipts + _return_receipts(s, sid, owner, key)
    return _finish(s, sid, p, key, accepted, receipts, reason)


def _advance_targets(s, sid, p, key, owner, data, root, real, accepted, model_receipts, *, questions=False):
    plan = _target_plan(s, sid, key)
    if plan is None:
        from discovery_control import peer_questions
        from review_report import brief
        from review_source_targets import select, symbol_seed
        version = 5 if questions else TARGET_PLAN_VERSION
        controlled = GOVERNOR_VERSION == 1 and SELECTION_VERSION == 3
        if questions and p.get('review_intent_version') == 2 and brief(p)['kind'] == 'implementation':
            version = 7 if controlled else 6
        elif questions and controlled and p.get('child_results') and peer_questions(p):
            version = 8
        planning = dict(p, discovery_question_version=1) if questions else p
        catalog = review_catalog(s, sid, planning)
        first = symbol_seed(data, catalog, p['request']) if version == 7 else None
        # The peer dialogue uses the ordinary broad seed recipe.
        seed_version = 5 if version == 8 else version
        plan = {'version': SYMBOL_PLAN if first else version, 'session': sid, 'key': key, 'owner': owner['id'],
                'reads': [first] if first else select(data, catalog, p['request'], version=seed_version)}
        if version == 8:
            plan['joined_invocations'] = [child['invocation_id'] for child in p['child_results']]
        with s.db:
            s._audit('PARENT_DISCOVERY_TARGETS', plan)
    receipts, skipped, index = _target_progress(s, sid, owner, plan)
    if index is None:
        if plan['version'] >= 5:
            return None  # The architect may investigate remaining gaps from the verified seed reads.
        return _finish(s, sid, p, key, accepted, receipts + model_receipts, _target_reason(skipped),
                       skipped_targets=skipped)
    read = plan['reads'][index]
    try:
        receipt = repo.execute(s, sid, p['workspace'], root, 'read', target=read['path'], line=read['line'],
                               request_id=_target_request_id(key, index), resource_check=real,
                               read_profile=read['profile'], host_discovery=key)
    except repo.SourceReadLimitExceeded as exc:
        if plan['version'] == 1:
            return _finish(s, sid, p, key, accepted, receipts + model_receipts, 'targeted_source_limit')
        skip = dict(_skip_binding(plan, index), required_bytes=exc.required_bytes,
                    page_limit_bytes=exc.page_limit_bytes)
        if not _source_page_limit(s, sid, skip):
            raise
        # The scoped size check stops before opening content or reserving a read.
        with s.db:
            s._audit('PARENT_DISCOVERY_TARGET_SKIPPED', skip)
        skipped.append(_skipped_target(s, sid, plan, index))
    else:
        receipts.append(receipt)
    if plan['version'] < 5 and index + 1 == len(plan['reads']):
        return _finish(s, sid, p, key, accepted, receipts + model_receipts, _target_reason(skipped),
                       skipped_targets=skipped)
    return {'complete': False, 'checkpoint': _state(key, accepted, receipts + model_receipts,
                                                   skipped_targets=skipped),
            'token_usage': None, 'result': None}


def _notes(accepted):
    return [{'summary': proposal['summary'], 'remaining': copy.deepcopy(proposal['remaining']),
             'citation_paths': sorted({entry['path'] for entry in packet['evidence']
                if any(f['page_id'] == entry['id'] for f in __import__('review_role').findings(proposal))})}
            for _, packet, proposal in accepted]


def memory(s, p, budget, *, materialize=False):
    import retained_context
    return retained_context.conversation_view(s, p, budget, system=role.SYSTEM,
                                               schema_for=role.schema, materialize=materialize)

def _protected_cost(budget, packet, schema):
    return {'calls': 3, 'tokens': 3*(budget.charge(role.SYSTEM, packet, schema)+budget.response_reserve),
            'operations': 1}


def _request_funding(s, sid, owner, budget, packet, schema, cause, *, provider=None):
    """Expose a real financial denial only after the same physical packet fits.

    This is a measurement, not a changed dispatch allocation. The existing
    working-set shortage supplies its byte charge when mandatory pins/latest
    turn cannot yet be materialized under the current financial share.
    """
    if packet.get('discovery_selection_version') == 3:
        return _fund_active_source(s, sid, owner, budget, packet, schema, provider)
    if packet.get('discovery_selection_version') not in (1, 2) or budget.context_profile != 2:
        return
    # The existing memory planner also reserves this repair allowance. Use
    # that same packet for the physical proof and financial gate so a minimal
    # grant can reconstruct its mandatory working set on the next fit.
    probe = dict(packet, repair={'errors': ['x'*140]*2})
    measured = budget
    shortage = cause
    for _ in range(4):
        try:
            probe['memory'] = memory(s, probe, measured, materialize=True)
            break
        except ContextBudgetExceeded as exc:
            shortage = exc
            required = getattr(shortage, 'budget', {}).get('required_input')
            if type(required) is not int or required < 0:
                return
            limit = required + budget.response_reserve
            if limit <= measured.input_limit:
                return
            measured = budget.with_limits(reservation_limit=limit)
    else:
        return
    from context_window import check
    try:
        actual = dict(probe)
        if 'repair' in packet: actual['repair'] = packet['repair']
        else: actual.pop('repair', None)
        check(budget, role.SYSTEM, actual, schema, planning=True)
        check(budget, role.SYSTEM, probe, schema, planning=True)
    except ContextBudgetExceeded:
        return  # More task units cannot repair a physical window overflow.
    machine.allowed(machine.gates(s, owner['id'], _protected_cost(budget, probe, schema)))
    from review_budget import require
    require(s, sid, _protected_cost(budget, probe, schema))


def _fund_active_source(s, sid, owner, budget, packet, schema, provider, *, planning_only=False):
    """Distinguish financial shortage from physical overflow for a new page.

    The current provider's trusted metadata supplies a conservative physical
    bound for Ollama. Exact-window providers retain their existing counter.
    Neither path changes a dispatch budget or grants capacity directly.
    """
    probe = dict(packet, repair={'errors': ['x'*140]*2})
    if budget.context_profile == 2:
        physical = budget
        for _ in range(4):
            try:
                probe['memory'] = memory(s, probe, physical, materialize=True)
                break
            except ContextBudgetExceeded as exc:
                required = getattr(exc, 'budget', {}).get('required_input')
                if type(required) is not int or required < 0:
                    return False
                limit = required + budget.response_reserve
                if limit <= physical.input_limit:
                    return False
                physical = physical.with_limits(reservation_limit=limit)
        else:
            return False
        from context_window import check
        try:
            actual = dict(probe)
            if 'repair' in packet: actual['repair'] = packet['repair']
            else: actual.pop('repair', None)
            check(physical, role.SYSTEM, actual, schema, planning=True)
            proof = check(physical, role.SYSTEM, probe, schema, planning=True)
        except ContextBudgetExceeded:
            return False
        capacity = proof['capacity']
        basis = proof['basis']
    else:
        metadata = getattr(provider, 'context_metadata', None)
        if not isinstance(metadata, dict):
            return False
        from model_context import allocation
        installed, _ = allocation(metadata)
        physical = Budget(installed.context_limit, budget.response_reserve, budget.template_reserve)
        try:
            probe['memory'] = memory(s, probe, physical, materialize=True)
            actual = dict(probe)
            if 'repair' in packet: actual['repair'] = packet['repair']
            else: actual.pop('repair', None)
            physical.check(role.SYSTEM, actual, schema)
            charge = physical.check(role.SYSTEM, probe, schema)
        except ContextBudgetExceeded:
            return False
        from smriti_adapter import SmritiAdapter
        capacity = SmritiAdapter().context(charge, budget.response_reserve, physical.context_limit)
        basis = 'conservative_utf8_upper_bound'
    if planning_only:
        from smriti_adapter import SmritiAdapter
        return {'physical_fit': True, 'basis': basis, 'physical_capacity': capacity,
            'allocation_capacity': SmritiAdapter().context(
                budget.charge(role.SYSTEM, probe, schema), budget.response_reserve, budget.input_limit)}
    with s.db:
        s._audit('DISCOVERY_ACTIVE_PAGE_FIT', {'session': sid, 'owner': owner['id'],
            'model': getattr(provider, 'model', None), 'basis': basis,
            'capacity': capacity, 'context_limit': physical.context_limit,
            'source_receipt': (packet.get('active_source_page') or {}).get('receipt')})
    cost = _protected_cost(budget, probe, schema)
    machine.allowed(machine.gates(s, owner['id'], cost))
    from review_budget import require
    require(s, sid, cost)
    return True


def _state(key, accepted, receipts, *, complete=False, reason=None, control=None, skipped_targets=()):
    result = {'version': VERSION, 'key': key, 'invocations': [iid for iid, _, _ in accepted],
              'receipts': [r['id'] for r in receipts], 'complete': complete, 'stop_reason': reason}
    if control is not None:
        result['governor_stop'] = copy.deepcopy(control)
    if skipped_targets:
        result['skipped_targets'] = copy.deepcopy(list(skipped_targets))
    return result


def _entries(s, sid, workspace, receipts):
    available = repo.evidence(s, sid, workspace)
    result = []
    for record in receipts:
        for entry in record['result'].get('excerpts', []):
            actual = available.get(entry['id'])
            if not actual:
                raise PageFault('Discovery source changed: ' + entry['path'], code='source_changed', key=entry['path'])
            result.append(actual)
    return result


def _page_working_set(s, sid, workspace, receipts, accepted):
    """Latest requested page wins; accepted deliveries retire only exact units."""
    entries = _entries(s, sid, workspace, receipts)
    reads = [r for r in receipts if r['operation']['kind'] == 'read' and r['result']['status'] == 'ok']
    by_id = {entry['id']: entry for entry in entries}
    seen = {entry['id'] for _, packet, _ in accepted for entry in packet['evidence']
            if entry['id'] in by_id and canonical(entry) == canonical(by_id[entry['id']])}
    pages = [(record, [by_id[e['id']] for e in record['result'].get('excerpts', [])
                       if e['id'] not in seen]) for record in reads]
    if not pages or not pages[-1][1]:
        return entries, None, [], pages
    record, unread = pages[-1]
    # Earlier accepted windows can leave a gap. Each delivered prefix remains
    # contiguous, rather than joining unseen text around that gap.
    units = record['result']['excerpts']; first = next(i for i, e in enumerate(units) if e['id'] == unread[0]['id'])
    prefix = []
    for entry in units[first:]:
        if entry['id'] in seen: break
        prefix.append(by_id[entry['id']])
    older = [entry for entry in entries if entry['receipt'] != record['id']]
    return older, (record, unread), prefix, pages


def _page_view(active, prefix):
    if active is None: return None
    record, unread = active
    if not prefix: raise ContextBudgetExceeded('No coherent unread source unit fits the discovery context')
    final = prefix[-1]
    end = final.get('end_position')
    if 'end_position' not in final:
        cursor = record['result'].get('next_cursor')
        end = {key: cursor[key] for key in ('line', 'column')} if cursor else None
    remaining = [entry for entry in unread if entry['id'] not in {item['id'] for item in prefix}]
    return {'version': 1, 'receipt': record['id'], 'path': prefix[0]['path'],
            'unit_ids': [e['id'] for e in unread], 'prefix': [e['id'] for e in prefix],
            'total_units': len(record['result']['excerpts']), 'start_line': prefix[0]['line'],
            'column': prefix[0].get('column', 0), 'end_position': end,
            'partial_page': bool(remaining), 'next_fresh_position':
                {'line': remaining[0]['line'], 'column': remaining[0].get('column', 0)} if remaining else None}


def _page_toc(pages, limit):
    result = []
    for _, unread in reversed(pages[:-1]):
        if not unread: continue
        first = unread[0]
        item = {'path': first['path'], 'start_line': first['line'],
                'column': first.get('column', 0), 'unread_units': len(unread)}
        if len(canonical(result + [item]).encode()) <= limit: result.append(item)
    return result


def _supplied_progress_rows(s, sid, workspace, receipts, accepted):
    """Positions actually supplied in accepted calls, never review claims."""
    available = {entry['id']: entry for entry in _entries(s, sid, workspace, receipts)}
    supplied = {}
    for ordinal, (_, packet, _) in enumerate(accepted):
        for entry in packet['evidence']:
            actual = available.get(entry['id'])
            # Older recipes could supply only part of a unit. Do not promote
            # that substring to a claim that the whole unit was delivered.
            if actual and canonical(entry) == canonical(actual):
                supplied[entry['id']] = (actual, ordinal)
    paths = {}
    for entry, ordinal in supplied.values():
        row = paths.setdefault(entry['path'], {'path': entry['path'], 'units': [], 'recent': ordinal})
        start = (entry['line'], entry.get('column', 0))
        supplied_end = entry.get('end_position')
        if isinstance(supplied_end, dict):
            # A unit may end between CR and LF, so the whole-source reader's
            # receipt position takes precedence over splitting this substring.
            end = (supplied_end['line'], supplied_end['column'])
        else:
            # Match repository paging's splitlines(True), including CR and
            # Unicode separators. The sentinel preserves a trailing empty line
            # for coordinate arithmetic only; it never becomes source evidence.
            lines = (entry['text'] + '\0').splitlines(True)
            end = (start[0] + len(lines) - 1,
                   (start[1] if len(lines) == 1 else 0) + len(lines[-1]) - 1)
        row['units'].append((start, end, entry.get('end_position', False) is None,
                             ordinal, entry['receipt']))
        row['recent'] = max(row['recent'], ordinal)
    result = []
    for row in paths.values():
        spans = []
        for start, end, eof, recent, _ in sorted(row['units']):
            if spans and start <= spans[-1][1]:
                previous = spans[-1]
                spans[-1] = (previous[0], max(previous[1], end), previous[2] or eof,
                             max(previous[3], recent))
            else:
                spans.append((start, end, eof, recent))
        prior = []; overlaps = 0; reads = 0
        for record in receipts:
            if record['operation']['kind'] != 'read': continue
            positions = [(start, end) for start, end, _, _, rid in row['units'] if rid == record['id']]
            if not positions: continue
            reads += 1
            overlaps += any(a < d and c < b for a, b in positions for c, d in prior)
            prior.extend(positions)
        result.append({'path': row['path'], 'spans': spans, 'recent': row['recent'],
                       'read_pages': reads, 'overlapping_read_pages': overlaps})
    return sorted(result, key=lambda row: (-row['recent'], row['path']))


def _progress_view(rows, limit):
    if type(limit) is not int or not 512 <= limit <= 2048:
        raise InvalidUpdate('Invalid supplied source progress allocation')
    result = {'meaning': 'Previously supplied source; not reviewed or understood.',
              'total_paths': len(rows), 'total_spans': sum(len(row['spans']) for row in rows),
              'read_pages': sum(row['read_pages'] for row in rows),
              'overlapping_read_pages': sum(row['overlapping_read_pages'] for row in rows),
              'omitted_paths': len(rows), 'omitted_spans': sum(len(row['spans']) for row in rows),
              'paths': []}
    for source in rows:
        row = {'path': source['path'], 'spans': [], 'read_pages': source['read_pages'],
               'overlapping_read_pages': source['overlapping_read_pages']}
        candidate = copy.deepcopy(result)
        candidate['paths'].append(row); candidate['omitted_paths'] -= 1
        if len(canonical(candidate).encode()) > limit: continue
        for start, end, eof, _ in sorted(source['spans'], key=lambda span: (-span[3], span[0])):
            span = {'start_line': start[0], 'column': start[1],
                    'end_position': None if eof else {'line': end[0], 'column': end[1]}}
            trial = copy.deepcopy(candidate)
            trial['paths'][-1]['spans'].append(span)
            trial['paths'][-1]['spans'].sort(key=lambda item: (item['start_line'], item['column']))
            trial['omitted_spans'] -= 1
            if len(canonical(trial).encode()) <= limit: candidate = trial
        result = candidate
    return result


def supplied_source_progress(s, sid, workspace, receipts, accepted, limit):
    return _progress_view(_supplied_progress_rows(s, sid, workspace, receipts, accepted), limit)


def memory_directory(sid, key):
    """Shared bounded content-addressed directory; labels never replace leaves."""
    pages, parents = {}, {}
    work = {'pages_built': 0, 'index_pages_built': 0, 'historical_roots_checked': 0}
    def put(body):
        ref = sha('discovery-memory-v1:' + canonical([sid, key, body]))
        pages[ref] = dict(ref=ref, **copy.deepcopy(body))
        work['pages_built'] += 1
        work['index_pages_built'] += body['kind'] in ('index', 'working_memory_root')
        if body['kind'] in ('index', 'working_memory_root') and len(canonical(pages[ref]).encode()) > 512:
            raise ContextBudgetExceeded('A mandatory working-memory index page cannot fit')
        for link in body.get('links', []): parents[link['ref']] = ref
        return ref
    def label(text):
        if len(canonical(text).encode()) <= 48: return text
        text = text[:45]  # JSON encoding never uses fewer bytes than characters.
        while len(canonical(text + '...').encode()) > 48:
            text = text[:-1]
        return text + '...'
    def index(name, links):
        # Bounded nested groups keep the mandatory root small at any journal
        # size. The full path/text lives in a leaf, never in an abbreviated label.
        def fits(items):
            return len(canonical({'ref': '0'*64, 'kind': 'index', 'label': name, 'links': items}).encode()) <= 512
        level = links
        while not fits(level):
            groups, current = [], []
            for link in level:
                if current and not fits(current + [link]):
                    groups.append(current); current = []
                if not fits([link]):
                    raise ContextBudgetExceeded('A mandatory working-memory index address cannot fit')
                current.append(link)
            if current: groups.append(current)
            if len(groups) >= len(level):
                raise ContextBudgetExceeded('The working-memory directory cannot be nested within its page bound')
            level = [{'label': name + ' ' + str(n + 1),
                      'ref': put({'kind': 'index', 'label': name, 'links': group})}
                     for n, group in enumerate(groups)]
        return put({'kind': 'index', 'label': name, 'links': level})
    return {'pages': pages, 'parents': parents, 'put': put, 'index': index,
            'label': label, 'work': work}


def _memory_graph(sid, key, accepted, receipts, seed_ids=frozenset()):
    """Address the verified journal, without turning its notes into authority."""
    directory = memory_directory(sid, key)
    pages, parents, work = (directory[k] for k in ('pages', 'parents', 'work'))
    put, index, label = (directory[k] for k in ('put', 'index', 'label'))
    note_refs, source_refs = {}, {}
    notes = _notes(accepted)
    note_links = []
    for ordinal, ((iid, packet, proposal), note) in enumerate(zip(accepted, notes)):
        ref = put({'kind': 'working_note_unverified', 'checkpoint': iid,
                   'ordinal': ordinal + 1, 'note': copy.deepcopy(note)})
        note_refs[iid] = ref
        note_links.append({'label': label(str(ordinal + 1) + ': ' + note['summary']), 'ref': ref})
    source_links = []
    for record in receipts:
        if record['operation'].get('invocation_id') not in note_refs and record['id'] not in seed_ids:
            raise InvalidUpdate('Working-memory source receipt is outside its accepted journal')
        groups = {}
        for entry in record['result'].get('excerpts', []):
            groups.setdefault(entry['path'], []).append(entry)
        for path, entries in sorted(groups.items()):
            ref = put({'kind': 'source_page_index', 'path': path,
                       'receipt': record['id'], 'operation': record['operation']['kind'],
                       'meaning': 'Saved source lookup; not reviewed or understood.',
                       'positions': [{'line': e['line'], 'column': e.get('column', 0)} for e in entries],
                       'units': len(entries)})
            source_refs.setdefault(path, []).append(ref)
            source_links.append({'label': label(path), 'ref': ref})
    # Keep historical *addresses* from their accepted deliveries. Missing
    # historical subtrees are reconstructed only when a known ref is requested,
    # rather than rebuilding every accepted prefix during every model step.
    old_roots = []
    for ordinal, (_, packet, _) in enumerate(accepted):
        if packet.get('discovery_memory_version') != 1: continue
        work['historical_roots_checked'] += 1
        saved = packet.get('discovery_memory_root') or {}
        body = {k: v for k, v in saved.items() if k != 'ref'}
        ref = sha('discovery-memory-v1:' + canonical([sid, key, body]))
        if saved.get('ref') != ref or saved.get('kind') != 'working_memory_root':
            raise InvalidUpdate('Historical working-memory root belongs to another journal')
        pages[ref] = copy.deepcopy(saved)
        old_roots.append({'label': str(ordinal), 'ref': ref})
    note_index = index('notes', note_links)
    source_index = index('sources', source_links)
    history_index = index('history', old_roots)
    root = put({'kind': 'working_memory_root', 'notes': len(notes), 'source_pages': len(source_links),
                'latest_note': note_refs[accepted[-1][0]] if accepted else None,
                'links': [{'label': 'notes', 'ref': note_index},
                          {'label': 'sources', 'ref': source_index},
                          {'label': 'history', 'ref': history_index}]})
    if len(canonical(pages[root]).encode()) > 512:
        raise ContextBudgetExceeded('The mandatory working-memory root cannot fit its page')
    return {'root': root, 'pages': pages, 'parents': parents, 'note_refs': note_refs,
            'source_refs': source_refs, 'work': work, 'resolved_prefixes': {}, 'seed_ids': seed_ids}


def _memory_resolve(graph, ref, sid, key, accepted, receipts):
    if ref in graph['pages']: return
    for count, (_, packet, _) in enumerate(accepted):
        if packet.get('discovery_memory_version') != 1: continue
        delivered = [packet['discovery_memory_root'], *packet.get('discovery_memory_pages', [])]
        known = {page['ref'] for page in delivered}
        known.update(link['ref'] for page in delivered for link in page.get('links', []))
        if ref not in known: continue
        if count not in graph['resolved_prefixes']:
            ids = {iid for iid, _, _ in accepted[:count]}
            prior = _memory_graph(sid, key, accepted[:count],
                [r for r in receipts if r['operation'].get('invocation_id') in ids or r['id'] in graph['seed_ids']],
                graph['seed_ids'])
            if prior['root'] != packet['discovery_memory_root']['ref']:
                raise InvalidUpdate('Historical working-memory directory changed')
            graph['resolved_prefixes'][count] = prior
        prior = graph['resolved_prefixes'][count]
        if ref not in prior['pages']: continue
        for address, page in prior['pages'].items():
            if address in graph['pages'] and canonical(graph['pages'][address]) != canonical(page):
                raise InvalidUpdate('Working-memory content address changed')
            graph['pages'][address] = copy.deepcopy(page)
        for address, parent in prior['parents'].items(): graph['parents'].setdefault(address, parent)
        return
    raise InvalidUpdate('Working-memory page was not advertised by this accepted journal')


def _memory_selection(packet, accepted, graph, sid, key, receipts):
    """Recall exact older notes from committed topic hints, rather than reread."""
    from review_context import retrieval_hints
    latest = accepted[-1][2] if accepted else {}
    last_tool = packet['repository'].get('last_tool') or {}
    active = packet.get('active_source_page') or {}
    text = '\n'.join([packet['request'], *latest.get('remaining', []),
                      canonical(last_tool), active.get('path', '')])
    paths, _ = retrieval_hints([text], graph['source_refs'])
    paths = list(dict.fromkeys([*( [active['path']] if active.get('path') else []), *paths]))
    note_ids = [accepted[-1][0]] if accepted else []
    refs = []
    # Earlier accepted deliveries that actually carried this file take
    # precedence over a note merely requesting its first read.
    for path in paths[:2]:
        candidates = [iid for iid, p, _ in accepted[:-1]
                      if any(e['path'] == path for e in p['evidence'])]
        if not candidates:
            candidates = [iid for iid, _, proposal in accepted[:-1]
                          if proposal['tool'].get('target') == path]
        if candidates: note_ids.append(candidates[0])
        saved = graph['source_refs'].get(path, [])
        refs.extend(saved[:1] + saved[-1:])
    # Existing remaining text can name a known page address. It never grants
    # access to a foreign journal, scope or file.
    advertised = set(graph['pages'])
    for _, old, _ in accepted:
        if old.get('discovery_memory_version') != 1: continue
        delivered = [old['discovery_memory_root'], *old.get('discovery_memory_pages', [])]
        advertised.update(page['ref'] for page in delivered)
        advertised.update(link['ref'] for page in delivered for link in page.get('links', []))
    for ref in sorted(advertised):
        if ref in text:
            _memory_resolve(graph, ref, sid, key, accepted, receipts)
            refs.append(ref)
    wanted = set(refs) | {graph['note_refs'][iid] for iid in note_ids}
    selected = {graph['root']}
    for ref in wanted:
        while ref not in selected:
            selected.add(ref); ref = graph['parents'][ref]
    note_ids = [iid for iid, _, _ in accepted if iid in set(note_ids)]
    def depth(ref):
        level = 0
        while ref != graph['root']:
            level += 1; ref = graph['parents'][ref]
        return level
    return note_ids, sorted(selected, key=lambda ref: (depth(ref), ref))


def _bind_memory(packet, sid, key, accepted, receipts, seeds=()):
    graph = _memory_graph(sid, key, accepted, receipts, frozenset(r['id'] for r in seeds))
    note_ids, selected = _memory_selection(packet, accepted, graph, sid, key, receipts)
    packet['discovery_memory_root'] = copy.deepcopy(graph['pages'][graph['root']])
    packet['discovery_memory_pages'] = [copy.deepcopy(graph['pages'][ref]) for ref in selected
                                         if ref != graph['root']]
    packet['discovery_memory_note_ids'] = note_ids
    packet['discovery_notes_unverified'] = [note for (iid, _, _), note in zip(accepted, _notes(accepted))
                                             if iid in set(note_ids)]
    packet['discovery_notes_start'] = 0


def _check_memory(s, sid, packet, accepted, receipts, seeds=()):
    # Even an evicted page's index must refer to current in-scope receipts.
    # Lookup addresses never bypass repository freshness or task permissions.
    _entries(s, sid, packet['workspace'], receipts)
    expected = copy.deepcopy(packet)
    _bind_memory(expected, sid, packet['discovery_key'], accepted, receipts, seeds)
    for name in ('discovery_memory_root', 'discovery_memory_pages', 'discovery_memory_note_ids',
                 'discovery_notes_unverified', 'discovery_notes_start'):
        if canonical(packet.get(name)) != canonical(expected.get(name)):
            raise InvalidUpdate('Discovery working-memory journal changed: ' + name)


def _source_recall(packet, accepted, entries, fresh_units=()):
    """Choose whole verified source units, never a semantic-completion claim."""
    from review_context import EvidenceFocus, retrieval_hints
    latest = '\n'.join(accepted[-1][2]['remaining']) if accepted else ''
    recent, user = EvidenceFocus(latest), EvidenceFocus(packet['request'])
    fresh_ids = {entry['id'] for entry in fresh_units}
    unread = set((packet.get('active_source_page') or {}).get('unit_ids', []))
    leaves = [page for page in packet['discovery_memory_pages'] if page['kind'] == 'source_page_index']
    by_path = {}
    for page in leaves:
        for entry in entries:
            if (entry['receipt'] == page['receipt'] and entry['path'] == page['path']
                    and (entry['id'] not in unread or entry['id'] in fresh_ids)):
                by_path.setdefault(entry['path'], {})[entry['id']] = entry
    preferred, _ = retrieval_hints([latest, packet['request']], by_path)
    paths = preferred + sorted(set(by_path) - set(preferred))
    required, focused = [], []
    for path in paths:
        addresses = [page for page in leaves if page['path'] == path]
        explicit_receipts = {page['receipt'] for page in addresses if page['ref'] in latest}
        names = '|'.join(re.escape(name) for name in {path, Path(path).name})
        lines = {int(n) for n in re.findall('(?:' + names + r')(?:#L|:|\s+line\s+)(\d+)', latest, re.I)}
        def score(entry):
            end = entry.get('end_position')
            if not isinstance(end, dict):
                parts = (entry['text'] + '\0').splitlines(True)
                end = {'line': entry['line'] + len(parts) - 1,
                       'column': (entry.get('column', 0) if len(parts) == 1 else 0) + len(parts[-1]) - 1}
            last_line = end['line'] if end['column'] else end['line'] - 1
            exact_line = any(entry['line'] <= line <= last_line for line in lines)
            return (not exact_line, entry['receipt'] not in explicit_receipts,
                    -recent.strength(entry['text']), -user.strength(entry['text']),
                    entry['id'] not in fresh_ids, entry['line'], entry.get('column', 0), entry['id'])
        ordered = sorted(by_path[path].values(), key=score)
        required.append(ordered[0])
        focused.extend(entry['id'] for entry in ordered)
    descriptor = {'required_unit_ids': [entry['id'] for entry in required],
                  'focused_unit_ids': focused,
                  'source_refs': sorted({page['ref'] for page in leaves})}
    return descriptor, required


def _recall_order(older, required, focused, prefix):
    protected = {entry['id'] for entry in required + prefix}
    available = {entry['id']: entry for entry in older if entry['id'] not in protected}
    promoted = [available[eid] for eid in focused if eid in available]
    focused_ids = set(focused)
    optional = [entry for entry in older if entry['id'] in available and entry['id'] not in focused_ids]
    prefix_ids = {entry['id'] for entry in prefix}
    return optional + promoted + [entry for entry in required if entry['id'] not in prefix_ids] + prefix


def _check_source_recall(s, sid, packet, accepted, receipts, older, prefix, fresh_units):
    entries = _entries(s, sid, packet['workspace'], receipts)
    expected, required = _source_recall(packet, accepted, entries, fresh_units)
    if canonical(packet.get('discovery_source_recall')) != canonical(expected):
        raise InvalidUpdate('Discovery recalled source selection changed')
    fresh_minimum = max([1] + [n + 1 for n, entry in enumerate(fresh_units)
                              if entry['id'] in set(expected['required_unit_ids'])]) if fresh_units else 0
    if len(prefix) < fresh_minimum:
        raise InvalidUpdate('Discovery fresh prefix omits a required source focus unit')
    ordered = _recall_order(older, required, expected['focused_unit_ids'], prefix)
    floor = _recall_order([], required, [], prefix)
    supplied = packet['evidence']
    suffix = ordered[len(ordered)-len(supplied):] if supplied else []
    if len(supplied) < len(floor) or canonical(supplied) != canonical(suffix):
        raise InvalidUpdate('Discovery recalled source floor or ordering changed')


def _shrink_optional(packet, data, request, latest, active, prefix, pages, progress_rows=None):
    """Retire reconstructible context before any newly earned source unit."""
    from chat_runtime import excerpts
    from review_context import discovery_catalog, discovery_symbols, overview
    if packet['discovery_notes_unverified'] and packet.get('discovery_memory_version') != 1:
        packet['discovery_notes_unverified'].pop(0); packet['discovery_notes_start'] += 1
    elif packet['discovery_catalog_bytes'] > 512:
        packet['discovery_catalog_bytes'] = max(512, packet['discovery_catalog_bytes'] * 4 // 5)
        packet['catalog_window'] = discovery_catalog(data, packet['repository']['catalog'],
            packet['discovery_catalog_bytes'], request, latest)
    elif packet['discovery_map_bytes'] > 512:
        packet['discovery_map_bytes'] = max(512, packet['discovery_map_bytes'] * 4 // 5)
        packet['workspace_map'] = overview(data, packet['discovery_map_bytes'], request, version=3)
    elif packet['discovery_symbol_bytes'] > 512:
        packet['discovery_symbol_bytes'] = max(512, packet['discovery_symbol_bytes'] * 4 // 5)
        packet['readable_symbols'] = discovery_symbols(data, packet['discovery_symbol_bytes'], request, latest)
    elif packet['discovery_page_toc_bytes'] > 512:
        packet['discovery_page_toc_bytes'] = max(512, packet['discovery_page_toc_bytes'] * 4 // 5)
        packet['source_page_toc'] = _page_toc(pages, packet['discovery_page_toc_bytes'])
    elif packet.get('discovery_progress_version') == 1 and packet['discovery_progress_bytes'] > 512:
        packet['discovery_progress_bytes'] = max(512, packet['discovery_progress_bytes'] * 4 // 5)
        packet['supplied_source_progress'] = _progress_view(progress_rows, packet['discovery_progress_bytes'])
    elif packet['discovery_child_start'] < len(packet.get('child_results', [])):
        packet['discovery_child_start'] += 1
    elif packet['initial_excerpt_bytes'] > 64:
        packet['initial_excerpt_bytes'] = max(64, packet['initial_excerpt_bytes'] * 4 // 5)
        packet['initial_excerpts'] = excerpts(data['sources'], request, packet['initial_excerpt_bytes'],
                                               data['graph'], whole_lines=True, recipe_version=3)
    elif packet.get('discovery_source_recall_version') == 1:
        protected = set(packet['discovery_source_recall']['required_unit_ids']) | {entry['id'] for entry in prefix}
        if not packet['evidence'] or packet['evidence'][0]['id'] in protected: return False
        packet['evidence'].pop(0)
    elif len(packet['evidence']) > len(prefix):
        packet['evidence'].pop(0)
    else:
        return False
    return True


def read_paths(s, sid, p):
    # Readiness uses successful, current read receipts. Search hits and model
    # notes cannot become inspected-file coverage.
    owner, key = scope(s, sid, p)
    accepted = _accepted(s, sid, history(s, sid, key))
    return _read_paths(s, sid, p, _target_receipts(s, sid, owner, key) + _tool_receipts(s, sid, accepted))


def _read_paths(s, sid, p, receipts):
    reads = [record for record in receipts if record['operation']['kind'] == 'read'
             and record['result']['status'] == 'ok']
    return sorted({entry['path'] for entry in _entries(s, sid, p['workspace'], reads)
                   if entry['text'].strip()})


def _delivered_duplicate(record, packets):
    """Check the exact earlier receipt, including the starting unit of a read."""
    op, result = record['operation'], record['result']
    rid = record['id']
    if op['kind'] == 'list':
        return any(last.get('receipt') == rid and last.get('files') == result['files']
                   for p in packets for last in [p['repository'].get('last_tool') or {}]), []
    rows = result['excerpts']
    if not rows and op['kind'] == 'search':
        return any(last.get('receipt') == rid and last.get('status') == 'ok'
                   and last.get('matches_or_excerpts') == 0
                   for p in packets for last in [p['repository'].get('last_tool') or {}]), []
    units = {row['id']: row for row in rows}
    supplied = {page['id'] for p in packets for page in p['evidence']
                if page.get('receipt') == rid and page['id'] in units and page.get('text')
                and all(page.get(k) == units[page['id']].get(k) for k in ('path', 'line', 'column', 'sha256', 'text'))}
    if op['kind'] == 'read' and (not rows or rows[0]['id'] not in supplied):
        return False, []
    return bool(supplied), [row['id'] for row in rows if row['id'] in supplied][:5]


def _rejected_acquisition(s, env, packet, receipt, accepted, receipts):
    from discovery_control import check_recovery_tool
    from model_packet import bind_output
    proposal = receipt.get('proposal')
    interface = env.get('model_interface')
    if (not isinstance(proposal, dict) or not interface or receipt.get('failure_kind')
            or 'transport_failure' in receipt):
        return {}
    raw = {key: proposal.get(key) for key in ('tool', 'summary', 'remaining')}
    if sha(canonical(raw)) != receipt.get('model_response_hash'):
        return {}
    try:
        bound, fields = bind_output('architect', packet, env['schema'], raw, interface['version'])
    except (InvalidUpdate, ValueError, TypeError, KeyError):
        return {}
    if bound != proposal or fields != receipt.get('host_fields'):
        return {}
    tool = raw['tool']
    kind = tool['kind']
    if (kind not in ('read', 'search', 'list')
            or tool['target'] and tool['target'] not in packet['repository']['catalog']):
        return {}
    delivered_packets = [p for _, p, _ in accepted if p['discovery_key'] == packet['discovery_key']] + [packet]
    feedback = {}
    for record in reversed(receipts):
        op = record['operation']
        if op['session'] != env['session'] or op['contract_hash'] != env['contract_hash']:
            continue
        # Replay precisely the guard that raised the recorded admission error.
        # No tool is dispatched, and other kinds of rejection stay opaque.
        try:
            check_recovery_tool(packet, tool, [record])
        except InvalidUpdate as exc:
            if receipt['admission']['errors'] != [str(exc)]:
                continue
        else:
            continue
        delivered, pages = _delivered_duplicate(record, delivered_packets)
        if not feedback or delivered:
            feedback = {'code': 'already_supplied' if delivered else 'already_acquired',
                        'operation': kind, 'prior_receipt': record['id']}
            if kind in ('read', 'search') and op['target']:
                feedback['path'] = op['target']
            if kind == 'read':
                feedback['line'] = op['line']
            if pages:
                feedback['supplied_page_ids'] = pages
        if delivered:
            break
    if not feedback:
        return {}
    run = s.run(env['run_id'])
    if (run['session'] != env['session'] or not any(event['kind'] == 'DISPATCH'
            and event['data'].get('invocation_id') == env['id'] and event['data'].get('role') == 'architect'
            for event in run['events'])):
        raise InvalidUpdate('Rejected discovery operation has no matching protocol dispatch')
    result = {'rejection': feedback}
    questions = [q.strip() for q in raw['remaining'] if isinstance(q, str)
                 and 0 < len(q.strip()) <= 160 and q.strip().isprintable()][:2]
    if questions:
        result['rejected_questions_unverified'] = questions
    return result


def _bridge_exchange(s, sid, records, accepted, receipts):
    replies = [(iid, packet, receipt) for iid, packet, receipt in records if 'discovery_bridge' in packet]
    if not replies:
        return None
    if len(replies) != 1:
        raise InvalidUpdate('Discovery bridge already received a reply')
    iid, packet, receipt = replies[0]
    exchange = {'invocation_id': iid, 'question': packet['discovery_bridge']['question'],
                'operator': None, 'status': 'rejected'}
    if 'peer_questions' in packet['discovery_bridge']:
        exchange['peer_questions'] = copy.deepcopy(packet['discovery_bridge']['peer_questions'])
    if receipt['status'] != 'accepted':
        from chat_runtime import rejected_review_receipt
        env, checked_packet, checked_receipt, _ = rejected_review_receipt(s, sid, iid, 'architect')
        if checked_packet != packet or checked_receipt != receipt:
            raise InvalidUpdate('Discovery bridge reply differs from its rejected receipt')
        before = {row[0] for row in records[:records.index(replies[0])]}
        exchange.update(_rejected_acquisition(s, env, packet, receipt,
                                              [item for item in accepted if item[0] in before], receipts))
        return exchange
    proposal = next(proposal for decision, _, proposal in accepted if decision == iid)
    kind = proposal['tool']['kind']
    exchange.update(operator=kind, status='existing_evidence' if kind == 'report' else 'unresolved',
                    summary_unverified=proposal['summary'][:400],
                    remaining_unverified=[gap[:160] for gap in proposal['remaining'][:2]])
    effect = next((record for record in receipts if record['operation'].get('invocation_id') == iid), None)
    if effect:
        result = effect['result']
        exchange['receipt_id'] = effect['id']
        if result['status'] == 'ok' and (result.get('excerpts') or result.get('files')):
            exchange['status'] = 'inspected'
            for following, next_packet, answer in accepted:
                delivered = next_packet.get('discovery_reply_result') or {}
                if (next_packet.get('discovery_previous') == iid
                        and (next_packet['repository'].get('last_tool') or {}).get('receipt') == effect['id']
                        and delivered.get('receipt') == effect['id'] and delivered.get('delivered') is True):
                    exchange.update(after_tool_invocation_id=following,
                                    after_tool_summary_unverified=answer['summary'][:400],
                                    after_tool_remaining_unverified=[gap[:160] for gap in answer['remaining'][:2]])
                    break
    return exchange


def _acquisition_step(plan, control, exchange):
    if exchange and exchange['status'] != 'inspected':
        return 'finish'
    routing = control['kernel']
    if routing['suggested_recovery'] != 'synthesize_partial':
        return 'continue'
    if routing['decision'] != 'BRIDGE' or not plan or plan['version'] not in BRIDGE_PLANS:
        return 'finish'
    if not exchange:
        return 'offer'
    # The existing governor needs consecutive novel results to clear yellow/red.
    # Let the selector interpret a genuinely advancing tool result on an ordinary
    # budgeted call. A second stagnant frontier cannot re-arm the exchange.
    return 'continue' if control['progress']['recovery_streak'] > 0 else 'finish'


def _reply_result(exchange, receipts, packet):
    last = packet['repository'].get('last_tool') or {}
    if (exchange and exchange.get('receipt_id') and last.get('receipt') == exchange['receipt_id']
            and packet['discovery_previous'] == exchange['invocation_id']):
        from discovery_control import reply_result
        return reply_result(exchange, receipts, packet)
    return None


def _finish_bridge(s, sid, p, key, records, accepted, receipts):
    reply = _bridge_exchange(s, sid, records, accepted, receipts)
    packet = next(packet for iid, packet, _ in records if iid == reply['invocation_id'])
    return _finish(s, sid, p, key, accepted, receipts, 'governor_bridge_' + reply['status'],
                   control={'version': 1, 'reason': 'source_acquisition_bridge', 'kernel': packet['discovery_control']['kernel']})


def _coverage(s, sid, p, accepted, receipts, reason):
    result = {'stop_reason': reason, 'model_steps': len(accepted),
              'tool_results': len(receipts), 'exhaustive_semantic_review': False}
    if p.get('discovery_selection_version') in (1, 2, 3):
        result['read_files'] = _read_paths(s, sid, p, receipts)
    if skipped := p.get('evidence_discovery', {}).get('skipped_targets'):
        result['skipped_targets'] = [{key: item[key] for key in (
            'path', 'line', 'reason', 'required_bytes', 'page_limit_bytes')} for item in skipped]
        result['partial_source_sample'] = True
    if p.get('discovery_question_version') == 1:
        key = p['evidence_discovery']['key']
        target_plan = _target_plan(s, sid, key)
        if target_plan and target_plan['version'] in BRIDGE_PLANS:
            exchange = _bridge_exchange(s, sid, history(s, sid, key), accepted, receipts)
            if exchange:
                result['bridge_exchange'] = exchange
    if reason and reason.startswith('governor_'):
        from discovery_control import observe
        result['governor'] = observe(sid, p, p['evidence_discovery']['key'], receipts, len(review_catalog(s, sid, p)))
        result['partial_source_sample'] = True
        result['governor_stop'] = copy.deepcopy(p['evidence_discovery'].get('governor_stop'))
    return result


def _finish(s, sid, p, key, accepted, receipts, reason, *, control=None, skipped_targets=()):
    plan = _target_plan(s, sid, key)
    if plan and plan['version'] >= 5:
        _, skipped_targets, _ = _target_progress(s, sid, machine.node(s, p['discovery_owner']), plan)
    checkpoint = _state(key, accepted, receipts, complete=True, reason=reason, control=control,
                        skipped_targets=skipped_targets)
    p['evidence_discovery'] = checkpoint
    p['discovery_notes_unverified'] = _notes(accepted)
    p['discovery_coverage'] = _coverage(s, sid, p, accepted, receipts, reason)
    import retained_context
    retained_context.bind(s, sid, p, owner=p.get('discovery_owner', p['snapshot_owner']))
    record = {'session': sid, 'owner': p['snapshot_owner'], 'checkpoint': checkpoint}
    if not s.db.execute("SELECT 1 FROM page_audit WHERE event='PARENT_DISCOVERY_CHECKPOINT' AND payload_json=?",
                        (canonical(record),)).fetchone():
        with s.db: s._audit('PARENT_DISCOVERY_CHECKPOINT', record)
    out = {'complete': True, 'checkpoint': checkpoint, 'followups': load(s, sid, p), 'token_usage': None}
    if exchange := p['discovery_coverage'].get('bridge_exchange'):
        out['bridge_status'] = exchange['status']
    return out


def _question_read(packet, proposal, read_pages=None):
    """Identify the delivered call site that prompted this particular definition read."""
    tool = proposal['tool']
    bridge = packet.get('discovery_bridge')
    if (packet.get('discovery_question_version') != 1 or tool['kind'] != 'read'
            or tool.get('cursor') or not (proposal['remaining'] or bridge)):
        return None
    candidates = {}
    for address in packet.get('visible_call_targets', ()):
        if (address['path'], address['line']) != (tool['target'], tool['line']):
            continue
        questions = [gap.strip() for gap in proposal['remaining'] if gap.strip()]
        names_symbol = re.compile(r'(?<!\w)' + re.escape(address['name']) + r'(?!\w)', re.I)
        if bridge and any((item['name'], item['path'], item['line']) ==
                          (address['name'], address['path'], address['line']) for item in bridge['unread_calls']):
            peers = [peer['question'] for peer in bridge.get('peer_questions', ())
                     if names_symbol.search(peer['question'])]
            questions = peers if len(peers) == 1 else [bridge['question']]
        if not questions:
            return None
        named = [gap for gap in questions if names_symbol.search(gap)]
        if len(questions) > 1 and len(named) != 1:
            continue
        for page in packet['evidence']:
            if ((read_pages is None or page['id'] in read_pages)
                    and page['path'] == address['caller_path'] and page['line'] <= address['caller_line']
                    < page['line'] + len(page['text'].splitlines())):
                question = {'question': (named or questions)[0], 'symbol': address['name'],
                            'caller_page': page['id'], 'line': address['line']}
                if 'target_sha256' in address:
                    question['target_sha256'] = address['target_sha256']
                candidates[address['caller_path'], address['caller_line'], address['name']] = question
                break
    return next(iter(candidates.values())) if len(candidates) == 1 else None


def checkpoint_receipts(s, sid, p, *, include_questions=False, include_call_targets=False):
    """Resolve the repository effects of the admitted, completed discovery chain."""
    checkpoint = p.get('evidence_discovery')
    if not checkpoint: return []
    owner, key = scope(s, sid, p)
    records = history(s, sid, key)
    accepted = _accepted(s, sid, records)
    targeted, skipped = _completed_target_reads(s, sid, owner, key, checkpoint.get('stop_reason'))
    receipts = targeted + _tool_receipts(s, sid, accepted) + _return_receipts(s, sid, owner, key)
    expected = _state(key, accepted, receipts, complete=checkpoint.get('complete'),
                      reason=checkpoint.get('stop_reason'), control=checkpoint.get('governor_stop'),
                      skipped_targets=skipped)
    if checkpoint != expected or not checkpoint['complete']:
        raise InvalidUpdate('Evidence discovery checkpoint changed')
    audit = s.db.execute("SELECT 1 FROM page_audit WHERE event='PARENT_DISCOVERY_CHECKPOINT' "
                         "AND payload_json=?", (canonical({'session': sid, 'owner': p['snapshot_owner'],
                                                          'checkpoint': checkpoint}),)).fetchone()
    if not audit: raise InvalidUpdate('Evidence discovery checkpoint was not committed')
    coverage = _coverage(s, sid, p, accepted, receipts, checkpoint['stop_reason'])
    original = p.get('discovery_coverage')
    # Saved reviews that recorded a generic rejection retain their original
    # projection. Every supplied detail must otherwise match the durable ledger.
    exchange = coverage.get('bridge_exchange') or {}
    if 'rejection' in exchange and isinstance(original, dict):
        old_exchange = (original.get('bridge_exchange') or {})
        if 'rejection' not in old_exchange and 'rejected_questions_unverified' not in old_exchange:
            exchange.pop('rejection')
            exchange.pop('rejected_questions_unverified', None)
    if p.get('discovery_notes_unverified') != _notes(accepted) or original != coverage:
        raise InvalidUpdate('Evidence discovery notes or coverage changed')
    if include_questions:
        read_pages = {page['id'] for record in receipts if record['operation']['kind'] == 'read'
                      for page in record['result'].get('excerpts', ())}
        by_invocation = {iid: question for iid, packet, proposal in accepted
                         if (question := _question_read(packet, proposal, read_pages))}
        receipts = [dict(record, question_read=question)
                    if (question := by_invocation.get(record['operation'].get('invocation_id'))) else record
                    for record in receipts]
    if include_call_targets:
        # An address is useful even when the model asked no separate question
        # about the call. Both ends still need their own committed source read.
        by_path = {}
        for _, packet, _ in accepted:
            for address in packet.get('visible_call_targets', ()):
                by_path.setdefault(address['path'], {})[canonical(address)] = address
        receipts = [dict(record, mapped_calls=list(by_path[record['operation']['target']].values()))
                    if record['operation']['kind'] == 'read' and record['operation']['target'] in by_path
                    else record for record in receipts]
    return receipts


def checkpoint_target_roles(s, sid, p):
    """Label already checked receipts using the host's committed read addresses."""
    if not p.get('evidence_discovery'):
        return {}
    _, key = scope(s, sid, p)
    plan = _target_plan(s, sid, key)
    return {_target_request_id(key, i): row['role']
            for i, row in enumerate(plan['reads'])} if plan else {}


def load(s, sid, p):
    receipts = checkpoint_receipts(s, sid, p)
    return earned_sources(s, sid, p['workspace'], receipts) if receipts else {}


def earned_sources(s, sid, workspace, receipts):
    """Existing exact read merge, shared by downstream planning and dispatch."""
    result = {}
    # Keep a real contiguous excerpt. Nonadjacent spans never become one fake
    # source location; earlier tool results remain in the immutable receipts.
    reads = [record for record in receipts if record['operation']['kind'] == 'read']
    for entry in _entries(s, sid, workspace, reads):
        if not entry['text'].strip(): continue
        current = dict(entry)
        record = next(r for r in receipts if r['id'] == entry['receipt'])
        cursor = record['result'].get('next_cursor')
        current['line_complete'] = (entry['line_complete'] if record['operation'].get('read_profile')
                                    else cursor is None or cursor['column'] == 0)
        old = result.get(entry['path'])
        joined_units = False
        if (record['operation'].get('read_profile') and old
                and old['sha256'] == current['sha256']
                and old.get('end_position') == {'line': current['line'], 'column': current.get('column', 0)}):
            # Verified adjacent units can reconstruct a long source line.
            # Nonadjacent windows never acquire an invented contiguous span.
            current['text'] = old['text'] + current['text']
            current['line'] = old['line']; current['column'] = old.get('column', 0)
            joined_units = True
        if current.get('column', 0):
            newline = current['text'].find('\n')
            if newline < 0: continue
            current['text'] = current['text'][newline+1:]
            current['line'] += 1; current['column'] = 0
            if not current['text'].strip(): continue
        if (old and not joined_units
                and old['sha256'] == current['sha256'] and old.get('column', 0) == 0
                and current.get('column', 0) == 0
                and old['line'] + old['text'].count('\n') == current['line']
                and old['text'].endswith('\n')):
            current['text'] = old['text'] + current['text']; current['line'] = old['line']
        result[entry['path']] = current
    return result


def check_request(s, sid, p):
    owner, key = scope(s, sid, p)
    if p.get('discovery_key') != key or p.get('evidence_discovery_version') != VERSION:
        raise InvalidUpdate('Evidence discovery request key changed')
    names = review_catalog(s, sid, p)
    machine.scope_check(owner, 'repository', names)
    if (p['repository']['catalog'] != names or p['repository']['total_files'] != len(names)
            or p['repository']['budget'] != repo.usage(s, sid)
            or p['repository'].get('last_tool') != repo.feedback(s, sid)):
        raise InvalidUpdate('Evidence discovery catalog or tool feedback changed')
    if p['repository']['operations_remaining'] != max(0, repo.usage(s, sid)['limit'] - repo.usage(s, sid)['used']):
        raise InvalidUpdate('Evidence discovery operation allocation changed')
    records = history(s, sid, key)
    accepted = _accepted(s, sid, records)
    previous = accepted[-1][0] if accepted else None
    if p.get('discovery_previous') != previous or p.get('derived_from') != ([previous] if previous else []):
        raise InvalidUpdate('Evidence discovery previous checkpoint changed')
    from discovery_control import check as check_control, validate_envelope
    plan = _target_plan(s, sid, key)
    questions = bool(plan and plan['version'] >= 5)
    if p.get('discovery_question_version') != (1 if questions else None):
        raise InvalidUpdate('Discovery question profile differs from its source plan')
    repair = p.get('discovery_reasoning_repair')
    if repair is not None:
        if not questions or not isinstance(repair, dict) or not isinstance(repair.get('model'), str):
            raise InvalidUpdate('Invalid discovery reasoning repair')
        failed = [r for r in history(s, sid, key) if r[2]['status'] != 'accepted'
                  and r[1].get('discovery_previous') == previous]
        expected = _reasoning_repair(s, sid, failed, repair['model'], p['reasoning'],
                                     p['memory_budget']['response_reserve'])
        if repair != expected:
            raise InvalidUpdate('Discovery reasoning repair requires its own measured output-limit receipt')
    current_receipts = _tool_receipts(s, sid, accepted)
    if questions:
        seeds, _, remaining = _target_progress(s, sid, owner, plan)
        if remaining is not None:
            raise InvalidUpdate('Discovery question requires completed seed reads')
        current_receipts = seeds + current_receipts
    check_control(sid, p, key, current_receipts, accepted)
    original = next((packet['discovery_envelope'] for _, packet, _ in history(s, sid, key)
                     if packet.get('discovery_envelope') is not None), None)
    if original is not None and p.get('discovery_envelope') != original:
        raise InvalidUpdate('Discovery stage allowance cannot be removed or replenished by retry or model switch')
    if p.get('discovery_envelope') is not None:
        validate_envelope(p['discovery_envelope'], sid, key, s=s)
    if 'discovery_memory_version' in p:
        if (type(p['discovery_memory_version']) is not int or p['discovery_memory_version'] != 1
                or type(p.get('discovery_selection_version')) is not int
                or p['discovery_selection_version'] != 3):
            raise InvalidUpdate('Unsupported discovery working-memory profile')
        _check_memory(s, sid, p, accepted, current_receipts, seeds if questions else ())
    else:
        if any(name in p for name in ('discovery_memory_root', 'discovery_memory_pages', 'discovery_memory_note_ids')):
            raise InvalidUpdate('Discovery working-memory journal requires its profile')
        start = p.get('discovery_notes_start', 0)
        if type(start) is not int or not 0 <= start <= len(accepted): raise InvalidUpdate('Invalid discovery note window')
        if p.get('discovery_notes_unverified') != _notes(accepted)[start:]:
            raise InvalidUpdate('Evidence discovery working notes changed')
    if p.get('source_paths') != sorted({e['path'] for e in p['evidence']}):
        raise InvalidUpdate('Evidence discovery source scope changed')
    machine.scope_check(owner, 'repository', p['source_paths'])
    repo.validate_evidence(s, sid, Path(p['workspace']), p['evidence'])
    if 'discovery_source_recall_version' in p:
        if (type(p['discovery_source_recall_version']) is not int or p['discovery_source_recall_version'] != 1
                or type(p.get('discovery_memory_version')) is not int or p['discovery_memory_version'] != 1
                or type(p.get('discovery_selection_version')) is not int or p['discovery_selection_version'] != 3):
            raise InvalidUpdate('Unsupported discovery source recall profile')
    elif 'discovery_source_recall' in p:
        raise InvalidUpdate('Discovery source recall needs its versioned profile')
    from static_runtime import load_partition
    from chat_runtime import excerpts
    initial = p.get('initial_excerpt_bytes')
    symbol_first = bool(plan and plan['version'] == SYMBOL_PLAN)
    if type(initial) is not int or not (initial == 0 if symbol_first else 64 <= initial <= 65536):
        raise InvalidUpdate('Invalid discovery initial source allocation')
    data = load_partition(s, sid, p['workspace'], p['snapshot_receipts'], p['snapshot_owner'])
    if questions:
        from review_source_targets import checked_address_maps, visible_call_targets
        imported = (checked_address_maps(s, sid, p['import_address_maps']).values()
                    if 'import_address_maps' in p else None)
        if p.get('visible_call_targets') != visible_call_targets(data, p['evidence'], names, imported_maps=imported):
            raise InvalidUpdate('Discovery question call addresses differ from the supplied source')
    elif 'visible_call_targets' in p or 'import_address_maps' in p:
        raise InvalidUpdate('Discovery call addresses require a question profile')
    child_start = p.get('discovery_child_start', 0)
    if type(child_start) is not int or not 0 <= child_start <= len(p.get('child_results', [])):
        raise InvalidUpdate('Invalid discovery child-note window')
    if p.get('child_results'):
        from subagent_runtime import joined_results
        expected = joined_results(s, sid, p['orchestration_parent'],
            [item['invocation_id'] for item in p['child_results']], p['request'], note_version=3)
        if p['child_results'] != expected:
            raise InvalidUpdate('Discovery child retrieval context changed')
    from discovery_control import recovery_feedback
    bridge = None
    post_tool = None
    if plan and plan['version'] in BRIDGE_PLANS:
        if plan['version'] == 8 and plan['joined_invocations'] != [child['invocation_id'] for child in p.get('child_results', ())]:
            raise InvalidUpdate('Discovery recovery differs from its joined child session')
        if p.get('discovery_control_version') != 1:
            raise InvalidUpdate('Discovery recovery requires its committed control profile')
        exchange = _bridge_exchange(s, sid, records, accepted, current_receipts)
        if exchange and accepted and accepted[-1][2]['tool']['kind'] in ('report', 'clarify'):
            raise InvalidUpdate('Discovery already returned its qualified answer to the writer')
        step = _acquisition_step(plan, p['discovery_control'], exchange)
        if step == 'finish':
            raise InvalidUpdate('Discovery recovery is unavailable at this checkpoint')
        if step == 'offer':
            bridge = recovery_feedback(p, current_receipts, include_peers=plan['version'] == 8)
        post_tool = _reply_result(exchange, current_receipts, p)
        if post_tool:
            effect = next(r for r in current_receipts if r['id'] == exchange['receipt_id'])
            _entries(s, sid, p['workspace'], [effect])
    if ('discovery_bridge' in p) != (bridge is not None) or canonical(p.get('discovery_bridge')) != canonical(bridge):
        raise InvalidUpdate('Discovery bridge differs from the current task, source receipts or available definitions')
    if ('discovery_reply_result' in p) != (post_tool is not None) or canonical(p.get('discovery_reply_result')) != canonical(post_tool):
        raise InvalidUpdate('Discovery reply result differs from the verified recovery tool')
    if p.get('initial_excerpts') != excerpts(data['sources'], p['request'], initial,
                                           data['graph'], whole_lines=True, recipe_version=3):
        raise InvalidUpdate('Discovery initial source snapshot changed')
    from review_context import overview
    map_bytes = p.get('discovery_map_bytes')
    if type(map_bytes) is not int or not 512 <= map_bytes <= 8192:
        raise InvalidUpdate('Invalid discovery symbol-index allocation')
    if p.get('workspace_map') != overview(data, map_bytes, p['request'], version=3):
        raise InvalidUpdate('Discovery source index changed')
    selection_version = p.get('discovery_selection_version')
    for marker, expected in (('discovery_note_version', 2), ('discovery_progress_version', 1),
                             ('discovery_search_version', 1), ('discovery_reasoning_version', 1),
                             ('discovery_tool_prompt_version', 1)):
        if marker in p and (type(p[marker]) is not int or p[marker] != expected
                            or type(selection_version) is not int or selection_version != 3):
            raise InvalidUpdate('Unsupported discovery note, progress or tool prompt profile')
    if p.get('discovery_progress_version') == 1:
        progress_bytes = p.get('discovery_progress_bytes')
        if type(progress_bytes) is not int or not 512 <= progress_bytes <= 2048:
            raise InvalidUpdate('Invalid supplied source progress allocation')
        expected = supplied_source_progress(s, sid, p['workspace'],
            current_receipts, accepted, progress_bytes)
        if p.get('supplied_source_progress') != expected:
            raise InvalidUpdate('Previously supplied source progress changed')
    elif any(key in p for key in ('discovery_progress_bytes', 'supplied_source_progress')):
        raise InvalidUpdate('Supplied source progress needs its versioned profile')
    if selection_version in (2, 3):
        if p.get('read_profile') != repo.discovery_read_profile(p['memory_budget']):
            raise InvalidUpdate('Discovery read page allocation changed')
        symbol_bytes = p.get('discovery_symbol_bytes')
        if type(symbol_bytes) is not int or not 512 <= symbol_bytes <= 8192:
            raise InvalidUpdate('Invalid discovery symbol address allocation')
        from review_context import discovery_symbols
        latest = '\n'.join(accepted[-1][2]['remaining']) if accepted else ''
        if p.get('readable_symbols') != discovery_symbols(data, symbol_bytes, p['request'], latest):
            raise InvalidUpdate('Discovery source symbol addresses changed')
        if selection_version == 3:
            from review_context import discovery_catalog
            catalog_bytes = p.get('discovery_catalog_bytes')
            if type(catalog_bytes) is not int or not 512 <= catalog_bytes <= 4096:
                raise InvalidUpdate('Invalid discovery catalog window allocation')
            if p.get('catalog_window') != discovery_catalog(data, names, catalog_bytes, p['request'], latest):
                raise InvalidUpdate('Discovery catalog window changed')
            toc_bytes = p.get('discovery_page_toc_bytes')
            if type(toc_bytes) is not int or not 512 <= toc_bytes <= 2048:
                raise InvalidUpdate('Invalid discovery prior source page allocation')
            older, active, units, pages = _page_working_set(s, sid, p['workspace'], current_receipts, accepted)
            saved = p.get('active_source_page')
            if active is None:
                if saved is not None: raise InvalidUpdate('Discovery active source page changed')
            else:
                count = len(saved.get('prefix', [])) if isinstance(saved, dict) else 0
                if (not 1 <= count <= len(units) or saved != _page_view(active, units[:count])
                        or p['evidence'][-count:] != units[:count]):
                    raise InvalidUpdate('Discovery active source prefix changed')
            if (len({e['id'] for e in p['evidence']}) != len(p['evidence'])
                    or p.get('source_page_toc') != _page_toc(pages, toc_bytes)):
                raise InvalidUpdate('Discovery source page working set changed')
            if p.get('discovery_source_recall_version') == 1:
                _check_source_recall(s, sid, p, accepted, current_receipts, older,
                                     units[:len(saved['prefix'])] if active else [], units)
    elif selection_version != 1:
        raise InvalidUpdate('Unsupported discovery selection profile')
    if p.get('memory') != memory(s, p, Budget(**p['memory_budget'])):
        raise InvalidUpdate('Discovery pinned conversation context changed')
    return current_receipts


def advance(s, sid, p, data, root, provider, real, *, writer_provider=None, targeted=False, mapped_pages=()):
    p['discovery_owner'] = machine.ACTIVE.get()
    p['discovery_selection_version'] = SELECTION_VERSION
    machine.checked(s, p['discovery_owner'])
    owner, key = scope(s, sid, p)
    if machine.ACTIVE.get() != owner['id']: raise InvalidUpdate('Evidence discovery requires its parent execution')
    records = history(s, sid, key)
    accepted = _accepted(s, sid, records)
    receipts = _tool_receipts(s, sid, accepted)
    plan = _target_plan(s, sid, key)
    if (plan and plan['version'] >= 5) or (not plan and not records and targeted == 'questions'):
        p['discovery_question_version'] = 1
    terminal = s.db.execute("SELECT payload_json FROM page_audit WHERE event='PARENT_DISCOVERY_CHECKPOINT' "
        "AND json_extract(payload_json,'$.checkpoint.key')=? ORDER BY seq DESC LIMIT 1", (key,)).fetchone()
    if terminal:
        checkpoint = json.loads(terminal[0])['checkpoint']
        targeted_reads, skipped = _completed_target_reads(s, sid, owner, key, checkpoint['stop_reason'])
        receipts = targeted_reads + receipts + _return_receipts(s, sid, owner, key)
        if checkpoint != _state(key, accepted, receipts, complete=True, reason=checkpoint['stop_reason'],
                                control=checkpoint.get('governor_stop'), skipped_targets=skipped):
            raise InvalidUpdate('Completed discovery history changed')
        return _finish(s, sid, p, key, accepted, receipts, checkpoint['stop_reason'],
                       control=checkpoint.get('governor_stop'), skipped_targets=skipped)
    seeds, skipped = [], []
    if (targeted and not records) or plan:
        step = _advance_targets(s, sid, p, key, owner, data, root, real, accepted, receipts,
                                questions=targeted == 'questions')
        if step is not None:
            return step
        plan = plan or _target_plan(s, sid, key)
        seeds, skipped, _ = _target_progress(s, sid, owner, plan)
        receipts = seeds + receipts

    # Recover the accepted-decision -> repository-effect gap before any new call.
    missing = [(iid, packet, proposal) for iid, packet, proposal in accepted
               if proposal['tool']['kind'] in ('read', 'search', 'list')
               and not any(r['operation']['invocation_id'] == iid for r in receipts)]
    if missing:
        iid, decision, proposal = missing[0]
        tool = proposal['tool']
        from review_budget import BudgetStop
        try:
            receipt = repo.execute(s, sid, p['workspace'], root, tool['kind'], target=tool['target'],
                query=tool['query'], line=tool['line'], cursor=tool.get('cursor'), invocation_id=iid,
                request_id=_request_id(iid), resource_check=real,
                read_profile=decision.get('read_profile') if tool['kind'] == 'read' else None)
        except (BudgetStop, machine.OrchestrationStop):
            if not plan and decision.get('discovery_selection_version') in (1, 2, 3): raise
            return _finish(s, sid, p, key, accepted, receipts, 'budget_boundary')
        except repo.SourceReadLimitExceeded:
            return _finish(s, sid, p, key, accepted, receipts, 'operation_failed')
        receipts = seeds + _tool_receipts(s, sid, accepted)
        if receipt['result']['status'] != 'ok':
            return _finish(s, sid, p, key, accepted, receipts, 'operation_failed')
        return {'complete': False, 'checkpoint': _state(key, accepted, receipts, skipped_targets=skipped), 'token_usage': None, 'result': None}
    exchange = _bridge_exchange(s, sid, records, accepted, receipts) if plan and plan['version'] in BRIDGE_PLANS else None
    if exchange and exchange['status'] != 'inspected':
        return _finish_bridge(s, sid, p, key, records, accepted, receipts)
    if accepted and accepted[-1][2]['tool']['kind'] in ('report', 'clarify'):
        reason = 'evidence_complete' if accepted[-1][2]['tool']['kind'] == 'report' else 'clarification'
        return _finish_focus(s, sid, p, key, accepted, receipts, reason, data=data, root=root, real=real)
    questions = bool(plan and plan['version'] >= 5)
    if questions:
        from section_synthesis import REPORT_CALL_FLOOR
        from review_budget import decision
        # Protect one writing and one checking call per section. Actual sentence
        # checks can consume more; this is a floor, not a new task reservation.
        cost = {'calls': 1 + REPORT_CALL_FLOOR, 'operations': 1}
        frames = machine.gates(s, owner['id'], cost)
        task_gate = decision(s, sid, cost)
        if any(f['decision'] != 'ALLOW' for f in frames + ([task_gate] if task_gate else [])):
            return _finish(s, sid, p, key, accepted, receipts, 'question_report_holdback')
    previous = accepted[-1][0] if accepted else None
    failed = [r for r in history(s, sid, key) if r[2]['status'] != 'accepted'
              and r[1].get('discovery_previous') == previous]
    if len(failed) >= 3:
        return _finish_focus(s, sid, p, key, accepted, receipts, 'proposal_rejected', data=data, root=root, real=real)
    remaining_ops = repo.usage(s, sid)
    if remaining_ops['decision'] != 'ALLOW': return _finish(s, sid, p, key, accepted, receipts, 'budget_boundary')
    names = review_catalog(s, sid, p)
    controlled = bool(GOVERNOR_VERSION == 1 and SELECTION_VERSION == 3)
    bridge = False
    if controlled:
        # Verify current source before deriving any navigation recommendation.
        _entries(s, sid, p['workspace'], receipts)
        from discovery_control import observe
        progress = observe(sid, p, key, receipts, len(names))
        from karma_adapter import KarmaAdapter
        routing = KarmaAdapter().discovery(progress)
        step = _acquisition_step(plan, {'kernel': routing, 'progress': progress}, exchange)
        bridge = step == 'offer'
        if step == 'finish':
            return _finish(s, sid, p, key, accepted, receipts, 'governor_repeated_acquisition',
                           control={'version': 1, 'reason': 'persistent_acquisition_stagnation', 'kernel': routing})
    writer = writer_provider or provider
    writer_budget = copy.deepcopy(writer.budget)
    from invocation_timing import seconds as downstream_seconds
    writer_seconds = downstream_seconds(writer, 'chat_reviewer', p)
    reviewer_seconds = downstream_seconds(writer, 'report_reviewer', dict(p, review_protocol=2))
    old_budget, old_thinking = provider.budget, getattr(provider, 'thinking', None)
    try:
        if real:
            from review_context import context_budget
            context_budget(provider, s, sid, slots=3, expand_output=False)
            provider.budget = provider.budget.with_limits(response_reserve=min(2048, provider.budget.response_reserve))
        from review_context import overview, discovery_catalog
        from chat_runtime import excerpts
        packet = {k: copy.deepcopy(p[k]) for k in ('contract', 'workspace', 'request', 'snapshot_owner', 'snapshot_receipts', 'discovery_owner')}
        if p.get('conversation_handoff'): packet['conversation_handoff'] = copy.deepcopy(p['conversation_handoff'])
        packet.update(evidence_discovery_version=VERSION, discovery_selection_version=SELECTION_VERSION,
            discovery_key=key, discovery_previous=previous,
            phase='explore', pages=[], derived_from=[previous] if previous else [],
            handoff=__import__('review_role').compact(accepted[-1][2]) if accepted else None,
            repository={'catalog': names, 'total_files': len(names),
                        'budget': remaining_ops, 'operations_remaining': max(0, remaining_ops['limit']-remaining_ops['used']),
                        'last_tool': repo.feedback(s, sid)},
            workspace_map=overview(data, min(8192, max(512, provider.budget.input_limit // 8)), p['request'], version=3),
            evidence=_entries(s, sid, p['workspace'], receipts), discovery_notes_unverified=_notes(accepted),
            discovery_notes_start=0)
        if questions:
            packet['discovery_question_version'] = 1
        if SELECTION_VERSION == 3:
            packet.update(discovery_note_version=2, discovery_tool_prompt_version=1, discovery_progress_version=1,
                          discovery_progress_bytes=1024)
            if MEMORY_VERSION == 1:
                packet['discovery_memory_version'] = 1
                if SOURCE_RECALL_VERSION == 1: packet['discovery_source_recall_version'] = 1
            if SEARCH_VERSION == 1:
                packet['discovery_search_version'] = 1
            if REASONING_VERSION == 1:
                packet['discovery_reasoning_version'] = 1
        packet['initial_excerpt_bytes'] = max(64, min(65536, provider.budget.input_limit // 4))
        if questions:
            packet['initial_excerpt_bytes'] = min(1024, packet['initial_excerpt_bytes'])
        if plan and plan['version'] == SYMBOL_PLAN:
            # The receipted caller is the source handoff. Supplying unrelated
            # file bodies here would preempt the model's next source selection.
            packet['initial_excerpt_bytes'] = 0
        packet['initial_excerpts'] = excerpts(data['sources'], p['request'], packet['initial_excerpt_bytes'],
                                               data['graph'], whole_lines=True, recipe_version=3)
        if p.get('child_results'):
            packet.update(child_results=copy.deepcopy(p['child_results']), parent_context_version=3,
                          orchestration_parent=p['orchestration_parent'])
        packet['discovery_map_bytes'] = min(8192, max(512, provider.budget.input_limit // 8))
        packet['read_profile'] = repo.discovery_read_profile(vars(provider.budget))
        packet['discovery_symbol_bytes'] = min(4096, max(512, provider.budget.input_limit // 16))
        from review_context import discovery_symbols
        latest = '\n'.join(accepted[-1][2]['remaining']) if accepted else ''
        packet['readable_symbols'] = discovery_symbols(data, packet['discovery_symbol_bytes'], p['request'], latest)
        if SELECTION_VERSION == 3:
            progress_rows = _supplied_progress_rows(s, sid, p['workspace'], receipts, accepted)
            packet['supplied_source_progress'] = _progress_view(progress_rows, packet['discovery_progress_bytes'])
            older, active, prefix, pages = _page_working_set(s, sid, p['workspace'], receipts, accepted)
            packet['evidence'] = older + prefix
            packet['active_source_page'] = _page_view(active, prefix)
            packet['discovery_catalog_bytes'] = min(4096, max(512, provider.budget.input_limit // 16))
            packet['catalog_window'] = discovery_catalog(data, packet['repository']['catalog'],
                packet['discovery_catalog_bytes'], p['request'], latest)
            packet['discovery_page_toc_bytes'] = 2048
            packet['source_page_toc'] = _page_toc(pages, packet['discovery_page_toc_bytes'])
            if packet.get('discovery_memory_version') == 1:
                _bind_memory(packet, sid, key, accepted, receipts, seeds)
            if packet.get('discovery_source_recall_version') == 1:
                packet['discovery_source_recall'], recalled = _source_recall(packet, accepted,
                    _entries(s, sid, p['workspace'], receipts), prefix)
                packet['evidence'] = _recall_order(older, recalled,
                    packet['discovery_source_recall']['focused_unit_ids'], prefix)
        packet['discovery_child_start'] = 0
        if failed: packet['repair'] = {'errors': failed[-1][2]['admission']['errors'][:2]}
        if controlled:
            from discovery_control import attach
            attach(sid, p, packet, key, receipts, accepted)
        from review_reasoning import bind
        bind(provider, packet, bounded_selection=True)
        if questions and failed and packet['reasoning']['step'] == 1:
            repair = _reasoning_repair(s, sid, failed, provider.model, packet['reasoning'],
                                       provider.budget.response_reserve)
            if repair:
                packet['discovery_reasoning_repair'] = repair
        imported = None
        if questions:
            from review_source_targets import checked_address_maps, imported_address_receipts, visible_call_targets
            address_receipts = imported_address_receipts(data, packet['evidence'], names, mapped_pages)
            maps = checked_address_maps(s, sid, address_receipts, skip_stale=True)
            packet['import_address_maps'] = list(maps)
            imported = maps.values()
        while True:
            if questions:
                packet['visible_call_targets'] = visible_call_targets(data, packet['evidence'], names, imported_maps=imported)
                if bridge:
                    from discovery_control import recovery_feedback
                    packet['discovery_bridge'] = recovery_feedback(packet, receipts, include_peers=plan['version'] == 8)
                if post_tool := _reply_result(exchange, receipts, packet):
                    packet['discovery_reply_result'] = post_tool
            if packet.get('discovery_reasoning_version') == 1:
                bind(provider, packet, bounded_selection=True)
            packet['source_paths'] = sorted({e['path'] for e in packet['evidence']})
            packet['memory_budget'] = vars(provider.budget).copy()
            fmt = role.schema(packet)
            try:
                packet['memory'] = memory(s, packet, provider.budget, materialize=True)
                charge = provider.budget.check(role.SYSTEM, packet, fmt)
                from context_window import check
                check(provider.budget, role.SYSTEM, packet, fmt, planning=True)
                break
            except ContextBudgetExceeded as exc:
                if packet['discovery_selection_version'] == 3:
                    if _shrink_optional(packet, data, p['request'], latest, active, prefix, pages, progress_rows):
                        continue
                    if controlled:
                        proof = _fund_active_source(s, sid, owner, provider.budget, packet, fmt,
                                                    provider, planning_only=True)
                        if proof:
                            return _finish(s, sid, p, key, accepted, receipts, 'governor_selector_capacity',
                                control={'version': 1, 'reason': 'selector_financial_fit',
                                         'kernel': proof['allocation_capacity'], 'physical_proof': proof})
                        physical_fit = False
                    else:
                        physical_fit = _request_funding(s, sid, owner, provider.budget, packet, fmt, exc,
                                                        provider=provider)
                    minimum_prefix = 1
                    if packet.get('discovery_source_recall_version') == 1:
                        required_ids = set(packet['discovery_source_recall']['required_unit_ids'])
                        minimum_prefix = max([1] + [n + 1 for n, entry in enumerate(prefix)
                                                   if entry['id'] in required_ids])
                    if physical_fit or not active or len(prefix) <= minimum_prefix:
                        raise
                    # Financial shortage never retires newly earned source.
                    # A smaller physical window may receive only a coherent
                    # prefix, with its actual next unread position explicit.
                    prefix.pop()
                    packet['evidence'] = (_recall_order([], recalled, [], prefix)
                        if packet.get('discovery_source_recall_version') == 1 else prefix.copy())
                    packet['active_source_page'] = _page_view(active, prefix)
                elif packet['discovery_notes_unverified']:
                    packet['discovery_notes_unverified'].pop(0); packet['discovery_notes_start'] += 1
                elif packet['initial_excerpt_bytes'] > 64:
                    packet['initial_excerpt_bytes'] = max(64, packet['initial_excerpt_bytes'] * 4 // 5)
                    packet['initial_excerpts'] = excerpts(data['sources'], p['request'], packet['initial_excerpt_bytes'],
                                                           data['graph'], whole_lines=True, recipe_version=3)
                elif packet['discovery_map_bytes'] > 512:
                    packet['discovery_map_bytes'] = max(512, packet['discovery_map_bytes'] * 4 // 5)
                    packet['workspace_map'] = overview(data, packet['discovery_map_bytes'], p['request'], version=3)
                elif packet['discovery_symbol_bytes'] > 512:
                    packet['discovery_symbol_bytes'] = max(512, packet['discovery_symbol_bytes'] * 4 // 5)
                    packet['readable_symbols'] = discovery_symbols(data, packet['discovery_symbol_bytes'], p['request'], latest)
                elif packet['discovery_child_start'] < len(packet.get('child_results', [])):
                    packet['discovery_child_start'] += 1
                elif len(packet['evidence']) > 1: packet['evidence'].pop(0)
                else:
                    _request_funding(s, sid, owner, provider.budget, packet, fmt, exc)
                    raise
        # New discovery profiles preserve a measured, uncharged downstream
        # holdback and a first-invocation stage allowance. A shortfall moves to
        # synthesis; it does not automatically enlarge discovery's allocation.
        if controlled:
            from discovery_capacity import measure, gate
            from discovery_control import envelope, stage_gate
            planning_data = dict(data, followups=earned_sources(s, sid, p['workspace'], receipts))
            planning_parent = dict(p, discovery_notes_unverified=_notes(accepted))
            plan = measure(s, sid, planning_parent, planning_data, writer_budget,
                writer_seconds=writer_seconds, reviewer_seconds=reviewer_seconds)
            if plan['status'] == 'unavailable':
                from karma_adapter import KarmaAdapter
                recovery = KarmaAdapter().evidence_admission(target_status='resolved',
                    evidence_status='missing', recovery_possible=True)
                return _finish(s, sid, p, key, accepted, receipts, 'governor_downstream_measurement',
                    control={'version': 1, 'reason': 'downstream_planning_view_unavailable',
                             'kernel': recovery, 'downstream_plan': plan,
                             'meaning': 'Attempt the existing writer fit with earned evidence; no physical failure or semantic completion is asserted.'})
            allowance = envelope(s, sid, key, records, plan)
            if allowance is not None:
                packet['discovery_envelope'] = allowance
            next_cost = {'calls': 1, 'tokens': charge + provider.budget.response_reserve,
                         'operations': 1}
            stage = stage_gate(s, sid, owner['id'], allowance, records, next_cost)
            if stage is not None and not stage['fits']:
                return _finish(s, sid, p, key, accepted, receipts, 'governor_stage_allowance',
                    control={'version': 1, 'reason': 'stage_allowance', 'kernel': stage['kernel'],
                             'stage': stage, 'allowance': allowance})
            capacity = gate(s, sid, owner['id'], plan, next_cost)
            if capacity['capacity_fits'] is False:
                return _finish(s, sid, p, key, accepted, receipts, 'governor_downstream_holdback',
                    control={'version': 1, 'reason': capacity['reason'], 'capacity': capacity,
                             'downstream_plan': plan})
        # Historical profiles retain their original reservation recipe.
        if not controlled:
            frames = machine.gates(s, owner['id'], _protected_cost(provider.budget, packet, fmt))
            if any(frame['decision'] != 'ALLOW' for frame in frames):
                if packet.get('discovery_selection_version') == 3 or (packet.get('discovery_selection_version') in (1, 2) and provider.budget.context_profile == 2):
                    machine.allowed(frames)
                return _finish(s, sid, p, key, accepted, receipts, 'budget_boundary')
            from review_budget import require, BudgetStop
            try:
                require(s, sid, _protected_cost(provider.budget, packet, fmt))
            except BudgetStop:
                if packet.get('discovery_selection_version') == 3 or (packet.get('discovery_selection_version') in (1, 2) and provider.budget.context_profile == 2): raise
                return _finish(s, sid, p, key, accepted, receipts, 'budget_boundary')
        from review_budget import require, BudgetStop
        from invocation_gateway import InvocationGateway
        run = s.begin_run(sid, p['request'], [], None, max_calls=1, max_repairs=0)
        s.reserve(run, 'ATTEMPT', {'attempt': len(failed)})
        delivery = s.prepare_delivery(sid, packet, charge)
        result = InvocationGateway(s.path, run, provider, ledger=s).invoke('architect', uuid.uuid4().hex,
            role.SYSTEM, packet, fmt, delivery)
        usage = result.get('token_usage')
        if not result['admission']['admitted']:
            s.event(run, 'FIN', {'reason': 'discovery_proposal_withheld'})
            if bridge:
                finished = _finish_bridge(s, sid, p, key, history(s, sid, key), accepted, receipts)
                finished.update(token_usage=usage, result=result)
                return finished
            return {'complete': False, 'checkpoint': _state(key, accepted, receipts, skipped_targets=skipped), 'token_usage': usage, 'result': result}
        s.event(run, 'ALLOW', {'reason': 'discovery_decision', 'invocation_id': result['invocation_id']})
        # A durable break after the decision prevents multiple expensive calls
        # in one bridge request. The next step recovers/executes this exact tool.
        records = history(s, sid, key)
        accepted = _accepted(s, sid, records)
        tool = result['accepted_output']['tool']
        if tool['kind'] in ('read', 'search', 'list'):
            try:
                receipt = repo.execute(s, sid, p['workspace'], root, tool['kind'], target=tool['target'],
                    query=tool['query'], line=tool['line'], cursor=tool.get('cursor'), invocation_id=result['invocation_id'],
                    request_id=_request_id(result['invocation_id']), resource_check=real,
                    read_profile=packet.get('read_profile') if tool['kind'] == 'read' else None)
            except (BudgetStop, machine.OrchestrationStop):
                if not questions and packet.get('discovery_selection_version') in (1, 2, 3): raise
                finished = _finish(s, sid, p, key, accepted, receipts, 'budget_boundary')
                finished.update(token_usage=usage, result=result); return finished
            except repo.SourceReadLimitExceeded:
                finished = _finish(s, sid, p, key, accepted, receipts, 'operation_failed')
                finished.update(token_usage=usage, result=result); return finished
            receipts = seeds + _tool_receipts(s, sid, accepted)
            if receipt['result']['status'] != 'ok':
                finished = _finish(s, sid, p, key, accepted, receipts, 'operation_failed')
                finished.update(token_usage=usage, result=result); return finished
            continuing = {'complete': False, 'checkpoint': _state(key, accepted, receipts, skipped_targets=skipped),
                          'token_usage': usage, 'result': result}
            if bridge:
                continuing['bridge_status'] = _bridge_exchange(s, sid, records, accepted, receipts)['status']
            return continuing
        if bridge:
            finished = _finish_bridge(s, sid, p, key, records, accepted, receipts)
            finished.update(token_usage=usage, result=result)
            return finished
        reason = 'evidence_complete' if tool['kind'] == 'report' else 'clarification'
        finished = _finish_focus(s, sid, p, key, accepted, receipts, reason, data=data, root=root, real=real)
        finished.update(token_usage=usage, result=result); return finished
    except ContextBudgetExceeded:
        if not questions and p.get('discovery_selection_version') == 3: raise
        return _finish(s, sid, p, key, accepted, receipts, 'budget_boundary')
    finally:
        provider.budget = old_budget
        provider.thinking = old_thinking
