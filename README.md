# UCAS Schedule ICS — 国科大课表与考试 `.ics` 导出 / 动态日历订阅工具

将中国科学院大学 **SEP 个人工作台课表** 与 **选课系统（`jwxk`）期末考试安排** 转换为标准 RFC 5545 `.ics` 日历，支持 iPhone / iPad / Mac / Android / Outlook / 飞书 / Google 日历导入或实时订阅。

针对**没有服务器的同学**与**有 VPS/NAS 的同学**，本项目提供 **3 种开箱即用方案**，全部**不保存 SEP 账号密码**、**不绕过验证码**，仅使用你在浏览器正常登录后的官方接口数据。

---

## 方案对比：没有服务器也能用！

| 方案 | 需要服务器？ | 支持自动更新日历？ | 包含内容 | 适合人群 |
| :--- | :---: | :---: | :--- | :--- |
| **方案 1：浏览器油猴脚本 / 控制台脚本** | **不需要** | 手动点击重新导出 | 课表 + 考试（油猴版） | 绝大多数同学，**30 秒上手，零环境依赖** |
| **方案 2：GitHub Actions + Pages 免费云订阅** | **不需要** | **是（每 6 小时自动刷新）** | 课表 + 考试 | 想要手机日历自动更新，但不想买服务器 |
| **方案 3：Docker / FastAPI 自部署看板** | 需要 VPS / NAS | **是（每 2 小时自动刷新）** | 课表 + 考试 + 周课表网页 + 调课 Diff + 考试倒计时 | 有自己的服务器/树莓派/NAS 的同学 |

### 核心特性
- **严格 RFC 5545 标准**：内置 `Asia/Shanghai` `VTIMEZONE` 与 75 字节折行，跨平台导入时间零偏差。
- **课表 + 考试合并**：
  - 课程自动带 **课前 20 分钟提醒**；
  - 期末考试自动带 **`📝 [考试]`** 标题、考场地点，以及 **考前 1 天 + 考前 1 小时双重提醒**。
- **调课/换教室追踪**：基于 SEP 按天实际排课接口（`/sepCardData/schedule`），能准确反映临时补课、停课和换教室；自部署版还提供变动 Diff 日志与考试倒计时。
- **零密码存储**：所有模式均基于你已登录的浏览器会话或 Cookie，绝不要求输入或保存 SEP 账号密码。

---

## 方案 1（零服务器最简单）：浏览器一键导出 `.ics`

