param([string]$Out, [string]$Stop)
"ts,cpu_pct,ollama_ws_mb,gpu_util_pct,gpu_mem_mb" | Set-Content $Out
while (-not (Test-Path $Stop)) {
  $cpu = (Get-Counter '\Processor(_Total)\% Processor Time' -SampleInterval 1 -MaxSamples 1).CounterSamples[0].CookedValue
  $ws = (Get-Process -Name 'ollama*' -ErrorAction SilentlyContinue | Measure-Object WorkingSet64 -Sum).Sum / 1MB
  $g = (nvidia-smi --query-gpu=utilization.gpu,memory.used --format=csv,noheader,nounits).Split(',')
  "{0},{1:N1},{2:N0},{3},{4}" -f (Get-Date -Format o), $cpu, $ws, $g[0].Trim(), $g[1].Trim() | Add-Content $Out
  Start-Sleep -Seconds 1
}
