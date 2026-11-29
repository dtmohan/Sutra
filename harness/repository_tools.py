"""Scoped repository reads/search with durable commitments and host receipts."""
import hashlib,json,os,stat,time,uuid
from contextlib import contextmanager
from pathlib import Path,PurePosixPath
from context_manager import InvalidUpdate,canonical,sha
from karma_adapter import budget_decision
from monitoring import require_resources

EXTENSIONS={'.py','.js','.ts','.tsx','.jsx','.json','.md','.txt','.toml','.yaml','.yml','.html','.css','.go','.rs','.java','.c','.h','.cpp','.m','.swift','.sql'}
EXCLUDE={'node_modules','vendor','dist','build','__pycache__','venv','target','coverage','secrets.json','secrets.yaml','credentials.json'}
MAX_FILES=128;MAX_FILE=64000

class SourceReadLimitExceeded(InvalidUpdate):
 """A regular source file exceeds its current scoped byte allocation."""
 def __init__(self,message,*,required_bytes=None,page_limit_bytes=None):
  super().__init__(message)
  self.required_bytes=required_bytes
  self.page_limit_bytes=page_limit_bytes

class RepositoryReceiptStale(InvalidUpdate):
 """An intact repository receipt was made under another contract or policy."""

class CatalogRefreshFailed(InvalidUpdate):
 """The latest verified catalog receipt records a failed scan, not source access."""
 def __init__(self,receipt,error):
  self.receipt=receipt
  self.error=error
  super().__init__('Catalog refresh failed: '+error)


def initialize(s):
 s.db.executescript('''CREATE TABLE IF NOT EXISTS repository_ops(id TEXT PRIMARY KEY,session TEXT,request_id TEXT UNIQUE,record_json TEXT,digest TEXT);
 CREATE TABLE IF NOT EXISTS repository_receipts(id TEXT PRIMARY KEY,session TEXT,seq INTEGER,operation_id TEXT UNIQUE,record_json TEXT,UNIQUE(session,seq));''')
 for table in ('repository_ops','repository_receipts'):
  for op in ('UPDATE','DELETE'):s.db.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{table}_{op} BEFORE {op} ON {table} BEGIN SELECT RAISE(ABORT,'immutable repository record'); END")
 s.db.commit()

def normalized(name,root=False):
 # Contract serialization trims each path and uses a comma delimiter.
 if (not isinstance(name,str) or not name or len(name)>180 or name!=name.strip()
     or '\\' in name or ',' in name):
  raise InvalidUpdate('Invalid repository path')
 p=PurePosixPath(name)
 if name=='.' and root:return name
 if ':' in name or p.is_absolute() or '..' in p.parts or str(p)!=name or any(x.startswith('.') or x.casefold() in EXCLUDE or x.endswith((' ','.')) or x.split('.')[0].upper() in {'CON','PRN','AUX','NUL',*[f'COM{i}' for i in range(1,10)],*[f'LPT{i}' for i in range(1,10)]} for x in p.parts):raise InvalidUpdate('Repository path is outside permitted code scope')
 if any(ord(c)<32 for c in name):raise InvalidUpdate('Control characters in path')
 return name

def settings(s,session):
 c=s.snapshot(session)['constraints']
 if c.get('review_only') is not True or c.get('edits_allowed') is not False or c.get('tests_allowed') is not False:raise InvalidUpdate('Create a read-only architecture contract first')
 if c.get('auto_review'):
  from review_budget import allocations
  allocations(c)
 elif type(c.get('max_tools')) is not int or not 1<=c['max_tools']<=32:raise InvalidUpdate('Repository tool budget must be 1..32')
 return c

def scoped(name,roots):return any(r=='.' or name==r or name.startswith(r+'/') for r in roots)

@contextmanager
def source_directory(workspace,parts):
 fd=os.open(str(Path(workspace).resolve()),os.O_RDONLY|os.O_DIRECTORY)
 try:
  for part in parts:
   nxt=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=nxt
  yield fd
 finally:os.close(fd)

@contextmanager
def source_stream(parent,name):
 fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=parent)
 with os.fdopen(fd,'rb') as stream:yield stream

