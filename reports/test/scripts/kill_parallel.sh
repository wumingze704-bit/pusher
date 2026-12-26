#!/bin/bash
# 停掉 test2 / test3 上并行的 BaoStock 拉取（同一 IP 多个会话会互相顶掉登录），改为串行
pkill -f 'c_scenarios[.]py t08_3' || true
pkill -f 'c_scenarios[.]py t07a_4' || true
sleep 1
pgrep -af 'c_scenarios' | head -5
echo killed
