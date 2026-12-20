# SLAI SenseCore 算力控制台

零第三方依赖（纯 Python 标准库 + 单页 HTML）的 SenseCore（商汤大装置）集群监控与运维看板，基于本机 `sco` CLI 实时拉取数据。**一套代码同时支持「个人单账号」与「多账号总控」两种用法，且仓库不含任何密钥或个人配置。**

---

## 两种使用模式（自动切换）

| 使用场景 | 适用人群 | 怎么触发 | 界面表现 |
| --- | --- | --- | --- |
| **模式 A：个人单账号** | 组内每位同学只看自己的卡和任务 | 本机只配 1 个 `sco` 账号，或启动时加 `--profile <name>` | 自动隐藏多账号栏、账号筛选器和「账号」列，极简显示个人 4 卡配额与自己的 ACP / CCI |
| **模式 B：多账号总控** | 需要同时管理多个账号配额的负责人 | 本机配置 ≥2 个 `sco` profile，直接默认启动 | 自动开启「全账号算力总控条」、分账号 4 卡槽、RESERVED/SPOT 分布条，以及跨账号日志与启停 |

### 核心功能
- **可用算力池与实时余量**：覆盖 H100（`share-cluster` / `computing-cluster-01g-02` / `debug-cluster`）、RTX 5090（`computing-cluster-5090-01g` / `debug-cluster-5090`）、CPU/MIG（`debug-mig-cluster`），清晰区分 **标准资源（RESERVED）** 与 **闲时资源（SPOT）**。
- **全量 ACP / CCI 管理**：自动合并 `RUNNING` 与 `STARTING` 任务防列表截断；支持按配额类型、状态、关键词快速筛选，在线查看实时日志、Workers、YAML 详情及一键启停。
- **全空间与关注队友**：无需队友密钥，填入工号即可查看同一工作空间（`share-space`）里其他成员的运行中任务。
- **选型手册与拓扑图**：内置概念速览、交互式算力池拓扑图、卡型快速选型器与 AFS 存储余量。

---

## 别人怎么用（3 分钟快速上手）

> 所有密钥只保存在你自己的本机 `~/.config/sco/profiles/`，**不会写入仓库，也不会和别人串号**。

### 第 1 步：配置你自己的 `sco` CLI

如果机器上还没装 `sco` 或未登录自己账号：

```bash
# 1. 安装 sco CLI
curl -sSfL https://sco.sensecore.cn/registry/install.sh | bash
export PATH="$HOME/.sco/bin:$PATH"

# 2. 用你自己的 SenseCore AK/SK 初始化
sco init \
  --access-key-id "<你的AccessKeyID>" \
  --access-key-secret "<你的AccessKeySecret>" \
  --region cnsh01 \
  --zone cn-sh-01g \
  --language zh-CN

sco config set core.subscription "<你的SubscriptionID>"
sco config set core.resource_group default

# 3. 验证连通性
sco doctor
```

> 如果你的机器配置了 HTTP/HTTPS 代理，`server.py` 与 `slai_submit.sh` 会自动清空代理环境变量再调用 `sco`，无需手动 unset。

### 第 2 步：拉取仓库并启动

```bash
git clone https://github.com/YihDu/slai-dashboard.git
cd slai-dashboard

# 直接启动（自动识别本机是单账号还是多账号）
python3 server.py --host 127.0.0.1 --port 8879
```

打开浏览器访问 `http://127.0.0.1:8879/` 即可。

- 如果你是**个人单账号**，直接就是清爽的个人看板；
- 如果本机配了多个账号但只想开一个单账号看板，加上 `--profile` 锁定即可：

```bash
python3 server.py --host 127.0.0.1 --port 8879 --profile default
```

### 第 3 步（可选）：后台常驻 + 外网手机/电脑访问

如果想在服务器后台常驻并通过外网随时看，建议加上 `--path-prefix /d/<随机Token>` 保护路径，再配合 `cloudflared`（无需域名）：