def source_stat(stream,name):
 result=os.fstat(stream.fileno())
 if not stat.S_ISREG(result.st_mode):raise InvalidUpdate('Source is not a regular file: '+name)
 if result.st_nlink!=1:raise InvalidUpdate('Source has multiple hard links: '+name)
 return result

@contextmanager
def opened_source(workspace,name):
 normalized(name)
 if os.name=='nt':
  from platform_support import windows_source
  with windows_source(workspace,name) as stream:yield stream
 else:
  parts=Path(name).parts
  with source_directory(workspace,parts[:-1]) as parent,source_stream(parent,parts[-1]) as stream:
   yield stream

def source_size(workspace,name,*,allow_missing=False):
 try:
  with opened_source(workspace,name) as stream:return source_stat(stream,name).st_size
 except FileNotFoundError:
  if allow_missing:return None
  raise InvalidUpdate('Source is missing: '+name) from None
 except OSError as exc:raise InvalidUpdate('Repository stat rejected: '+str(exc)) from None

def read_source(stream,name,limit):
 before=source_stat(stream,name)
 if before.st_size>limit:raise SourceReadLimitExceeded(f'Source {name} needs {before.st_size} bytes; remaining page allocation is {limit} bytes')
 raw=stream.read(limit+1);after=source_stat(stream,name)
 if len(raw)>limit or (before.st_mtime_ns,before.st_size)!=(after.st_mtime_ns,after.st_size):raise InvalidUpdate('File changed while reading')
 return raw,before

def read_bytes(workspace,name,limit=MAX_FILE,*,binary=False,allow_missing=False):
 if type(limit) is not int or limit<=0:raise InvalidUpdate('Invalid source byte allocation')
 try:
  with opened_source(workspace,name) as stream:raw,_=read_source(stream,name,limit)
  if not binary:
   if b'\0' in raw:raise InvalidUpdate('Binary file rejected')
   raw.decode('utf-8')
  return raw
 except FileNotFoundError:
  if allow_missing:return None
  raise InvalidUpdate('Source is missing: '+name) from None
 except (OSError,UnicodeError) as exc:raise InvalidUpdate('Repository read rejected: '+str(exc)) from None

def link_reason(metadata):
 if stat.S_ISLNK(metadata.st_mode):return 'symlink'
 if getattr(metadata,'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',0):
  return 'reparse_point'
 return None

def inventory(workspace,roots,automatic=False,exclusions=None):
 result=[];visited=0;started=time.monotonic();observed={'.'}
 omitted={} if exclusions is None else exclusions
 for folder,dirs,files in os.walk(workspace,followlinks=False):
  visited+=1
  if visited>5000 or time.monotonic()-started>2:raise InvalidUpdate('Catalog scan bound reached; narrow the review roots')
  relative=Path(folder).relative_to(workspace).as_posix()
  children=[]
  for name in sorted(dirs):
   logical=(Path(relative)/name).as_posix()
   try:normalized(logical)
   except InvalidUpdate:continue
   observed.add(logical)
   in_scope=scoped(logical,roots)
   descendants=[r for r in roots if r.startswith(logical+'/')]
   if not in_scope and not descendants:continue
   reason=link_reason((Path(folder)/name).lstat())
   if reason:
    visited+=1
    if visited>5000 or time.monotonic()-started>2:raise InvalidUpdate('Catalog scan bound reached; narrow the review roots')
    for path in ([logical] if in_scope else descendants):omitted[path]=reason
   else:children.append(name)
  dirs[:]=children
  for name in sorted(files):
   visited+=1
   if visited>5000 or time.monotonic()-started>2:raise InvalidUpdate('Catalog scan bound reached; narrow the review roots')
   logical=(Path(relative)/name).as_posix()
   try:normalized(logical)
   except InvalidUpdate:continue
   if not scoped(logical,roots):continue
   observed.add(logical)
   supported=Path(name).suffix.lower() in EXTENSIONS
   if not supported and logical not in roots:continue
   p=Path(folder)/name;st=p.lstat()
   reason=link_reason(st)
   if reason is None:
    if not stat.S_ISREG(st.st_mode):reason='not_regular'
    elif st.st_nlink!=1:reason='hard_link'
    elif not supported:reason='unsupported_extension'
    elif not automatic and st.st_size>MAX_FILE:reason='too_large'
   if reason:
    omitted[logical]=reason
    continue
   result.append(logical)
   if not automatic and len(result)>MAX_FILES:raise InvalidUpdate('More than 128 code files; narrow the review roots')
 for requested in roots:
  if requested not in observed and requested not in omitted:omitted[requested]='missing'
 if not result and not omitted:raise InvalidUpdate('No supported code files in the review scope')
 return sorted(result)

