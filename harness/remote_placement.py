"""One opt-in cold placement negotiation, separate from inference authority."""
import json
from pathlib import PureWindowsPath
import re

from context_manager import InvalidUpdate, canonical, sha
from karma_adapter import KarmaAdapter
from remote_profiles import _trusted_bytes, registry_path, require_assignment

MIB = 1024**2
MAX_DEFICIT = 1536 * MIB
DIGEST = re.compile(r'[0-9a-f]{64}')
STATES = {'waiting', 'blocked', 'ready', 'absent'}


def approval(profile):
    """The opt-in is bound to the existing profile, leaving saved task identity intact."""
    path = registry_path().with_name('placement.json')
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    try:
        policy = json.loads(_trusted_bytes(path, 4096))
    except (ValueError, UnicodeError) as error:
        raise InvalidUpdate('Invalid remote placement policy') from error
    fields = {'version', 'profile_hash', 'helper_sha256', 'helper_path'}
    if (not isinstance(policy, dict) or set(policy) != fields or type(policy['version']) is not int
            or policy['version'] != 1 or any(not isinstance(policy[key], str)
            or not DIGEST.fullmatch(policy[key]) for key in ('profile_hash', 'helper_sha256'))):
        raise InvalidUpdate('Invalid remote placement policy binding')
    if policy['profile_hash'] != profile['profile_hash']:
        return None
    helper = policy['helper_path']
    if (not isinstance(helper, str) or len(helper) > 512
            or not re.fullmatch(r'[A-Za-z]:\\[a-zA-Z0-9_. \\-]+\.ps1', helper, re.I)
            or '..' in PureWindowsPath(helper).parts or not profile.get('gpu_uuid')
            or not profile.get('executable_sha256') or not profile.get('cold_context_tokens')):
        raise InvalidUpdate('Remote placement requires a pinned local helper and complete cold profile')
    return policy


def _invoke(policy, action, episode=None):
    from remote_control import ps_literal
    if action not in ('Recover', 'Receipt') or (action == 'Recover' and
            (not isinstance(episode, str) or not DIGEST.fullmatch(episode))):
        raise InvalidUpdate('Invalid remote placement operation')
    arguments = (' -Episode ' + ps_literal(episode)) if episode else ''
    # Deny writes/renames while the exact verified script is being invoked.
    return r"""
$ownerPath=HELPER_PATH
$ownerFile=Get-Item -LiteralPath $ownerPath -Force
if($ownerFile.PSIsContainer -or ($ownerFile.Attributes -band [IO.FileAttributes]::ReparsePoint)) {throw 'Invalid placement helper'}
$ownerStream=[IO.File]::Open($ownerPath,'Open','Read','Read')
try {
    $digest=(Get-FileHash -InputStream $ownerStream -Algorithm SHA256).Hash.ToLowerInvariant()
    if($digest -cne OWNER_DIGEST) {throw 'Placement helper identity changed'}
    & $ownerPath -Action ACTION EPISODE
} finally { $ownerStream.Dispose() }
""".replace('HELPER_PATH', ps_literal(policy['helper_path'])).replace(
        'OWNER_DIGEST', ps_literal(policy['helper_sha256'])).replace('ACTION', action).replace('EPISODE', arguments)


def sample_script(profile):
    policy = approval(profile)
    if not policy:
        return '$placement=$null'
    # The deployed owner emits a single JSON object on stdout. Capture only
    # numeric-offload workers; the incumbent full-offload service is unaffected.
    return ("$placement=$null\nif((Read-Argument @('--n-gpu-layers','--gpu-layers','-ngl')) -cmatch '^[1-9][0-9]*$') {\n"
            "$ownerResult = & {\n" + _invoke(policy, 'Receipt') + "\n}\n"
            "$placement=@{helper_sha256='" + policy['helper_sha256'] + "';"
            "receipt=(($ownerResult -join [Environment]::NewLine) | ConvertFrom-Json)}\n}")


def _integer(obj, key, minimum=0):
    value = obj.get(key)
    if type(value) is not int or not minimum <= value < 2**53:
        raise ValueError('Invalid remote placement ' + key)
    return value


