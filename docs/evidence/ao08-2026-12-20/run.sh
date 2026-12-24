#!/usr/bin/env bash
# Benchmark qwen3.5 on the frozen pilot split only; never the held-out split
S="$1"; cd "$(dirname "$0")/../../.."
declare -A CFG=(
 [A]="--max-tokens 256 --reasoning-effort none --timeout 30"
 [B]="--max-tokens 256 --reasoning-effort none --timeout 120"
 [C]="--max-tokens 512 --reasoning-effort low --timeout 120"
)
for c in A B C; do for r in 1 2 3; do
  powershell -NoProfile -File "$(cygpath -w $S/sample.ps1)" -Out "$(cygpath -w $S/res-$c$r.csv)" -Stop "$(cygpath -w $S/stop-$c$r)" &
  sp=$!; start=$(date +%s)
  uv run python -m triage.evaluate --split pilot --provider openai --model qwen3.5:latest ${CFG[$c]} > "$S/out-$c$r.txt" 2>&1
  echo "wall_s: $(( $(date +%s) - start ))" >> "$S/out-$c$r.txt"
  touch "$S/stop-$c$r"; wait $sp
  echo "$c$r done: $(grep -E 'accuracy|timeouts' $S/out-$c$r.txt | tr '\n' ' ')"
done; done