```bash
TOKEN=$(openssl rand -hex 12)
mkdir -p ~/.local/state/slai-dashboard

# 后台启动看板服务
tmux -L slai-dashboard new-session -d -s web \
  "python3 $(pwd)/server.py --host 127.0.0.1 --port 8879 --path-prefix /d/${TOKEN} > ~/.local/state/slai-dashboard/web.log 2>&1"

# 启动外网隧道
tmux -L slai-dashboard new-session -d -s tunnel \
  "cloudflared tunnel --no-autoupdate --protocol http2 --url http://127.0.0.1:8879 > ~/.local/state/slai-dashboard/tunnel.log 2>&1"

# 查看公网基础域名（访问时在末尾拼上 /d/${TOKEN}/）
grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' ~/.local/state/slai-dashboard/tunnel.log | tail -n 1
```

> **安全提醒**：带 Token 的公网链接拥有本机 `sco` 的任务启停权限（可点击停止/重启任务），**请仅自己保存，不要直接发到公开群里**。组内其他同学直接按上面步骤在自己机器启动即可，互不干扰。

---

## 多账号配置（仅需要管理多个账号时使用）

如果组里有人共享算力配额给你统一调度，在本机追加新的 `sco` Profile 后重启或刷新页面，看板会自动切换为 **多账号总控模式**：

```bash
sco init --profile teammate1 \
  --access-key-id "<队友AK>" \
  --access-key-secret "<队友SK>" \
  --region cnsh01 --zone cn-sh-01g --language zh-CN
sco --profile teammate1 config set core.subscription "<SubscriptionID>"
sco --profile teammate1 config set core.resource_group default
```

配合仓库自带的 `slai_submit.sh` 可以直接用指定账号提交 ACP 任务并挂载共享 AFS 存储：

```bash
./slai_submit.sh --profile teammate1 --cluster share-cluster --gpus 4 --name exp-1 --cmd "python train.py" --dry-run
```

---

## 日常升级与维护

看板更新后，所有人只需要在各自目录下拉取最新代码即可（不会影响本机密钥和关注列表）：

```bash
cd slai-dashboard
git pull origin main
```

- 如果只更新了 `index.html`：浏览器直接刷新即生效，无需重启；
- 如果更新了 `server.py`：重启 `web` 进程即可（`tmux` 场景下只需重启 `web` 会话，不用重启 `tunnel`，公网链接不变）。

---

## 常见问题

1. **任务状态一直是 `STARTING` 是怎么回事？**
   - `STARTING` 表示任务已进入调度队列，正在等 GPU 资源或拉取容器镜像。
   - 对 **SPOT 闲时任务**：当算力池暂时没有空闲卡（或被抢占后正在自动重试）时会停在 `STARTING`，**排队期间不扣配额、不计卡时**；一旦有空卡释放会自动转为 `RUNNING` 继续跑。
2. **为什么看不到某个老任务？**
   - `server.py` 会并发拉取最近 60 条记录并强制合并全部 `RUNNING` 与 `STARTING` 任务，因此运行中/排队中的长任务永远不会被历史记录截断。
3. **关注成员列表存在哪里？**
   - 保存在本机 `~/.local/state/slai-dashboard/watchlist.json`，不在 Git 仓库中。

---

## 项目结构与接口速查

| 文件 | 职责 | 修改后是否需重启 |
| --- | --- | --- |
| `server.py` | Python `ThreadingHTTPServer` 后端：并发调用 `sco` CLI，汇总单/多账号数据并提供 `/api/*` | 需要重启 `server.py` |
| `index.html` | 单页前端（纯原生 HTML/CSS/JS，无构建步骤），自动适配单账号 / 多账号视图 | 无需重启，刷新即生效 |
| `slai_submit.sh` | Multi-Profile ACP 提交脚本，封装常用 H100 / RTX 5090 / CPU 规格与 AFS 挂载 | 无需重启 |

### 主要 API
- `GET /api/overview?profile=all|<name>&workspace=<w>`：聚合账号配额、6 个算力池余量、AFS 存储、ACP/CCI、全空间运行状态与关注成员。
- `GET /api/workspace/search?kind=acp|cci&user=<uid>&keyword=<kw>&state=<st>`：全空间实时检索。
- `GET /api/acp/<job_id>/logs?profile=<p>`、`GET /api/acp/<job_id>/describe?profile=<p>`、`POST /api/acp/<job_id>/(stop|start)?profile=<p>`
- `GET /api/cci/<app_name>/describe?profile=<p>`、`POST /api/cci/<app_name>/(stop|start)?profile=<p>`
- `GET / POST /api/watchlist`、`DELETE /api/watchlist/<uid>`
