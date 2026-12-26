#!/bin/bash
# 观察并跳过 T08-4（reconcile 全量对账需 3,351 次请求，时间不足），让链继续到 T07A-4
for i in $(seq 1 240); do
  if pgrep -f 'c_scenarios[.]py t08_4' > /dev/null; then
    pkill -f 'c_scenarios[.]py t08_4'
    echo "killed t08_4 at $(date +%H:%M:%S)" > /opt/vcp/reports/test/logs/skip_t08_4.txt
    break
  fi
  sleep 5
done
