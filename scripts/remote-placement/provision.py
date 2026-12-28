"""Provision the validated, same-user Windows placement guardian for one pinned profile."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "harness"))
import remote_control
import remote_profiles

def render(profile, installation):
    if profile["profile_hash"] != installation["profile_hash"] or profile["context_tokens"] != 65536:
        raise ValueError("Calibration is for another profile or physical context")
    spec = dict(installation)
    owner = PureWindowsPath(spec["helper_path"])
    if (not owner.is_absolute() or owner.name != "owner.ps1" or '"' in str(owner) or
            not re.fullmatch(r"[A-Za-z0-9_-]+", spec["owner_task"])):
        raise ValueError("Invalid owner name or location")
    for pin in ("fitter_sha", "arguments_sha"):
        if not re.fullmatch("[0-9a-f]{64}", spec[pin]):
            raise ValueError("Missing executable or launch geometry pin")
    spec.update(port=profile["remote_port"], registered_task=profile["remote_task"],
                exe_sha=profile["executable_sha256"], model_sha=profile["model_sha256"],
                model_path=profile["model_path"], gpu_uuid=profile["gpu_uuid"],
                gpu_reserve_bytes=profile["gpu_reserve_bytes"],
                host_reserve_bytes=profile["host_reserve_bytes"],
                cold_gpu_bytes=profile["cold_gpu_bytes"], cold_host_bytes=profile["cold_host_bytes"],
                working_bytes=profile["working_set_bytes"], near_bytes=1536*2**20)
    spec["powershell"] = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    encoded = base64.b64encode(json.dumps(spec, separators=(",", ":")).encode()).decode()
    sensors = "    Add-Type -TypeDefinition @'\n" + (HERE/"sensors.cs").read_text() + "\n'@"
    script = (HERE/"owner.ps1").read_text().replace("__SPEC__", encoded).replace("__NATIVE__", sensors)
    wire = script.encode("utf-8-sig")
    sidecar = dict(version=1, helper_path=str(owner), profile_hash=profile["profile_hash"],
                   helper_sha256=hashlib.sha256(wire).hexdigest())
    return wire, sidecar

def provision(profile, install, wire, sidecar, previous):
    q = remote_control.ps_literal
    remote = r"""
