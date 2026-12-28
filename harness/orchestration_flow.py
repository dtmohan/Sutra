"""Host-owned native workflow. The UI renders states and supplies user grants."""
import copy,json,math,re
from pathlib import Path
from context_manager import InvalidUpdate,ContextBudgetExceeded,canonical,sha
import orchestration as m
from memory_layer import PageFault, fault_details, observe_fault
from review_budget import BudgetStop
from review_targets import (
    DOCUMENT_TEXT_REQUIRED, document_file_target, document_input_notice, document_text, greeting_salutation, has_document_text,
    may_use_retained_document, refers_to_previous_review_target, refers_to_retained_document,
)
from evidence_admission import (browser_entry, browser_feedback_goal, browser_feedback_intent, browser_goal_matches,
                                explicit_project_patch, explicit_workspace_review,
                                explicit_workspace_test, measure as evidence_measure, record_document,
                                resolve_browser_target, workspace_roots, workspace_target)


def standalone_greeting(req, prompt):
    """The Auto chat shortcut is an exact match, never an intent guess."""
    if req.get('local_greeting') is not True:
        return None
    salutation = greeting_salutation(prompt)
    if req.get('tier') != 'auto' or req.get('think_for_turn') or not salutation:
        raise InvalidUpdate('Local greeting is only available for a standalone Sutra Auto greeting')
    return salutation


def finish_greeting(s, flow, salutation, *, resumed=False):
    move(s, flow['id'], 'DONE', 'LOCAL_GREETING',
         local_greeting={'answer': salutation+' How can I help?', 'resumed': resumed,
                         'parent': flow.get('conversation_parent')}, workflow_stop=None)
    return response(s, flow['id'])


def document_workspace_notice(prompt):
    notice=document_input_notice(prompt)
    if not notice and has_document_text(prompt):
        return 'Open Sutra Auto in VS Code Local Chat to review the pasted document text.'
    return notice

def latest_chat_flow(s,workspace,chat):
    previous=s.db.execute(
            """SELECT id FROM orchestration_nodes
               WHERE json_extract(record_json,'$.kind')='flow'
               AND json_extract(record_json,'$.workspace')=? AND json_extract(record_json,'$.chat_key')=?
               AND (SELECT json_extract(e.record_json,'$.kind') FROM orchestration_events e
                    WHERE e.node_id=orchestration_nodes.id ORDER BY e.seq DESC LIMIT 1) IS NOT 'LOCAL_GREETING'
               ORDER BY rowid DESC LIMIT 1""",(str(workspace),chat)).fetchone()
    return info(s,previous[0]) if previous else None


def previous_browser_context(s, workspace, current, *, goal_preface=None):
    """Resolve a continuation using recorded context, before any new source read."""
    chat = current.get('chat_key')
    if not chat:
        return (), None
    row = s.db.execute("""SELECT id FROM orchestration_nodes WHERE rowid <
        (SELECT rowid FROM orchestration_nodes WHERE id=?)
        AND json_extract(record_json,'$.kind')='flow'
        AND json_extract(record_json,'$.chat_key')=? AND json_extract(record_json,'$.workspace')=?
        AND json_extract(record_json,'$.local_greeting') IS NOT 1
        ORDER BY rowid DESC LIMIT 1""", (current['id'],chat,str(workspace))).fetchone()
    if not row:
        return (), None
    from task_stack import owner
    if owner(s,workspace,row[0]) != chat:
        return (), None
    previous,data = info(s,row[0])
    if m.state(s,previous['id']) != 'DONE':
        return (), None
    receipt = browser_receipt_for(s,previous['id'],data)
    if receipt and receipt['evidence']['status']=='observed':
        if goal_preface and not browser_goal_matches(goal_preface,receipt['evidence']):
            return (), None
        return (receipt['evidence']['entry'],), {
            'flow_id':receipt['flow_id'],'receipt_id':receipt['id'],
            'source_sha256':receipt['source_sha256'],'judgment_flow_id':previous['id']}
    if goal_preface:
        return (), None
    if inquiry := data.get('browser_inquiry'):
        if entry := browser_entry(inquiry.get('entry')):
            return (entry,), None
    sid = (data.get('binding') or {}).get('session')
    if not sid or data.get('permission',{}).get('operation')!='read':
        return (), None
    from repository_tools import catalog_snapshot, scoped
    from native_access import read_scope
    try:
        roots = read_scope(s,sid)
        files = catalog_snapshot(s,sid)['files']
    except InvalidUpdate:
        return (), None
    return tuple(path for path in files if browser_entry(path) and scoped(path,roots)), None


def browser_receipt_for(s, fid, data):
    """Resolve only a verified receipt retained for this exact chat and entry."""
    from browser_review import checked_receipt
    if data.get('browser_receipt'):
        return checked_receipt(s,fid,data)
    ref = data.get('browser_reused')
    if not ref:
        return None
    from task_stack import owner
    flow, prior = m.node(s,fid), m.node(s,ref['flow_id'])
    chat,workspace = flow.get('chat_key'),flow['workspace']
    if (not chat or flow['id']==prior['id'] or prior.get('chat_key')!=chat or prior.get('workspace')!=workspace
            or owner(s,workspace,prior['id'])!=chat):
        raise InvalidUpdate('Saved browser evidence belongs to another chat or workspace')
    _,old = info(s,prior['id'])
    receipt = checked_receipt(s,prior['id'],old)
    if (not receipt or receipt['id']!=ref['receipt_id'] or receipt['source_sha256']!=ref['source_sha256']
            or receipt['evidence']['status']!='observed'
            or data.get('permission',{}).get('paths')!=[receipt['evidence']['entry']]):
        raise InvalidUpdate('Saved browser evidence changed or does not cover this request')
    return receipt


def _published_browser_judgment(s, fid, data):
    ref = data.get('browser_reused')
    prior_id = (ref or {}).get('judgment_flow_id')
    if data.get('browser_judgment_version') != 3 or not prior_id or prior_id == fid:
        return None
    receipt = browser_receipt_for(s,fid,data)
    current = m.node(s,fid)
    prior = m.node(s,prior_id)
    from task_stack import owner
    chat, workspace = current.get('chat_key'), current['workspace']
    if (not chat or prior['kind'] != 'flow' or prior.get('chat_key') != chat or prior.get('workspace') != workspace
            or owner(s,workspace,prior_id) != chat):
        return None
    events = m.events(s,prior_id)
    if not events or events[-1]['to'] != 'DONE' or events[-1]['kind'] != 'BROWSER_CRITIQUE_COMPLETED':
        return None
    terminal = events[-1]['data']
    if terminal.get('observation_delivery') != 'admitted':
        return None
    previous = {key:value for event in events for key,value in event['data'].items()}
    prior_receipt = browser_receipt_for(s,prior_id,previous)
    if not prior_receipt or prior_receipt['id'] != receipt['id']:
        return None
    iid = terminal.get('invocation_id')
    sid = (previous.get('binding') or {}).get('session')
    row = s.db.execute(
        """SELECT i.record_json,i.digest,r.record_json,r.id,d.payload_json,d.payload_hash
           FROM invocations i JOIN invocation_receipts r ON r.invocation_id=i.id AND r.session=i.session
           JOIN deliveries d ON d.id=i.delivery_id AND d.session=i.session
           WHERE i.id=? AND i.session=?
           AND NOT EXISTS (SELECT 1 FROM invocation_quarantine q WHERE q.invocation_id=i.id)""",
        (iid,sid)).fetchone()
    if not row:
        return None
    envelope_raw,envelope_hash,result_raw,result_hash,payload_raw,payload_hash = row
    if (sha('invocation-v1:'+envelope_raw) != envelope_hash
            or sha('invocation-receipt-v1:'+result_raw) != result_hash
            or sha(payload_raw) != payload_hash):
        return None
    envelope,result,payload = (json.loads(raw) for raw in (envelope_raw,result_raw,payload_raw))
    from conversation_memory import LEGACY_POLICIES
    if (envelope['role'] != 'browser_reviewer' or result['role'] != envelope['role']
            or envelope['id'] != iid or result['invocation_id'] != iid
            or result['status'] != 'accepted' or not result['admission']['admitted']
            or result['invocation_hash'] != envelope_hash
            or result['payload_hash'] != payload_hash or envelope['payload_hash'] != payload_hash
            or result['logic_hash'] != envelope['logic_hash']
            or (result['logic_hash'] != s.logic_hash and result['logic_hash'] not in LEGACY_POLICIES)
            or payload['flow_id'] != prior_id or payload['receipt_id'] != receipt['id']
            or payload['entry'] != receipt['evidence']['entry'] or payload['request'] != prior['prompt']):
        return None
    outcome = terminal['browser_result']
    proposal = result['proposal']
    if (not isinstance(proposal,dict) or sha(canonical(proposal)) != result['response_hash']
            or not outcome.get('markdown') or outcome.get('model') != envelope['model']):
        return None
    version = payload.get('judgment_version')
    if version == 3:
        from browser_review import goal_proposal
        proposal = goal_proposal(payload,proposal)
    priority = proposal.get('priority')
    if version not in (2,3) or priority not in {item['id'] for item in payload['judgment_choices']}:
        return None
    judgment = {'priority':priority,'request':prior['prompt']}
    if receipt['flow_id'] != prior_id:
        original_request = m.node(s,receipt['flow_id'])['prompt']
        if original_request != judgment['request']:
            judgment['original_request'] = original_request
    if version == 3:
        published = outcome.get('judgment') or {}
        why = proposal.get('why_first')
        if not isinstance(why,str) or not why.strip() or published != {'priority':priority,'why_first':why}:
            return None
        judgment['why_first'] = why
    return judgment


def browser_prior_judgment(s, fid, data):
    """Check the immediate prior publication for this reused browser receipt."""
    judgment = _published_browser_judgment(s,fid,data)
    if 'prior_browser_judgment' in data and data['prior_browser_judgment'] != judgment:
        raise InvalidUpdate('Saved browser judgment differs from the prior admitted report')
    return judgment


def route_browser(s, fid, session, work, *, conversation_id=None, working_question=None, retained=None, chat=None,
                  reuse_only=False):
    """Record a single proposed check. Actual execution still needs the exact permit."""
    frame,_ = evidence_measure(s,session,'resolved','available',False)
    if frame['decision']!='ALLOW':
        move(s,fid,'DONE','EVIDENCE_FIN',kernel=frame,request_notice='The task budget is exhausted.')
    else:
        move(s,fid,'NEED_ARM','BROWSER_REVIEW_REQUESTED',kernel=frame,conversation_id=conversation_id,
             permission=work,source_roots=work['paths'],working_question=working_question,
             browser_retained=retained,browser_judgment_version=3,
             **({'browser_reuse_only':True} if reuse_only else {}))
    return response(s,fid,**({'conversation':chat} if chat else {}))


def _original_ask(s, turn):
    """A restart's creation time does not make its original ask newer."""
    current = turn; seen = set()
    while current.get('restarted_from'):
        if current['id'] in seen: raise InvalidUpdate('Review restart lineage contains a cycle')
        seen.add(current['id'])
        prior = m.node(s, current['restarted_from'])
        if (prior.get('kind') != 'flow' or any(prior.get(key) != turn.get(key)
                for key in ('workspace', 'chat_key', 'prompt'))):
            raise InvalidUpdate('Review restart lineage changed its original request or chat')
        current = prior
    return current['id']


def _latest_ask_flow(s, workspace, chat):
    original = s.db.execute("""SELECT id FROM orchestration_nodes
        WHERE json_extract(record_json,'$.kind')='flow'
        AND json_extract(record_json,'$.workspace')=? AND json_extract(record_json,'$.chat_key')=?
        AND (SELECT json_extract(e.record_json,'$.kind') FROM orchestration_events e
             WHERE e.node_id=orchestration_nodes.id ORDER BY e.seq DESC LIMIT 1) IS NOT 'LOCAL_GREETING'
        AND json_extract(record_json,'$.restarted_from') IS NULL ORDER BY rowid DESC LIMIT 1""",
        (str(workspace), chat)).fetchone()
    if not original: return None
    for raw, in s.db.execute("""SELECT record_json FROM orchestration_nodes
        WHERE json_extract(record_json,'$.kind')='flow'
        AND json_extract(record_json,'$.workspace')=? AND json_extract(record_json,'$.chat_key')=?
        ORDER BY rowid DESC""", (str(workspace), chat)):
        turn = json.loads(raw)
        if _original_ask(s, turn) == original[0]: return turn
    return None


def recover_action_lookup(s, workspace, request):
    """Recover a same-chat execution receipt on an explicit status lookup."""
    chat = request.get('chat_key')
    if not isinstance(chat, str) or not re.fullmatch('[a-f0-9]{64}', chat):
        return
    if request['event'] == 'recoverable_review':
        latest = _latest_ask_flow(s, workspace, chat)
        fid = latest['id'] if latest else None
    else:
        fid = request.get('flow_id')
    if not fid:
        return
    from task_stack import owner
    if owner(s, workspace, fid) != chat:
        return
    flow, data = info(s, fid)
    if flow['workspace'] != str(workspace):
        return
    operation = data.get('permission', {}).get('operation')
    if operation == 'project_patch':
        from lifecycle import reconcile_project_action
        reconcile_project_action(s, fid)
    elif data.get('branch_dispatch'):
        from branch_review import recover
        recover(s, fid)
    elif operation == 'browser_review':
        from browser_review import recover
        recover(s,fid)


def referenced_document_notice(s,workspace,prompt,chat,parent,prior_prompt=None):
    if not refers_to_previous_review_target(prompt):
        return None
    if chat:
        previous=latest_chat_flow(s,workspace,chat)
        if previous:
            turn,data=previous
            if (data.get('workflow_stop') or {}).get('status')=='evidence_bridge':
                bridge=data['workflow_stop']['evidence_bridge']
                if bridge['target_kind']=='document':return data['workflow_stop']['error']
            if data.get('request_notice') and m.events(s,turn['id'])[-1]['kind']=='DOCUMENT_INPUT_REQUIRED':
                return data['request_notice']
            notice=document_input_notice(turn['prompt'])
            if notice:return notice
            if data.get('conversation_id')!=parent:return None
    if not isinstance(parent,str) or not re.fullmatch('[a-f0-9]{32}',parent):
        # A chat can omit both a stable ID and a model receipt after host guidance.
        # This hint can only request document input. It never binds or grants work.
        return document_input_notice(prior_prompt)
    row=s.db.execute('SELECT session FROM invocations WHERE id=?',(parent,)).fetchone()
    if row:
        from conversation_memory import history
        previous=history(s,row[0],parent)[0]
        if not has_document_text(previous['user']):
            return document_input_notice(previous['user']) or (
                DOCUMENT_TEXT_REQUIRED if previous['intent']=='document' else None)
    return None


def retained_chat_document(s, workspace, chat, parent, prompt, *, implicit=False):
    eligible = may_use_retained_document if implicit else refers_to_retained_document
    if not chat or not parent or not eligible(prompt):
        return None
    latest = latest_chat_flow(s, workspace, chat)
    if not latest:
        return None
    turn, data = latest
    last = m.events(s, turn['id'])[-1]
    phase = last['to']
    # A withheld reply is never published as the native conversation parent.
    retry = (last['kind'] == 'REJECTED' and turn.get('conversation_parent') == parent
             and (data.get('document_evidence') or {}).get('retained_from') == parent)
    if data.get('conversation_id') != parent and not retry:
        return None
    # A legacy router can misdirect a document follow-up before arming. Its
    # accepted conversation receipt is usable while no workspace task is bound.
    if phase != 'DONE' and (phase != 'NEED_ARM' or data.get('binding') or data.get('root_node')):
        return None
    from conversation import retained_document_reference
    session = data.get('conversation_session')
    if not session:
        return None
    ref = retained_document_reference(s, session, parent, unique=implicit)
    if not ref:
        return None
    source_id = ref['key'].removeprefix('document-bridge:')
    source = m.node(s, source_id)
    if source.get('chat_key') != chat or source.get('workspace') != str(workspace):
        return None
    return session, dict(ref, retained_from=parent)


def repage_document(s, fid, session, ref):
    frame,_=evidence_measure(s,session,'resolved','available',False)
    if frame['decision']!='ALLOW':
        move(s,fid,'DONE','EVIDENCE_FIN',kernel=frame,request_notice='The task budget is exhausted.')
        return False
    move(s,fid,'CLASSIFYING','EVIDENCE_REPAGED',kernel=frame,
         conversation_session=session,document_evidence=ref,routing_continuation=None)
    return True


