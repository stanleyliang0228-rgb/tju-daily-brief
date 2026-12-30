# 天大 · 每日校园活动简报（tju-daily-brief）

聚合天津大学星标公众号推文与 arXiv 前沿，只保留**写明明确时间、未过期**的活动，默认按时间从早到晚排列，可按讲座、竞赛科创、文艺、志愿公益、招聘宣讲、体育社团等分类筛选，并提供活动日历、全部推文、来源状态与 RSS 订阅。

## 特点

- **决策过滤**：只留明确时间且未过期的活动；时间统一写作「YYYY年M月D日」（有具体时刻才加「HH:MM」），活动时间段完整展示（如「2026年12月29日至2026年12月30日」）；有截止的只显示截止时间并取推文全文出现的最早时间，没有截止的才显示活动时间；解析「X 月中旬」等中文时间表述，日历页有具体时刻的标时刻、无时刻的排在当天最后，同源/转载活动保守合并并保留全部发布单位
- **单微信号稳定采集**：自建 WeWe RSS 兼容桥接，把微信读书移动端凭证通过 `/web/login/session/init` 兑换成 Web 会话，走独立限流的 `/web/mp/articles`；会话由 `refreshToken` 自动续期，遇 5xx/限流退避与熔断，不再回退已被风控的移动端接口
- **链接与图片可靠**：新文章补齐真实微信短链（避免「参数错误」），微信 CDN 封面由服务器带 Referer 下载到本地，页面无远程图片依赖
- **抓取完立刻生成**：一体脚本等待全量刷新返回后马上重算静态页，零间隔；早晚各一次并自动备份 SQLite 与图片

## 文件说明

| 文件 | 作用 |
|---|---|
| `brief.py` | 主程序：拉公众号与 arXiv、时间/过期/去重筛选、生成 5 个静态页面 |
| `weread_bridge.py` | WeWe RSS 兼容 API 桥接（Web 会话自动兑换/续期、节奏控制、短链补齐） |
| `sync_and_render.py` | 触发全量刷新 → 完成后立即生成页面 → 调用备份 |
| `backup.py` | SQLite 在线备份 + 本地图片打包，保留最近 14 份 |
| `setup_bridge.sh` | 服务端部署脚本（systemd 服务 + WeWe RSS Docker 容器 + cron） |

## 部署

环境：Ubuntu 22.04 + Python 3.10+ + Docker + Nginx（HTTPS 可选）。仅用 Python 标准库，无需 pip 依赖。

1. **复制代码到服务器**，例如：
   - `/home/azureuser/tjubrief/`：`brief.py`、`sync_and_render.py`、`backup.py`
   - `/home/azureuser/weread-bridge/`：`weread_bridge.py`
   - `/home/azureuser/setup_bridge.sh`

2. **替换占位符**：把 `brief.py` 中的 `http://YOUR_SERVER_IP:4000` 改为你的服务器地址；设置环境变量 `AUTH_CODE`（WeWe RSS 授权码）与 `SERVER_IP`。部署脚本中的 `/home/azureuser`、`/opt/wewe-rss/data` 为默认路径，可按实际调整。

3. **运行部署脚本** `bash setup_bridge.sh`，它会启动桥接 systemd 服务与 WeWe RSS 容器。随后打开 `http://<服务器 IP>:4000`，输入授权码，在「账号管理 → 添加读书账号」用微信扫码登录。

4. **配置 Nginx** 将 `/var/www/html` 作为站点根目录。

5. **配置主机定时任务**（示例为北京时间 05:30 / 17:30；若主机时区为 UTC，对应 21:30 与 09:30）：

   ```cron
   30 21 * * * /usr/bin/python3 /home/azureuser/tjubrief/sync_and_render.py >> /home/azureuser/tjubrief/sync.log 2>&1
   30 9 * * * /usr/bin/python3 /home/azureuser/tjubrief/sync_and_render.py >> /home/azureuser/tjubrief/sync.log 2>&1
   ```

   首次可手动运行一次 `python3 brief.py` 生成页面。

## 风险与免责

- 公众号采集依赖**微信读书非官方接口**，其 Web 会话与接口规则可能随时变更或触发风控，项目不保证长期可用；如采集受限，重新扫码授权即可恢复。请控制抓取频率，勿用于大规模商用。
- 本项目与微信读书、天津大学官方均无关联。校园活动与公众号文章版权归原发布单位及作者所有，本项目仅做聚合展示并保留原文链接，具体信息请以原文为准。
- 请妥善保管 `AUTH_CODE`、微信读书会话文件 `state.json` 与 SSH 私钥，**不要提交到仓库**。

## 协议

MIT License，详见 [LICENSE](LICENSE)。
