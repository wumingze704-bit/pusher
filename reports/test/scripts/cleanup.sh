#!/bin/bash
# §8 收尾：把结果打包、与基线对比、删除测试副本
set -e
cd /opt
tar czf /tmp/testout_final.tgz --exclude=data vcp/reports/probe vcp/reports/test vcp/logs/app.log \
  vcp_test/logs/app.log vcp_test/reports/test vcp_test_bt/reports/test vcp_test_bt/reports/bt_* \
  vcp_test_init/reports vcp_test_init/logs 2>/dev/null || true
echo "=== 基线对比 ==="
sha256sum /opt/vcp/data/daily.parquet /opt/vcp/data/state.json /opt/vcp/data/meta.parquet \
  /opt/vcp/data/calendar.parquet /opt/vcp/data/g_base.parquet
echo "--- baseline ---"
cat /opt/vcp/reports/test/baseline/sha256.txt
echo "--- crontab 差异 ---"
crontab -l > /tmp/cron_now.txt
diff /opt/vcp/reports/test/baseline/crontab.txt /tmp/cron_now.txt && echo "crontab 未变更"
echo "--- data 目录 ---"
ls -l /opt/vcp/data
echo "--- state 关键字段 ---"
grep -o '"last_update_date": [0-9]*' /opt/vcp/data/state.json
grep -o '"last_source": "[a-z]*"' /opt/vcp/data/state.json
grep -o '"last_push_date": [0-9]*' /opt/vcp/data/state.json
echo "=== 删除测试副本 ==="
sudo rm -rf /opt/vcp_test /opt/vcp_test_init /opt/vcp_test_bt /opt/vcp_test2 /opt/vcp_test3
ls -d /opt/vcp* || true
echo done
