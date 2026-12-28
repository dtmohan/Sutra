'use strict';
const {StringDecoder}=require('node:string_decoder');
const fs=require('node:fs'),path=require('node:path'),crypto=require('node:crypto');
const retention=require('./harness/memory-policy.json').diagnostics;
const generationProgress=require('./media/generation_progress');
const MAX_BYTES=retention.reasoning_bytes,MAX_AGE=retention.max_age_seconds*1000;
const KINDS=new Set(['start','control','thinking','progress','finish']);
function callLabel(role){
  const labels={
    architect:'Architecture review',review_reader:'Evidence selection',report_reviewer:'Claim check',
    section_writer:'Report draft',section_reviewer:'Claim check',
    subagent:'Child review',chat_reviewer:'Workspace review',conversation:'Conversation / routing',
    document_extract:'Document evidence extraction',document_synthesis:'Document synthesis',
    document_verdict_reviewer:'Document verdict review',
  };
  return Object.hasOwn(labels,role)?labels[role]:'Model call';
}
// This projection is independent of the reasoning stream. Source anchors come
// from the host's catalog. Counts and enum values describe a single settled call.
function publicOutcome(value,status){
  if(value?.version!==1||typeof value.kind!=='string')return null;
  const result={version:1,kind:value.kind};
  const count=n=>Number.isSafeInteger(n)&&n>=0&&n<=1000000;
  if(status==='withheld'){
    if(value.kind!=='call_withheld'||!['output_limit','timeout','resource_wait','invalid_response','provider_error','not_admitted'].includes(value.reason))return null;
    return {...result,reason:value.reason};
  }
  if(status!=='accepted')return null;
  switch(value.kind){
    case 'tool_requested':
      if(!['read','search','list'].includes(value.tool))return null;
      result.tool=value.tool;
      break;
    case 'source_reads_selected':
      if(!count(value.reads)||value.reads>4)return null;
      result.reads=value.reads;
      break;
    case 'route_selected':
      if(!['conversation','workspace','document'].includes(value.route))return null;
      return {...result,route:value.route};
    case 'draft_prepared':
      if(count(value.paragraphs))result.paragraphs=value.paragraphs;
      else if(count(value.claims))result.claims=value.claims;
      else return null;
      break;
    case 'claims_checked':
      for(const name of ['supported','contradicted','insufficient']){
        if(!count(value[name]))return null;
        result[name]=value[name];
      }
      if(['directly_answers','off_topic'].includes(value.relevance))result.relevance=value.relevance;
      break;
    case 'child_checkpoint':
    case 'child_report':
      if(!count(value.citations))return null;
      result.citations=value.citations;
      break;
    case 'report_prepared':
    case 'clarification_requested':
    case 'call_completed':
      return result;
    default:return null;
  }
  const p=value.path;
  if(typeof p==='string'&&p.length<=240&&/^[\p{L}\p{N} /._-]+$/u.test(p)&&
      p.split('/').every(part=>part&&part!=='.'&&part!=='..')){
    result.path=p;
    if(Number.isSafeInteger(value.line)&&value.line>0&&value.line<=2147483647)result.line=value.line;
  }
  return result;
}
function counted(n,singular,plural=singular+'s'){return n+' '+(n===1?singular:plural);}
function outcomeMessage(outcome,call,event){
  if(!outcome){
    if(!call.received)return '';
    if(event.status==='interrupted')return 'The call was interrupted before a result was recorded.';
    if(event.status==='withheld')return 'The result was withheld. No reason was recorded for this call.';
    return 'The call finished without a recorded outcome description.';
  }
  const anchor=outcome.path?' `'+outcome.path+(outcome.line?':'+outcome.line:'')+'`':'';
  const reference=anchor?' Cited source excerpt'+anchor+'.':'';
  switch(outcome.kind){
    case 'tool_requested':
      if(outcome.tool==='read')return anchor?'Requested a read of'+anchor+'.':'Requested a source read.';
      if(outcome.tool==='list')return 'Requested a file listing'+(anchor?' for'+anchor:'')+'.';
      return 'Requested a source search'+(anchor?' in'+anchor:'')+'.';
    case 'source_reads_selected':
      if(!outcome.reads)return 'Selected no further source reads.';
      return 'Requested '+counted(outcome.reads,'source read')+(anchor?', starting at'+anchor:'')+'.';
    case 'child_checkpoint':
    case 'child_report':
      return 'Returned a '+(outcome.kind==='child_checkpoint'?'checkpoint':'child report')+' with '+counted(outcome.citations,'source citation')+'.'+reference;
    case 'draft_prepared':
      return 'Drafted '+(outcome.paragraphs!==undefined?counted(outcome.paragraphs,'paragraph'):counted(outcome.claims,'claim'))+' for checking.'+reference;
    case 'claims_checked':{
      const total=outcome.supported+outcome.contradicted+outcome.insufficient;
      const findings=[[outcome.supported,'supported'],[outcome.contradicted,'contradicted by the evidence'],
        [outcome.insufficient,'with insufficient evidence']].filter(([n])=>n).map(([n,label])=>n+' '+label);
      const checked=total?'Reviewed '+counted(total,'claim')+' ('+findings.join(', ')+').':'Returned no claim verdicts.';
      return checked+(outcome.relevance==='off_topic'?' The reviewer marked the passage off topic.':'')+reference;
    }
    case 'route_selected':
      if(outcome.route==='conversation'&&!call.received)return '';
      return 'Selected the '+outcome.route+' workflow.';
    case 'report_prepared':return 'Returned a report for the host to check.';
    case 'clarification_requested':return 'Requested clarification before continuing.';
    case 'call_withheld':return {
      output_limit:'The host withheld this result because the call reached its output limit.',
      timeout:'The call timed out before an answer was accepted.',
      resource_wait:'The call paused for resources.',
      invalid_response:'The response did not pass validation for this call.',
      provider_error:'The provider reported an error before a result was accepted.',
      not_admitted:'The host withheld the result of this call.',
    }[outcome.reason];
    default:return call.role==='conversation'&&!call.received?'':'Returned a response. No further outcome details were recorded.';
  }
}
function controlMetadata(value){
  if(!value||typeof value!=='object')return {};
  const result={};
  if(value.effective==='model_default')result.effective='model_default';
  if(value.switch_supported===false)result.switch_supported=false;
  if(value.thinking_only===true)result.thinking_only=true;
  return result;
}
function controlLabel(requested,metadata={}){
  const value=controlMetadata(metadata);
  if(value.effective==='model_default'&&value.switch_supported===false&&value.thinking_only===true)
    return 'model default; thinking-only; off switch unsupported';
  return requested===undefined?'not reported':requested===null?'model default':requested===false?'off requested':requested===true?'on requested':String(requested).slice(0,80);
}
// A call starting (or finishing) does not establish that it emitted reasoning.
// Keep metadata out of VS Code's thinking UI until actual reasoning arrives.
function chatActivity(vscode,progress,activityLink,showOutcome){
  const calls=new Map();
  return e=>{
    if(e.kind==='start'){
      if(calls.has(e.id))return;
      calls.set(e.id,{...e,opened:false,done:false,progressReported:false,progressSeq:e.seq===1?1:null});
      return;
    }
    const outcome=e.kind==='finish'?publicOutcome(e.outcome,e.status):null;
    // A coordinator replay can retain a decoded finish after its start has
    // aged out. It carries the role bound by the decoder at call start.
    if(!calls.has(e.id)&&outcome&&typeof e.role==='string'&&typeof e.id==='string')
      calls.set(e.id,{role:e.role,opened:false,done:false,progressSeq:null});
    const c=calls.get(e.id);if(!c||c.done)return;
    const progressSequence=c.progressSeq!==null&&Number.isSafeInteger(e.seq)&&e.seq>c.progressSeq;
    if(e.kind==='progress'){
      if(c.progressSeq===null||!Number.isSafeInteger(e.seq)||e.seq<=c.progressSeq)return;
      const value=generationProgress.normalize(e.generation_progress);
      if(!value||!value.repetition_indicator||!value.alert_emitted)return;
      c.progressSeq=e.seq;
      if(!c.progressReported){
        c.progressReported=true;
        if(typeof vscode.LanguageModelTextPart==='function')try{
          progress.report(new vscode.LanguageModelTextPart(generationProgress.notice+'\n\n'));
        }catch{/* A diagnostic display failure cannot interrupt generation. */}
      }
      return;
    }
    if(Number.isSafeInteger(e.seq)&&c.progressSeq!==null&&e.seq>c.progressSeq)c.progressSeq=e.seq;
    if(e.kind==='control'){c.requested=e.requested;Object.assign(c,controlMetadata(e));return;}
    const canThink=typeof vscode.LanguageModelThinkingPart==='function';
    if(e.kind==='thinking'&&typeof e.text==='string'&&e.text.trim())c.received=true;
    if(e.kind==='thinking'&&typeof e.text==='string'&&canThink){
      if(!c.opened){
        if(!e.text.trim())return;
        c.opened=true;
        const header=callLabel(c.role)+' · '+c.model+' · '+c.role+'\n'+(c.node_id?'Task '+c.node_id+'\n':'')+
          'Unverified model reasoning.\nReasoning control: '+controlLabel(c.requested,c)+'.\n';
        progress.report(new vscode.LanguageModelThinkingPart(header,e.id));
      }
      progress.report(new vscode.LanguageModelThinkingPart(e.text,e.id));
    }
    if(e.kind!=='finish')return;
    const finalProgress=progressSequence?generationProgress.normalize(e.generation_progress):null;
    if(finalProgress?.repetition_indicator&&!c.progressReported){
      c.progressReported=true;
      if(typeof vscode.LanguageModelTextPart==='function')try{
        progress.report(new vscode.LanguageModelTextPart(generationProgress.notice+'\n\n'));
      }catch{/* Keep this observation separate from model output and actions. */}
    }
    c.done=true;
    const status=e.status==='accepted'?'checks passed; task completion and answer correctness are not verified':e.status;
    const shortened=e.display_truncated?' Display shortened; full generation still charged.':'';
    if(c.opened){
      progress.report(new vscode.LanguageModelThinkingPart('\nProtocol: '+status+' · '+(e.usage?.input_tokens??'?')+
        ' input / '+(e.usage?.output_tokens??'?')+' output tokens (reasoning included).'+shortened+'\n',e.id));
      progress.report(new vscode.LanguageModelThinkingPart('',e.id,{vscode_reasoning_done:true}));
    }
    const summary=outcomeMessage(outcome,c,e);
    if(summary&&typeof vscode.LanguageModelTextPart==='function'){
      let markdown='**'+callLabel(c.role)+'** · '+summary+'\n\n';
      try{
        const marker=showOutcome?.(e.id,markdown);
        if(marker===false)return;
        if(typeof marker==='string'&&/^[0-9a-f]{24}$/.test(marker))
          markdown=markdown.trimEnd()+' <!-- sutra-step:'+marker+' -->\n\n';
      }catch{/* Missing history should leave a new outcome visible. */}
      try{progress.report(new vscode.LanguageModelTextPart(markdown));}catch{/* Presentation cannot change the result. */}
    }
  };
}
// Only the private bridge transport uses this decoder. Events never become tools,
// conversation memory, grants or ledger receipts.
function decoder(onEvent,onStderr){
  const utf8=new StringDecoder('utf8');let pending='',discard=false,closed=false;
  const active=new Map(),completed=new Set();
  function remember(id){
    completed.delete(id);completed.add(id);
    while(completed.size>128)completed.delete(completed.values().next().value);
  }
  function line(raw){
    if(closed)return;
    if(!raw.startsWith('SUTRA_EVENT ')){onStderr(raw+'\n');return;}
    let e;try{e=JSON.parse(raw.slice(12));}catch{return;}
    if(!e||!KINDS.has(e.kind)||typeof e.id!=='string'||e.id.length>128||!Number.isSafeInteger(e.seq))return;
    if(e.kind==='start'){
      if(active.has(e.id)||completed.has(e.id)||active.size>=64||e.seq!==1||typeof e.model!=='string'||typeof e.role!=='string')return;
      active.set(e.id,{seq:0,chars:0,done:false,identity:{id:e.id,model:e.model.slice(0,160),role:e.role.slice(0,80),node_id:typeof e.node_id==='string'?e.node_id.slice(0,128):null}});
    }
    const state=active.get(e.id);if(!state||state.done||e.seq<=state.seq)return;
    const event={...state.identity,kind:e.kind,seq:e.seq};
    if(e.kind==='progress'){
      const value=generationProgress.normalize(e.generation_progress);
      if(state.progressReported||!value||!value.repetition_indicator||!value.alert_emitted)return;
      state.progressReported=true;event.generation_progress=value;
    }
    if(e.kind==='thinking'){
      if(typeof e.text!=='string')return;
      event.text=e.text.slice(0,Math.min(2048,Math.max(0,retention.reasoning_chars-state.chars)));state.chars+=event.text.length;
      if(!event.text)return;
    }
    if(e.kind==='control'){
      event.requested=typeof e.requested==='string'?e.requested.slice(0,80):(typeof e.requested==='boolean'||e.requested===null)?e.requested:null;
      Object.assign(event,controlMetadata(e));
    }
    if(e.kind==='finish'){
      state.done=true;event.status=e.status==='accepted'?'accepted':'withheld';event.display_truncated=!!e.display_truncated;
      event.thinking_chars=Number.isSafeInteger(e.thinking_chars)&&e.thinking_chars>=0?e.thinking_chars:null;
      event.usage={};for(const k of ['input_tokens','output_tokens'])event.usage[k]=Number.isSafeInteger(e.usage?.[k])&&e.usage[k]>=0?e.usage[k]:null;
      const outcome=publicOutcome(e.outcome,event.status);if(outcome)event.outcome=outcome;
      const value=generationProgress.normalize(e.generation_progress);if(value)event.generation_progress=value;
      active.delete(e.id);remember(e.id);
    }
    state.seq=e.seq;
    try{onEvent(event);}catch{/* Diagnostics cannot abort governed work. */}
  }
  function feed(text){
    for(const chunk of text.split(/(?<=\n)/)){
      if(!discard)pending+=chunk;
      if(pending.length>65536){pending='';discard=true;}
      if(chunk.endsWith('\n')){if(!discard)line(pending.trimEnd());pending='';discard=false;}
    }
  }
  return {write:bytes=>{if(!closed)feed(utf8.write(bytes));},end(){if(closed)return;feed(utf8.end());if(pending&&!discard)line(pending);pending='';},
    close(){
      if(closed)return;closed=true;pending='';discard=false;
      const unfinished=[...active.values()];active.clear();
      for(const s of unfinished)if(!s.done){s.done=true;remember(s.identity.id);try{onEvent({...s.identity,kind:'finish',seq:s.seq+1,status:'interrupted',usage:{input_tokens:null,output_tokens:null}});}catch{}}
    }};
}

