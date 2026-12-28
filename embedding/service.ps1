param([ValidateSet('start','stop','status')] [string]$Action='status')
$ErrorActionPreference='Stop'
$homeDir=Join-Path $PSScriptRoot 'local'
$exe=Join-Path $homeDir 'llama-b13710\llama-server.exe'
$model=Join-Path $homeDir 'Qwen3-Embedding-0.6B-Q8_0.gguf'
$keyFile=Join-Path $homeDir 'service.key'
$idFile=Join-Path $homeDir 'server.pid'
$endpoint='http://127.0.0.1:17983/health'
function Test-OcsEmbedding {
    try {return (Invoke-RestMethod -Uri $endpoint -TimeoutSec 2).status -eq 'ok'} catch {return $false}
}
$proc=$null
if (Test-Path -LiteralPath $idFile) {
    $proc=Get-Process -Id ([int](Get-Content -LiteralPath $idFile)) -ErrorAction SilentlyContinue
    if ($proc -and $proc.Path -ne $exe) { $proc=$null }
}
if ($Action -eq 'stop') {
    if ($proc) { Stop-Process -Id $proc.Id -ErrorAction Stop }
    Write-Output 'Stopped'
    return
}
if ($Action -eq 'start' -and !$proc) {
    if (Test-OcsEmbedding) {throw 'Port 17983 is already in use'}
    if ((Get-FileHash -LiteralPath $model).Hash -ne '06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439') {throw 'Model checksum mismatch'}
    if (!(Test-Path -LiteralPath $keyFile)) {
        $token=[guid]::NewGuid().ToString('N')+[guid]::NewGuid().ToString('N')
        [IO.File]::WriteAllText($keyFile,$token,[Text.Encoding]::ASCII)
    }
    $argsList=@('-m','Qwen3-Embedding-0.6B-Q8_0.gguf','--alias','ocs-qwen3-06507c7b','--embedding','--pooling','last','--embd-normalize','2','-c','4096','-b','2048','-ub','2048','-np','4','--threads','6','--threads-batch','8','--host','127.0.0.1','--port','17983','--api-key-file','service.key','--no-webui','--no-warmup')
    $proc=Start-Process -FilePath $exe -ArgumentList $argsList -WorkingDirectory $homeDir -WindowStyle Hidden -RedirectStandardOutput "$homeDir\server.out" -RedirectStandardError "$homeDir\server.err" -PassThru
    Set-Content -LiteralPath $idFile -Value $proc.Id -Encoding ascii
    for ($n=0;$n -lt 40;$n++) {
        if ($proc.HasExited) {throw 'Embedding service exited. Inspect local/server.err'}
        if (Test-OcsEmbedding) {break}
        Start-Sleep -Milliseconds 350
    }
}
if ($proc -and (Test-OcsEmbedding)) {Write-Output "Ready 127.0.0.1:17983 PID $($proc.Id)"} else {Write-Output 'Offline';exit 1}