$path=HELPER
$dir=Split-Path $path
$bytes=[Convert]::FromBase64String(WIRE)
$me=[Security.Principal.WindowsIdentity]::GetCurrent()
# Only explicit user/admin/SYSTEM control over the owner, its tickets and its receipts.
if (!(Test-Path -LiteralPath $dir)){[IO.Directory]::CreateDirectory($dir)|Out-Null}
$entry=Get-Item -LiteralPath $dir
while ($entry) {if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Unexpected reparse point'}; $entry=$entry.Parent}
$acl=Get-Acl -LiteralPath $dir
$acl.SetAccessRuleProtection($true,$false)
foreach($rule in @($acl.Access)){$acl.RemoveAccessRuleSpecific($rule)}
foreach($sid in @($me.User,[Security.Principal.SecurityIdentifier]::new('S-1-5-18'),[Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))){
 $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($sid,'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
}
Set-Acl -LiteralPath $dir -AclObject $acl
if ([IO.File]::Exists($path)){
 $current=(Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant()
 if ($current -cne DIGEST){
    $oldTask=Get-ScheduledTask -TaskPath '\' -TaskName TASKNAME
    if ($current -cne OLDHASH -or $oldTask.State -ne 'Ready'){throw 'An active or different placement owner exists'}
    $state=Join-Path $dir 'state.json'
    if ([IO.File]::Exists($state)){
       $status=Get-Content -LiteralPath $state -Raw | ConvertFrom-Json
       if ($status.episode -cnotmatch '^[0-9a-f]{64}$') {throw 'Unbound prior placement record'}
       $archive=$state+'.'+$current+'.'+$status.episode+'.previous'
       if (!(Test-Path -LiteralPath $archive)){[IO.File]::Copy($state,$archive,$false)}
    }
    $tmp=$path+'.'+[guid]::NewGuid().ToString('N')+'.new'
    [IO.File]::WriteAllBytes($tmp,$bytes)
    try{[IO.File]::Replace($tmp,$path,($path+'.'+$current+'.previous'))}finally{[IO.File]::Delete($tmp)}
 }
} else {
 $stream=[IO.File]::Open($path,'CreateNew','Write','None');try{$stream.Write($bytes,0,$bytes.Length)}finally{$stream.Dispose()}
}
if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() -cne DIGEST){throw 'Owner installation hash mismatch'}
$tokens=$null;$errors=$null
[Management.Automation.Language.Parser]::ParseFile($path,[ref]$tokens,[ref]$errors)|Out-Null
if ($errors.Count){throw ('Owner syntax: '+$errors[0].Message)}
$argsText='-NoProfile -NonInteractive -File "'+$path+'" -Action Serve'
$exe='C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
$task=Get-ScheduledTask -TaskPath '\' -TaskName TASKNAME -ErrorAction SilentlyContinue
if ($task) {
 if ($task.Triggers -or ([Security.Principal.NTAccount]::new($task.Principal.UserId).Translate([Security.Principal.SecurityIdentifier]).Value -ne $me.User.Value) -or $task.Principal.LogonType -ne 'S4U' -or $task.Settings.MultipleInstances -ne 'IgnoreNew' -or $task.Actions.Count -ne 1 -or $task.Actions[0].Execute -ine $exe -or $task.Actions[0].Arguments -cne $argsText -or $task.Principal.RunLevel -ne 'Limited'){throw 'Existing task differs from placement owner'}
} else {
 $action=New-ScheduledTaskAction -Execute $exe -Argument $argsText -WorkingDirectory $dir
 $settings=New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
 $principal=New-ScheduledTaskPrincipal -UserId $me.Name -LogonType S4U -RunLevel Limited
 Register-ScheduledTask -TaskPath '\' -TaskName TASKNAME -Action $action -Settings $settings -Principal $principal|Out-Null
}
@{installed=$true;digest=DIGEST;task=TASKNAME;run_level='Limited';started=$false}|ConvertTo-Json -Compress
"""
    return remote_control.run_ps(profile, remote.replace("HELPER", q(sidecar["helper_path"]))
        .replace("TASKNAME", q(install["owner_task"])).replace("DIGEST", q(sidecar["helper_sha256"]))
        .replace("OLDHASH", q(previous["helper_sha256"] if previous else "")).replace("WIRE", q(base64.b64encode(wire).decode())), timeout_seconds=30)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path)
    parser.add_argument("--registry", type=Path, default=remote_profiles.registry_path())
    parser.add_argument("--enable", action="store_true")
    args = parser.parse_args()
    install = json.loads(args.installation.read_text())
    profile = remote_profiles.load(install["profile_name"], args.registry)
    wire, sidecar = render(profile, install)
    if not args.enable:
        print(json.dumps(sidecar)); return
    target = args.registry.parent / "placement.json"
    previous = json.loads(remote_profiles._trusted_bytes(target, 8192, secret=True)) if target.exists() else None
    if previous and any(previous.get(field) != sidecar[field] for field in ("version", "profile_hash", "helper_path")):
        raise ValueError("Another placement enrollment exists")
    receipt = provision(profile, install, wire, sidecar, previous)
    if receipt.get("digest") != sidecar["helper_sha256"] or receipt.get("installed") is not True:
        raise ValueError("Windows owner deployment could not be verified")
    if previous != sidecar:
        fd, temp = tempfile.mkstemp(dir=target.parent, prefix=".placement-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(sidecar, stream); stream.flush(); os.fsync(stream.fileno())
            if previous is None:
                os.link(temp, target)
            elif json.loads(remote_profiles._trusted_bytes(target, 8192, secret=True)) == previous:
                os.replace(temp, target)
            else:
                raise ValueError("Enrollment changed during installation")
        finally:
            Path(temp).unlink(missing_ok=True)
    print(json.dumps(receipt))
if __name__ == "__main__":
    main()