def records(s,session):
 if not s.db.execute("SELECT 1 FROM sqlite_master WHERE name='repository_ops'").fetchone():return []
 result=[];previous='GENESIS';seq=0
 for raw,digest,rid,rraw in s.db.execute('SELECT o.record_json,o.digest,r.id,r.record_json FROM repository_ops o LEFT JOIN repository_receipts r ON r.operation_id=o.id WHERE o.session=? ORDER BY r.seq',(session,)):
  op=json.loads(raw)
  if sha('repository-op-v1:'+raw)!=digest:raise InvalidUpdate('Repository commitment corrupted')
  if not rraw:raise InvalidUpdate('Repository operation pending or interrupted; inspect before continuing')
  r=json.loads(rraw);seq+=1
  if r['seq']!=seq or r['previous_hash']!=previous or r['operation_hash']!=digest or sha('repository-receipt-v1:'+rraw)!=rid:raise InvalidUpdate('Repository receipt chain corrupted')
  previous=rid;result.append({'id':rid,'operation':op,'result':r['result']})
 return result

def current_records(s,session):
 from review_upgrade import repository_policy
 origin=s.origin(session)
 return [r for r in records(s,session) if r['operation']['contract_hash']==origin['contract_hash'] and repository_policy(s,session,r['operation'])]

def catalog_snapshot(s,session):
 if s.snapshot(session)['constraints'].get('auto_review'):
  row=s.db.execute("SELECT r.id FROM repository_ops o JOIN repository_receipts r ON r.operation_id=o.id WHERE o.session=? AND json_extract(o.record_json,'$.kind')='catalog' ORDER BY r.seq DESC LIMIT 1",(session,)).fetchone()
  if not row:raise InvalidUpdate('Automatic catalog absent')
  record=record_by_id(s,session,row[0])
  if record['result']['status']!='ok':
   raise CatalogRefreshFailed(record['id'],str(record['result'].get('error') or 'Scan did not complete'))
 else:
  rows=[r for r in current_records(s,session) if r['operation']['kind']=='catalog' and r['result']['status']=='ok']
  if not rows:raise InvalidUpdate('Review catalog absent or stale; start a new architecture review')
  record=rows[-1]
 result=record['result']
 return {'files':result['files'],'excluded':result.get('excluded') or {}}

def catalog(s,session):
 return catalog_snapshot(s,session)['files']

def require_catalog_source(name,roots,snapshot,scope_error):
 normalized(name)
 if not scoped(name,roots):raise InvalidUpdate(scope_error)
 if name in snapshot['files']:return
 excluded=snapshot['excluded']
 reason=excluded.get(name)
 if reason is None:
  # Link metadata can identify a blocked directory without following it.
  reason=next((excluded[part.as_posix()] for part in PurePosixPath(name).parents
               if excluded.get(part.as_posix()) in ('symlink','reparse_point')),None)
 if reason:raise InvalidUpdate(f'The committed catalog excludes {name} ({reason}).')
 raise InvalidUpdate(scope_error)

def usage(s,session):
 c=settings(s,session);origin=s.origin(session)
 used=sum(json.loads(raw)['contract_hash']==origin['contract_hash'] for raw, in s.db.execute('SELECT record_json FROM repository_ops WHERE session=?',(session,))) if c.get('auto_review') else sum(r['operation']['contract_hash']==origin['contract_hash'] for r in records(s,session))
 from review_budget import usage as task_usage
 allocation=task_usage(s,session)
 return budget_decision(used,allocation['limits']['operations'] if allocation else c['max_tools'])