### 1A. 油猴脚本版（推荐：同时导出课表 + 考试）
1. 在 Chrome / Edge / Firefox 安装浏览器扩展 [Tampermonkey](https://www.tampermonkey.net/) 或 [Violentmonkey](https://violentmonkey.github.io/)。
2. 新建脚本，将本仓库的 [`userscript/ucas-ics-exporter.user.js`](userscript/ucas-ics-exporter.user.js) 完整粘贴进去并保存。
3. 打开并登录国科大 [SEP 个人工作台](https://sep.ucas.ac.cn/sepCard/card)。
4. 点击页面右下角自动出现的 **「📅 导出课表+考试 .ics」** 按钮，等待几秒自动下载 `ucas-schedule-YYYY-MM-DD.ics`。
5. 双击 `.ics` 文件（或发送到手机点开），即可直接导入系统日历！

### 1B. 免插件控制台版（连油猴都不用装）
1. 在浏览器打开并登录 [SEP 个人工作台](https://sep.ucas.ac.cn/sepCard/card)。
2. 按 `F12` 打开开发者工具，切换到 **Console（控制台）**。
3. 复制 [`browser/console-export-ics.js`](browser/console-export-ics.js) 全部内容，粘贴进控制台按回车，即刻下载 `.ics` 课表文件。

---

## 方案 2（零服务器免费自动更新）：GitHub Actions + GitHub Pages

如果你希望手机日历**自动跟随学校调课和新公布的考试时间更新**，但没有自己的服务器，可以直接白嫖 GitHub 免费托管：

1. **Fork 本仓库**到你自己的 GitHub 账号下。
2. 在你的仓库页面进入 **Settings → Pages**，将 **Source** 改为 **`GitHub Actions`**。
3. 获取你的 SEP Cookie（方法见下方「如何获取 SEP Cookie」）。
4. 进入仓库 **Settings → Secrets and variables → Actions → New repository secret**，添加两条 Secret：
   - `SEP_COOKIE`：粘贴你的 SEP Cookie（支持直接粘贴 Chrome/Edge 的 `Copy as cURL`）。
   - `ICS_FILENAME`：填写一个**不易被猜到的随机文件名**（例如 `my-ucas-8f3k9p2a7x.ics`，用于保护你的课表隐私，不要用默认名）。
5. 进入 **Actions → Sync UCAS Schedule ICS to GitHub Pages → Run workflow** 手动触发一次，绿勾完成后，你的免费动态订阅链接就是：
   ```text
   https://<你的GitHub用户名>.github.io/<仓库名>/<你设置的ICS_FILENAME>
   ```
6. 把该链接添加到手机/电脑日历订阅即可！此后 GitHub Actions 会每天自动同步 4 次（每 6 小时）。

> **本地 Python 命令行用法**（也可直接在本机跑脚本导出）：
> ```bash
> pip install requests beautifulsoup4
> python scripts/sync_ucas.py --cookie "JSESSIONID=...; sepuser=..." --out ucas.ics
> ```

---

## 方案 3（有 VPS / NAS）：Docker 一键自部署完整网页版

自部署版包含：**响应式周课表网页、期末考试倒计时、调课/换教室 Diff 历史记录、网页登录（30 天 Cookie 会话）、手动补录临时日程、每 2 小时自动轮询**。

```bash
git clone <your-repo-url> ucas-schedule-ics
cd ucas-schedule-ics
cp .env.example .env
# 编辑 .env 设置你的 AUTH_USER / AUTH_PASSWORD / PUBLIC_BASE
docker compose up -d
```

服务默认监听 `8012` 端口。若配合 **Caddy** 挂载在子路径 `/schedule/` 下，只需放行带随机 Token 的 `.ics` 与推送路由，其余走内置网页登录即可：

```caddy
redir /schedule /schedule/ 301
handle /schedule/cal/* {
    uri strip_prefix /schedule
    reverse_proxy 127.0.0.1:8012
}
handle /schedule/api/push {
    uri strip_prefix /schedule
    reverse_proxy 127.0.0.1:8012
}
handle_path /schedule/* {
    reverse_proxy 127.0.0.1:8012
}
```
*(若挂载在 `/schedule` 子路径下，请在 `.env` 中设置 `URL_PREFIX=/schedule` 与 `PUBLIC_BASE=https://你的域名/schedule`。)*

---

## 各设备如何订阅 `.ics` 动态链接

- **iPhone / iPad**：设置 → 日历 → 账户 → 添加账户 → 其他 → **添加已订阅的日历** → 粘贴 HTTPS 链接。
- **macOS 日历**：菜单栏 `文件 → 新建日历订阅` → 粘贴链接（自部署版也可直接点页面上的 `webcal://` 一键订阅）。
- **Android**：华为/小米系统日历支持直接添加网络日历 URL；原生 Android 推荐使用开源软件 [ICSx⁵](https://icsx5.bitfire.at/) 粘贴链接，刷新间隔设为 1 小时。
- **Windows Outlook / Google 日历 / 飞书日历**：选择「通过 URL 添加/订阅日历」，粘贴链接即可。

---

## 如何获取 SEP Cookie（供方案 2 / 方案 3 使用）

1. 在电脑浏览器登录 [SEP 个人工作台](https://sep.ucas.ac.cn/sepCard/card)。
2. 按 `F12` 打开开发者工具 → 切换到 **Network（网络）** → 按 `F5` 刷新。
3. 在请求列表中点击 `schedule?scheduleDate=...`，右键选择 **Copy → Copy as cURL (bash)** 或 **Copy as cURL (cmd)**（或在 Request Headers 中复制 `Cookie` 整行）。
4. 本项目的清洗器会自动提取其中的 `JSESSIONID` 与 `sepuser`（保留引号）。

---

## 隐私、安全与合规声明

- **请勿公开提交你的 Cookie 或个人 `.ics` 文件**：`.gitignore` 已默认忽略 `.env`、`data/`、`*.db` 和 `*.ics`。
- **关于 GitHub Pages 隐私**：GitHub Pages 站点本质上可通过精确 URL 访问，因此务必在方案 2 中配置长随机字符的 `ICS_FILENAME` 作为私密订阅路径；如对隐私要求更高，建议使用方案 1 本地导出或方案 3 自部署。
- **礼貌请求**：所有脚本内置请求间隔，仅读取你个人已选课表与考试信息，绝不包含任何选课/抢课或绕过验证码功能。
- 本项目与中国科学院大学官方无隶属关系，仅供个人学习与日程管理使用，采用 [MIT License](LICENSE) 开源。
