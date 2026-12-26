#!/bin/bash
# 时间不够，跳过 T08-2 / T08-4（各需一次 3,351 次请求的 BaoStock 全市场拉取），让链继续到 T07A-4
pkill -f 'c_scenarios[.]py t08_2' || true
pkill -f 'c_scenarios[.]py t08_4' || true
sleep 1
pgrep -af 'c_scenarios' | head -3
echo skip_done
