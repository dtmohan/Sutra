"""Single-use, chat-approved process observations within a saved source review."""
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

from context_manager import InvalidUpdate, canonical, sha
import orchestration as machine
import repository_tools as repo
import branch_python
import branch_ts_profile

VERSION = 1
SECONDS = 6
MAX_FILE_BYTES = 512 * 1024
METHODS = {branch_ts_profile.PROFILE: branch_ts_profile, 'python-literal-calls': branch_python}


def wants(prompt):
    if not isinstance(prompt, str) or re.search(
            r"\b(?:(?:do not|don't|never)\s+(?:run|execute|test)|(?:no|without)\s+(?:tests?|execution)|"
            r"(?:source|static)(?:[- ]only| (?:analysis|review) only))\b", prompt, re.I):
        return False
    return any(module.wants(prompt) for module in METHODS.values())


def _files(s, sid, meta):
    """Use checked source versions already acquired by the current mapped review."""
    from native_access import read_scope
    catalog = set(repo.catalog(s, sid))
    roots = read_scope(s, sid)
    pages = meta.get('auto', {}).get('pages', [])
    if len(pages) > 1024:
        return {}
    seen, found = set(), {}
    for page in reversed(pages):
        rid = page.get('receipt')
        if not rid or rid in seen or page.get('superseded'):
            continue
        seen.add(rid)
        if not set(page.get('files', ())).intersection(catalog):
            continue
        row = repo.record_by_id(s, sid, rid)
        data = row['result']
        if row['operation']['kind'] != 'static_map' or data.get('status') != 'ok':
            continue
        nodes = {}
        for n in data['graph']['nodes']:
            nodes.setdefault(n['path'], []).append(n)
        for path, text in data['sources'].items():
            if path in found or path not in catalog or not repo.scoped(path, roots):
                continue
            if path.endswith(('.py', '.ts', '.tsx')) and len(text) <= MAX_FILE_BYTES:
                found[path] = {'path': path, 'text': text, 'sha256': data['versions'][path],
                               'receipt': rid, 'nodes': nodes.get(path, [])}
    return found


def _cost(proposal):
    return {'operations': 1, 'seconds': SECONDS, 'source_bytes': proposal['source_bytes']}


def _digest(s, sid, fid, proposal):
    body = {k: v for k, v in proposal.items() if k != 'plan_digest'}
    return sha(canonical(['branch-plan-v1', fid, machine.binding(s, sid), body]))


def plan(s, sid, fid, workspace, prompt, meta):
    from orchestration_flow import info
    from review_budget import require, BudgetStop
    if sys.platform != 'darwin' or not Path('/usr/bin/sandbox-exec').is_file() or not wants(prompt):
        return None
    _, d = info(s, fid)
    checkpoint = d.get('parent_evidence') or {}
    if not checkpoint.get('complete') or meta.get('active') != sid:
        return None
    try:
        files = _files(s, sid, meta)
        selected = next((p for module in METHODS.values() if module.wants(prompt)
                         for p in [module.candidate(prompt, files)] if p), None)
        if not selected:
            return None
        paths = selected['paths']
        if len(paths) != 2 or len(set(paths)) != 2:
            return None
        sizes = {p: len(files[p]['text'].encode('utf8')) for p in paths}
        if max(sizes.values()) > MAX_FILE_BYTES:
            return None
        proposal = dict(selected, version=VERSION, timeout_ms=SECONDS*1000, source_bytes=sum(sizes.values()),
                        sizes=sizes, receipts={p: files[p]['receipt'] for p in paths},
                        versions={p: files[p]['sha256'] for p in paths}, network_allowed=False, writes_allowed=False,
                        discovery_key=checkpoint['key'], question_sha256=sha(prompt))
        proposal.setdefault('method', 'Two literal Python calls in a staged, read-only sandbox.')
        proposal['plan_digest'] = _digest(s, sid, fid, proposal)
        # Planning inspects already committed source only. Do not pause a read-only
        # report when an optional action cannot be funded by its existing allocation.
        cost = _cost(proposal)
        require(s, sid, cost)
        machine.allowed(machine.gates(s, d['root_node'], dict(cost, actions=1)))
        return proposal
    except (BudgetStop, machine.OrchestrationStop, repo.RepositoryReceiptStale):
        return None


def _fresh(s, sid, workspace, proposal):
    raw = {}
    for path in proposal['paths']:
        repo.request_check(s, sid, 'read', path)
        row = repo.record_by_id(s, sid, proposal['receipts'][path])
        if (row['operation']['kind'] != 'static_map' or row['result']['status'] != 'ok'
                or row['result']['versions'].get(path) != proposal['versions'][path]):
            raise InvalidUpdate('Branch sources no longer match the approved mapping')
        raw[path] = repo.read_bytes(workspace, path, limit=proposal['sizes'][path])
        if sha(raw[path].decode()) != proposal['versions'][path]:
            raise InvalidUpdate('Branch source changed after the preview')
    return raw


def _authorize(s, sid, fid, req, proposal):
    from orchestration_flow import identity, info
    _, data = info(s, fid)
    if (machine.state(s, fid) != 'NEED_TOOL_APPROVAL' or data.get('branch_proposal') != proposal
            or req.get('flow_id') != fid or req.get('event') != 'branch_grant'
            or req.get('cursor') != machine.events(s, fid)[-1]['receipt']
            or req.get('binding') != data.get('binding') or req.get('binding') != identity(s, sid)
            or req.get('plan_digest') != proposal['plan_digest'] or proposal['plan_digest'] != _digest(s, sid, fid, proposal)):
        raise InvalidUpdate('The saved flow and exact branch plan require a matching approval')
    expected = dict(version=VERSION, **{k: req.get(k) for k in ('flow_id', 'cursor', 'binding', 'plan_digest')})
    raw_proof = os.environ.get('SUTRA_BRANCH_AUTHORIZATION')
    try:
        proof = json.loads(raw_proof) if raw_proof and len(raw_proof) <= 4096 else None
    except ValueError:
        proof = None
    if proof != expected or not isinstance(proof, dict) or type(proof['version']) is not int:
        raise InvalidUpdate('Approve this exact branch check in its originating VS Code chat')