def validate(profile, sample, adapter=None):
    """Replay both startup decisions and confirm the fresh guardian owns this exact PID."""
    policy = approval(profile)
    evidence = sample.get('placement')
    if (not policy or not isinstance(evidence, dict) or evidence.get('helper_sha256') != policy['helper_sha256']
            or not isinstance(evidence.get('receipt'), dict)):
        raise ValueError('Remote numeric GPU placement has no approved owner receipt')
    receipt = evidence['receipt']
    proc, gpu = sample['process'], sample['gpu']
    if (_integer(receipt, 'version') != 1 or receipt.get('status') != 'ready'
            or receipt.get('monitored') is not True or not isinstance(receipt.get('episode'), str)
            or not DIGEST.fullmatch(receipt['episode']) or _integer(receipt, 'pid', 1) != proc['pid']
            or receipt.get('started_at') != proc['started_at']
            or str(_integer(receipt, 'gpu_layers', 1)) != proc['gpu_layers']
            or _integer(receipt, 'context_tokens', 1) != profile['context_tokens']
            or proc['pid'] not in gpu['process_pids']):
        raise ValueError('Remote negotiated placement is not bound to the active monitored GPU process')
    for pool in ('gpu', 'host'):
        reserve = _integer(receipt, pool + '_reserve_bytes', 1)
        if reserve != profile[pool + '_reserve_bytes'] or _integer(receipt, pool + '_free_bytes') < reserve:
            raise ValueError('Remote placement guardian cannot verify both memory reserves')
    plan = receipt.get('plan')
    if not isinstance(plan, dict) or _integer(plan, 'attempts', 1) != 1:
        raise ValueError('Remote placement has no single negotiated plan')
    adapter = adapter or KarmaAdapter()
    working = profile['working_set_bytes']
    original_gpu = profile['cold_gpu_bytes'] + working
    original_host = profile['cold_host_bytes'] + working
    gpu_reserve, host_reserve = profile['gpu_reserve_bytes'], profile['host_reserve_bytes']
    before_gpu = _integer(plan, 'before_gpu_free_bytes')
    before_host = _integer(plan, 'before_host_free_bytes')
    full = _integer(plan, 'full_gpu_bytes', 1)
    selected = _integer(plan, 'selected_gpu_bytes', 1)
    if (not 0 < original_gpu + gpu_reserve - before_gpu <= MAX_DEFICIT
            or adapter.memory_allocation(original_gpu, before_gpu, gpu_reserve)['decision'] != 'BRIDGE'
            or selected > full):
        raise ValueError('Remote placement was not a near-boundary GPU-only BRIDGE')
    requirements = ((original_host, before_host, host_reserve),
                    (selected + working, _integer(plan, 'launch_gpu_free_bytes'), gpu_reserve),
                    (original_host + full - selected, _integer(plan, 'launch_host_free_bytes'), host_reserve))
    if any(adapter.memory_allocation(cost, free, reserve)['decision'] != 'ALLOW'
           for cost, free, reserve in requirements):
        raise ValueError('Remote negotiated placement exceeds the GPU or host startup allowance')
    return receipt


def compact(evidence):
    receipt = evidence['receipt']
    fields = ('version', 'status', 'monitored', 'episode', 'pid', 'started_at', 'gpu_layers',
              'context_tokens', 'gpu_free_bytes', 'host_free_bytes', 'gpu_reserve_bytes', 'host_reserve_bytes')
    plan = ('attempts', 'before_gpu_free_bytes', 'before_host_free_bytes', 'full_gpu_bytes',
            'selected_gpu_bytes', 'launch_gpu_free_bytes', 'launch_host_free_bytes')
    return {'helper_sha256': evidence['helper_sha256'], 'receipt': {
        **{key: receipt[key] for key in fields}, 'plan': {key: receipt['plan'][key] for key in plan}}}


def recover_missing(profile, flow_id, state):
    """Ask the owner once per task/profile episode. Repeated polls use the same idempotency key."""
    if (not isinstance(flow_id, str) or not re.fullmatch(r'[0-9a-f]{32}', flow_id)
            or state.get('decision') != 'BRIDGE' or state.get('blocker') != 'measurement_unavailable'
            or (state.get('observation_failure') or {}).get('listener_absent') is not True):
        return None
    require_assignment(profile)
    policy = approval(profile)
    if not policy:
        return None
    from remote_control import run_ps
    episode = sha(canonical(['sutra-remote-placement-v1', profile['profile_hash'], flow_id]))
    value = run_ps(profile, _invoke(policy, 'Recover', episode), timeout_seconds=8, reuse_tunnel=True)
    if (not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != 1
            or value.get('status') not in STATES or value.get('episode') != episode
            or not isinstance(value.get('reason'), str) or len(value['reason']) > 512):
        raise InvalidUpdate('Remote placement owner returned an unbound recovery result')
    # Even a ready result is only a hint. The usual read-only gate must obtain
    # a fresh independent process, GPU, RAM, model and slot observation.
    return {'status': value['status'], 'reason': value['reason'], 'episode': episode,
            'profile_hash': profile['profile_hash'], 'automatic_inference': False}