class ActivityLog{
  constructor(){this.calls=[];this.progressSeq=new Map();}
  accept(e){
    if(e.kind==='start'){
      const call={...e,text:'',status:'generating',startedAt:Date.now()};delete call.generation_progress;
      this.calls.push(call);
      this.calls=this.calls.slice(-retention.reasoning_calls);
      this.progressSeq.set(e.id,e.seq===1?1:null);
      const kept=new Set(this.calls.map(c=>c.id));for(const id of this.progressSeq.keys())if(!kept.has(id))this.progressSeq.delete(id);
    }else{
      const c=this.calls.find(x=>x.id===e.id);if(!c)return;
      const progressSequence=c.status==='generating'&&this.progressSeq.get(e.id)!==null&&this.progressSeq.has(e.id)
        &&Number.isSafeInteger(e.seq)&&e.seq>this.progressSeq.get(e.id);
      if(e.kind==='progress'){
        const seq=this.progressSeq.get(e.id),value=generationProgress.normalize(e.generation_progress);
        if(c.status!=='generating'||seq===null||seq===undefined||!Number.isSafeInteger(e.seq)||e.seq<=seq||!value||!value.repetition_indicator||!value.alert_emitted)return;
        c.generation_progress=value;this.progressSeq.set(e.id,e.seq);return;
      }
      if(Number.isSafeInteger(e.seq)&&this.progressSeq.get(e.id)!==null&&e.seq>(this.progressSeq.get(e.id)??0))this.progressSeq.set(e.id,e.seq);
      if(e.kind==='thinking')c.text=(c.text+e.text).slice(0,retention.reasoning_chars);
      if(e.kind==='control'){
        c.requested=e.requested;Object.assign(c,controlMetadata(e));c.control_label=controlLabel(c.requested,c);
      }
      if(e.kind==='finish'){
        Object.assign(c,{status:e.status,usage:e.usage,thinking_chars:e.thinking_chars,display_truncated:e.display_truncated,finishedAt:Date.now()});
        const value=progressSequence?generationProgress.normalize(e.generation_progress):null;if(value)c.generation_progress=value;
      }
    }
  }
  clear(){this.calls=[];this.progressSeq.clear();}
}
// Diagnostic text only: never imported into task memory, contracts or receipts.
// Keep the archive small even when a model emits multi-byte Unicode or escapes.
class ActivityArchive extends ActivityLog{
  constructor(directory){
    super();this.directory=directory;this.file=path.join(directory,'reasoning.json');this.error='';this.lastWrite=0;
    let fd;
    try{
      fd=fs.openSync(this.file,fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW);
      const stat=fs.fstatSync(fd);
      if(!stat.isFile()||stat.nlink!==1||stat.size>MAX_BYTES)throw Error('Invalid reasoning archive');
      const saved=JSON.parse(fs.readFileSync(fd,'utf8'));
      if(saved.version!==1||!Array.isArray(saved.calls))throw Error('Unknown reasoning archive');
      const seen=new Set();
      for(const raw of saved.calls.slice(-retention.reasoning_calls)){
        const c=cleanCall(raw);if(!c||seen.has(c.id))continue;seen.add(c.id);
        if(c.status==='generating'){c.status='interrupted';c.finishedAt=c.updatedAt;c.interruptedOnReload=true;}
        this.calls.push(c);
      }
      this.prune();
    }catch(e){if(e.code!=='ENOENT')this.error='Saved reasoning could not be loaded.';}
    finally{if(fd!==undefined)fs.closeSync(fd);}
  }
  prune(){
    this.calls=this.calls.filter(c=>c.startedAt>=Date.now()-MAX_AGE).slice(-retention.reasoning_calls);
    while(this.calls.length&&Buffer.byteLength(JSON.stringify({version:1,calls:this.calls}))>MAX_BYTES)this.calls.shift();
  }
  accept(e){
    if(!/^[a-f0-9]{32}$/.test(e.id))return;
    if(e.kind==='start'&&this.calls.some(c=>c.id===e.id))return;
    super.accept(e);
    const c=this.calls.find(c=>c.id===e.id);if(c)c.updatedAt=Date.now();
    this.calls=this.calls.map(cleanCall).filter(Boolean);this.prune();
    if(e.kind==='start'||e.kind==='finish'||Date.now()-this.lastWrite>=2000)this.flush();
    else if(!this.timer){this.timer=setTimeout(()=>{this.timer=undefined;this.flush();},2000);this.timer.unref();}
  }
  flush(){
    clearTimeout(this.timer);this.timer=undefined;this.prune();this.lastWrite=Date.now();
    const temp=path.join(this.directory,'.reasoning-'+crypto.randomBytes(12).toString('hex')+'.tmp');
    try{
      fs.mkdirSync(this.directory,{recursive:true,mode:0o700});
      fs.writeFileSync(temp,JSON.stringify({version:1,calls:this.calls}),{mode:0o600,flag:'wx'});
      fs.renameSync(temp,this.file);this.error='';
    }catch{this.error='Reasoning is visible in this window, but could not be saved for reload.';}
    finally{try{fs.unlinkSync(temp);}catch{}}
  }
  dispose(){this.flush();}
  document(id){
    this.prune();const c=this.calls.find(c=>c.id===id);
    if(!c)return 'Sutra reasoning details\n\nThis call is unavailable or outside the retained history (12 calls, 7 days, 1 MiB). Earlier versions did not save reasoning.\n';
    return ['Sutra model call details — reasoning is unverified model commentary',
      'This is diagnostic text, not an accepted answer, task memory or protocol evidence.',
      '',`Invocation: ${c.id}`,`Model: ${c.model}`,`Stage: ${c.role}`,`Task: ${c.node_id||'not recorded'}`,
      `Status: ${c.status}${c.interruptedOnReload?' (window closed before completion was observed)':''}`,
      'Protocol admission does not verify task completion or answer correctness.',
      `Reasoning control: ${controlLabel(c.requested,c)}`,
      `Reasoning characters reported: ${c.thinking_chars??'not recorded'}`,
      `Tokens: ${c.usage?.input_tokens??'?'} input / ${c.usage?.output_tokens??'?'} output (includes reasoning)`,
      ...(c.generation_progress?[generationProgress.describe(c.generation_progress)]:[]),
      c.display_truncated?'Display shortened at 16,000 characters; generation remains charged.':'',
      '', '--- Model commentary (plain text) ---', '',c.text||(c.status==='generating'?'No separate reasoning text received yet.':
        c.thinking_chars>0?'Reasoning was reported but its text is unavailable in this archive.':'No separate reasoning text received.'), ''].join('\n');
  }
}
function cleanCall(c){
  if(!c||!/^[a-f0-9]{32}$/.test(c.id)||typeof c.model!=='string'||typeof c.role!=='string'||!Number.isFinite(c.startedAt)||c.startedAt>Date.now()+60000)return null;
  const number=n=>Number.isSafeInteger(n)&&n>=0?n:null;
  const result={id:c.id,model:c.model.slice(0,160),role:c.role.slice(0,80),node_id:typeof c.node_id==='string'?c.node_id.slice(0,128):null,
    text:typeof c.text==='string'?c.text.slice(0,retention.reasoning_chars):'',status:['generating','accepted','withheld','interrupted'].includes(c.status)?c.status:'interrupted',
    startedAt:c.startedAt,updatedAt:Number.isFinite(c.updatedAt)?c.updatedAt:c.startedAt,finishedAt:Number.isFinite(c.finishedAt)?c.finishedAt:undefined,
    requested:typeof c.requested==='string'?c.requested.slice(0,80):typeof c.requested==='boolean'?c.requested:c.requested===null?null:undefined,
    thinking_chars:number(c.thinking_chars),
    usage:c.usage?{input_tokens:number(c.usage.input_tokens),output_tokens:number(c.usage.output_tokens)}:undefined,
    display_truncated:!!c.display_truncated,interruptedOnReload:!!c.interruptedOnReload};
  Object.assign(result,controlMetadata(c));
  result.control_label=controlLabel(result.requested,result);
  const value=generationProgress.normalize(c.generation_progress);if(value)result.generation_progress=value;
  return result;
}
function activityUri(directory,id){
  const key=path.basename(directory);
  return /^[a-f0-9]{24}$/.test(key)&&/^[a-f0-9]{32}$/.test(id)?`karma-preview:/activity/${key}/${id}/Reasoning.txt`:null;
}
function parseActivityUri(uri){
  const match=String(uri).match(/^karma-preview:\/activity\/([a-f0-9]{24})\/([a-f0-9]{32})\/Reasoning\.txt$/);
  return match?{workspace:match[1],id:match[2]}:null;
}
module.exports={decoder,ActivityLog,ActivityArchive,activityUri,parseActivityUri,chatActivity,controlLabel};
