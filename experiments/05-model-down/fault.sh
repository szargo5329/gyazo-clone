# Container command for the worker while experiment 5 runs (run.sh fills in the time and
# patches it in). The fault ends by itself: timeout stops the worker at FAULT_UNTIL, the
# kubelet restarts the container, and this script then starts the worker normally. Pods
# created after FAULT_UNTIL also start normally. A time more than 600 s ahead is ignored.
FAULT_UNTIL=__FAULT_UNTIL__
left=$((FAULT_UNTIL - $(date +%s)))
if [ "$left" -gt 0 ] && [ "$left" -le 600 ]; then
  echo "exp5: model endpoint overridden for ${left}s"
  export AZURE_OPENAI_ENDPOINT=https://model-down.invalid/
  exec timeout -k 45 "$left" python -m gyazo_worker.worker
fi
echo "exp5: fault expired, starting normally"
exec python -m gyazo_worker.worker