def _settle(s, fid, dispatch, evidence, elapsed):
    proposal = dispatch['proposal']
    record = {'version': VERSION, 'flow_id': fid, 'session': dispatch['session'], 'run_id': dispatch['run_id'],
              'plan_digest': proposal['plan_digest'], 'versions': proposal['versions'], 'profile': proposal['profile'],
              'elapsed_seconds': elapsed, 'evidence': evidence, 'assertions_verified': False}
    digest = sha('branch-receipt-v1:' + canonical(record))
    with s.db:
        s.db.execute('BEGIN IMMEDIATE')
        machine.settle(s, dispatch['owner'], digest, elapsed)
        target = 'DONE' if machine.state(s, fid) == 'CANCELLING' else 'SYNTHESIS'
        from orchestration_flow import move
        move(s, fid, target, 'BRANCH_CHECK_SETTLED', branch_proposal=None, branch_receipt=dict(record, id=digest))


def execute(s, sid, fid, workspace, root, req, proposal):
    from lifecycle import timeout
    from monitoring import require_resources
    from review_budget import require
    from storage_policy import require_space
    _authorize(s, sid, fid, req, proposal)
    if not machine.ACTIVE.get():
        raise InvalidUpdate('Branch check requires the active review execution')
    require_space(root)
    if timeout(SECONDS) < SECONDS:
        raise InvalidUpdate('The bridge has insufficient time for the approved branch check')
    resource = require_resources(root)
    cost = _cost(proposal)
    run_id = uuid.uuid4().hex
    with s.db:
        s.db.execute('BEGIN IMMEDIATE')
        require(s, sid, cost)
        if machine.state(s, fid) != 'NEED_TOOL_APPROVAL':
            raise InvalidUpdate('The branch check already left approval')
        owner = machine.admit(s, sid, 'branch_check', run_id, dict(cost, actions=1), paths=proposal['paths'], resource=resource)
        dispatch = {'session': sid, 'run_id': run_id, 'owner': owner, 'approval_cursor': req['cursor'], 'proposal': proposal}
        machine.transition(s, fid, 'EXECUTING_ACTION', 'BRANCH_CHECK_DISPATCH', {'branch_dispatch': dispatch})
    started = time.monotonic()
    try:
        sources = _fresh(s, sid, workspace, proposal)
        evidence = METHODS[proposal['profile']].run(proposal, sources)
        if evidence.get('status') not in ('observed', 'failed', 'unsupported', 'unavailable') or not evidence.get('summary') or len(canonical(evidence)) > 16384:
            raise InvalidUpdate('Incomplete branch process observation')
    except (InvalidUpdate, OSError, ValueError, KeyError, TypeError) as exc:
        evidence = {'status': 'failed', 'summary': f'The branch check could not establish the requested behavior. {str(exc)[:240]}',
                    'method': proposal['method'], 'cases': []}
    _settle(s, fid, dispatch, evidence, min(SECONDS, time.monotonic() - started))
    return None


def recover(s, fid):
    from orchestration_flow import info
    if machine.state(s, fid) in ('EXECUTING_ACTION', 'CANCELLING'):
        _, data = info(s, fid)
        if (dispatch := data.get('branch_dispatch')) and not data.get('branch_receipt'):
            _settle(s, fid, dispatch, {'status': 'interrupted', 'summary': 'The branch check was interrupted. Its allocation remains charged.',
                                      'method': dispatch['proposal']['method'], 'cases': []}, None)


def checked_receipt(s, fid, data, *, workspace=None):
    saved = data.get('branch_receipt')
    if not saved:
        return None
    record = {k: v for k, v in saved.items() if k != 'id'}
    dispatch = data.get('branch_dispatch') or {}
    proposal = dispatch.get('proposal') or {}
    if (saved['id'] != sha('branch-receipt-v1:' + canonical(record)) or record['flow_id'] != fid
            or record['run_id'] != dispatch.get('run_id') or record['session'] != dispatch.get('session')
            or record['plan_digest'] != proposal.get('plan_digest') or record['versions'] != proposal.get('versions')):
        raise InvalidUpdate('Branch evidence differs from its approved execution')
    charge = s.db.execute('SELECT r.record_json,r.digest,c.resource_id FROM orchestration_settlements r '
                          'JOIN orchestration_charges c ON c.id=r.charge_id WHERE c.kind=? AND c.id=?',
                          ('branch_check', dispatch['owner']['charge_id'])).fetchone()
    if (not charge or sha('orchestration-settlement-v1:'+charge[0]) != charge[1]
            or json.loads(charge[0])['receipt'] != saved['id'] or charge[2] != record['run_id']):
        raise InvalidUpdate('Branch evidence has no matching settled charge')
    if workspace is not None and record['evidence']['status'] == 'observed':
        try:
            _fresh(s, record['session'], workspace, proposal)
        except InvalidUpdate:
            return dict(saved, evidence={'status':'stale', 'summary':'The approved observation belongs to an earlier source snapshot.',
                                         'method':proposal['method'], 'cases':[]})
    return saved