def request_check(s,session,kind,target='',query='',line=1,cursor=None,*,search_version=None):
 c=settings(s,session)
 if kind not in ('catalog','read','search','list','api_index','static_map'):raise InvalidUpdate('Unsupported repository operation')
 if type(line) is not int or line<1:raise InvalidUpdate('Line/offset must be positive')
 if cursor is not None:
  if kind!='read' or not isinstance(cursor,dict) or set(cursor)!={'line','column','sha256'}:raise InvalidUpdate('Invalid read continuation')
  if type(cursor['line']) is not int or cursor['line']!=line or type(cursor['column']) is not int or cursor['column']<0:raise InvalidUpdate('Invalid read continuation position')
  if not isinstance(cursor['sha256'],str) or len(cursor['sha256'])!=64 or any(c not in '0123456789abcdef' for c in cursor['sha256']):raise InvalidUpdate('Invalid read continuation version')
 if kind=='catalog':
  if target or query or line!=1:raise InvalidUpdate('Unexpected catalog arguments')
  return
 snapshot=catalog_snapshot(s,session)
 if kind=='static_map':
  files=target.split('\n') if isinstance(target,str) else []
  if not files or (not c.get('auto_review') and len(files)>8) or len(set(files))!=len(files) or query or line!=1:raise InvalidUpdate('Choose unique static-map files within the task scope')
  for name in files:
   require_catalog_source(name,c['allowed_paths'],snapshot,'Static source outside committed scope')
 elif kind in ('read','api_index'):
  require_catalog_source(target,c['allowed_paths'],snapshot,'Read target outside committed catalog')
  if query:raise InvalidUpdate('Read cannot contain a query')
  if cursor is not None and not any(
      r['operation']['kind']=='read' and r['operation']['target']==target
      and r['result']['status']=='ok' and r['result'].get('next_cursor')==cursor
      for r in current_records(s,session)):
   raise InvalidUpdate('Unknown read continuation for this file. Use a cursor from a read receipt or start a new read.')
 elif kind=='search':
  if search_version is None:
   if target or not isinstance(query,str) or not 1<=len(query)<=80 or '\n' in query or line!=1:raise InvalidUpdate('Search requires one bounded literal query')
  else:
   if type(search_version) is not int or search_version!=1:raise InvalidUpdate('Unsupported repository search profile')
   if not isinstance(query,str) or not 1<=len(query)<=80 or '\n' in query or line!=1:raise InvalidUpdate('Search needs one literal query of 1 to 80 characters and line=1')
   if target:require_catalog_source(target,c['allowed_paths'],snapshot,'Search target outside committed catalog')
 elif target or query or line>len(snapshot['files']):raise InvalidUpdate('Invalid catalog page')

def read_excerpt(text,line,column=0):
 lines=text.splitlines(True)
 if line>len(lines) or column>=len(lines[line-1]):raise InvalidUpdate('Requested position is beyond source')
 body=''.join(lines[line-1:line+29])[column:].encode()[:1200].decode('utf-8','ignore')
 index=line-1;position=column+len(body)
 while index<len(lines) and position>=len(lines[index]):
  position-=len(lines[index]);index+=1
 return body,({'line':index+1,'column':position} if index<len(lines) else None)

