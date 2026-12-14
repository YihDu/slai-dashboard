# SLAI SenseCore 算力与多账号运维看板

零第三方依赖（纯 Python 标准库 + 单页 HTML）的 SenseCore（商汤大装置）集群看板，基于 `sco` CLI 实时聚合：

- **可用算力池与实时余量**：H100（`share-cluster` / `computing-cluster-01g-02` / `debug-cluster`）、RTX 5090（`computing-cluster-5090-01g` / `debug-cluster-5090`）、CPU/MIG（`debug-mig-cluster`），区分 **标准资源（Reserved）** 与 **闲时资源（Spot）**。
- **个人配额与任务管理**：查看当前账号全部 ACP 任务与 CCI 容器，在线看日志、Workers、YAML 详情，一键停止/重启/启动。
- **关注成员与全空间监控**：无需队友 AK/SK，填工号即可追踪同 `share-space` 内其他成员的 CCI 与 ACP。
- **Multi-Profile 多账号切换**：本机配置多个 `sco` Profile 后，前端下拉框一键切换不同账号。
- **集群入门与选型手册**：内置零基础概念科普、交互式 SVG 拓扑图、卡型快速选型器与 AFS 存储对照。

---

## 前置条件

只需要你本机能运行 `sco` CLI 且已完成自己账号的 AK/SK 初始化（无需仓库提供任何密钥）：

```bash
# 1. 安装 sco CLI（如未安装）
curl -sSfL https://sco.sensecore.cn/registry/install.sh | bash
export PATH="$HOME/.sco/bin:$PATH"

# 2. 用你自己的 SenseCore AK/SK 初始化（密钥仅保存在你本机 ~/.config/sco/profiles/）
sco init \
  --access-key-id "<你的AccessKeyID>" \
  --access-key-secret "<你的AccessKeySecret>" \
  --region cnsh01 \
  --zone cn-sh-01g \
  --language zh-CN

sco config set core.subscription "<你的SubscriptionID>"
sco config set core.resource_group default
sco doctor
```

> 如果本机开了系统代理导致 `sco` 访问失败，`server.py` 与 `slai_submit.sh` 已自动清除 `http_proxy` / `https_proxy` / `all_proxy` 环境变量，无需额外配置。

---

## 快速启动与部署

### 1. 本地开发启动

```bash
git clone https://github.com/YihDu/slai-dashboard.git
cd slai-dashboard

python3 server.py --host 127.0.0.1 --port 8879
```

浏览器打开 `http://127.0.0.1:8879/` 即可。前端 `index.html` 每次请求都会实时从磁盘读取，**改完 HTML/CSS/JS 直接刷新浏览器即可生效，无需重启 Python**；改完 `server.py` 后重启进程即可。

### 2. 后台常驻 + 外网访问（推荐）

建议加上 `--path-prefix /d/<随机Token>` 防止公网裸奔，并用 `cloudflared` 暴露外网链接：

```bash
TOKEN=$(openssl rand -hex 12)
mkdir -p ~/.local/state/slai-dashboard

# 后台启动 Web 服务（可用 tmux 或 systemd）
tmux -L slai-dashboard new-session -d -s web \
  "python3 $(pwd)/server.py --host 127.0.0.1 --port 8879 --path-prefix /d/${TOKEN} > ~/.local/state/slai-dashboard/web.log 2>&1"

# 启动 Cloudflare Quick Tunnel（无需域名）
tmux -L slai-dashboard new-session -d -s tunnel \
  "cloudflared tunnel --no-autoupdate --protocol http2 --url http://127.0.0.1:8879 > ~/.local/state/slai-dashboard/tunnel.log 2>&1"

# 查看公网访问地址（拼上 /d/${TOKEN}/）
grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' ~/.local/state/slai-dashboard/tunnel.log | tail -n 1
```

> **安全提示**：带 `--path-prefix` 的完整链接具备任务启停权限（调用本机 `sco` 执行 `stop` / `start`），请勿公开泄露。如需面向不可信成员开放，建议在 `server.py` 中禁用或隔离 `POST` 写操作路由。

---

## 多账号配置（可选）

如果团队成员共享配额，在本机追加新的 `sco` Profile 即可，前端左侧下拉框会自动识别：

```bash
sco init --profile friend1 \
  --access-key-id "<队友AK>" \
  --access-key-secret "<队友SK>" \
  --region cnsh01 --zone cn-sh-01g --language zh-CN
sco --profile friend1 config set core.subscription "<SubscriptionID>"
sco --profile friend1 config set core.resource_group default
```

配合 `slai_submit.sh` 可一键指定 Profile、算力池和卡数提交 ACP 任务（会自动探测默认工号与剩余空间最大的 AFS 卷，也可通过 `--owner-uid`、`--afs-vol-id`、`--conda-env`、`--workdir` 覆盖）：

```bash
./slai_submit.sh --profile friend1 --cluster share-cluster --gpus 4 --name exp-1 --cmd "python train.py" --dry-run
```

---

## 项目结构与二次开发指南

整个项目只有 3 个核心文件，结构极其简单：

| 文件 | 职责 | 修改后是否需重启 |
|---|---|---|
| `server.py` | Python `ThreadingHTTPServer` 后端：并发调用 `sco` CLI，解析 JSON/表格输出，提供 `/api/*` 接口；关注成员列表持久化在 `~/.local/state/slai-dashboard/watchlist.json` | 需要重启 `server.py` |
| `index.html` | 单页前端（纯原生 HTML/CSS/JS，无构建步骤），包含总览、我的 ACP、我的 CCI、关注成员与全空间检索、集群入门与选型手册、多账号配置 6 个视图 | 无需重启，刷新页面即生效 |
| `slai_submit.sh` | Multi-Profile ACP 任务提交脚本，封装常用 H100 / 5090 / CPU 规格映射 | 无需重启 |

### 主要后端 API

- `GET /api/overview?profile=<p>&workspace=<w>`：聚合个人配额、6 个算力池状态、AFS 存储、个人 ACP/CCI、全空间运行中 ACP/CCI 及关注成员数据。
- `GET /api/workspace/search?kind=acp|cci&user=<uid>&keyword=<kw>&state=<st>`：全空间按工号/关键词检索。
- `GET /api/acp/<job_id>/logs`、`GET /api/acp/<job_id>/describe`、`POST /api/acp/<job_id>/(stop|start)`
- `GET /api/cci/<app_name>/describe`、`POST /api/cci/<app_name>/(stop|start)`
- `GET / POST /api/watchlist`、`DELETE /api/watchlist/<uid>`

### 环境变量

- `SLAI_WORKSPACE`：默认工作空间（默认 `share-space`）
- `SLAI_CLUSTER` / `SLAI_OWNER_UID` / `SLAI_AFS_VOL_ID` / `SLAI_CONDA_ENV` / `SLAI_WORKDIR` / `SLAI_IMAGE`：`slai_submit.sh` 的默认覆盖项