def saved_document_notice(s,workspace,flow,phase,data):
    if phase in m.TERMINAL|{'CLASSIFYING','EXECUTING_ACTION','CANCELLING'}:
        return None
    if phase=='PAUSED' and (data.get('workflow_stop') or {}).get('resume_phase')=='CLASSIFYING':
        return None
    return document_workspace_notice(flow['prompt']) or referenced_document_notice(
        s,workspace,flow['prompt'],None,flow.get('conversation_parent'))


def metadata_path(root, flow_id=None):
    if flow_id is None:
        return Path(root)/'workspace.json'
    if not isinstance(flow_id,str) or not re.fullmatch('[a-f0-9]{32}',flow_id):
        raise InvalidUpdate('Invalid workspace workflow identity')
    return Path(root)/'workflows'/(flow_id+'.json')

def flow_metadata(root,workspace,fid):
    path=metadata_path(root,fid)
    meta=json.loads(path.read_text()) if path.exists() else {'workspace':str(workspace),'_flow':fid}
    if meta.get('workspace')!=str(workspace) or meta.get('_flow')!=fid:
        raise InvalidUpdate('Workspace checkpoint belongs to another workflow')
    return meta

def save(root,meta):
    path=metadata_path(root,meta.get('_flow'))
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix('.tmp');temp.write_text(canonical(meta));temp.replace(path)

def info(s,fid):
    n=m.node(s,fid)
    if n['kind']!='flow':raise InvalidUpdate('Expected a workflow identity')
    history=m.events(s,fid);data={}
    for e in history:data.update(e['data'])
    return n,data

def move(s,fid,target,kind,*,kernel=None,**data):
    with s.db:
        result = m.transition(s,fid,target,kind,data,kernel)
        if target == 'DONE':
            from execution_sessions import finish
            finish(s, fid)
            from task_stack import close, owner, view
            workspace=m.node(s,fid)['workspace']
            chat=owner(s,workspace,fid)
            if chat:
                close(s,workspace,chat,fid,expected_cursor=view(s,workspace,chat)['cursor'])
        return result

def pending_flows(s,workspace,exclude=None):
    return [nid for nid, in s.db.execute(
        "SELECT id FROM orchestration_nodes WHERE json_extract(record_json,'$.kind')='flow' ORDER BY rowid DESC")
        if nid!=exclude and m.node(s,nid).get('workspace')==str(workspace)
        and not m.node(s,nid).get('chat_key')
        and m.state(s,nid) not in m.TERMINAL]

def _public_section_recovery(projection, invocation):
    """Persist only the host's bounded counters and locations for this result."""
    if (not isinstance(projection, dict) or projection.get('authority') != 'host_section_review'
            or not isinstance(invocation, str) or not re.fullmatch('[a-f0-9]{32}', invocation)
            or projection.get('invocation_id') != invocation):
        return None
    counters = ('planned_sections', 'off_topic_paragraphs', 'unsupported_paragraphs', 'inconclusive_sentences')
    if (any(type(projection.get(k)) is not int or not 0 <= projection[k] < 2**53 for k in counters)
            or projection['planned_sections'] < 1):
        return None
    from repository_tools import normalized
    locations = []
    sources = projection.get('sources')
    for source in sources[:3] if isinstance(sources, list) else ():
        if not isinstance(source, dict) or type(source.get('line')) is not int or not 1 <= source['line'] < 2**53:
            continue
        try:
            path = normalized(source.get('path'))
        except InvalidUpdate:
            continue
        locations.append({'path': path, 'line': source['line']})
    return {'authority': 'host_section_review', 'invocation_id': invocation,
            **{k: projection[k] for k in counters}, 'sources': locations}

def response(s,fid,*,_runner_poll=False,**extra):
    n,data=info(s,fid);history=m.events(s,fid)
    if 'report_sections' in data:
        extra.setdefault('report_sections', data['report_sections'])
    if data.get('mapping_exclusions'):
        extra.setdefault('mapping_exclusions', data['mapping_exclusions'])
    if m.state(s,fid)=='NEED_PERMISSION':
        extra.setdefault('bound_task',data.get('permission_binding'))
    if m.state(s,fid)=='NEED_TOOL_APPROVAL':
        if data.get('branch_proposal'):
            extra.setdefault('branch_proposal', data['branch_proposal'])
        elif data.get('browser_proposal'):
            extra.setdefault('browser_proposal',data['browser_proposal'])
            if data.get('working_question'):
                extra.setdefault('browser_question',data['working_question'])
        else:
            import capabilities
            p=data.get('capability_proposal')
            extra.setdefault('capability_proposal',p)
            extra['capability_settled']=bool(p and capabilities.completed(s,p['id']))
    if data.get('branch_receipt'):
        from branch_review import checked_receipt
        receipt = checked_receipt(s, fid, data)
        extra.setdefault('branch_observation', dict(receipt['evidence'], receipt_id=receipt['id']))
    if receipt := browser_receipt_for(s,fid,data):
        extra.setdefault('browser_observation',dict(receipt['evidence'],receipt_id=receipt['id'],
                                                    reused=bool(data.get('browser_reused'))))
    if m.state(s,fid)=='DONE':
        for key in ('capability_result','request_notice','local_greeting','browser_result'):
            if key in data:extra.setdefault(key,data[key])
        last = history[-1]
        terminal = last['data']
        if (not _runner_poll and 'data' not in extra and last['kind'] == 'WORKFLOW_FINISHED'
                and terminal.get('observation_delivery') == 'withheld' and terminal.get('report_sections') == []):
            # Inspect/reload can report the verified outcome without reopening a
            # draft, fetching a file, spending an inference or duplicating usage.
            iid = terminal['invocation_id']
            extra['data'] = {'result': {'invocation_id': iid, 'admission': {'admitted': False, 'errors': []},
                                        'accepted_output': None}, 'report_sections': []}
            if projection := _public_section_recovery(terminal.get('section_recovery'), iid):
                extra['data']['section_recovery'] = projection
        if last['kind']=='ACTION_SETTLED' and data.get('permission', {}).get('operation')=='project_patch':
            from host_actions import project_receipt
            receipt = project_receipt(s,last['data']['action_id'],fid,last['data']['receipt'])
            if receipt:
                extra.setdefault('action_receipt',receipt)
    if m.state(s,fid)=='AWAITING_ACTION':
        extra.setdefault('pending_action',data.get('invocation_id'))
    from task_observations import summary
    outcome = extra.get('data', {}).get('result')
    observations = summary(s, data.get('conversation_id'), data.get('invocation_id'),
        ('awaiting_action' if m.state(s,fid)=='AWAITING_ACTION' else 'admitted' if outcome['admission']['admitted'] else 'withheld') if outcome else data.get('observation_delivery'))
    from coherence_observations import read_observation
    publication = extra.get('data', {}).get('report_review') or {}
    coherence_id = (publication.get('reviewer_id') or (outcome or {}).get('invocation_id')
                    or data.get('invocation_id') or data.get('conversation_id'))
    coherence = read_observation(s, coherence_id)
    if not _runner_poll and m.state(s, fid) == 'PAUSED' and data.get('binding'):
        extra.setdefault('claim_review_usage', workflow_usage(s, fid))
    result = dict(task_observations=observations,coherence_observation=coherence,
                flow_id=fid,state=m.state(s,fid),cursor=history[-1]['receipt'] if history else None,
                conversation_id=data.get('conversation_id'),binding=data.get('binding'),
                git_provenance=data.get('git_provenance'),
                resource_fallback=data.get('resource_fallback'),
                stop=(data.get('workflow_stop') or data.get('mapping_stop')) if m.state(s,fid)=='PAUSED' else None,
                recovery=recovery(s,fid),allocation_version=data.get('allocation_version',0),
                execution_id=data.get('root_node') if data.get('root_node') and m.node(s,data['root_node'])['kind']=='execution' else None,
                children=[{'id':i,'state':m.state(s,i),'files':m.node(s,i)['files']} for i in data.get('children',[])],**extra)
    if predecessor := n.get('parent_synthesis_predecessor'):
        result.update(continued_from=predecessor['flow_id'], previous_execution_id=predecessor['execution_id'])
    from task_continuation import describe
    result['continuation'] = describe(result, result.get('continuation_probe'))
    return result

def _terminal_review(s, flow, data):
    """Only the latest closed, unpublished workspace draft can be restarted.

    Historical output is inspected as an immutable receipt, never admitted as
    fresh evidence under a new policy. A restart still reads the source again.
    """
    chat = flow.get('chat_key')
    if not chat or m.state(s, flow['id']) != 'DONE': return False
    last = m.events(s, flow['id'])[-1]
    if last['kind'] != 'WORKFLOW_FINISHED' or last['data'].get('observation_delivery') != 'withheld': return False
    from task_stack import owner
    if owner(s, flow['workspace'], flow['id']) != chat: return False
    latest = _latest_ask_flow(s, flow['workspace'], chat)
    if not latest or latest['id'] != flow['id']: return False
    checkpoint = data.get('parent_checkpoint') or {}
    cid = checkpoint.get('candidate_id')
    if not cid or checkpoint.get('version') != 1 or last['data'].get('invocation_id') != cid: return False
    row = s.db.execute('SELECT i.record_json,i.digest,d.payload_json,d.payload_hash,r.record_json,r.id '
        'FROM invocations i JOIN deliveries d ON d.id=i.delivery_id '
        'JOIN invocation_receipts r ON r.invocation_id=i.id WHERE i.id=?', (cid,)).fetchone()
    if not row: return False
    raw, digest, payload, payload_hash, receipt, rid = row
    env, source, accepted = json.loads(raw), json.loads(payload), json.loads(receipt)
    parent = m.node(s, data['root_node'])
    actor_id = (env.get('orchestration') or {}).get('node_id')
    if not actor_id: return False
    actor = m.node(s, actor_id)
    return (sha('invocation-v1:' + raw) == digest and sha('invocation-receipt-v1:' + receipt) == rid
        and accepted.get('invocation_hash') == digest and accepted.get('status') == 'accepted'
        and sha(canonical(accepted.get('proposal'))) == accepted.get('response_hash')
        and 'report' in (accepted.get('proposal') or {}) and env.get('role') == 'chat_reviewer'
        and env.get('session') == parent['session'] and actor.get('flow_id') == flow['id']
        and sha(payload) == payload_hash == env.get('payload_hash') == checkpoint.get('packet_hash')
        and sha(canonical(accepted['proposal'])) == checkpoint.get('candidate_hash')
        and source.get('workspace') == flow['workspace'] and source.get('request') == flow['prompt']
        and not s.db.execute('SELECT 1 FROM invocation_quarantine WHERE invocation_id=?', (cid,)).fetchone())


def recovery(s,fid):
    """Inspect incompatibility without accepting or rewriting old commitments."""
    n,data=info(s,fid)
    terminal = m.state(s,fid) in m.TERMINAL
    if terminal:
        from parent_synthesis import offer
        parent_recovery = offer(s, n, data)
        if parent_recovery:
            return parent_recovery
    if not data.get('root_node') or terminal and not _terminal_review(s, n, data): return None
    parent=m.node(s,data['root_node']);old=parent['binding']
    try:current=m.binding(s,parent['session'])
    except InvalidUpdate:
        return {'kind':'binding_changed','restart_allowed':False,
                'message':'The saved task calibration is no longer usable. Discard this request and establish a valid task before continuing.'}
    changed=[key for key in old if old[key]!=current.get(key)]
    if changed == ['logic_hash'] and not terminal:
        import review_upgrade as upgrade
        if upgrade.recorded(s, fid, data):
            changed = []
        elif upgrade.offer(s, fid, data):
            return {'kind':'compatible_review_upgrade', 'restart_allowed':True,
                    'message':'Resume this review under the current Sutra version with the same '
                              'source evidence, checkpoints, permissions and consumed budget.'}
    if terminal:
        if changed != ['logic_hash'] or not s.snapshot(parent['session'])['constraints'].get('auto_review'): return None
        from task_stack import view
        stack = view(s, n['workspace'], n['chat_key'])
        return {'kind': 'policy_changed', 'restart_allowed': True, 'terminal_review': True,
                'stack_cursor': stack['cursor'], 'parked_flow_id': stack['focused'],
                'message': 'This unpublished review ended under an older Sutra policy. Restart review keeps the '
                           'original task, constraints and consumed spending, and reads fresh source under the current policy.'
                           + (' The older open task will remain saved and be parked while this review continues.'
                              if stack['focused'] else '')}
    if set(changed) <= {'logic_hash', 'contract_hash'}:
        from native_access import read_scope_correction
        correction = read_scope_correction(s, n, data, old)
        if correction:
            return {'kind': 'source_scope_correction', 'restart_allowed': True,
                    'binding': {key: value for key, value in current.items() if key != 'logic_hash'},
                    'source_roots': correction['read_scope'],
                    'message': 'The original request asked for this workspace, but the router committed suggested '
                               'filenames as its scope. Restart review corrects that read-only target to the workspace '
                               'in a new contract version. The original request, other constraints, consumed spending '
                               'and total allocation remain; no edits, tests or network access are granted.'}
    if not changed:
        if (data.get('workflow_stop') or {}).get('status') != 'provenance_changed':
            return None
        return {'kind': 'provenance_changed', 'restart_allowed': True,
                'message': 'Source changed during this review. Restart with this workspace to check fresh source and retain the request, constraints and consumed budget.'}
    policy_only=changed==['logic_hash']
    return {'kind':'policy_changed' if policy_only else 'binding_changed',
            'restart_allowed':policy_only and bool(s.snapshot(parent['session'])['constraints'].get('auto_review')),
            'message':('Sutra was updated after this review started. Its previous worker results cannot be resumed under the new policy. '
                       'Restart review keeps the original request, task constraints and consumed budget, releases unused child reservations, and reads sources again.'
                       if policy_only else 'The task contract or calibration changed. Discard this saved request and submit a new request under the current task.'),
            'changed':changed}

def identity(s,sid):
    return {k:v for k,v in m.binding(s,sid).items() if k!='logic_hash'}


def checked_section_route(source, route):
    """Replay a review-stage selection using the original source measurements."""
    from karma_adapter import KarmaAdapter
    if not isinstance(route, dict):
        raise InvalidUpdate('Report section has no committed model selection')
    signals = source['route']['record']['choice']['signals']
    expected = KarmaAdapter().route(source['request'], route.get('models'), route.get('mode'), signals)
    if expected != route:
        raise InvalidUpdate('Report section model selection differs from its committed route')
    return expected


def section_route(s, fid, data, request):
    from karma_adapter import KarmaAdapter
    source = data['section_source']
    signals = source['route']['record']['choice']['signals']
    choice = KarmaAdapter().route(source['request'], request['models'], request['tier'], signals)
    if choice != data.get('section_route'):
        move(s, fid, 'SYNTHESIS', 'REPORT_SECTION_ROUTE', section_route=choice)
    return choice


def prepare_initial_catalog(s, fid, sid, workspace, root, data):
    """Keep catalog retries on the task which admitted or attempted the scan."""
    import repository_tools as repo
    if not data.get('binding'):
        task = m.task(s, sid)
        move(s, fid, 'BINDING', 'INITIAL_CATALOG_BOUND', binding=identity(s, sid), root_node=task['id'])
    row = s.db.execute(
        "SELECT r.id FROM repository_ops o JOIN repository_receipts r ON r.operation_id=o.id "
        "WHERE o.session=? AND json_extract(o.record_json,'$.kind')='catalog' ORDER BY r.seq DESC LIMIT 1",
        (sid,)).fetchone()
    if not row or repo.record_by_id(s, sid, row[0])['result']['status'] == 'interrupted':
        repo.execute(s, sid, workspace, root, 'catalog', resource_check=False)
    move(s, fid, 'BINDING', 'INITIAL_CATALOG_SETTLED', initial_catalog_pending=False)