def discovery_read_profile(budget_profile):
 """Host page sizing from the same budget committed by the accepted decision."""
 from paging import Budget
 budget=Budget(**budget_profile)
 return {'version':1,'max_bytes':min(16384,max(4,budget.input_limit//4)),'max_lines':256}

def _read_position(lines,line,column,body):
 index=line-1;position=column+len(body)
 while index<len(lines) and position>=len(lines[index]):
  position-=len(lines[index]);index+=1
 return {'line':index+1,'column':position} if index<len(lines) else None

def read_page(text,line,column,profile):
 """One bounded page, partitioned into independently located receipt units."""
 lines=text.splitlines(True)
 if line>len(lines) or column>=len(lines[line-1]):raise InvalidUpdate('Requested position is beyond source')
 body=''.join(lines[line-1:line-1+profile['max_lines']])[column:].encode()[:profile['max_bytes']].decode('utf-8','ignore')
 remaining=body;position={'line':line,'column':column};units=[]
 while remaining:
  unit=remaining.encode()[:1200].decode('utf-8','ignore')
  newline=unit.rfind('\n')
  if newline>=0:unit=unit[:newline+1]
  end=_read_position(lines,position['line'],position['column'],unit)
  units.append(dict(position,text=unit,end_position=end,line_complete=end is None or end['column']==0))
  remaining=remaining[len(unit):];position=end
 return units,_read_position(lines,line,column,body)

def _replay(s,session,request_id,arguments,cursor,invocation_id,automatic,read_profile=None,search_version=None):
 prior=s.db.execute("""SELECT o.session,r.id FROM repository_ops o
  LEFT JOIN repository_receipts r ON r.operation_id=o.id WHERE o.request_id=?""",(request_id,)).fetchone()
 if not prior:return None
 if prior[0]!=session:raise InvalidUpdate('Repository request ID is already in use')
 if not prior[1]:raise InvalidUpdate('Repository operation pending')
 if not automatic:records(s,session)
 row=record_by_id(s,session,prior[1]);op=row['operation']
 if (op['kind'],op['target'],op['query'],op['line'])!=arguments:raise InvalidUpdate('Replayed request has changed arguments')
 if op.get('cursor')!=cursor:raise InvalidUpdate('Replayed request has changed continuation')
 if op.get('invocation_id')!=invocation_id:raise InvalidUpdate('Replayed request has changed model invocation')
 if canonical(op.get('read_profile'))!=canonical(read_profile):raise InvalidUpdate('Replayed request has changed read profile')
 if op.get('search_version')!=search_version:raise InvalidUpdate('Replayed request has changed search profile')
 return dict(row,replayed=True)


def accepted_search_version(s,session,invocation_id):
 """A file-search capability comes only from an accepted architect delivery."""
 if not invocation_id:return None
 row=s.db.execute('SELECT d.payload_json FROM invocations i JOIN deliveries d ON d.id=i.delivery_id '
  "WHERE i.id=? AND i.session=? AND json_extract(i.record_json,'$.role')='architect'",(invocation_id,session)).fetchone()
 if not row:return None
 request=json.loads(row[0])
 if 'discovery_search_version' not in request:return None
 if (type(request['discovery_search_version']) is not int or request['discovery_search_version']!=1
     or request.get('evidence_discovery_version')!=4 or type(request.get('discovery_selection_version')) is not int
     or request['discovery_selection_version']!=3):raise InvalidUpdate('Unsupported repository search profile')
 s.load_result(session,invocation_id)
 from review_discovery import authorize_tool
 authorize_tool(s,session,request)
 return 1


def execute(s,session,workspace,root,kind,*,target='',query='',line=1,cursor=None,invocation_id=None,request_id=None,resource_check=True,read_profile=None,host_discovery=None):
 from lifecycle import timeout
 timeout(20)
 initialize(s);contract_hash=s.origin(session)['contract_hash'];c=settings(s,session);automatic=c.get('auto_review',False)
 request_id=request_id or uuid.uuid4().hex
 arguments=(kind,target,query,line)
 search_version=accepted_search_version(s,session,invocation_id) if kind=='search' else None
 replayed=_replay(s,session,request_id,arguments,cursor,invocation_id,automatic,read_profile,search_version)
 if replayed and read_profile is None and host_discovery is None:return replayed
 request_check(s,session,kind,target,query,line,cursor,search_version=search_version)
 planned_read=False;discovery=False;request_payload=None;envelope=None
 offered_catalog=None
 if invocation_id:
  p=s.load_result(session,invocation_id)
  expected={'kind':kind,'target':target,'query':query,'line':line}
  if cursor is not None:expected['cursor']=cursor
  if 'reads' in p:
   from review_followup import authorizes
   if kind!='read' or query or cursor is not None or not authorizes(s,session,invocation_id,target,line):
    raise InvalidUpdate('Follow-up source request differs from approved plan')
   planned_read=True
  elif p.get('tool')!=expected:raise InvalidUpdate('Tool request differs from accepted model proposal')
  request=s.db.execute('SELECT d.payload_json,i.record_json FROM invocations i JOIN deliveries d ON d.id=i.delivery_id '
      "WHERE i.id=? AND i.session=? AND json_extract(i.record_json,'$.role')='architect'",
      (invocation_id,session)).fetchone()
  if request:request_payload=json.loads(request[0]);envelope=json.loads(request[1])
  discovery=bool(request_payload and request_payload.get('evidence_discovery_version')==4)
  if discovery:
   from review_discovery import authorize_tool
   authorize_tool(s,session,request_payload)
   # Discovery's checked catalog can be narrower than this task's grants when
   # the requested overview proceeds with partial mapping coverage.
   if kind in ('list','search'):
    current=set(catalog(s,session))
    offered_catalog=[name for name in request_payload['repository']['catalog'] if name in current]
 if host_discovery is not None:
  if not automatic or kind!='read' or invocation_id or cursor is not None or query:
   raise InvalidUpdate('Invalid targeted discovery operation')
  from review_discovery import authorize_targeted_read
  authorize_targeted_read(s,session,host_discovery,target,line,request_id,read_profile)
  discovery=True
 elif read_profile is not None or (kind=='read' and request_payload and request_payload.get('discovery_selection_version') in (2,3)):
  if (kind!='read' or not automatic or not discovery or type(request_payload.get('discovery_selection_version')) is not int
      or request_payload.get('discovery_selection_version') not in (2,3)
      or not isinstance(read_profile,dict) or set(read_profile)!={'version','max_bytes','max_lines'}
      or any(type(read_profile[key]) is not int for key in read_profile)
      or canonical(read_profile)!=canonical(request_payload.get('read_profile'))
      or canonical(read_profile)!=canonical(discovery_read_profile(envelope['budget_profile']))):
   raise InvalidUpdate('Read profile differs from the admitted architect decision budget')
 if replayed:return replayed
 from review_budget import require
 source_charge=sum(source_size(workspace,p) for p in target.split('\n')) if kind=='static_map' else 0 if kind in ('catalog','list') else MAX_FILE
 if planned_read:
  source_charge=min(MAX_FILE,max(1,source_size(workspace,target)))
 read_limit=source_charge if planned_read else MAX_FILE;source_limits={}
 if automatic and discovery and kind in ('read','search'):
  # This version already has a committed automatic catalog and a governed
  # source-byte allocation. Keep the historical 64KB tool profile unchanged.
  read_limit=c['review_page_kib']*1024
  names=([target] if kind=='read' or (kind=='search' and search_version==1 and target)
         else offered_catalog if offered_catalog is not None else catalog(s,session))
  sizes=[source_size(workspace,name) for name in names]
  source_limits={name:max(1,size) for name,size in zip(names,sizes)}
  source_charge=max(1,sum(sizes))
  if kind=='read' and sizes[0]>read_limit:
   raise SourceReadLimitExceeded(
    f'Source {target} needs {sizes[0]} bytes; scoped source-page allocation is {read_limit} bytes',
    required_bytes=sizes[0],page_limit_bytes=read_limit)
 from storage_policy import require_space
 require_space(root,max(16*1024**2,source_charge*32))
 cost={'operations':1,'source_bytes':source_charge,'seconds':20}
 require(s,session,cost)
 budget=usage(s,session)
 if budget['decision']!='ALLOW':
  with s.db:s._audit('REPOSITORY_DENIED',{'session':session,'kernel':budget})
  raise InvalidUpdate('Repository budget exhausted: '+budget['decision'])
 hardware=require_resources(root) if resource_check else {'profile':'bounded-metadata-scan' if kind=='catalog' else 'unit-test-fixture'}
 op={'id':uuid.uuid4().hex,'session':session,'request_id':request_id,'invocation_id':invocation_id,
     'actor':'governed_model' if invocation_id else 'host_tool','kind':kind,'target':target,'query':query,'line':line,
     'contract_hash':contract_hash,'logic_hash':s.logic_hash,'resource':hardware,'task_cost':cost if automatic else {}}
 if cursor is not None:op['cursor']=cursor
 if read_profile is not None:op['read_profile']=dict(read_profile)
 if search_version is not None:op['search_version']=search_version
 with s.db:
  s.db.execute('BEGIN IMMEDIATE')
  if s.origin(session)['contract_hash']!=contract_hash:raise InvalidUpdate('Repository contract changed before dispatch')
  replayed=_replay(s,session,request_id,arguments,cursor,invocation_id,automatic,read_profile,search_version)
  if replayed:return replayed
  # Reserve against the current count under the lock that records the read.
  budget=usage(s,session)
  if budget['decision']!='ALLOW':
   s._audit('REPOSITORY_DENIED',{'session':session,'kernel':budget})
  else:
   from orchestration import admit,ACTIVE,node
   if ACTIVE.get() and node(s,ACTIVE.get())['kind']=='branch' and kind not in ('read','api_index','static_map'):
    raise InvalidUpdate('Child repository operation requires an exact scoped target')
   if kind in ('list','search'):
    names=offered_catalog if offered_catalog is not None else catalog(s,session)
    if kind=='search' and search_version==1 and target:names=[target]
   op.update(kernel=budget,task_budget_kernel=require(s,session,cost),started_at=time.time())
   op['orchestration']=admit(s,session,'repository',op['id'],cost,paths=target.split('\n') if target else [],resource=hardware)
   digest=sha('repository-op-v1:'+canonical(op))
   s.db.execute('INSERT INTO repository_ops VALUES(?,?,?,?,?)',(op['id'],session,request_id,canonical(op),digest));s._audit('REPOSITORY_DISPATCH',op)
 if budget['decision']!='ALLOW':raise InvalidUpdate('Repository budget exhausted: '+budget['decision'])
 started_op=time.monotonic()
 try:
  if kind=='catalog':
   excluded={}
   files=inventory(Path(workspace),c['allowed_paths'],automatic=automatic,exclusions=excluded)
   result={'status':'ok','files':files,'excluded':excluded,'excerpts':[]}
  elif kind=='list':
   result={'status':'ok','files':names[line-1:line+19],'next_line':line+20 if line+19<len(names) else None,'excerpts':[]}
  elif kind=='static_map':
   from static_analysis import snapshot
   result=snapshot(workspace,target.split('\n'),max_total=max(1,min(c['review_page_kib']*1024,source_charge)) if automatic else None)
  elif kind=='api_index':
   from api_extract import extract
   raw=read_bytes(workspace,target);facts=extract(target,raw.decode('utf-8'))
   result={'status':'ok','api':facts,'versions':{target:facts['sha256']},'excerpts':[]}
  else:
   selected=[target] if kind=='read' else names;excerpts=[];versions={};started=time.monotonic();truncated=False;next_position=None
   for name in selected:
    if time.monotonic()-started>3:truncated=True;break
    if automatic and discovery and kind=='search' and source_limits[name]>read_limit:
     truncated=True;continue
    raw=read_bytes(workspace,name,limit=min(read_limit,source_limits.get(name,read_limit)));text=raw.decode();version=hashlib.sha256(raw).hexdigest();versions[name]=version;lines=text.splitlines(True)
    if kind=='read':
     if cursor and cursor['sha256']!=version:raise InvalidUpdate('Source changed since read continuation; restart the read')
     column=cursor['column'] if cursor else 0
     if read_profile is None:
      body,next_position=read_excerpt(text,line,column)
      excerpts.append({'path':name,'line':line,'column':column,'text':body,'sha256':version})
     else:
      units,next_position=read_page(text,line,column,read_profile)
      excerpts.extend(dict(unit,path=name,sha256=version) for unit in units)
     truncated=next_position is not None
    else:
     for n,body in enumerate(lines,1):
      if query in body:
       start=max(0,body.index(query)-60);snippet=body[start:start+240]
       excerpts.append({'path':name,'line':n,'text':snippet,'sha256':version})
       if len(excerpts)>=5:truncated=True;break
     if len(excerpts)>=5:break
   result={'status':'ok','excerpts':excerpts,'versions':versions,'truncated':truncated,'scanned_files':len(versions)}
   if kind=='read':
    result['next_line']=next_position['line'] if next_position else None
    result['next_cursor']=dict(next_position,sha256=version) if next_position else None
 except Exception as exc:result={'status':'failed','error':type(exc).__name__+': '+str(exc),'excerpts':[]}
 for i,e in enumerate(result.get('excerpts',[])):e['id']='e'+op['id'][:10]+'_'+str(i)
 return finish(s,op,digest,result,time.monotonic()-started_op)

def finish(s,op,digest,result,elapsed_seconds):
 session=op['session']
 with s.db:
  s.db.execute('BEGIN IMMEDIATE')
  seq,previous=s.db.execute('SELECT seq,id FROM repository_receipts WHERE session=? ORDER BY seq DESC LIMIT 1',(session,)).fetchone() or (0,'GENESIS')
  receipt={'operation_id':op['id'],'operation_hash':digest,'session':session,'seq':seq+1,'previous_hash':previous,'result':result,'finished_at':time.time(),'elapsed_seconds':elapsed_seconds}
  rid=sha('repository-receipt-v1:'+canonical(receipt))
  s.db.execute('INSERT INTO repository_receipts VALUES(?,?,?,?,?)',(rid,session,seq+1,op['id'],canonical(receipt)));s._audit('REPOSITORY_RECEIPT',{'id':rid,'record':receipt})
  from orchestration import settle
  settle(s,op.get('orchestration'),rid,elapsed_seconds)
 return {'id':rid,'operation':op,'result':result}

def record_by_id(s,session,rid):
 from review_upgrade import repository_policy
 row=s.db.execute('SELECT o.record_json,o.digest,r.record_json FROM repository_ops o JOIN repository_receipts r ON r.operation_id=o.id WHERE r.id=? AND r.session=?',(rid,session)).fetchone()
 if not row:raise InvalidUpdate('Repository receipt absent')
 raw,digest,receipt=row;op=json.loads(raw);r=json.loads(receipt);origin=s.origin(session)
 if sha('repository-op-v1:'+raw)!=digest or sha('repository-receipt-v1:'+receipt)!=rid or r['operation_hash']!=digest or r['operation_id']!=op['id']:raise InvalidUpdate('Repository receipt corrupted')
 if op['contract_hash']!=origin['contract_hash'] or not repository_policy(s,session,op):raise RepositoryReceiptStale('Repository receipt stale')
 return {'id':rid,'operation':op,'result':r['result']}

def evidence(s,session,workspace):
 result={};cache={}
 for row in current_records(s,session):
  if row['result']['status']!='ok':continue
  for e in row['result'].get('excerpts',[]):
   try:
    if e['path'] not in cache:
     limit=max(MAX_FILE,row['operation'].get('task_cost',{}).get('source_bytes',MAX_FILE))
     cache[e['path']]=hashlib.sha256(read_bytes(workspace,e['path'],limit=limit)).hexdigest()
   except InvalidUpdate:continue
   if cache[e['path']]==e['sha256']:result[e['id']]=dict(e,receipt=row['id'])
 return result

def validate_evidence(s,session,workspace,items):
 available=evidence(s,session,workspace)
 for item in items:
  original=available.get(item['id'])
  if not original or any(item[k]!=original[k] for k in ('path','line','sha256','receipt')) or not item['text'] or item['text'] not in original['text']:
   raise InvalidUpdate('Repository evidence is stale, fabricated or outside a receipt')
 return available

def status(s,session):
 rows=current_records(s,session);snapshot=catalog_snapshot(s,session)
 return {'catalog_files':len(snapshot['files']),'catalog':snapshot['files'],'excluded':snapshot['excluded'],'budget':usage(s,session),'operations':[{'id':r['id'],'kind':r['operation']['kind'],'target':r['operation']['target'],'query':r['operation']['query'],'status':r['result']['status']} for r in rows],
         'inspected_files':sorted({e['path'] for r in rows for e in r['result'].get('excerpts',[])})}


def feedback(s,session):
 rows=current_records(s,session)
 if not rows:return None
 row=rows[-1];op=row['operation'];result=row['result']
 item={'receipt':row['id'],'kind':op['kind'],'target':op['target'],'query':op['query'],'status':result['status'],
       'matches_or_excerpts':len(result.get('excerpts',[])),'truncated':result.get('truncated',False)}
 for key in ('error','scanned_files','next_line','next_cursor'):
  if key in result:item[key]=result[key]
 if op['kind']=='list':item['files']=result.get('files',[])
 return item
