# Render the pinned profile and native sensors with provision.py before installation.
param([ValidateSet('Recover','Receipt','Serve')][string]$Action='Receipt',
      [ValidatePattern('^[a-f0-9]{64}$')][string]$Episode)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$spec = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__SPEC__')) | ConvertFrom-Json
$root = $PSScriptRoot
$stateFile = Join-Path $root 'state.json'
$requestFile = Join-Path $root 'request.json'
# Deployment is operator-pinned. A failed planning-only owner can be replaced without overwriting its receipts.
$ownerId=(Get-FileHash -LiteralPath $PSCommandPath -Algorithm SHA256).Hash.ToLowerInvariant()

function Store([string]$path,$value) {
    $tmp = $path+'.'+[guid]::NewGuid().ToString('N')+'.tmp'
    [IO.File]::WriteAllText($tmp, ($value|ConvertTo-Json -Depth 6 -Compress), [Text.UTF8Encoding]::new($false))
    try {
        if ([IO.File]::Exists($path)) { [IO.File]::Replace($tmp,$path,($tmp+'.bak')); [IO.File]::Delete($tmp+'.bak') }
        else { [IO.File]::Move($tmp,$path) }
    } finally { [IO.File]::Delete($tmp) }
}
function Reply($value) { $value | ConvertTo-Json -Depth 6 -Compress }
function Read-State {
    if (!(Test-Path -LiteralPath $stateFile)) {return @{version=1;status='absent';reason='No supervised placement'}}
    $stream=[IO.File]::Open($stateFile,'Open','Read',([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
    try {$reader=[IO.StreamReader]::new($stream);try {$s=$reader.ReadToEnd()|ConvertFrom-Json}finally{$reader.Dispose()}}finally{$stream.Dispose()}
    if ($s.status -in 'ready','waiting') {
        $age=([DateTime]::UtcNow-[DateTimeOffset]::Parse($s.utc).UtcDateTime).TotalSeconds
        if ($age -lt 0 -or $age -gt $(if ($s.status -eq 'ready') {8} else {180}) -or
            (Get-ScheduledTask -TaskPath '\' -TaskName $spec.owner_task).State -ne 'Running') {
            return @{version=1;status='blocked';episode=$s.episode;reason='Placement owner or measurement expired'}
        }
    }
    return $s
}
function Budget-Check($sample,$gpuRequired,$hostRequired) {
    if ($sample[0] -lt $gpuRequired) {throw 'Insufficient board VRAM for this placement'}
    if ($sample[1] -lt $hostRequired) {throw 'Insufficient host RAM for this placement'}
    if ($sample[2] -ge 85) {throw 'GPU temperature guard'}
}
function Assert-Pin([string]$path,[string]$digest) {
    $info=Get-Item -LiteralPath $path -Force
    if ($info.PSIsContainer -or ($info.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() -cne $digest) {throw 'Pinned runtime or model identity changed'}
}

if ($Action -eq 'Receipt') {Reply (Read-State);return}
if ($Action -eq 'Recover') {
    if (!$Episode) {throw 'A saved recovery episode is required'}
    # The exclusive lock and per-episode ticket make retries read-only after the first attempt.
    $lock=$null
    try {
        $lock=[IO.File]::Open((Join-Path $root 'admission.lock'),'OpenOrCreate','ReadWrite','None')
        $prior=Read-State
        if ($prior.status -in 'ready','waiting') {
            if ($prior.episode -ceq $Episode) {Reply $prior}
            else {Reply @{version=1;status='waiting';episode=$Episode;reason='Another owned placement is active'}}
            return
        }
        $ticket=Join-Path $root ('attempt-'+$ownerId+'-'+$Episode+'.json')
        if (Test-Path -LiteralPath $ticket) {Reply @{version=1;status='blocked';episode=$Episode;reason='Placement already attempted for this load'};return}
        $ownerTask=Get-ScheduledTask -TaskPath '\' -TaskName $spec.owner_task
        if ($ownerTask.State -ne 'Ready' -or $ownerTask.Triggers -or $ownerTask.Principal.RunLevel -ne 'Limited' -or
            $ownerTask.Principal.LogonType -ne 'S4U' -or ([Security.Principal.NTAccount]::new($ownerTask.Principal.UserId).Translate([Security.Principal.SecurityIdentifier]).Value -ne [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) -or
            $ownerTask.Settings.MultipleInstances -ne 'IgnoreNew' -or @($ownerTask.Actions).Count -ne 1 -or
            $ownerTask.Actions[0].Execute -ine $spec.powershell -or
            $ownerTask.Actions[0].Arguments -cne ('-NoProfile -NonInteractive -File "'+$PSCommandPath+'" -Action Serve')) {
            throw 'Placement owner configuration changed'
        }
        # Only an eligible cold GPU-only BRIDGE may consume the episode's one attempt.
        if (@(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object {$_.LocalPort -eq $spec.port}).Count -gt 0) {
            Reply @{version=1;status='blocked';episode=$Episode;reason='Configured port is already occupied'};return
        }
        $os=Get-CimInstance Win32_OperatingSystem
        $inventory=@(& nvidia-smi --query-gpu=uuid,memory.free --format=csv,noheader,nounits)
        $gpu=@($inventory | ConvertFrom-Csv -Header uuid,free | Where-Object {$_.uuid.Trim() -ceq $spec.gpu_uuid})
        if ($LASTEXITCODE -ne 0 -or $gpu.Count -ne 1) {throw 'GPU observation unavailable'}
        $rawGpu=[long]$gpu[0].free.Trim()*1MB
        $deficit=$spec.cold_gpu_bytes+$spec.working_bytes+$spec.gpu_reserve_bytes-$rawGpu
        if ([long]$os.FreePhysicalMemory*1024 -lt ($spec.cold_host_bytes+$spec.working_bytes+$spec.host_reserve_bytes) -or
            $deficit -le 0 -or $deficit -gt $spec.near_bytes) {
            Reply @{version=1;status='blocked';episode=$Episode;reason='Outside GPU-only placement boundary or insufficient cold host RAM'};return
        }
        $req=@{version=1;episode=$Episode;utc=[DateTime]::UtcNow.ToString('o')}
        Store $ticket $req
        Store $requestFile $req
        Start-ScheduledTask -TaskPath '\' -TaskName $spec.owner_task
        Reply @{version=1;status='waiting';episode=$Episode;reason='Owned placement worker starting'}
    } finally {if ($lock) {$lock.Dispose()}}
    return
}

# A limited, on-demand owner supervises only its own process. No service is evicted here.
$inputRequest=Get-Content -LiteralPath $requestFile -Raw | ConvertFrom-Json
$Episode=$inputRequest.episode
if ($Episode -cnotmatch '^[a-f0-9]{64}$') {throw 'Missing recovery ticket'}
$ticket=Join-Path $root ('attempt-'+$ownerId+'-'+$Episode+'.json')
$issued=Get-Content -LiteralPath $ticket -Raw | ConvertFrom-Json
$age=([DateTime]::UtcNow-[DateTimeOffset]::Parse($issued.utc).UtcDateTime).TotalSeconds
if ($issued.episode -cne $Episode -or $issued.utc -cne $inputRequest.utc -or $age -lt 0 -or $age -gt 120) {throw 'Stale recovery ticket'}
$claim=[IO.File]::Open((Join-Path $root ('consumed-'+$ownerId+'-'+$Episode+'.lock')),'CreateNew','Write','None')
$claim.Dispose()
$receipt=@{version=1;episode=$Episode;status='waiting';reason='Checking owned cold placement';attempts=0}
$server=$null; $job=[IntPtr]::Zero; $sensor=$false
function Publish {$receipt.utc=[DateTime]::UtcNow.ToString('o'); Store $stateFile $receipt}
try {
    Publish
    Assert-Pin $spec.exe $spec.exe_sha
    Assert-Pin $spec.fitter $spec.fitter_sha
    Assert-Pin $spec.model_path $spec.model_sha
    $task=Get-ScheduledTask -TaskPath '\' -TaskName $spec.registered_task
    $h=[Security.Cryptography.SHA256]::Create()
    try {$argHash=[BitConverter]::ToString($h.ComputeHash([Text.Encoding]::UTF8.GetBytes([string]$task.Actions[0].Arguments))).Replace('-','').ToLowerInvariant()}finally{$h.Dispose()}
    if ($task.State -ne 'Ready' -or $argHash -cne $spec.arguments_sha -or $task.Actions[0].Arguments -notmatch '^/d /c ""[^"]+" (.+?) --log-file ') {throw 'Registered server or launch geometry changed'}
    $launchArgs=$Matches[1]
    # Only the GPU layer count can change. Command, alias, loopback, slot count and context stay pinned.
    if ([regex]::Matches($launchArgs,'--n-gpu-layers all').Count -ne 1) {throw 'Launch template changed'}
__NATIVE__
    [FitSample]::Open($spec.gpu_uuid); $sensor=$true
    $coldHost=$spec.cold_host_bytes+$spec.working_bytes+$spec.host_reserve_bytes
    $coldGpu=$spec.cold_gpu_bytes+$spec.working_bytes+$spec.gpu_reserve_bytes
    $before=[FitSample]::Read()
    Budget-Check $before $spec.gpu_reserve_bytes $coldHost
    if ($coldGpu-$before[0] -le 0 -or $coldGpu-$before[0] -gt $spec.near_bytes) {throw 'Fresh GPU reading outside the validated boundary'}
    $job=[PlacementLifetime]::NewJob()
    $paired=[PlacementProbe]::Measure($spec.gpu_uuid)
    $extra=[Math]::Max([double]0,([double]$paired[0]-[double]$paired[1]))
    $target=[int][Math]::Ceiling(($spec.gpu_reserve_bytes+$extra)/1MB)
    $fitInfo=[Diagnostics.ProcessStartInfo]::new()
    $fitInfo.FileName=$spec.fitter
    $fitInfo.Arguments='--model "'+$spec.model_path+'" --ctx-size 65536 --parallel 1 --device CUDA0 --threads 8 --flash-attn on --cache-type-k f16 --cache-type-v f16 --fit on --fit-target '+$target+' --verbosity 4'
    $fitInfo.UseShellExecute=$false;$fitInfo.RedirectStandardOutput=$true;$fitInfo.RedirectStandardError=$true
    $receipt.attempts=1; $receipt.owner_sha256=$ownerId; Publish
    $fitOutPath=Join-Path $root ('fit-'+$ownerId+'-'+$Episode+'.out')
    $fitErrPath=Join-Path $root ('fit-'+$ownerId+'-'+$Episode+'.err')
    $clock=[Diagnostics.Stopwatch]::StartNew();$prev=0
    $fit=[PlacementLifetime]::StartFitter($job,$spec.fitter,$fitInfo.Arguments,(Split-Path $spec.fitter),$fitOutPath,$fitErrPath)
    try {
        while (!$fit.HasExited) {
            $t=$clock.ElapsedMilliseconds
            if ($t -gt 45000 -or $t-$prev -gt 2500) {throw 'Fit evaluation or observation timed out'}
            $prev=$t;Budget-Check ([FitSample]::Read()) $spec.gpu_reserve_bytes $spec.host_reserve_bytes
            [void]$fit.WaitForExit(200)
        }
        foreach($path in @($fitOutPath,$fitErrPath)) {if ((Get-Item -LiteralPath $path).Length -gt 8MB) {throw 'Fitter output exceeded bound'}}
        $fitOut=[IO.File]::ReadAllText($fitOutPath).Trim();$details=[IO.File]::ReadAllText($fitErrPath)
        $receipt.fitter_exit_code=$fit.ExitCode
        if ($receipt.fitter_exit_code -ne 0 -or $details -match 'failed to fit' -or $fitOut -notmatch '^-c 65536 -ngl ([0-9]{1,2})$') {throw 'Fitter returned incomplete or unsupported placement'}
        $layers=[int]$Matches[1]
    } finally {if (!$fit.HasExited) {$fit.Kill();[void]$fit.WaitForExit(5000)};$fit.Dispose()}
    $layout=[regex]::Matches($details,'- CUDA0 \([^\r\n]+\):\s*(\d+) layers,\s*(\d+) MiB used,\s*(\d+) MiB free')
    $initial=[regex]::Match($details,'projected to use (\d+) MiB of device memory vs\. (\d+) MiB of free device memory')
    if ($layout.Count -ne 1 -or !$initial.Success -or $layers -ne [int]$layout[0].Groups[1].Value -or $layers -lt 1 -or $layers -gt 65) {throw 'Unverified GPU layer projection'}
    $full=[long]$initial.Groups[1].Value*1MB; $selected=[long]$layout[0].Groups[2].Value*1MB
    $nativeFree=[long]$initial.Groups[2].Value*1MB; $left=[long]$layout[0].Groups[3].Value*1MB
    if ($selected -lt 1 -or $selected -gt $full -or $selected+$left -gt $nativeFree+1MB -or $nativeFree -gt $paired[0]+1MB) {throw 'Inconsistent native projection'}
    if (@(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object {$_.LocalPort -eq $spec.port}).Count -ne 0) {throw 'A provider already owns the port'}
    $timer=[Diagnostics.Stopwatch]::StartNew(); $last=0; $sent=-2000
    $ready=[FitSample]::Read()
    Budget-Check $ready ($selected+$spec.working_bytes+$spec.gpu_reserve_bytes) ($coldHost+$full-$selected)
    $receipt.plan=@{before_gpu_free_bytes=$before[0];before_host_free_bytes=$before[1];full_gpu_bytes=$full;selected_gpu_bytes=$selected;launch_gpu_free_bytes=$ready[0];launch_host_free_bytes=$ready[1];attempts=1;target_mib=$target}
    $receipt.gpu_layers=$layers;$receipt.context_tokens=65536
    $receipt.gpu_reserve_bytes=$spec.gpu_reserve_bytes;$receipt.host_reserve_bytes=$spec.host_reserve_bytes
    $receipt.reason='Loading negotiated placement'; Publish
    $startInfo=[Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName=$spec.exe;$startInfo.WorkingDirectory=Split-Path $spec.exe
    $startInfo.Arguments=$launchArgs.Replace('--n-gpu-layers all',('--n-gpu-layers '+$layers))+' --log-file "'+(Join-Path $root ('load-'+$ownerId+'-'+$Episode+'.log'))+'"'
    $startInfo.UseShellExecute=$false;$startInfo.CreateNoWindow=$true
    $server=[PlacementLifetime]::StartOwned($job,$startInfo.FileName,$startInfo.Arguments,$startInfo.WorkingDirectory)
    $receipt.pid=$server.Id
    $log=Join-Path $root ('load-'+$ownerId+'-'+$Episode+'.log')
    while (!$server.HasExited) {
        $now=$timer.ElapsedMilliseconds
        if ($now-$last -gt 2500) {throw 'Placement sample expired'}
        $last=$now
        $sample=[FitSample]::Read();Budget-Check $sample $spec.gpu_reserve_bytes $spec.host_reserve_bytes
        $receipt.gpu_free_bytes=$sample[0];$receipt.host_free_bytes=$sample[1]
        if (!$receipt.samples) {
            $receipt.gpu_min_bytes=$sample[0];$receipt.host_min_bytes=$sample[1];$receipt.samples=0
        }
        $receipt.samples+=1
        $receipt.gpu_min_bytes=[Math]::Min([long]$receipt.gpu_min_bytes,[long]$sample[0])
        $receipt.host_min_bytes=[Math]::Min([long]$receipt.host_min_bytes,[long]$sample[1])
        if (!$receipt.started_at) {
            $identity=Get-CimInstance Win32_Process -Filter ('ProcessId='+$server.Id)
            $receipt.started_at=$identity.CreationDate.ToUniversalTime().ToString('o')
        }
        if ($receipt.status -ne 'ready' -and $now -gt 120000) {throw 'Negotiated server startup expired'}
        if ($now-$sent -ge 1000) {
            if ($receipt.status -ne 'ready' -and (Test-Path -LiteralPath $log)) {
                $tail=(Get-Content -LiteralPath $log -Tail 220) -join "`n"
                if ($tail -match ('offloaded '+$layers+'/65 layers to GPU') -and $tail.Contains(('listening on http://127.0.0.1:'+$spec.port))) {
                    $receipt.status='ready';$receipt.monitored=$true;$receipt.reason='Negotiated placement active'
                }
            }
            Publish;$sent=$now
        }
        Start-Sleep -Milliseconds 200
    }
    throw 'Negotiated server exited'
} catch {
    $receipt.status='blocked';$receipt.monitored=$false;$receipt.reason=$_.Exception.Message
} finally {
    if ($server) {try {if (!$server.HasExited) {$server.Kill();$server.WaitForExit(5000)|Out-Null}}finally{$server.Dispose()}}
    if ($job -ne [IntPtr]::Zero) {[PlacementLifetime]::Close($job)}
    if ($sensor) {[void][FitSample]::nvmlShutdown()}
    Publish
}