def plan(s,meta,workspace,prompt,conversation_id,parent_id=None,*,tier=None):
    """Measured partition proposal; every allocation still needs kernel ALLOW.

    Leave a parent share when proposing the initial child grants. Auto
    architecture reviews also budget one writer and one check per section.
    File count is a workload signal, not a claim of semantic complexity.
    """
    import auto_review as auto
    import static_analysis as analysis
    from review_report import brief, intent_packet
    from section_synthesis import REPORT_CALL_FLOOR
    parent=m.checked(s,parent_id) if parent_id else m.task(s,meta['active']);s.db.commit()
    if m.state(s,parent['id'])=='WAITING_CHILDREN':
        fork=[e for e in m.events(s,parent['id']) if e['kind']=='FORK'][-1]
        children=[m.node(s,i) for i in m.fork_children(s,parent['id'])]
        if all(c['context']['request']==prompt and c['context'].get('conversation_id')==conversation_id for c in children):return parent,children,fork['data']['signals']
        raise InvalidUpdate('Another parent request owns the outstanding children')
    pages,_=auto.current_pages(s,meta,workspace);versions={};calls=0;unresolved=0
    for page in pages:
        data=analysis.load(s,meta['active'],workspace,page['receipt'])
        versions.update(data['versions']);calls+=len(data['graph']['calls']);unresolved+=sum(c['target'] is None for c in data['graph']['calls'])
    s.db.commit();used=m.spent(s,parent['id'])
    left={k:max(0,v-used[k]) for k,v in m.effective_limits(s,parent).items()}
    # One fresh map plus up to three calls per participant. Actual use is charged.
    minimum={'calls':3,'tokens':3*16384,'seconds':470,'operations':1}
    affordable=min(int(left[k]//v) for k,v in minimum.items())-1
    presentation = brief(intent_packet(s.pinned(parent['session']), prompt))
    structured_auto = tier == 'auto' and presentation['structured']
    if structured_auto:
        child_calls = max(0, left['calls'] - REPORT_CALL_FLOOR)
        affordable = min(affordable, int(child_calls // minimum['calls']))
    names=auto.ranked([p for p in versions if Path(p).suffix in auto.CODE],prompt)
    configs=[p for p in versions if Path(p).name=='tsconfig.json']
    count=min(len(names),max(0,affordable))
    signals={'source_files':len(names),'static_calls':calls,'unresolved_calls':unresolved,'affordable_children':max(0,affordable),
             'policy':'source-partition-v1','semantic_complexity_verified':False}
    if presentation['kind'] == 'implementation' and not presentation['diagram_requested']:
        # Source partitions cover the catalog. A question about one behavior can
        # instead spend the same grant following its call path through discovery.
        return parent, [], dict(signals, policy='focused-source-discovery')
    if structured_auto:
        signals.update(policy='source-partition-v2', parent_report_call_floor=REPORT_CALL_FLOOR)
    if count<2:return parent,[],signals
    groups=[configs+names[i::count] for i in range(count)]
    proposals=[]
    for i,files in enumerate(groups):
        # Preserve a parent share for synthesis and fresh source reads.
        limits={k:v/(count+1) for k,v in left.items()}
        if structured_auto:
            limits['calls'] = min(limits['calls'], child_calls // count)
        if any(v<=0 for v in limits.values()):return parent,[],signals
        permissions=copy.deepcopy(parent['permissions']);permissions.update(read_paths=files,write_paths=[],test_paths=[],network_allowed=False,dependencies_allowed=False)
        proposals.append({'objective':'Review source partition '+str(i+1)+' of '+str(count)+' for: '+prompt,
                          'files':files,'permissions':permissions,'limits':limits})
    context={'request':prompt,'conversation_id':conversation_id,'versions':versions,'goal':parent['goal']}
    # Persist the full source version commitment once; each child gets its subset.
    return parent,m.fork(s,parent['id'],proposals,signals,context),signals

def permission(s,sid,requested):
    from native_access import read_scope
    from repository_tools import scoped
    c=s.snapshot(sid)['constraints'];operation=requested.get('operation','read');paths=requested.get('paths',[])
    roots=read_scope(s,sid)
    if any(not scoped(p,roots) for p in paths):raise InvalidUpdate('Requested file is outside the armed read scope')
    if operation == 'project_patch':
        if roots != ['.']:
            raise InvalidUpdate('Isolated project tests require whole-workspace read access')
        if c.get('project_patch_allowed') is True and sorted(paths) == c['allowed_paths']:
            return None
        return {'operation': operation, 'paths': paths, 'read_scope': roots,
                'goal': s.snapshot(sid)['goal'], 'test_profile': 'python-unittest'}
    test_paths = requested.get('test_paths', [])
    needed = ((operation == 'edit' and not c.get('edits_allowed'))
              or (operation == 'test' and (not c.get('tests_allowed')
                                           or not set(test_paths) <= set(c.get('test_paths', [])))))
    if operation in ('edit','test') and c.get('native_task') and any(p not in c['allowed_paths'] for p in paths):needed=True
    return {'operation':operation,'paths':list(dict.fromkeys((c['allowed_paths'] if c.get('native_task') else [])+paths)),
            **({'test_paths': test_paths} if test_paths else {}),
            'read_scope':roots,'goal':s.snapshot(sid)['goal']} if needed else None

def defer_model_slice(s, meta, root, fid, phase, owner, data, exc):
    """Give an unstarted call one fresh bridge while its evidence and work stay the same."""
    from invocation_timing import BRIDGE_HEADROOM
    repair = getattr(exc, 'child_repair', {})
    charge = s.db.execute('SELECT id FROM orchestration_charges WHERE node_id=? ORDER BY rowid DESC LIMIT 1',
                          (owner,)).fetchone()
    pending = {'phase': phase, 'owner': owner, 'intent': getattr(exc, 'intent_hash', None),
               'role': getattr(exc, 'role', None), 'model': getattr(exc, 'model', None),
               'slice': repair.get('child_slice'), 'remaining_attempts': repair.get('remaining_attempts'),
               'charge_head': charge[0] if charge else None}
    phase_name = {'CHILDREN': 'child review', 'SYNTHESIS': 'report synthesis', 'CODING': 'coding'}[phase]
    details = {'model_slice_deferral': pending}
    if phase == 'CHILDREN':
        details['last_child'] = owner
    if data.get('model_slice_deferral') == pending:
        window = int(exc.available)
        reason = (f'The same {phase_name} call could not start in two execution windows. '
                  f'After preparation, {window} seconds remained. The call needed {exc.seconds} seconds '
                  f'plus {BRIDGE_HEADROOM} seconds to finish recording its result. '
                  'No model call was dispatched on either attempt.')
        stop = {'status': 'model_preparation_timeout', 'error': reason, 'resume_phase': phase,
                'available_seconds': window, 'required_seconds': exc.seconds,
                'headroom_seconds': BRIDGE_HEADROOM, 'automatic_retry': False}
        if pending['slice']:
            stop.update(branch_id=owner, slice_ordinal=pending['slice']['ordinal'])
        move(s, fid, 'PAUSED', 'MODEL_PREPARATION_STOPPED', workflow_stop=stop, **details)
        save(root, meta)
        return response(s, fid)
    move(s, fid, phase, 'MODEL_SLICE_DEFERRED', **details)
    save(root, meta)
    return response(s, fid, progress=f'Continuing the saved {phase_name} in a fresh execution slice.',
                    claim_review_usage=workflow_usage(s, fid))


def budget_pause(s, meta, root, req, fid, phase, stop, kind='CONTEXT_STOPPED', **details):
    """Record the failed gate, then consider a separately admitted reserve draw."""
    move(s, fid, 'PAUSED', kind, workflow_stop=stop, **details)
    save(root, meta)
    if not req.get('armed'):
        return response(s, fid)

    from workspace_allocation import try_amend
    outcome = try_amend(s, fid, meta)
    if not outcome:
        return response(s, fid)
    if outcome['status'] != 'amended':
        stop = dict(stop, automatic_allocation=outcome)
        move(s, fid, 'PAUSED', 'WORKSPACE_RESERVE_STOPPED', workflow_stop=stop)
        return response(s, fid)

    amendment = outcome['amendment']
    dimension = outcome['dimension']
    move(s, fid, phase, 'WORKSPACE_RESERVE_RESUMED', workflow_stop=None, mapping_stop=None)
    return response(s, fid, allocation_amendment=amendment,
                    progress='Sutra added '+dimension.replace('_', ' ')+' from the workspace reserve. Continuing with prior spending retained.')


def task_projection(s,workspace,chat_key,*,_runner_poll=False):
    from task_stack import view
    stack=view(s,workspace,chat_key)
    fid=stack['focused']
    focus=response(s,fid,_runner_poll=_runner_poll) if fid else None
    if not _runner_poll and focus and focus['binding']:
        from review_budget import usage
        focus['task_budget']=usage(s,focus['binding']['session'])
    return {'task_stack':stack,'focused_flow':focus}

def handle(s,meta,workspace,root,req,providers=None):
    from task_continuation import attach, check_request, stop
    if req.get('event') == 'runner_stop':
        return stop(s, root, workspace, req)
    before_step = check_request(s, req)
    import review_upgrade as upgrade
    with upgrade.use(s, upgrade.recorded(s, req.get('flow_id'))):
        result = _handle_chat(s, meta, workspace, root, req, providers)
        return attach(s, root, req, result, before_step)


def _handle_chat(s,meta,workspace,root,req,providers=None):
    req=dict(req)
    chat=req.get('chat_key')
    event=req.get('event','step')
    fid=req.get('flow_id')
    if chat is None:
        if fid and m.node(s,fid).get('chat_key'):
            raise InvalidUpdate('This workflow requires its originating Sutra chat')
        return run(s,meta,workspace,root,req,providers)
    if not isinstance(chat,str) or not re.fullmatch('[a-f0-9]{64}',chat):
        raise InvalidUpdate('Invalid Sutra chat identity')
    if fid is not None and event in ('start','start_existing','start_review'):
        raise InvalidUpdate('A new request needs a new workflow identity')
    from task_stack import assert_focused, close, owner, select
    if event in ('task_list','pending','recoverable_review'):
        projection=task_projection(s,workspace,chat)
        if event=='task_list':
            return projection
        if event=='recoverable_review':
            latest = _latest_ask_flow(s, workspace, chat)
            if latest:
                saved = response(s, latest['id'], prompt=latest['prompt'])
                if (saved.get('action_receipt') or saved.get('browser_result')
                        or saved.get('data', {}).get('report_sections') == []
                        or (saved.get('recovery') or {}).get('terminal_review')):
                    return dict(saved, **projection)
        return dict(projection['focused_flow'] or {'state':'DONE','flow_id':None},**projection)
    if fid:
        n=m.node(s,fid)
        original_chat = (n.get('chat_key') if n.get('local_greeting') and event in ('inspect','runner_summary')
                         else owner(s,workspace,fid))
        if n.get('workspace')!=str(workspace) or original_chat!=chat:
            raise InvalidUpdate('Workflow belongs to another Sutra chat')
        meta=flow_metadata(root,workspace,fid)
        if event in ('task_focus','task_close','cancel'):
            if req.get('cursor')!=response(s,fid)['cursor']:
                raise InvalidUpdate('Workflow event is stale or replayed')
            if event=='cancel':
                assert_focused(s,workspace,chat,fid)
            expected=req.get('stack_cursor') if event!='cancel' else task_projection(s,workspace,chat)['task_stack']['cursor']
            with s.db:
                if event=='task_focus':
                    select(s,workspace,chat,fid,expected_cursor=expected)
                else:
                    close(s,workspace,chat,fid,expected_cursor=expected)
                    if m.state(s,fid) not in m.TERMINAL:
                        from execution_sessions import finish
                        finish(s,fid,cancelled=True)
                        m.transition(s,fid,'CANCELLED','CANCELLED',{'spending_retained':True})
            projection=task_projection(s,workspace,chat)
            return dict(response(s,fid),**projection) if event=='cancel' else projection
        if event not in ('inspect', 'runner_summary') and not (event in ('restart_review','continue_parent_report')
                and (recovery(s,fid) or {}).get('terminal_review')):
            assert_focused(s,workspace,chat,fid)
    else:
        meta={'workspace':str(workspace)}
    out=run(s,meta,workspace,root,req,providers)
    return dict(out,**task_projection(s,workspace,chat,_runner_poll=event in ('continuation_probe', 'runner_summary')))

def workflow_usage(s, fid):
    """Complete receipt-backed usage for this flow, including interrupted calls."""
    from token_usage import history, summarize
    flow, data = info(s, fid)
    flow_ids = {fid}
    linked = (flow.get('parent_synthesis_predecessor') or {}).get('flow_id')
    while linked and linked not in flow_ids:
        flow_ids.add(linked)
        linked = (m.node(s, linked).get('parent_synthesis_predecessor') or {}).get('flow_id')
    sid = (data.get('binding') or {}).get('session')
    call_ids = set(); runs = set()
    if sid:
        for raw, in s.db.execute('SELECT record_json FROM invocations WHERE session=? ORDER BY rowid', (sid,)):
            env = json.loads(raw)
            owner = (env.get('orchestration') or {}).get('node_id')
            while owner:
                node = m.node(s, owner)
                if node.get('flow_id') in flow_ids:
                    call_ids.add(env['id']); runs.add(env['run_id']); break
                owner = node.get('parent_id')
    calls = [call for run in runs for call in history(s.db, run_id=run)['calls']
             if call['invocation_id'] in call_ids]
    calls.sort(key=lambda call: (call['created_at'], call['invocation_id']))
    return {'calls': calls, 'totals': summarize(calls), 'total_calls': len(calls), 'limit': None}


def run(s,meta,workspace,root,req,providers=None):
    """Translate measured resource stops at the shared orchestration boundary."""
    from monitoring import ResourceWait
    from lifecycle import Interrupted
    req=dict(req)
    req.pop('_created_flow_id',None)
    try:
        return _handle(s,meta,workspace,root,req,providers)
    except Interrupted as exc:
        fid = req.get('_created_flow_id') or req.get('flow_id')
        if not fid or m.state(s, fid) in (m.TERMINAL | {'EXECUTING_ACTION'}):
            raise
        # The bridge owns the workspace lock here. Settle durable commitments
        # before returning normal saved-pause guidance; never replay or refund.
        from lifecycle import reconcile
        reconcile(s, workspace)
        _, data = info(s, fid)
        phase = m.state(s, fid)
        target = (data.get('workflow_stop') or {}).get('resume_phase') if phase == 'PAUSED' else phase
        stop = {'status': 'interrupted', 'resume_phase': target, 'stage': target,
                'error': str(exc), 'automatic_retry': False}
        move(s, fid, 'PAUSED', 'BRIDGE_INTERRUPTED', workflow_stop=stop)
        save(root, meta)
        return response(s, fid, claim_review_usage=workflow_usage(s, fid))
    except (BudgetStop,m.OrchestrationStop) as exc:
        fid=req.get('flow_id')
        if not fid or m.state(s,fid) not in ('BINDING','WORKSPACE','NEED_TOOL_APPROVAL','MAPPING','BRANCHING','CHILDREN'):raise
        phase=m.state(s,fid)
        stop = {
            'status': 'task_budget', 'stage': phase, 'error': str(exc),
            'resume_phase': phase, 'frame': exc.frame, 'automatic_retry': False}
        if getattr(exc, 'child_repair', None):
            stop['child_repair'] = exc.child_repair
        return budget_pause(s, meta, root, req, fid, phase, stop)
    except (PageFault, ContextBudgetExceeded) as exc:
        fid=req.get('_created_flow_id') or req.get('flow_id')
        if not fid:raise
        _,data=info(s,fid);phase=m.state(s,fid)
        target=(data.get('workflow_stop') or {}).get('resume_phase') if phase=='PAUSED' else phase
        if target not in ('CLASSIFYING','MAPPING','BRANCHING','CHILDREN','SYNTHESIS','CODING'):raise
        detail=fault_details(exc)
        stop={'status':'memory_fault','stage':target,'resume_phase':target,'error':str(exc),
              'memory_fault':detail,'automatic_retry':False}
        if target == 'CHILDREN' and isinstance(exc, ContextBudgetExceeded):
            sizing = getattr(exc, 'details', {})
            if sizing.get('branch_id') in (data.get('children') or []):
                stop['child_context'] = sizing
                need = sizing.get('task_allocation_need')
                if need:
                    stop.update(status='context_budget', allocation=sizing, allocation_need=need)
                    if sizing.get('minimum_packet', {}).get('source_bearing'):
                        stop['error'] = (
                            f'The next source-bearing child packet needs {need["required_context"]:,} '
                            f'reservation units, including {sizing["output_reserve"]:,} reserved for output; '
                            f'{sizing["available_tokens"]:,} task/parent units remain. '
                            'The context-sizing check passed for the selected model. '
                            f'The measured additional task allocation is {need["minimum"]:,} units. '
                            'The saved checkpoints, source receipts, constraints and consumed spending are retained.')
                    return budget_pause(s, meta, root, req, fid, target, stop)
        observe_fault(s,(data.get('binding') or {}).get('session',''),exc)
        kind = 'MEMORY_STOPPED'
        if target == 'SYNTHESIS' and detail['code'] == 'source_changed':
            from review_followup import FollowupSourceChanged
            if isinstance(exc, FollowupSourceChanged):
                stop['followup_source_changed'] = detail['page']
                if data.get('resumed_followup_source') == detail['page']:
                    stop['status'] = 'provenance_changed'
                    kind = 'GIT_SNAPSHOT_CHANGED'
        move(s,fid,'PAUSED',kind,workflow_stop=stop)
        save(root,meta)
        return response(s,fid)
    except ResourceWait as exc:
        fid=req.get('_created_flow_id') or req.get('flow_id')
        if not fid:
            # A start can stop during classification after its durable creation.
            # The private bridge serializes requests; match this workspace/request.
            pending=[nid for nid, in s.db.execute("SELECT id FROM orchestration_nodes WHERE json_extract(record_json,'$.kind')='flow' ORDER BY rowid DESC")
                     if m.node(s,nid).get('workspace')==str(workspace) and m.node(s,nid).get('prompt')==req.get('prompt') and m.state(s,nid) not in m.TERMINAL]
            if len(pending)!=1:raise
            fid=pending[0]
        _,data=info(s,fid);phase=m.state(s,fid)
        target=(data.get('workflow_stop') or {}).get('resume_phase') if phase=='PAUSED' else phase
        if target not in ('CLASSIFYING','MAPPING','CHILDREN','SYNTHESIS','CODING','WORKSPACE','NEED_TOOL_APPROVAL'):raise
        from resource_routing import propose
        from section_synthesis import SHARED_PROSE_VERSIONS
        category=exc.category
        hardware_wait=category in ('hardware_pressure','model_admission')
        section_plan = data.get('section_plan')
        shared_report = bool(section_plan and section_plan['version'] in SHARED_PROSE_VERSIONS)
        fallback=propose(s,fid,data,req,exc.state,target) if hardware_wait and (
            not section_plan or shared_report) and target not in ('WORKSPACE','NEED_TOOL_APPROVAL') else None
        if fallback:
            with s.db:
                m.transition(s,fid,target,'RESOURCE_MODEL_FALLBACK',
                             {'resource_fallback':fallback,'workflow_stop':None},fallback['bounded_switch'])
            save(root,meta)
            return response(s,fid,progress='Memory admission blocked '+fallback['from_model']+'. Auto will try '+
                fallback['model']+(' with the same saved source evidence, task, permissions and remaining budget.'
                    if shared_report else ' with fresh paging and the same task, permissions and remaining budget.'))
        stop={'status':'resource_wait','stage':target,'resume_phase':target,'error':str(exc),
              'blocker':category,'measurement':exc.state,'automatic_retry':False}
        # Bounded host recovery never retries inference or changes task grants.
        # Persist the original stop before any optional idle-model release.
        move(s,fid,'PAUSED','RESOURCE_STOPPED',workflow_stop=stop)
        save(root,meta)
        if not hardware_wait:
            return response(s,fid)
        try:
            from provider_resources import recover
            def audit(kind,value):
                with s.db:s._audit(kind,dict(flow_id=fid,**value))
            recovery_result=exc.state.get('runtime_recovery') or recover(root,audit,model=(exc.state.get('runtime') or {}).get('model'))
            if recovery_result:
                stop['recovery']=recovery_result
                move(s,fid,'PAUSED','RESOURCE_RECOVERY_OBSERVED',workflow_stop=stop)
        except ResourceWait as recovery_error:
            stop['recovery']={'admitted':False,'error':str(recovery_error),'automatic_inference':False}
            move(s,fid,'PAUSED','RESOURCE_RECOVERY_OBSERVED',workflow_stop=stop)
        return response(s,fid)


def child_rejection(s, fid, child):
    """Save a rejected worker as an inspectable stop, never a join candidate."""
    node = m.node(s, child)
    final = m.events(s, child)[-1]
    iid = final['data'].get('invocation_id')
    errors, model, receipt_id = [], None, None
    if iid:
        row = s.db.execute(
            'SELECT i.record_json,r.record_json,r.id FROM invocations i '
            'JOIN invocation_receipts r ON r.invocation_id=i.id AND r.session=i.session '
            'WHERE i.id=? AND i.session=?', (iid, node['session'])).fetchone()
        if not row or not s.verify_invocations(node['session']):
            raise InvalidUpdate('Rejected child receipt is absent or corrupt')
        envelope, receipt = json.loads(row[0]), json.loads(row[1])
        if ((envelope.get('orchestration') or {}).get('node_id') != child
                or receipt['status'] != 'quarantined'):
            raise InvalidUpdate('Rejected child receipt does not match its owner')
        errors = [str(error)[:500] for error in receipt['admission'].get('errors', [])[:4]]
        model, receipt_id = envelope['model'], row[2]
    eligible = final['kind'] == 'CHILD_REJECTED' and not node.get('replacement_of')
    used, limits = m.spent(s, child), m.effective_limits(s, node)
    eligible = eligible and all(used[key] < limits[key] for key in limits)
    stop = {'status': 'child_review_rejected', 'resume_phase': 'CHILDREN',
            'branch_id': child, 'invocation_id': iid, 'receipt': receipt_id,
            'model': model, 'errors': errors, 'retryable': eligible,
            'error': ('The child review failed its output checks. Its rejected output cannot be published or joined. '
                      + ('Resume may allocate one replacement from this branch’s remaining allowance.' if eligible else
                         'This branch has no further bounded replacement; its results remain quarantined.')),
            'automatic_retry': False}
    move(s, fid, 'PAUSED', 'CHILD_REVIEW_STOPPED', workflow_stop=stop)
    return response(s, fid)


def retry_child(s, fid, data, models, tier):
    stop = data['workflow_stop']
    if not stop.get('retryable'):
        return response(s, fid)
    child = stop['branch_id']
    retry_route = None
    if tier == 'auto':
        from model_routing import TIERS
        choices = [candidate for candidate in reversed(TIERS)
                   if models.get(candidate) and models[candidate] != stop.get('model')]
        if not choices:
            updated = dict(stop, error=stop['error'] + ' Auto has no alternate configured model. Choose another model before resuming.')
            move(s, fid, 'PAUSED', 'CHILD_REVIEW_STOPPED', workflow_stop=updated)
            return response(s, fid)
        retry_route = {'tier': choices[0], 'model': models[choices[0]], 'models': dict(models),
                       'reason': 'one bounded alternate-model review after rejected structured output'}
    try:
        replacement = m.replace_child(s, data['root_node'], child, retry_route)
    except m.OrchestrationStop as exc:
        updated = dict(stop, retryable=False, frame=exc.frame,
                       error='The remaining child/parent allocation cannot admit a fresh replacement. Spending is retained.')
        move(s, fid, 'PAUSED', 'CHILD_REVIEW_STOPPED', workflow_stop=updated)
        return response(s, fid)
    children = list(data['children'])
    children[children.index(child)] = replacement['id']
    move(s, fid, 'CHILDREN', 'CHILD_REPAIR_ALLOCATED', children=children, workflow_stop=None,
         previous_rejected_child=child, replacement_child=replacement['id'], resource_fallback=None)
    return response(s, fid, progress='Preparing one fresh child review with remaining allocation; rejected output stays quarantined.')


def review_provenance(s, meta, workspace, fid, data, prompt):
    """Capture a read-only architecture review's custody before source work."""
    from git_provenance import inspect, summary, upstream_requested
    from review_report import requested
    active = meta.get('active')
    task = s.snapshot(active) if active else {}
    constraints = task.get('constraints', {})
    if (data.get('permission', {}).get('operation', 'read') != 'read' or
            constraints.get('native_task') or not requested({'contract': {'goal': task.get('goal') or ''},
                                                             'request': prompt})):
        return None, None
    if upstream_requested(prompt):
        pending = inspect(workspace, include_dirty=False)
        stop = {'status': 'provenance_confirmation', 'resume_phase': 'BINDING',
                'error': summary(pending) + ' Open the intended checkout, or confirm review of the open snapshot.'}
        move(s, fid, 'PAUSED', 'PROVENANCE_CONFIRMATION_REQUIRED', workflow_stop=stop,
             git_provenance=pending)
        return None, response(s, fid)
    snapshot = inspect(workspace)
    move(s, fid, 'NEED_ARM', 'GIT_SNAPSHOT_RECORDED', git_provenance=snapshot)
    return snapshot, None


def provenance_changed(s, workspace, fid, data):
    from git_provenance import inspect, same_snapshot, summary
    before = data.get('git_provenance')
    if not before:
        return False
    current = inspect(workspace)
    if not same_snapshot(before, current):
        stop = {'status': 'provenance_changed', 'error': 'Source snapshot changed. ' + summary(current)}
        move(s, fid, 'PAUSED', 'GIT_SNAPSHOT_CHANGED', workflow_stop=stop)
        return True
    return False


def with_provenance(out, snapshot):
    if snapshot is None:
        return out
    from git_provenance import summary
    from review_report import references
    result = dict(out, git_provenance=snapshot)
    if result.get('report_markdown'):
        result['report_markdown'] = ('**Source snapshot** · ' + summary(snapshot) + '\n\n'
            + references([snapshot['workspace_root']]) + '\n\n' + result['report_markdown'])
    return result


def evidence_gap(s,f,session,kind,notice,*,recoverable=True,target_status=None,conversation_id=None):
    target_status=target_status or ('resolved' if kind=='document' else 'missing')
    frame,budget=evidence_measure(s,session,target_status,'missing',recoverable)
    fid=f['id']
    data={'conversation_session':session}
    if conversation_id:
        data['conversation_id']=conversation_id
    if frame['decision']!='BRIDGE':
        message='The task budget is exhausted.' if frame['budget_exhausted'] else notice
        move(s,fid,'DONE','EVIDENCE_FIN',kernel=frame,request_notice=message,**data)
        return
    target,required = {'document':('Requested document','document_text'),
                       'browser':('HTML entry','browser_entry'),
                       'workspace':('Workspace scope','workspace_selection')}[kind]
    file_target=document_file_target(f['prompt'], classified=bool(conversation_id)) if kind=='document' else None
    if file_target:
        target,required=file_target,'document_file'
        notice='Sutra can look for the named DOCX in this workspace and request permission to read it.'
    stop={'status':'evidence_bridge','resume_phase':'CLASSIFYING','error':notice,'budget':budget,
          'automatic_retry':False,'evidence_bridge':{'target_kind':kind,'target':target,
                                                       'required':required,'decision':frame['decision']}}
    move(s,fid,'PAUSED','EVIDENCE_BRIDGE',kernel=frame,workflow_stop=stop,**data)


def supply_evidence(s,f,d,req):
    bridge=d['workflow_stop']['evidence_bridge']
    supplied=req.get('evidence_text')
    if not isinstance(supplied,str) or not supplied.strip() or len(supplied)>1800:
        raise InvalidUpdate('Supply the requested evidence in a message of 1–1800 characters')
    session=d['conversation_session']
    frame,_=evidence_measure(s,session,'resolved','available',False)
    if frame['decision']!='ALLOW':
        move(s,f['id'],'DONE','EVIDENCE_FIN',kernel=frame,request_notice='The task budget is exhausted.')
        return response(s,f['id'])
    if bridge['target_kind']=='document':
        text=document_text(supplied,leading=True)
        if not text:raise InvalidUpdate('Reply with the document text below a Document text: heading')
        ref=record_document(s,session,f,text)
        move(s,f['id'],'CLASSIFYING','EVIDENCE_SUPPLIED',kernel=frame,workflow_stop=None,
             document_evidence=ref,routing_continuation=None)
    elif bridge['target_kind']=='browser':
        entry = browser_entry(supplied.strip().strip('`\"\''))
        if not entry:
            raise InvalidUpdate('Reply with one workspace-relative HTML file')
        move(s,f['id'],'NEED_ARM','EVIDENCE_SUPPLIED',kernel=frame,workflow_stop=None,
             permission={'operation':'browser_review','paths':[entry]},source_roots=[entry],
             conversation_id=d.get('conversation_id'))
    else:
        if re.fullmatch(r'use this workspace[.!?]*',supplied.strip(),re.IGNORECASE):
            work={'operation':'read','scope':'workspace','paths':[]}
        else:
            header,_,body=supplied.strip().partition('\n')
            paths=[line.strip() for line in body.splitlines() if line.strip()]
            if header.strip().lower()!='workspace files:' or not 1<=len(paths)<=8:
                raise InvalidUpdate('Reply Use this workspace or list up to eight paths below Workspace files:')
            work={'operation':'read','paths':paths}
        status,roots=workspace_roots(work)
        if status!='resolved':
            raise InvalidUpdate('Select paths within the workspace or reply Use this workspace')
        move(s,f['id'],'NEED_ARM','EVIDENCE_SUPPLIED',kernel=frame,workflow_stop=None,
             permission=work,source_roots=roots)
    return response(s,f['id'])


def workspace_document_evidence(s,workspace,f,d,req):
    from document_source import locate_document
    from document_review import approve

    stop=d['workflow_stop']
    bridge=stop['evidence_bridge']
    session=d['conversation_session']
    filename=document_file_target(f['prompt'], classified=bool(d.get('conversation_id')))
    if not filename:
        return response(s,f['id'])
    if req['event']=='locate_document':
        frame,_=evidence_measure(s,session,'resolved','missing',True)
        if frame['decision']!='BRIDGE':
            move(s,f['id'],'DONE','EVIDENCE_FIN',kernel=frame,request_notice='The task budget is exhausted.')
            return response(s,f['id'])
        lookup=locate_document(workspace,filename)
        messages={'found':'Confirm a one-time read of the named DOCX to continue.',
                  'ambiguous':'Choose which matching DOCX to read.',
                  'missing':'The named DOCX was not found in this workspace.',
                  'blocked':'The named DOCX cannot be read within this workspace scope.',
                  'scan_limit':'Sutra reached the lookup limit. Use the workspace-relative path in a new request.'}
        updated=dict(stop,error=messages.get(lookup['status'],'Sutra could not locate the named DOCX.'),
                     evidence_bridge=dict(bridge,target=filename,required='document_file'),document_lookup=lookup)
        move(s,f['id'],'PAUSED','DOCUMENT_LOCATED',kernel=frame,workflow_stop=updated)
        return response(s,f['id'])
    lookup=stop.get('document_lookup') or {}
    path=req.get('document_path')
    if (req.get('confirmed') is not True or not isinstance(path,str)
            or lookup.get('status') not in ('found','ambiguous') or path not in lookup['sizes']):
        raise InvalidUpdate('Document read requires confirmation of a located file.')
    try:
        ref=approve(s,session,workspace,f,path,lookup['sizes'][path])
    except InvalidUpdate as exc:
        _,budget=evidence_measure(s,session,'resolved','missing',True)
        updated=dict(stop,error=str(exc),budget=budget,document_lookup={'status':'read_failed'})
        move(s,f['id'],'PAUSED','DOCUMENT_READ_STOPPED',kernel=getattr(exc,'frame',None),workflow_stop=updated)
        return response(s,f['id'])
    frame,_=evidence_measure(s,session,'resolved','available',False)
    if frame['decision']!='ALLOW':
        move(s,f['id'],'DONE','EVIDENCE_FIN',kernel=frame,document_evidence=ref,
             request_notice='The task budget is exhausted.')
        return response(s,f['id'])
    move(s,f['id'],'CLASSIFYING','EVIDENCE_SUPPLIED',kernel=frame,workflow_stop=None,
         document_evidence=ref,routing_continuation=None)
    return response(s,f['id'])


def advance_document_stage(s, root, flow, data, request, provider):
    from document_stages import extract, plan, synthesis_packet
    from review_budget import require

    sid = request['conversation_session']
    fid = flow['id']
    staged = data.get('document_stage_plan')
    if staged is None:
        staged = plan(s, sid, flow['prompt'], request['document_evidence'], request['parent'],
                      request['tier'], request['models'])
        if staged is None:
            return None
        final_calls = 2 if staged['version'] == 2 else 1
        frame = require(s, sid, {'calls': len(staged['sections']) + final_calls})
        move(s, fid, 'CLASSIFYING', 'DOCUMENT_STAGE_PLAN', kernel=frame, document_stage_plan=staged)
        synthesis = (f"Evidence review starts after a first answer from {staged['synthesis_model']}."
                     if staged['version'] == 2 else f"Synthesis is assigned to {staged['synthesis_model']}.")
        progress = f"Reading {len(staged['sections'])} document sections with {staged['extract_model']}. {synthesis}"
        return response(s, fid, document_stage_progress=progress)
    receipts = data.get('document_stage_receipts', [])
    count = len(staged['sections'])
    if len(receipts) == count:
        if not synthesis_packet(s, sid, fid)['evidence']:
            move(s, fid, 'DONE', 'DOCUMENT_STAGE_EMPTY', request_notice=(
                'Sutra found no supporting quotations for this request in the approved document. '
                'Ask about a specific section or provide more source material.'))
            return response(s, fid)
        request['document_stage_flow'] = fid
        return None
    result = extract(s, sid, root, fid, staged, receipts, provider=provider('document_extract'))
    if not result['admission']['admitted']:
        stop_document_stage(s, fid, result['admission']['errors'], 'Document evidence extraction stopped.')
        progress = f"Evidence extraction stopped at section {len(receipts) + 1} of {count}."
    else:
        move(s, fid, 'CLASSIFYING', 'DOCUMENT_STAGE_EXTRACTED',
             document_stage_receipts=[*receipts, result['invocation_id']])
        progress = f"Recorded evidence for section {len(receipts) + 1} of {count}."
    step = {'result': result, 'route': result['route'],
            'routing_followup': {'kind': 'document_extract', 'reason': progress}}
    return response(s, fid, routing_step=step, progress=progress)


def stop_document_stage(s, fid, errors, title):
    stop = {'status': 'document_stage', 'resume_phase': 'CLASSIFYING',
            'error': title + ' ' + ' '.join(errors), 'automatic_retry': False}
    move(s, fid, 'PAUSED', 'DOCUMENT_STAGE_STOPPED', workflow_stop=stop)


def advance_document_verdict(s, meta, root, fid, data, request, axis, provider):
    from conversation import answer, read
    from conversation_routing import next_tier
    from document_stages import (CANDIDATE_EVENT, ESCALATION_EVENT, PUBLICATION_EVENT,
                                recover_candidate, synthesis_route, verification_candidate)
    from document_verdict_review import ROLE, review
    from model_routing import TIERS
    from review_budget import require

    sid = request['conversation_session']
    plan = data['document_stage_plan']
    route = synthesis_route(s, fid, plan)
    invocation = data.get('document_candidate_id')
    if not invocation:
        candidate = recover_candidate(s, sid, fid, route)
        if candidate is None:
            require(s, sid, {'calls': 2})
            candidate = answer(s, meta, root, request, provider=provider('conversation'),
                               axis=axis, orchestrated=True)
        result = candidate['result']
        if result['admission']['admitted']:
            move(s, fid, 'CLASSIFYING', CANDIDATE_EVENT, document_candidate_id=result['invocation_id'])
            progress = f"Checking the draft from {route['model']} against the document quotations."
        else:
            progress = 'Document synthesis stopped.'
            stop_document_stage(s, fid, result['admission']['errors'], progress)
        step = {'result': {key: value for key, value in result.items() if key != 'accepted_output'},
                'route': route, 'routing_followup': {'kind': 'document_synthesis', 'reason': progress}}
        return response(s, fid, routing_step=step, progress=progress)

    candidate = verification_candidate(s, sid, fid)
    result = review(s, sid, root, fid, provider=provider(ROLE))
    review_route = result['route']
    assessed = None
    if not result['admission']['admitted']:
        progress = 'Document evidence review stopped.'
        stop_document_stage(s, fid, result['admission']['errors'], progress)
    else:
        verdict = result['accepted_output']
        assessed = {**verdict, 'model': review_route['model'], 'synthesis_model': candidate['model'],
                    'invocation_id': result['invocation_id'], 'authority': 'model_assessment'}
        if verdict['verdict'] == 'supported':
            move(s, fid, 'DONE', PUBLICATION_EVENT, conversation_id=invocation,
                 document_verification=assessed)
            chat = read(s, invocation)
            chat.update(route=route, memory_used=bool(request['parent']))
            progress = 'Document evidence review complete.'
        elif verdict['verdict'] == 'insufficient_evidence':
            progress = 'The evidence review found a gap in the supplied quotations.'
            move(s, fid, 'DONE', 'DOCUMENT_EVIDENCE_INSUFFICIENT', document_verification=assessed,
                 request_notice='Sutra could not establish the conclusion from the selected quotations. '
                                'Point to a specific section or provide the missing source to continue.')
        else:
            tried = [plan['models'][rank] for rank in TIERS[:TIERS.index(route['tier']) + 1]]
            tier = next_tier(route, tried)
            if tier is None:
                progress = 'Document evidence review did not support the conclusion.'
                move(s, fid, 'DONE', 'DOCUMENT_SYNTHESIS_UNSUPPORTED', document_verification=assessed,
                     request_notice='Sutra withheld the verdict after the evidence review found an unsupported conclusion.')
            else:
                try:
                    frame = require(s, sid, {'calls': 2})
                except BudgetStop as exc:
                    progress = 'Evidence review found a problem in the draft. The next stage exceeds the remaining allocation.'
                    stop = {'status': 'routing_budget', 'resume_phase': 'CLASSIFYING', 'error': str(exc),
                            'budget': exc.frame, 'automatic_retry': False}
                    move(s, fid, 'PAUSED', 'ROUTING_STOPPED', kernel=exc.frame, workflow_stop=stop,
                         document_verification=assessed)
                else:
                    progress = f"Evidence review found a problem in the draft. Trying {plan['models'][tier]} with the same quotations."
                    move(s, fid, 'CLASSIFYING', ESCALATION_EVENT, kernel=frame, document_synthesis_tier=tier,
                         document_candidate_id=None, document_verification=assessed)

    if assessed and assessed['verdict'] == 'supported':
        # The candidate's own call was already reported on the preceding step.
        chat['result']['token_usage'] = result['token_usage']
        return response(s, fid, conversation=chat)
    step = {'result': {key: value for key, value in result.items() if key != 'accepted_output'},
            'route': review_route, 'routing_followup': {'kind': ROLE, 'reason': progress}}
    return response(s, fid, routing_step=step, progress=progress)


def _handle(s,meta,workspace,root,req,providers=None):
    # Only the extension's private bridge can supply arming/permission events.
    # Model proposals cannot invoke this endpoint or set permissions.
    from conversation import answer as converse, chat_axis, session_for
    event=req.get('event','step');models=req.get('models');tier=req.get('tier','auto')
    if req.get('local_greeting') is True and event not in ('start','resume'):
        raise InvalidUpdate('Local greeting can only start or resume a Sutra Auto request')
    def provider(stage):return providers(stage) if providers else None
    if event=='pending':
        pending=pending_flows(s,workspace)
        return response(s,pending[0]) if pending else {'state':'DONE','flow_id':None}
    if event in ('start','start_existing','start_review'):
        prompt=req.get('prompt','')
        if not isinstance(prompt,str) or not prompt.strip():raise InvalidUpdate('Empty workflow request')
        chat=req.get('chat_key')
        axis=chat_axis(workspace,chat)
        if event=='start' and req.get('parent'):
            session_for(s,{'prompt':prompt,'parent':req['parent']},axis=axis)
        if event=='start' and (salutation := standalone_greeting(req, prompt)):
            with s.db:
                greeting=m.create(s,'flow',objective=prompt,workspace=str(workspace),prompt=prompt,
                                  conversation_parent=req.get('parent'),chat_key=chat,local_greeting=True)
                m.transition(s,greeting['id'],'CLASSIFYING','REQUEST')
                return finish_greeting(s, greeting, salutation)
        retained=retained_chat_document(s,workspace,chat,req.get('parent'),prompt) if event=='start' else None
        notice=None if retained else (document_input_notice(prompt) if event=='start' else document_workspace_notice(prompt))
        if not retained and not notice and event=='start':
            notice=referenced_document_notice(s,workspace,prompt,chat,req.get('parent'),req.get('prior_prompt'))
            if notice and chat:
                from task_stack import view
                previous=view(s,workspace,chat)['focused']
                if previous and m.state(s,previous)=='PAUSED':
                    _,data=info(s,previous)
                    if (data.get('workflow_stop') or {}).get('evidence_bridge',{}).get('target_kind')=='document':
                        latest=latest_chat_flow(s,workspace,chat)
                        if latest and latest[0]['id']==previous:return response(s,previous)
        offer = (retained_chat_document(s,workspace,chat,req.get('parent'),prompt,implicit=True)
                 if event=='start' and not retained and not notice else None)
        # Classify ordinary chat before asking the user to replace saved work.
        if not notice and not chat and event!='start' and pending_flows(s,workspace):
            raise InvalidUpdate('A saved workflow exists; explicitly resume or discard it before starting another request')
        if not notice and event=='start_existing':
            from conversation import workspace_handoff,read
            if chat:
                from task_stack import owner
                previous=req.get('action_flow_id')
                if not previous or owner(s,workspace,previous)!=chat:
                    raise InvalidUpdate('Continuation requires the original Sutra action workflow')
                _,prior=info(s,previous)
                settled=m.events(s,previous)[-1]
                if (settled['to']!='DONE' or settled['kind']!='ACTION_SETTLED'
                        or settled['data'].get('status') not in ('applied','process_exited_zero','process_failed')
                        or prior.get('conversation_id')!=req.get('conversation_id')):
                    raise InvalidUpdate('Continuation requires a settled Sutra action')
                if s.db.execute("SELECT 1 FROM orchestration_nodes WHERE json_extract(record_json,'$.action_flow_id')=?",
                                (previous,)).fetchone():
                    raise InvalidUpdate('This action has already been continued')
                meta.update(flow_metadata(root,workspace,previous))
            workspace_handoff(s,meta.get('active'),req.get('conversation_id'),prompt)
            proposal=read(s,req['conversation_id'])['result']['accepted_output']
            if proposal['intent']!='workspace' and not explicit_workspace_test(prompt):
                raise InvalidUpdate('Continuation requires an admitted workspace intent')
        with s.db:
            f=m.create(s,'flow',objective=prompt,workspace=str(workspace),prompt=prompt,
                       conversation_parent=req.get('parent'),chat_key=chat,
                       action_flow_id=req.get('action_flow_id') if chat and event=='start_existing' else None)
            m.transition(s,f['id'],'CLASSIFYING','REQUEST')
            if chat and (event=='start' or not notice):
                from task_stack import select,view
                select(s,workspace,chat,f['id'],expected_cursor=view(s,workspace,chat)['cursor'],attach=True)
                meta['_flow']=f['id']
                save(root,meta)
        fid=f['id']
        req['_created_flow_id']=fid
        if retained:
            session,ref=retained
            from conversation import document_evidence
            session_for(s,{'prompt':prompt,'parent':req['parent'],'conversation_session':session},axis=axis)
            document_evidence(s,session,ref,prompt,req['parent'])
            if not repage_document(s,fid,session,ref):
                return response(s,fid)
        elif offer:
            session,ref=offer
            move(s,fid,'CLASSIFYING','DOCUMENT_OFFERED',conversation_session=session,document_offer=ref)
        if notice:
            if event=='start':
                session=session_for(s,{'prompt':prompt,'parent':req.get('parent')},axis=axis)
                evidence_gap(s,f,session,'document',notice)
            else:
                move(s,fid,'DONE','DOCUMENT_INPUT_REQUIRED',request_notice=notice)
            return response(s,fid)
        if event=='start_review':
            sid=meta.get('active')
            if not req.get('armed') or not sid or req.get('binding')!=identity(s,sid) or not s.snapshot(sid)['constraints'].get('auto_review'):raise InvalidUpdate('Explicit review requires a user-created read-only task')
            roots=s.snapshot(sid)['constraints']['allowed_paths']
            frame,_=evidence_measure(s,sid,'resolved','available',False)
            if frame['decision']!='ALLOW':
                move(s,fid,'DONE','EVIDENCE_FIN',kernel=frame,request_notice='The task budget is exhausted.')
            else:
                move(s,fid,'NEED_ARM','USER_REVIEW',kernel=frame,conversation_id=req.get('conversation_id'),
                     permission={'operation':'read','paths':[]},source_roots=roots)
            return response(s,fid)
        if event=='start_existing':
            work=proposal.get('workspace_request') or {'operation':'read','paths':[]}
            work,status,roots=workspace_target(work,prompt)
            if status!='resolved':
                raise InvalidUpdate('Continuation needs the original admitted workspace target')
            move(s,fid,'NEED_ARM','ACTION_CONTINUATION',conversation_id=req['conversation_id'],
                 permission=work,source_roots=roots)
            return response(s,fid)
    else:
        fid=req.get('flow_id');f,d=info(s,fid)
        if f['workspace']!=str(workspace):raise InvalidUpdate('Workflow belongs to another workspace')
        if event in ('inspect', 'runner_summary'):
            extra={'prompt':f['prompt']}
            if event == 'runner_summary':
                from task_continuation import summary
                current = response(s, fid, _runner_poll=True)
                return response(s, fid, _runner_poll=True, **summary(s, fid, current), **extra)
            notice=saved_document_notice(s,workspace,f,m.state(s,fid),d)
            if notice:return response(s,fid,request_notice=notice,**extra)
            if (m.state(s,fid) == 'DONE' and d.get('conversation_id')
                    and (d.get('document_verification') or {}).get('verdict') == 'supported'):
                from conversation import read
                extra['conversation'] = read(s, d['conversation_id'])
            if m.state(s,fid)=='NEED_TOOL_APPROVAL' and not (d.get('browser_proposal') or d.get('branch_proposal')):
                extra['capability_proposal']=d.get('capability_proposal')
            if m.state(s,fid)=='NEED_PERMISSION' and not recovery(s,fid):extra.update(permission=permission(s,meta['active'],d['permission']),bound_task=identity(s,meta['active']))
            return response(s,fid,**extra)
        if req.get('cursor')!=response(s,fid,_runner_poll=event=='continuation_probe')['cursor']:raise InvalidUpdate('Workflow event is stale or replayed')
    f,d=info(s,fid);phase=m.state(s,fid);prompt=f['prompt']
    if event in ('branch_grant', 'branch_decline') and (phase != 'NEED_TOOL_APPROVAL' or not d.get('branch_proposal')):
        raise InvalidUpdate('There is no branch check awaiting this decision')
    if event=='browser_grant' and (phase!='NEED_TOOL_APPROVAL' or not d.get('browser_proposal')):
        raise InvalidUpdate('There is no browser plan awaiting this approval')
    if event=='resume' and (salutation := standalone_greeting(req, prompt)):
        stop=d.get('workflow_stop') or {}
        if (phase!='PAUSED' or stop.get('status')!='provider_wait' or stop.get('resume_phase')!='CLASSIFYING'
                or d.get('document_evidence')):
            raise InvalidUpdate('Local greeting resume requires a saved conversation provider wait')
        return finish_greeting(s, f, salutation, resumed=True)
    if event == 'continuation_probe' or event == 'resume' and 'continuation_fingerprint' in req:
        from task_continuation import describe, probe
        current = response(s, fid, _runner_poll=True)
        descriptor = describe(current)
        if event == 'resume' and req['continuation_fingerprint'] != descriptor['fingerprint']:
            raise InvalidUpdate('Automatic continuation belongs to another blocker or checkpoint')
        observed = probe(s, root, current)
        if event == 'continuation_probe' or not observed['ready']:
            return response(s, fid, _runner_poll=True, continuation_probe=observed)
    if event in ('supply_evidence','locate_document','approve_document') and phase=='PAUSED' and d.get('conversation_session'):
        session_for(s,{'prompt':prompt,'parent':f.get('conversation_parent'),
                       'conversation_session':d['conversation_session']},
                    axis=chat_axis(workspace,f.get('chat_key')))
    if event=='supply_evidence':
        if phase!='PAUSED' or (d.get('workflow_stop') or {}).get('status')!='evidence_bridge':
            raise InvalidUpdate('This workflow is not waiting for evidence')
        return supply_evidence(s,f,d,req)
    if event in ('locate_document','approve_document'):
        stop=d.get('workflow_stop') or {}
        if (phase!='PAUSED' or stop.get('status')!='evidence_bridge'
                or stop['evidence_bridge']['target_kind']!='document'):
            raise InvalidUpdate('This workflow is not waiting for document evidence.')
        return workspace_document_evidence(s,workspace,f,d,req)
    if event!='cancel':
        notice=saved_document_notice(s,workspace,f,phase,d)
        if notice:return response(s,fid,request_notice=notice)
    if event in ('allocation_preview','allocation_grant'):
        from allocation_recovery import preview,grant
        if event=='allocation_preview':
            return response(s,fid,allocation_proposal=preview(s,fid,meta,req.get('additions')))
        if req.get('confirmed') is not True:
            raise InvalidUpdate('Allocation increase requires explicit user confirmation')
        amended=grant(s,fid,meta,req.get('proposal'))
        return response(s,fid,allocation_amendment=amended)
    if event=='cancel':
        if phase in ('EXECUTING_ACTION','CANCELLING'):
            m.cancel(s,fid);return response(s,fid)
        if d.get('root_node'):
            from execution_sessions import finish
            finish(s, fid, cancelled=True)
            m.abandon_children(s,d['root_node'],'Workflow cancelled')
        m.cancel(s,fid);return response(s,fid)
    incompatibility=recovery(s,fid)
    if event=='continue_parent_report':
        from parent_synthesis import continue_saved
        return continue_saved(s, meta, workspace, root, f, d, req)
    if event=='restart_review':
        if not incompatibility or not incompatibility['restart_allowed']:raise InvalidUpdate('This saved request cannot restart as a policy-only or source-snapshot review')
        if incompatibility['kind'] == 'parent_output_recovery':
            raise InvalidUpdate('Use the linked report continuation for this withheld draft')
        parent=m.node(s,d['root_node']);sid=parent['session']
        terminal_restart = incompatibility.get('terminal_review') is True
        if terminal_restart and req.get('confirmed') is not True:
            raise InvalidUpdate('Restarting an unpublished completed review requires explicit confirmation')
        if terminal_restart:
            from task_stack import view
            if req.get('stack_cursor') != view(s, workspace, f['chat_key'])['cursor']:
                raise InvalidUpdate('Task stack changed before review restart; inspect its current state')
        if not req.get('armed') or meta.get('active')!=sid or req.get('binding')!=identity(s,sid):
            raise InvalidUpdate('Restart requires the same user-armed task and current binding')
        if incompatibility['kind'] == 'compatible_review_upgrade':
            if req.get('confirmed') is not True:
                raise InvalidUpdate('Continuing this saved review under the updated runtime requires confirmation')
            if provenance_changed(s, workspace, fid, d):
                return response(s, fid)
            import review_upgrade as upgrade
            stamp = upgrade.offer(s, fid, d)
            if not stamp:
                raise InvalidUpdate('The saved review is no longer eligible for this upgrade')
            with upgrade.use(s, stamp):
                upgrade.confirm(s, stamp, d, closed=bool(stamp.get('active_previous')))
                move(s, fid, 'MAPPING' if stamp.get('mapping_cursor') else 'PAUSED',
                     'REVIEW_POLICY_UPGRADED', review_policy_upgrade=stamp)
                return response(s, fid, progress='Saved review verified under the current runtime. Existing spending remains charged.')
        correction = None
        if incompatibility['kind'] == 'source_scope_correction':
            if req.get('confirmed') is not True:
                raise InvalidUpdate('Read-scope correction requires explicit user confirmation')
            from native_access import read_scope_correction
            correction = read_scope_correction(s, f, d, parent['binding'])
            if not correction:
                raise InvalidUpdate('The confirmed read-scope correction changed')
        conversation_id = d.get('conversation_id')
        if conversation_id and not correction:
            from conversation import workspace_handoff
            session_for(s,{'prompt':prompt,'parent':conversation_id},axis=chat_axis(workspace,f.get('chat_key')))
            workspace_handoff(s,sid,conversation_id,prompt)
        # This is an explicit host UI event. Keep the task and all consumed use.
        # Policy/source restarts retain scope; a separately confirmed router
        # target correction versions only read scope. Old model results never
        # become new evidence or action authority.
        chat=f.get('chat_key')
        if correction:
            from execution_sessions import finish, idle
            idle(s, parent['id'])
            finish(s, fid, cancelled=True)
            if parent['kind'] != 'execution':
                with s.db:
                    m.abandon_children(s, parent['id'], 'Read-only source target corrected after confirmation')
            from native_access import correct_read_scope
            correct_read_scope(s, meta, workspace, correction)
            save(root, meta)
        with s.db:
            from execution_sessions import finish
            if not terminal_restart: finish(s, fid, cancelled=True)
            if chat and not terminal_restart:
                from task_stack import close, select, view
                close(s,workspace,chat,fid,expected_cursor=view(s,workspace,chat)['cursor'])
                m.transition(s,fid,'CANCELLED','CANCELLED',{'spending_retained':True})
            elif not terminal_restart:
                m.abandon_children(s,parent['id'],'User restarted review after a policy or source change')
                m.cancel(s,fid)
            new=m.create(s,'flow',objective=prompt,workspace=str(workspace),prompt=prompt,
                         conversation_parent=conversation_id,restarted_from=fid,chat_key=chat)
            restart_kind = ('SOURCE_SCOPE_RESTART' if correction else
                            'SOURCE_RESTART' if incompatibility['kind']=='provenance_changed' else 'POLICY_RESTART')
            m.transition(s,new['id'],'CLASSIFYING',restart_kind,{'previous_flow':fid})
            m.transition(s,new['id'],'NEED_ARM','USER_REVIEW',{'conversation_id':conversation_id,
                         'permission':correction['permission'] if correction else d.get('permission') or {'operation':'read','paths':[]},
                         **({'source_roots': correction['read_scope']} if correction else {})})
            if chat:
                from task_stack import select, view
                select(s,workspace,chat,new['id'],expected_cursor=(req['stack_cursor'] if terminal_restart
                    else view(s,workspace,chat)['cursor']),attach=True)
                meta['_flow']=new['id']
                save(root,meta)
        return response(s,new['id'],progress=('Review restarted with the original workspace target; other constraints, consumed spending and total allocation retained.'
                        if correction else 'Review restarted with the current source snapshot; task constraints and consumed budget retained.'
                        if incompatibility['kind']=='provenance_changed' else
                        'Review restarted under the current policy; task constraints and consumed budget retained.'))
    if incompatibility:return response(s,fid)
    if phase=='PAUSED':
        stop = d.get('workflow_stop') or {}
        if stop.get('status')=='evidence_bridge':
            return response(s,fid)
        if stop.get('status') == 'provenance_confirmation':
            if event == 'resume':
                return response(s, fid)
            if event != 'accept_provenance' or req.get('confirmed') is not True or not req.get('armed'):
                raise InvalidUpdate('Source snapshot selection requires explicit confirmation in this workspace')
            from git_provenance import checkout, inspect, summary
            snapshot = inspect(workspace, include_dirty=False)
            if checkout(snapshot) == checkout(d['git_provenance']):
                snapshot = inspect(workspace)
            if checkout(snapshot) != checkout(d['git_provenance']):
                stop = dict(stop, error='The checkout changed before confirmation. ' + summary(snapshot))
                move(s, fid, 'PAUSED', 'PROVENANCE_CONFIRMATION_REQUIRED', workflow_stop=stop,
                     git_provenance=snapshot)
                return response(s, fid)
            move(s, fid, 'BINDING', 'GIT_SNAPSHOT_CONFIRMED', workflow_stop=None, git_provenance=snapshot,
                 prebinding_version=1)
            return response(s, fid, progress=summary(snapshot))
        if event!='resume':raise InvalidUpdate('Workflow paused. Choose Resume or Discard; allocations remain unchanged.')
        saved_phase_stops = ('RESOURCE_STOPPED', 'ROUTING_STOPPED', 'MEMORY_STOPPED',
                             'CLAIM_REVIEW_STOPPED', 'REPORT_SECTION_STOPPED', 'REVIEWER_UNAVAILABLE',
                             'BRIDGE_INTERRUPTED', 'DOCUMENT_STAGE_STOPPED', 'CHILD_SLICE_STOPPED', 'CHILD_REVIEW_STOPPED',
                             'RUNNER_STALLED', 'MODEL_PREPARATION_STOPPED')
        stopped = [e for e in m.events(s, fid)
                   if e['kind'] in (*saved_phase_stops, 'MAPPING_STOPPED', 'CONTEXT_STOPPED')]
        if not stopped:raise InvalidUpdate('Paused workflow requires inspection before recovery')
        last=stopped[-1]
        target=(last['data']['workflow_stop']['resume_phase'] if last['kind'] in saved_phase_stops
                else last['from'] if last['kind']=='CONTEXT_STOPPED' else 'MAPPING')
        if target != 'CLASSIFYING':
            if not req.get('armed'):raise InvalidUpdate('Workspace workflow requires a user-armed harness')
            sid = meta.get('active')
            saved = d.get('permission_binding') if target == 'NEED_PERMISSION' else d.get('binding')
            if (target == 'BINDING' and not saved and d.get('prebinding_version') != 1):
                raise InvalidUpdate('This older binding pause has no verified task identity. Its receipts are retained.')
            unbound = target in ('NEED_ARM', 'BINDING') and saved is None and not d.get('root_node')
            if req.get('binding') not in ((None, saved) if unbound or target == 'NEED_PERMISSION' else (saved,)):
                raise InvalidUpdate('Workflow task, calibration or permissions changed')
            if target == 'NEED_PERMISSION' and saved and sid == saved['session'] and identity(s, sid) != saved:
                from native_access import settle_interrupted_grant
                if settle_interrupted_grant(s, meta, saved, d['conversation_id'], d['permission']['operation']):
                    save(root, meta)
                    move(s, fid, 'BINDING', 'PERMISSION_RECOVERED', workflow_stop=None, prebinding_version=1)
                    return response(s, fid)
            if not unbound and (not sid or not saved or identity(s, sid) != saved):
                raise InvalidUpdate('Workflow task, calibration or permissions changed')
        if target != 'CLASSIFYING' and provenance_changed(s, workspace, fid, d):
            return response(s, fid)
        if last['kind'] == 'CHILD_REVIEW_STOPPED':
            return retry_child(s, fid, d, models, tier)
        if last['kind']=='RESOURCE_STOPPED':
            from provider_resources import require_resources, recover, stopped_model
            selected=stopped_model(stop,req)
            def audit(kind,value):
                with s.db:s._audit(kind,dict(flow_id=fid,**value))
            recovered=recover(root,audit,model=selected)
            if recovered and not recovered['admitted']:
                from monitoring import ResourceWait
                raise ResourceWait(dict(recovered['after'],runtime_recovery=recovered))
            require_resources(root,model=selected)
        move(s,fid,target,'RESUME_REQUESTED',workflow_stop=None,mapping_stop=None,
             resumed_followup_source=stop.get('followup_source_changed'),
             reason='User resumed with existing contract and allocation')
        if target == 'NEED_PERMISSION':
            return response(s, fid, permission=permission(s, sid, d['permission']), bound_task=saved)
        return response(s,fid)
    if phase=='CLASSIFYING':
        axis=chat_axis(workspace,f.get('chat_key'))
        notice=None if d.get('document_evidence') else document_input_notice(prompt)
        if notice:
            session=session_for(s,{'prompt':prompt,'parent':f.get('conversation_parent'),
                                   'conversation_session':d.get('conversation_session')},axis=axis)
            evidence_gap(s,f,session,'document',notice)
            return response(s,fid)
        from conversation_routing import RoutingBlocked
        request={'prompt':prompt,'parent':f.get('conversation_parent'),'models':models,'tier':tier,
                 'conversation_session':d.get('conversation_session'),'routing_continuation':d.get('routing_continuation'),'one_step':True}
        if d.get('document_evidence'):
            request['document_evidence']=d['document_evidence']
        elif d.get('document_offer'):
            request['document_offer_flow']=fid
        request['conversation_session']=session_for(s,request,axis=axis)
        if not d.get('conversation_session'):
            move(s,fid,'CLASSIFYING','CONVERSATION_BOUND',conversation_session=request['conversation_session'])
        inquiry = d.get('browser_inquiry')
        if not any(request.get(key) for key in ('routing_continuation','document_evidence','document_offer_flow')):
            explicit = resolve_browser_target(prompt)
            feedback = browser_feedback_intent(prompt)
            goal = browser_feedback_goal(prompt) if req.get('armed') and not (explicit or feedback) else None
            if explicit or feedback or goal:
                candidates, retained = previous_browser_context(s,workspace,f,goal_preface=goal)
                sid = request['conversation_session']
                if explicit:
                    work = resolve_browser_target(prompt,candidates)
                    if work['paths']:
                        return route_browser(s,fid,sid,work)
                    evidence_gap(s,f,sid,'browser','Which HTML file should I run? Reply with its workspace-relative path.')
                    return response(s,fid)
                if len(candidates)==1 and retained:
                    work = {'operation':'browser_review','paths':list(candidates)}
                    return route_browser(s,fid,sid,work,retained=retained,reuse_only=bool(goal))
                if len(candidates)==1 and not goal and not inquiry:
                    inquiry = {'version':2,'flow_id':fid,'entry':candidates[0]}
                    move(s,fid,'CLASSIFYING','BROWSER_INQUIRY_OFFERED',browser_inquiry=inquiry)
        if inquiry:
            request['browser_inquiry'] = inquiry
        if f.get('chat_key') and not any(request.get(key) for key in
                                        ('parent', 'routing_continuation', 'document_evidence', 'document_offer_flow')):
            direct = explicit_workspace_review(prompt)
            if direct:
                work, roots = direct
                frame, _ = evidence_measure(s, request['conversation_session'], 'resolved', 'available', False)
                if frame['decision'] == 'ALLOW':
                    move(s, fid, 'NEED_ARM', 'EXPLICIT_WORKSPACE_REVIEW', kernel=frame, conversation_id=None,
                         permission=work, source_roots=roots)
                else:
                    move(s, fid, 'DONE', 'EVIDENCE_FIN', kernel=frame, request_notice='The task budget is exhausted.')
                return response(s, fid)
        try:
            if 'document_evidence' in request:
                staged = advance_document_stage(s, root, f, d, request, provider)
                if staged is not None:
                    return staged
                if d.get('document_stage_plan', {}).get('version') == 2:
                    return advance_document_verdict(s, meta, root, fid, d, request, axis, provider)
            chat=converse(s,meta,root,request,provider=provider('conversation'),axis=axis,orchestrated=True)
        except (ContextBudgetExceeded,BudgetStop,m.OrchestrationStop,RoutingBlocked) as exc:
            if isinstance(exc,ContextBudgetExceeded):observe_fault(s,request['conversation_session'],exc)
            stop={'status':'routing_budget','resume_phase':'CLASSIFYING','error':str(exc),
                  'budget':getattr(exc,'frame',None),'automatic_retry':False}
            move(s,fid,'PAUSED','ROUTING_STOPPED',workflow_stop=stop)
            return response(s,fid)
        r=chat['result']
        if not r['admission']['admitted']:
            if r.get('failure_kind') == 'timeout' and not request.get('document_stage_flow'):
                transport = r.get('transport_failure') or {}
                phase = transport.get('phase')
                if phase == 'response_headers':
                    detail = ('The local provider did not return response headers before the timeout. '
                              'It may still have been loading or waiting behind another client; generation was not observed.')
                elif phase == 'stream':
                    detail = 'The local provider did not finish its response stream before the timeout. Its output has not been admitted.'
                else:
                    detail = 'The local provider did not complete before the transport timeout. Queueing and generation state are unknown.'
                stop = {'status': 'provider_wait', 'resume_phase': 'CLASSIFYING',
                        'error': detail, 'automatic_retry': False,
                        'failed_invocation_id': r['invocation_id'], 'model': chat['route']['model']}
                if transport:
                    stop['transport_failure'] = transport
                # The failed call remains charged and quarantined. It cannot
                # become a conversation parent or routing continuation.
                move(s, fid, 'PAUSED', 'ROUTING_STOPPED', workflow_stop=stop)
                return response(s, fid, claim_review_usage=r.get('token_usage'))
            if request.get('document_stage_flow'):
                progress = 'Document synthesis stopped.'
                stop_document_stage(s, fid, r['admission']['errors'], progress)
                chat['routing_followup'] = {'kind': 'document_synthesis', 'reason': progress}
                return response(s, fid, routing_step=chat, progress=progress)
            move(s,fid,'DONE','REJECTED',conversation_id=r['invocation_id']);return response(s,fid,conversation=chat)
        next_step=chat.get('routing_followup')
        if next_step:
            move(s,fid,'CLASSIFYING','ROUTING_CHECKPOINT',routing_continuation=r['invocation_id'],next_routing=next_step)
            if next_step['kind']=='blocked':
                stop={'status':'routing_choice','resume_phase':'CLASSIFYING','error':next_step['reason'],'automatic_retry':False}
                move(s,fid,'PAUSED','ROUTING_STOPPED',workflow_stop=stop)
            return response(s,fid,routing_step=chat,progress=next_step['reason'])
        p=r['accepted_output']
        if probe := p.get('browser_probe'):
            work = {'operation':'browser_review','paths':[probe['entry']]}
            return route_browser(s,fid,request['conversation_session'],work,
                                 working_question=probe['working_question'],conversation_id=r['invocation_id'],chat=chat)
        work=p.get('workspace_request') or {'operation':'read','paths':[]}
        # A catalog review cannot read DOCX contents. Route an admitted read
        # of exactly the document named by the user through scoped approval.
        named_doc = (document_file_target(prompt, classified=True)
                     if p['intent']=='workspace' and work['operation']=='read' and not work.get('scope') else None)
        if p['intent']=='document' or (named_doc and work['paths']==[named_doc]):
            session=request['conversation_session']
            if p.get('document_request')=='previous_snapshot':
                from conversation import document_evidence
                ref=dict(d['document_offer'], selected_by=r['invocation_id'])
                document_evidence(s,session,ref,prompt,request['parent'])
                if not repage_document(s,fid,session,ref):
                    return response(s,fid,conversation=chat)
                progress='Loading the approved document snapshot from this chat.'
                chat['routing_followup']={'kind':'document_page_in','reason':progress}
                return response(s,fid,routing_step=chat,progress=progress)
            evidence_gap(s,f,session,'document',p.get('context_question') or DOCUMENT_TEXT_REQUIRED,
                         conversation_id=r['invocation_id'])
            return response(s,fid,conversation=chat)
        explicit_test = explicit_workspace_test(prompt)
        project_patch = explicit_project_patch(prompt)
        if p['intent']!='workspace' and not (explicit_test or project_patch):
            move(s,fid,'DONE','CLASSIFIED',conversation_id=r['invocation_id'])
            return response(s,fid,conversation=chat)
        work,status,roots=workspace_target(work,prompt)
        if status!='resolved':
            recoverable=status=='missing' and work['operation']=='read'
            guidance=('Reply **Use this workspace**, or list up to eight relative paths below a **Workspace files:** heading.'
                      if recoverable else 'Name the authorized workspace files for this operation.')
            evidence_gap(s,f,request['conversation_session'],'workspace',guidance,recoverable=recoverable,target_status=status,
                         conversation_id=r['invocation_id'])
            return response(s,fid,conversation=chat)
        frame,_=evidence_measure(s,request['conversation_session'],'resolved','available',False)
        if frame['decision']!='ALLOW':
            move(s,fid,'DONE','EVIDENCE_FIN',kernel=frame,conversation_id=r['invocation_id'],
                 request_notice='The task budget is exhausted.')
            return response(s,fid,conversation=chat)
        target='NEED_ARM'
        other=[] if f.get('chat_key') else pending_flows(s,workspace,exclude=fid)
        if target=='NEED_ARM' and other:
            # Only the host can resolve this conflict. No source reads or grants
            # are made, and the existing task/allocations remain untouched.
            move(s,fid,'DONE','WORKSPACE_DEFERRED',kernel=frame,conversation_id=r['invocation_id'],saved_flow_id=other[0])
            return response(s,fid,conversation=chat,deferred_flow_id=other[0])
        move(s,fid,target,'PROJECT_PATCH_ROUTED' if project_patch else 'EXPLICIT_TEST_ROUTED' if explicit_test else 'CLASSIFIED',
             kernel=frame,conversation_id=r['invocation_id'],permission=work,source_roots=roots)
        return response(s,fid,conversation=chat)
    if phase in m.TERMINAL:return response(s,fid)
    if not req.get('armed'):raise InvalidUpdate('Workspace workflow requires a user-armed harness')
    if phase=='NEED_ARM':
        snapshot, pending = review_provenance(s, meta, workspace, fid, d, prompt)
        if pending:
            return pending
        move(s,fid,'BINDING','ARM_CONFIRMED',prebinding_version=1);phase='BINDING'
    else:
        snapshot = None
    if phase in ('BINDING','NEED_PERMISSION'):
        from vscode_bridge import _handle
        sid=meta.get('active')
        if sid and req.get('binding') and req['binding']!=identity(s,sid):raise InvalidUpdate('Task changed during arming')
        if not sid or not any(s.snapshot(sid)['constraints'].get(k) for k in ('native_task','auto_review')):
            path=metadata_path(root,meta.get('_flow'))
            roots=d.get('source_roots')
            if not roots:raise InvalidUpdate('A workspace review requires an admitted source target')
            work=d['permission']
            catalog=(work['operation'] not in ('project_patch','browser_review') and
                     not (work['operation']=='capability' and work.get('capability_action')=='install'))
            if catalog or work['operation'] in ('project_patch','browser_review'):
                import repository_tools as repo
                repo.initialize(s)
            if catalog:
                move(s, fid, 'BINDING', 'INITIAL_CATALOG_PENDING', initial_catalog_pending=True)
            try:
                _handle(Path(root), Path(workspace), {'op':'auto_new','goal':prompt,'roots':roots,'conversation_id':d['conversation_id']},
                        metadata=path, prepare_catalog=False)
            finally:
                if path.exists():
                    saved = json.loads(path.read_text())
                    meta.clear()
                    meta.update(saved)
            sid = meta['active']
            _, d = info(s, fid)
        if phase == 'BINDING' and d.get('initial_catalog_pending'):
            prepare_initial_catalog(s, fid, sid, workspace, root, d)
        wanted=permission(s,sid,d['permission'])
        if phase=='NEED_PERMISSION':
            if d.get('permission_binding')!=identity(s,sid):raise InvalidUpdate('Task changed while asking for permission')
            if event!='grant':raise InvalidUpdate('Explicit permission grant required')
            grant=req.get('grant') or {}
            if grant.get('operation')!=d['permission']['operation']:raise InvalidUpdate('Grant operation differs from pending request')
            if wanted and wanted['operation']=='project_patch' and (grant.get('paths') != wanted['paths'] or grant.get('test_paths')):
                raise InvalidUpdate('Project patch grant must match the exact named Python targets')
            if wanted and wanted.get('test_paths') and (grant.get('test_paths') != wanted['test_paths']
                    or not isinstance(grant.get('paths'), list)
                    or any(not isinstance(path, str) for path in grant['paths'])
                    or sorted(grant['paths']) != sorted(wanted['paths'])):
                raise InvalidUpdate('Test grant must match the named test and its snapshot files')
            from native_access import grant as grant_access
            grant_access(s,meta,workspace,dict(grant,**identity(s,sid),conversation_id=d['conversation_id']));save(root,meta)
            move(s,fid,'BINDING','PERMISSION_GRANTED',prebinding_version=1);wanted=None
        if wanted:
            move(s,fid,'NEED_PERMISSION','PERMISSION_REQUIRED',permission_binding=identity(s,sid),
                 binding=None,root_node=None)
            return response(s,fid,permission=wanted,bound_task=identity(s,sid))
        from conversation import workspace_handoff
        if d['conversation_id']:workspace_handoff(s,sid,d['conversation_id'],prompt)
        from execution_sessions import open_session
        task=m.task(s,sid);s.db.commit()
        move(s,fid,'BINDING','EXECUTION_PENDING',binding=identity(s,sid),root_node=task['id'])
        with s.db:
            parent=open_session(s,sid,fid)
            m.transition(s,fid,'WORKSPACE','TASK_BOUND',{'binding':identity(s,sid),'root_node':parent['id']})
        from git_provenance import summary
        return response(s,fid,**({'progress': summary(snapshot)} if snapshot else {}))
    if d.get('binding')!=identity(s,meta.get('active')) or req.get('binding')!=d['binding']:raise InvalidUpdate('Workflow task, calibration or permissions changed')
    parent=m.checked(s,d['root_node']);sid=parent['session']
    if phase=='NEED_TOOL_APPROVAL':
        if proposal := d.get('branch_proposal'):
            if event == 'branch_decline' and req.get('plan_digest') == proposal['plan_digest']:
                move(s, fid, 'SYNTHESIS', 'BRANCH_CHECK_DECLINED', branch_proposal=None)
                return response(s, fid, progress='Continuing the review with source evidence.')
            if event != 'branch_grant':
                raise InvalidUpdate('The branch check requires an explicit decision on the current plan')
            from branch_review import execute
            with m.scope(parent['id']):
                changed = execute(s, sid, fid, workspace, root, req, proposal)
            if changed:
                move(s, fid, 'NEED_TOOL_APPROVAL', 'BRANCH_CHECK_PLAN_CHANGED', branch_proposal=changed)
            return response(s, fid)
        if proposal := d.get('browser_proposal'):
            if event!='browser_grant':
                raise InvalidUpdate('The browser check requires explicit approval')
            from browser_review import execute
            with m.scope(parent['id']):
                changed = execute(s,sid,fid,workspace,root,req,proposal)
            if changed:
                move(s,fid,'NEED_TOOL_APPROVAL','BROWSER_PLAN_CHANGED',browser_proposal=changed)
                return response(s,fid,progress='The HTML entry changed. Approve the updated browser plan to run it.')
            return response(s,fid)
        import capabilities
        p=d['capability_proposal']
        receipt=capabilities.completed(s,p['id'])
        if receipt:
            capabilities.materialize(s,receipt,receipt['receipt'])
        else:
            if event!='capability_grant':raise InvalidUpdate('Tool approval required')
            with m.scope(parent['id']):
                receipt=capabilities.execute(s,sid,workspace,root,p['id'],req.get('authorization'))
        if receipt['result']['status']=='installed' and d['permission'].get('capability_action')=='check':
            move(s,fid,'WORKSPACE','TOOL_INSTALLED',capability_proposal=None)
            return response(s,fid,progress='Approved tool installed; preparing its separate source-check permission.',capability_result=receipt)
        move(s,fid,'DONE','CAPABILITY_FINISHED',capability_result=receipt)
        return response(s,fid,capability_result=receipt)
    if phase=='WORKSPACE':
        if d['permission'].get('operation')=='browser_review':
            from browser_review import plan as browser_plan, validate_entry
            try:
                entry = d['permission']['paths'][0]
                retained = d.get('browser_retained')
                if retained and validate_entry(s,sid,workspace,entry)['source_sha256']==retained['source_sha256']:
                    reused = dict(d,browser_reused=retained)
                    browser_receipt_for(s,fid,reused)
                    judgment = browser_prior_judgment(s,fid,reused)
                    move(s,fid,'SYNTHESIS','BROWSER_RECEIPT_REUSED',browser_reused=retained,
                         **({'prior_browser_judgment':judgment} if judgment else {}))
                    return response(s,fid)
                if d.get('browser_reuse_only'):
                    move(s,fid,'DONE','BROWSER_REUSE_UNAVAILABLE',
                         request_notice=('The saved browser observations are for an earlier source version. '
                                         f'Ask Sutra to run `{entry}` in the browser to review the current version.'))
                    return response(s,fid)
                proposal,_ = browser_plan(s,sid,fid,workspace,d['permission']['paths'][0])
            except BudgetStop:
                raise
            except InvalidUpdate as exc:
                from review_report import prose
                move(s,fid,'DONE','BROWSER_PLAN_UNAVAILABLE',browser_result={'markdown':
                     'The offline browser check could not be prepared. '+prose(str(exc))})
                return response(s,fid)
            move(s,fid,'NEED_TOOL_APPROVAL','BROWSER_PROPOSED',browser_proposal=proposal)
            return response(s,fid,**({'progress':'The HTML changed since the saved browser run. Approve a new check to review this version.'}
                                      if retained else {}))
        if d['permission'].get('operation')=='capability':
            import capabilities
            wanted=d['permission'];name=wanted['capability'];action=wanted['capability_action']
            if action=='check' and not capabilities.installed(s,root,name):action='install'
            with m.scope(parent['id']):
                p=capabilities.preview(s,sid,workspace,root,name,action,wanted['paths'] if action=='check' else [])
            move(s,fid,'NEED_TOOL_APPROVAL','TOOL_PROPOSED',capability_proposal=p)
            return response(s,fid,capability_proposal=p)
        c=s.snapshot(sid)['constraints']
        move(s,fid,'CODING' if c.get('native_task') else 'MAPPING','WORK_SELECTED')
        return response(s,fid)
    if phase=='MAPPING':
        import auto_review as auto
        read_grant=d.get('permission') or {}
        whole_workspace=(d.get('source_roots')==['.'] and read_grant.get('operation')=='read'
                         and not read_grant.get('paths') and read_grant.get('scope') in (None,'workspace'))
        with m.scope(parent['id']):
            out=auto.step(s,meta,workspace,root,{'explain':False,'allow_oversized_omissions':whole_workspace},
                          provider=provider('mapping'))
        save(root,meta)
        status=out['auto']['status'] if 'auto' in out else out.get('status')
        if status=='resource_wait' and out.get('auto',out).get('resource_stop'):
            from monitoring import ResourceWait
            raise ResourceWait(out.get('auto',out)['resource_stop'])
        if status=='structural_pass_complete':
            move(s,fid,'WORKSPACE','SOURCE_MAPPED')
            move(s,fid,'BRANCHING','PLAN_CHILDREN')
        elif status=='bounded_source_pass':
            if exclusions:=out.get('mapping_exclusions'):
                move(s,fid,'WORKSPACE','SOURCE_BREADTH_DEFERRED',mapping_exclusions=exclusions)
                move(s,fid,'BRANCHING','PLAN_CHILDREN')
                return response(s,fid,progress=(f"Mapped {exclusions['mapped_files']} of {exclusions['source_files']} "
                                "source files. Continuing the review with partial coverage."),mapping=out)
            move(s,fid,'WORKSPACE','SOURCE_BREADTH_DEFERRED')
            move(s,fid,'BRANCHING','PLAN_BOUNDED_SYNTHESIS')
            move(s,fid,'SYNTHESIS','PAGING_BEFORE_INCREASE',children=[],signals={'policy':'bounded-source-pages','pending_files':out['auto']['pending_files']})
        elif status in ('ready','page_rejected'):
            checkpoint=out.get('page_progress')
            if checkpoint and checkpoint!=d.get('mapping_checkpoint'):
                kind='SOURCE_PAGE_MAPPED' if status=='ready' else 'SOURCE_PAGE_REJECTED'
                move(s,fid,'MAPPING',kind,mapping_checkpoint=checkpoint)
                detail=out['auto']
                progress=f"Mapped {detail['mapped_files']} of {detail['source_files']} source files."
                if status=='page_rejected':
                    progress+=f" Could not map {checkpoint['path']}. Continuing with the remaining files."
                return response(s,fid,progress=progress,mapping=out)
        else:
            detail=out.get('auto',out);failures=detail.get('failures') or {}
            stop={'status':status,'error':detail.get('error'),'failure_count':len(failures),
                  'failures':[{'path':p,'error':str(e)[:500]} for p,e in sorted(failures.items())[:5]],
                  'mapped_files':detail.get('mapped_files'),'source_files':detail.get('source_files'),
                  'budget':detail.get('stop_frame') or detail.get('budget')}
            if status == 'budget_stopped' and detail.get('stop_frame'):
                stop['frame'] = detail['stop_frame']
                return budget_pause(s, meta, root, req, fid, 'MAPPING', stop, kind='MAPPING_STOPPED',
                                    reason=status, mapping_stop=stop)
            move(s,fid,'PAUSED','MAPPING_STOPPED',reason=status,mapping_stop=stop,workflow_stop=stop)
        return response(s,fid,progress='Fresh source mapping: '+str(status),mapping=out)
    if phase=='BRANCHING':
        parent,children,signals=plan(s,meta,workspace,prompt,d['conversation_id'],parent['id'],tier=tier)
        move(s,fid,'CHILDREN' if children else 'SYNTHESIS','BRANCH_PLAN',children=[c['id'] for c in children],signals=signals)
        if signals.get('policy') == 'focused-source-discovery':
            return response(s, fid, progress='Tracing the requested behavior through the source.')
        return response(s,fid,progress=('Reviewing '+str(len(children))+' source partitions' if children else 'Preparing a bounded overview directly; no child review was allocated'))
    if phase=='CHILDREN':
        from subagent_runtime import run
        from invocation_timing import BridgeStepRequired
        from resource_routing import effective
        pending=[i for i in d['children'] if m.state(s,i)!='DONE']
        if pending:
            child = pending[0]
            if m.state(s,child) in m.TERMINAL:
                return child_rejection(s, fid, child)
            retry = m.node(s, child).get('retry_route') or {}
            mode = effective(d,models,tier,phase,child)
            if mode == 'auto' and retry.get('models') == models:
                mode = retry['tier']
            try:
                out=run(s,meta,workspace,root,child,models,mode,provider('subagent'))
            except BridgeStepRequired as exc:
                return defer_model_slice(s, meta, root, fid, phase, child, d, exc)
            latest = {'last_child': child, 'last_model': out['route']['model']}
            if m.state(s, child) in ('QUARANTINED', 'CANCELLED'):
                return child_rejection(s, fid, child)
            if out.get('child_repair_pending'):
                stop = out['child_repair_pending']
                move(s, fid, 'PAUSED', 'CHILD_SLICE_STOPPED', workflow_stop=stop, **latest)
                return response(s, fid, child=out)
            if out.get('slice_status') == 'timeout':
                reason = out.get('slice_reason', 'timeout')
                message = {
                    'output_limit': 'The child review reached its output allowance before returning a checkpoint.',
                    'interrupted': 'The child review was interrupted before returning a checkpoint.',
                }.get(reason, 'The child review reached its time limit before returning a checkpoint.')
                stop = {'status': 'child_slice_timeout', 'resume_phase': 'CHILDREN',
                        'error': message, 'slice_reason': reason, 'slice_ordinal': out['slice_ordinal'],
                        'branch_id': child, 'automatic_retry': False}
                move(s, fid, 'PAUSED', 'CHILD_SLICE_STOPPED', workflow_stop=stop, **latest)
                return response(s, fid, child=out)
            if out.get('slice_status') == 'checkpoint':
                ordinal = out['slice_ordinal']
                move(s, fid, 'CHILDREN', 'CHILD_SLICE_SAVED', slice_ordinal=ordinal, **latest)
                return response(s, fid, child=out,
                                progress=f'Child review saved slice {ordinal}. Continuing the partition.')
            move(s, fid, 'CHILDREN', 'CHILD_FINISHED', **latest)
            return response(s, fid, child=out, progress='Child review '+m.state(s, child))
        if m.state(s,parent['id'])=='READY':
            joined=[e for e in m.events(s,parent['id']) if e['kind']=='JOIN']
            ids=joined[-1]['data']['invocations'] if joined else []
            if len(ids)!=len(d['children']) or any(m.events(s,i)[-1]['data'].get('invocation_id')!=iid for i,iid in zip(d['children'],ids)):raise InvalidUpdate('Recovered join does not match children')
        else:ids=m.join(s,parent['id'])
        move(s,fid,'SYNTHESIS','CHILDREN_JOINED',child_results=ids,resource_fallback=None)
        return response(s,fid)
    if phase in ('SYNTHESIS','CODING'):
        from invocation_timing import BridgeStepRequired
        from resource_routing import effective
        from static_analysis import StaticSourceChanged
        from review_followup import FollowupSourceChanged
        if phase == 'SYNTHESIS' and provenance_changed(s, workspace, fid, d):
            return response(s, fid)
        request={'prompt':prompt,'models':models,'tier':effective(d,models,tier,phase,parent['id']),'conversation_id':d['conversation_id'],**d['binding'],'child_results':d.get('child_results',[]),'orchestration_parent':d.get('result_parent',parent['id']), '_parent_step': phase == 'SYNTHESIS'}
        if phase == 'SYNTHESIS':
            from branch_review import wants
            request['_offer_branch_check'] = (not d.get('branch_offer_considered') and
                                              d.get('permission', {}).get('operation') == 'read' and wants(prompt))
            if d.get('branch_receipt'):
                request['_branch_receipt_flow'] = fid
        if phase=='SYNTHESIS' and (d.get('browser_receipt') or d.get('browser_reused')):
            from browser_review import critique
            try:
                with m.scope(parent['id']):
                    result,report = critique(s,sid,fid,workspace,root,request,d,provider('synthesis'))
            except (BudgetStop,m.OrchestrationStop) as exc:
                stop = {'status':'task_budget','stage':phase,'resume_phase':phase,
                        'error':str(exc),'frame':exc.frame,'automatic_retry':False}
                return budget_pause(s,meta,root,req,fid,phase,stop)
            move(s,fid,'DONE','BROWSER_CRITIQUE_COMPLETED',browser_result=report,
                 invocation_id=result['invocation_id'],
                 observation_delivery='admitted' if result['admission']['admitted'] else 'withheld')
            return response(s,fid,claim_review_usage=result.get('token_usage'))
        if phase == 'SYNTHESIS' and d.get('context_recall'):
            request['context_recall'] = d['context_recall']
        claim_retry = d.get('claim_review_retry') if phase == 'SYNTHESIS' else None
        try:
            with m.scope(parent['id']):
                if phase=='CODING':
                    from native_runtime import turn
                    if f.get('action_flow_id'):
                        request['native_action_continuation'] = True
                    if d.get('permission', {}).get('operation') == 'project_patch':
                        request['project_patch'] = True
                    out=turn(s,meta,workspace,root,request,provider=provider('coder'))
                elif d.get('section_plan'):
                    from section_synthesis import SHARED_PROSE_VERSIONS, step
                    section_plan = d['section_plan']
                    shared = ({'model': section_route(s, fid, d, request)['model']}
                              if section_plan['version'] in SHARED_PROSE_VERSIONS else {})
                    out = step(s, sid, fid, root, section_plan, provider=provider('synthesis'),
                               source=d.get('section_source'), **shared)
                elif d.get('parent_summary_revalidation'):
                    from chat_runtime import resume_revalidated_parent
                    out = resume_revalidated_parent(s, meta, workspace, root, request,
                        d['parent_summary_revalidation'], review_provider=provider('synthesis'), retry=claim_retry)
                elif claim_retry:
                    from chat_runtime import resume_claim_review
                    out=resume_claim_review(s,meta,workspace,root,request,claim_retry,
                                            review_provider=provider('synthesis'))
                else:
                    from chat_runtime import answer, recover_parent_checkpoint, resume_parent_review
                    checkpoint = d.get('parent_checkpoint')
                    if phase == 'SYNTHESIS' and not checkpoint and not d.get('context_recall'):
                        checkpoint = recover_parent_checkpoint(s, sid, workspace, request)
                        if checkpoint:
                            move(s, fid, 'SYNTHESIS', 'PARENT_CANDIDATE_RECOVERED', parent_checkpoint=checkpoint)
                            save(root, meta)
                            return response(s, fid, progress='The saved draft is ready for claim review.',
                                            claim_review_usage=workflow_usage(s, fid))
                    if checkpoint:
                        out = resume_parent_review(s, meta, workspace, root, request, checkpoint,
                                                   review_provider=provider('synthesis'))
                    elif d.get('parent_output_retry') and not request.get('context_recall'):
                        from chat_runtime import resume_parent_output
                        from retained_context import recover_requests
                        retry = d['parent_output_retry']
                        recalled = recover_requests(s, sid, parent, request,
                                                    parent_output_failure=retry['failed_invocation'])
                        if recalled:
                            out = {'retained_context_pending': recalled}
                        else:
                            out = resume_parent_output(s, meta, workspace, root, request, retry,
                                                       provider=provider('synthesis'))
                    else:
                        out = answer(s,meta,workspace,root,request,provider=provider('synthesis'))
        except BridgeStepRequired as exc:
            return defer_model_slice(s, meta, root, fid, phase, request['orchestration_parent'], d, exc)
        except (StaticSourceChanged, FollowupSourceChanged) as exc:
            if (not claim_retry and not d.get('section_plan')
                    and (d.get('parent_generation') or {}).get('reason') != 'compact_output'):
                raise
            stop = {'status': 'provenance_changed', 'error': str(exc)}
            move(s, fid, 'PAUSED', 'GIT_SNAPSHOT_CHANGED', workflow_stop=stop)
            save(root,meta)
            return response(s,fid)
        except (ContextBudgetExceeded, m.OrchestrationStop, BudgetStop) as exc:
            observe_fault(s,sid,exc)
            import review_budget
            allocation = getattr(exc, 'details', None)
            stop={'status':'context_budget' if isinstance(exc,ContextBudgetExceeded) else 'task_budget','stage':phase,'error':str(exc),
                  'allocation':allocation,'budget':review_budget.usage(s,sid)}
            if isinstance(exc, (m.OrchestrationStop, BudgetStop)):
                stop['frame'] = exc.frame
            if allocation and allocation.get('task_allocation_need'):
                stop['allocation_need'] = allocation['task_allocation_need']
            elif isinstance(exc, ContextBudgetExceeded) and allocation:
                stop['automatic_allocation'] = {'status': 'model_context',
                    'reason': 'The host could not show that more task allocation would fit this packet in the selected model.'}
            return budget_pause(s, meta, root, req, fid, phase, stop)
        if phase == 'SYNTHESIS':
            if provenance_changed(s, workspace, fid, d):
                return response(s, fid)
            if section_plan := out.get('section_plan'):
                move(s, fid, 'SYNTHESIS', 'REPORT_SECTION_PLAN', section_plan=section_plan,
                     section_source=out['section_source'], report_sections=[])
                save(root, meta)
                return response(s, fid, progress='Writing the review from the selected source evidence.',
                                claim_review_usage=workflow_usage(s, fid))
            if section_stop := out.get('section_stop'):
                move(s, fid, 'PAUSED', 'REPORT_SECTION_STOPPED',
                     workflow_stop=dict(section_stop, resume_phase='SYNTHESIS', stage='SYNTHESIS'),
                     report_sections=out['report_sections'])
                save(root, meta)
                return response(s, fid)
            if out.get('section_pending'):
                rows = out['report_sections']
                move(s, fid, 'SYNTHESIS', 'REPORT_SECTION_CHECKPOINT', report_sections=rows)
                save(root, meta)
                progress = ('Published a source-reviewed section. Continuing the saved review.'
                            if len(rows) > len(d.get('report_sections', [])) else
                            'Report progress saved. Continuing the current section.')
                return response(s, fid, progress=progress, claim_review_usage=workflow_usage(s, fid))
            if out.get('retained_context_pending'):
                move(s, fid, 'SYNTHESIS', 'RETAINED_CONTEXT_REQUESTED',
                     context_recall=out['retained_context_pending'], parent_checkpoint=None, parent_output_retry=None)
                save(root, meta)
                return response(s, fid, progress='Recalling saved context for the next review step.',
                                claim_review_usage=workflow_usage(s, fid))
            if out.get('evidence_discovery_pending'):
                checkpoint = out['evidence_discovery_pending']
                if request.get('_offer_branch_check') and checkpoint.get('complete'):
                    from branch_review import plan as plan_branch_check
                    move(s, fid, 'SYNTHESIS', 'PARENT_EVIDENCE_CHECKPOINT', parent_evidence=checkpoint)
                    with m.scope(parent['id']):
                        proposal = plan_branch_check(s, sid, fid, workspace, prompt, meta)
                    move(s, fid, 'NEED_TOOL_APPROVAL' if proposal else 'SYNTHESIS',
                         'BRANCH_CHECK_PROPOSED' if proposal else 'BRANCH_CHECK_UNAVAILABLE',
                         branch_proposal=proposal, branch_offer_considered=True, parent_evidence=checkpoint)
                    save(root, meta)
                    return response(s, fid, claim_review_usage=workflow_usage(s, fid))
                bridge_status = out.get('discovery_bridge_status')
                notice = {'discovery': checkpoint['key'], 'status': bridge_status} if bridge_status else None
                notify = notice and notice != d.get('discovery_exchange_notice')
                move(s, fid, 'SYNTHESIS', 'PARENT_EVIDENCE_CHECKPOINT',
                     parent_evidence=checkpoint, **({'discovery_exchange_notice': notice} if notify else {}))
                save(root, meta)
                if notify:
                    progress = {
                        'inspected': 'A repository tool returned data for the reader’s follow-up question.',
                        'existing_evidence': 'The reader chose to answer from the evidence already collected.',
                        'unresolved': 'The reader left an open question for the writer.',
                        'rejected': 'The proposed follow-up could not be used. The writer can use the evidence already collected.',
                        'already_supplied': 'The reader requested evidence it had already received. Sutra skipped the duplicate operation and passed the outcome to the writer.',
                        'already_acquired': 'Sutra already holds a result for this operation. It skipped the duplicate and passed the outcome to the writer.',
                    }[out.get('discovery_bridge_reason') or bridge_status]
                    return response(s, fid, progress=progress, discovery_bridge_status=bridge_status,
                                    claim_review_usage=workflow_usage(s, fid))
                return response(s, fid, progress='Gathering source evidence for the review.',
                                claim_review_usage=workflow_usage(s, fid))
            if out.get('parent_generation_pending'):
                compact = out['parent_generation_pending'].get('reason') == 'compact_output'
                if compact:
                    from section_synthesis import make_plan
                    try:
                        section_plan = make_plan(s, sid, out['parent_generation_pending']['invocation_id'])
                    except InvalidUpdate:
                        section_plan = None
                    if section_plan:
                        move(s, fid, 'SYNTHESIS', 'REPORT_SECTION_PLAN', section_plan=section_plan, report_sections=[])
                        save(root, meta)
                        return response(s, fid, progress='Report synthesis reached its output allowance. Continuing in bounded sections.',
                                        claim_review_usage=workflow_usage(s, fid))
                details = {}
                if out.get('parent_output_retry'):
                    details['parent_output_retry'] = out['parent_output_retry']
                move(s, fid, 'SYNTHESIS', 'PARENT_GENERATION_CHECKPOINT',
                     parent_generation=out['parent_generation_pending'], **details)
                save(root, meta)
                progress = ('Report synthesis reached its output allowance. Using a remaining attempt for a compact report.'
                            if compact else 'Review attempt saved. Continuing its remaining repair allowance.')
                return response(s, fid, progress=progress,
                                claim_review_usage=workflow_usage(s, fid))
            if out.get('parent_checkpoint'):
                move(s, fid, 'SYNTHESIS', 'PARENT_REVIEW_CHECKPOINT',
                     parent_checkpoint=out['parent_checkpoint'], claim_review_retry=None,
                     context_recall=None,
                     parent_review_progress=out.get('claim_review_pending'))
                save(root, meta)
                return response(s, fid, progress='Draft saved. Continuing the claim review.',
                                claim_review_usage=workflow_usage(s, fid))
            claim_stop = out.get('claim_review_stop')
            if claim_stop:
                if claim_stop.get('status') == 'reviewer_unavailable':
                    from chat_runtime import parent_checkpoint
                    checkpoint = d.get('parent_checkpoint') or parent_checkpoint(s, sid, claim_stop['candidate_id'])
                    move(s, fid, 'PAUSED', 'REVIEWER_UNAVAILABLE', workflow_stop=claim_stop,
                         parent_checkpoint=checkpoint, parent_review_progress=claim_stop)
                    save(root, meta)
                    return response(s, fid, claim_review_usage=workflow_usage(s, fid))
                if claim_stop.get('status') == 'claim_review_timeout' and claim_stop.get('automatic_retry') is True:
                    move(s, fid, 'SYNTHESIS', 'CLAIM_REVIEW_CHECKPOINT', claim_review_retry=claim_stop,
                         parent_review_progress=claim_stop)
                    save(root, meta)
                    return response(s, fid, progress='Claim review saved. Continuing its remaining attempt with thinking off.',
                                    claim_review_usage=workflow_usage(s, fid))
                move(s, fid, 'PAUSED', 'CLAIM_REVIEW_STOPPED', workflow_stop=claim_stop,
                     claim_review_retry=claim_stop)
                save(root,meta)
                return response(s,fid,claim_review_usage=out['result']['token_usage'])
            out = with_provenance(out, d.get('git_provenance'))
        save(root,meta)
        action=(out['result'].get('accepted_output') or {}).get('action',{}).get('kind')
        awaiting=phase=='CODING' and action in ('edit','run_tests','worktree_patch')
        terminal_report = {'report_sections': out['report_sections']} if 'report_sections' in out else {}
        if (phase == 'SYNTHESIS' and terminal_report.get('report_sections') == []
                and out['result']['admission']['admitted'] is False and out['result'].get('accepted_output') is None):
            if projection := _public_section_recovery(out.get('section_recovery'), out['result']['invocation_id']):
                terminal_report['section_recovery'] = projection
        move(s,fid,'AWAITING_ACTION' if awaiting else 'DONE','ACTION_PROPOSED' if awaiting else 'WORKFLOW_FINISHED',invocation_id=out['result']['invocation_id'],
             observation_delivery='awaiting_action' if awaiting else 'admitted' if out['result']['admission']['admitted'] else 'withheld',
             **terminal_report)
        return response(s,fid,data=out)
    raise InvalidUpdate('Workflow needs explicit recovery: '+phase)
