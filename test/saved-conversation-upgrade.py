"""Validate conversation migration on an isolated SQLite backup, without inference."""
import argparse,json,re,sqlite3,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/'harness'))
import conversation,conversation_memory
from context_manager import InvalidUpdate,canonical,sha
from invocation_gateway import InvocationLedger
from paging import PageFault
from test_conversation import Fake


def saved_chat_axis(s, sid, turns):
    """Use the validated delivery lineage and, when present, its owning workflow."""
    conversation.contract(s, sid)
    axes = set()
    for turn in turns:
        owner = conversation.legacy_receipt_axis(s, turn['id'])
        axis = turn.get('conversation_axis', owner)
        if 'conversation_axis' in turn and not (isinstance(axis, str) and re.fullmatch('[0-9a-f]{64}', axis)):
            raise InvalidUpdate('Invalid saved conversation axis')
        if owner is not None and axis != owner:
            raise InvalidUpdate('Saved conversation and originating workflow disagree on the chat')
        axes.add(axis)
    if len(axes) != 1:
        raise InvalidUpdate('Saved conversation ancestry has no single chat binding')
    axis = axes.pop()
    conversation.require_chat_axis(s, sid, turns, axis)
    return axis


def run(state,output):
    output.mkdir(parents=True,exist_ok=True)
    copied=output/'conversation-backup.sqlite'
    assert not copied.exists()
    original=sqlite3.connect((state/'state.sqlite').resolve().as_uri()+'?mode=ro',uri=True)
    backup=sqlite3.connect(copied);original.backup(backup);backup.close();original.close()
    s=InvocationLedger(copied)
    try:
        row=s.db.execute("SELECT i.id,i.session FROM invocations i JOIN invocation_receipts r ON r.invocation_id=i.id WHERE json_extract(i.record_json,'$.role')='conversation' AND json_extract(r.record_json,'$.status')='accepted' ORDER BY i.rowid DESC LIMIT 1").fetchone()
        assert row
        iid,sid=row
        before=conversation_memory.history(s,sid,iid);contract=s.current_contract(sid)
        axis = saved_chat_axis(s, sid, before)
        try:s.load_result(sid,iid)
        except PageFault:old_executable_withheld=True
        else:old_executable_withheld=False
        assert old_executable_withheld
        model=Fake()
        request = {'prompt':'Continue our existing conversation.', 'parent':iid,
                   'models':{'low':model.model,'mid':model.model,'high':model.model},'tier':'low'}
        if axis is not None:
            other = ('1' if axis[0] == '0' else '0') + axis[1:]
            for rejected_axis in (None, other):
                try:
                    conversation.session_for(s, request, axis=rejected_axis)
                except InvalidUpdate as error:
                    if 'another Sutra chat' not in str(error):
                        raise
                else:
                    raise AssertionError('A scoped saved chat accepted an unbound or foreign continuation')
        out=conversation.answer(s,{'workspace':str(output)},output,request,provider=model,axis=axis)
        assert out['result']['admission']['admitted'], 'Saved conversation continuation was withheld'
        memory=model.payloads[0]['memory']
        assert memory['legacy_data_restored'] and memory['stored_turns']==len(before)
        assert out['session']==sid and s.current_contract(sid)==contract
        assert s.verify_invocations(sid,complete=False)
        result={'passed':True,'source_read_only':True,'inference':False,'saved_turns':len(before),
                'same_session':True,'contract_preserved':True,'old_executable_withheld':True,
                'chat_scoped':axis is not None,'missing_and_foreign_axes_rejected':axis is not None,
                'memory_sha256':sha(canonical(memory))}
        (output/'Saved-conversation-upgrade.json').write_text(json.dumps(result,indent=2)+'\n')
        print(json.dumps(result))
    finally:s.close()

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--state',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();run(a.state,a.output)
