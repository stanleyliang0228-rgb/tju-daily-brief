#!/bin/bash
# 一键部署：weread-bridge + WeWe RSS 接管官方接口 + 时区/定时修正
set -e
cd ~

echo "=== 1/5 准备桥接服务 ==="
mkdir -p ~/weread-bridge
cp ~/weread_bridge.py ~/weread-bridge/weread_bridge.py
cd ~/weread-bridge

# 已在跑就先停掉
pkill -f 'python3 weread_bridge.py' 2>/dev/null || true
sleep 1

# 生成 systemd 服务，开机自启
cat > /tmp/weread-bridge.service <<'UNIT'
[Unit]
Description=WeRead Bridge for WeWe RSS
After=network.target

[Service]
Type=simple
User=azureuser
WorkingDirectory=/home/azureuser/weread-bridge
Environment=BRIDGE_PORT=4100
Environment=BRIDGE_STATE=/home/azureuser/weread-bridge/state.json
Environment=BRIDGE_WEWE_DB=/opt/wewe-rss/data/wewe-rss.db
# 风控策略：请求随机抖动 + 周期性长暂停 + 限流熔断 + Web 会话自动续期
# 注意：WeWe RSS 的 axios 超时是 15 秒，桥接内的等待会计入调用耗时，
# 所以这里抖动取小值，大间隔交给容器的 UPDATE_DELAY_TIME。
Environment=BRIDGE_JITTER_MIN=1
Environment=BRIDGE_JITTER_MAX=3
Environment=BRIDGE_LONG_PAUSE_EVERY_MIN=8
Environment=BRIDGE_LONG_PAUSE_EVERY_MAX=12
Environment=BRIDGE_LONG_PAUSE_MIN=6
Environment=BRIDGE_LONG_PAUSE_MAX=12
Environment=BRIDGE_CIRCUIT_TTL=1800
Environment=BRIDGE_KEEPALIVE_INTERVAL=1800
# wr_skey 有效期约 1.5 小时，提前 1 小时用 wr_rt 续期
Environment=BRIDGE_WEB_SESSION_TTL=3600
# Web 通道遇到服务端 5xx 时的退避重试次数
Environment=BRIDGE_WEB_RETRY=3
ExecStart=/usr/bin/python3 /home/azureuser/weread-bridge/weread_bridge.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

sudo cp /tmp/weread-bridge.service /etc/systemd/system/weread-bridge.service
sudo systemctl daemon-reload
sudo systemctl enable weread-bridge >/dev/null 2>&1 || true
sudo systemctl restart weread-bridge
sleep 4

echo "=== 2/5 桥接服务自检 ==="
sudo systemctl is-active weread-bridge
curl -s --max-time 10 http://127.0.0.1:4100/health; echo

echo "=== 3/5 重建 WeWe RSS（PLATFORM_URL 指向桥接 + 时区；容器 cron 禁用，由主机一体调度）==="
HOSTIP=$(ip -4 route get 8.8.8.8 | grep -oP "src \K[0-9.]+")
echo "宿主 IP = $HOSTIP"

sudo docker rm -f wewe-rss >/dev/null 2>&1 || true
sudo docker run -d \
  --name wewe-rss \
  --restart unless-stopped \
  --add-host=host.docker.internal:host-gateway \
  -p 4000:4000 \
  -e DATABASE_TYPE=sqlite \
  -e AUTH_CODE=${AUTH_CODE:-CHANGE_ME} \
  -e SERVER_ORIGIN_URL=http://${SERVER_IP:-YOUR_SERVER_IP}:4000 \
  -e PLATFORM_URL=http://${HOSTIP}:4100 \
  -e TZ=Asia/Shanghai \
  -e CRON_EXPRESSION="0 0 31 2 *" \
  -e UPDATE_DELAY_TIME=20 \
  -v /opt/wewe-rss/data:/app/data \
  cooderl/wewe-rss-sqlite:latest >/dev/null

sleep 12
echo "=== 4/5 容器状态 ==="
sudo docker ps --format '{{.Names}} | {{.Status}} | {{.Ports}}'
echo "容器时间（应为北京时间）："
sudo docker exec wewe-rss date

echo "=== 5/5 容器 -> 桥接连通性 ==="
sudo docker exec wewe-rss sh -c "wget -q -O - --timeout=8 http://${HOSTIP}:4100/health 2>/dev/null || echo FAIL"

echo
echo "=== 桥接登录二维码接口自检（应返回 uuid + scanUrl）==="
curl -s --max-time 20 http://127.0.0.1:4100/api/v2/login/platform
echo
echo "=== 容器 PLATFORM_URL ==="
sudo docker exec wewe-rss env | grep -E 'PLATFORM_URL|TZ|CRON_EXPRESSION'
echo
echo "=== 配置主机一体调度（抓取完成立刻生成页面）==="
(crontab -l | grep -v 'brief.py\|sync_and_render.py\|北京时间'; \
 echo '# 北京时间 05:30 = UTC 21:30（主机时区为 UTC）'; \
 echo '30 21 * * * /usr/bin/python3 /home/azureuser/tjubrief/sync_and_render.py >> /home/azureuser/tjubrief/sync.log 2>&1'; \
 echo '# 北京时间 17:30 = UTC 09:30'; \
 echo '30 9 * * * /usr/bin/python3 /home/azureuser/tjubrief/sync_and_render.py >> /home/azureuser/tjubrief/sync.log 2>&1') | crontab -
crontab -l | grep sync_and_render

echo "完成。Web 后台: http://${SERVER_IP:-YOUR_SERVER_IP}:4000  (授权码 ${AUTH_CODE:-CHANGE_ME})"
echo "操作：进入「账号管理」→「添加读书账号」→ 微信扫码确认"
