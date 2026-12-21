# wecom-archive-sync · 企业微信会话存档云边同步

> 云端拉取 + 边缘盒子解密入库的可迁移框架：把企业微信「会话内容存档」变成可检索、可下载、可对接任何问答后端的数据资产。

企业微信官方只提供 C 版 SDK（`libWeWorkFinanceSdk_C.so`）负责拉取与解密，没有现成的「多企业 / 多盒子 / 落库 / 归档 / 对外查询」链路。本仓库把这套链路拆成两个可独立部署的进程：

- **cloud（云端）**：按企业拉取会话存档 → 解密 → 落库 → 下载媒体；对盒子提供 WebSocket 长连接（下发查询 / 语音识别 / 项目列表），对外提供带 API Key 的 SSE 查询接口与归档查询接口。
- **box（边缘盒子）**：装在客户内网的 Linux 小主机上，连云端 WebSocket，负责把云端下发的查询交给「可插拔的问答后端」，并把本地缓存的消息与媒体落盘。

两端的问答后端、ASR 后端都是**接口 + 环境变量切换**的，默认 `echo` 处理器开箱即可跑通全链路，接入真实 RAG / 大模型只需换一个环境变量。

## 功能概览

- 企业微信会话存档拉取（`GetChatData` → RSA 私钥解 `encrypt_random_key` → `DecryptData`）与 seq 游标持久化
- 媒体文件分片下载（`GetMediaData`）与本地归档、HTTP 下载
- 多租户：一个云端实例管理多个企业（`corp_id`）/ 多个盒子（`client_id`）
- 云端 ↔ 盒子 WebSocket：认证、心跳、查询流式回传、ASR 结果回传、项目列表同步
- 可插拔问答后端：`echo`（演示）/ `http`（任意 HTTP/SSE 接口）/ `openai`（OpenAI 兼容 Chat Completions）
- 可插拔 ASR 后端：`none` / `http`
- 对外 API：`/api/public/query_stream`（SSE）、`/api/public/query`、`/api/public/transcribe`、`/api/public/projects`、`/api/public/client_lookup`
- 管理 API：`/api/admin/verify`（校验企微凭据）、`/api/admin/clients`、`/api/admin/pull`（手动触发拉取）
- 安全：HMAC-SHA256 请求签名、WebSocket 认证、静态 Token、路径穿越校验、CORS 白名单

## 技术栈

| 层 | 技术 |
|---|---|
| 云端服务 | Python 3.10+、FastAPI、uvicorn、SQLAlchemy 2.x、APScheduler |
| 边缘盒子 | Python 3.10+、websockets、SQLAlchemy 2.x、httpx |
| 存储 | 默认 SQLite（零依赖），可切 MySQL / PostgreSQL（仅改 `DATABASE_URL`） |
| 企业微信 SDK | `libWeWorkFinanceSdk_C.so`（官方 C SDK，ctypes 封装） |
| 加密 | pycryptodome（RSA PKCS#1 v1.5）、hmac/sha256（标准库） |

## 目录结构

```
wecom-archive-sync/
├── cloud/                       # 云端服务
│   ├── app/
│   │   ├── main.py              # FastAPI 入口：注册、WS、对外/管理/归档 API
│   │   ├── config.py            # 环境变量配置
│   │   ├── database.py          # SQLAlchemy engine / session
│   │   ├── models.py            # Client / Project / Group / RawMessage / SeqControl / MediaFile
│   │   ├── security.py          # HMAC 签名、静态 Token、常量时间比较
│   │   ├── wecom_sdk.py         # 官方 C SDK 的 ctypes 封装
│   │   ├── connection_manager.py# 在线盒子连接、查询会话、ASR / 项目列表 future
│   │   ├── pull_worker.py       # 拉取 → 解密 → 入库 → 下载媒体
│   │   ├── scheduler.py         # 定时触发 pull_worker
│   │   └── admin.py             # 管理 API
│   ├── requirements.txt
│   └── Dockerfile
├── box/                         # 边缘盒子
│   ├── agent/
│   │   ├── main.py              # 入口：建表 → 注册 → 启动 WS + 轮询兜底
│   │   ├── config.py
│   │   ├── database.py / models.py / store.py
│   │   ├── sdk.py               # C SDK 封装 + RSA 私钥解密
│   │   ├── device_id.py         # 无 sudo 设备指纹
│   │   ├── handlers.py          # QueryHandler / AsrHandler（echo / http / openai）
│   │   └── ws_client.py         # WS 客户端 + 消息处理 + 轮询兜底
│   ├── requirements.txt
│   └── Dockerfile
├── docs/architecture.md         # 架构、协议、数据流
├── tests/                       # pytest（云端 + 盒子）
└── .env.example
```

## 快速开始（本地演示，不需要真实企业微信）

```bash
python -m venv .venv
. .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r cloud/requirements.txt -r box/requirements.txt -r requirements-dev.txt

cp .env.example .env          # 按需改 REGISTER_TOKEN / PUBLIC_API_KEY / ADMIN_TOKEN
```

启动云端（在 `cloud/` 目录下）：

```bash
cd cloud
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

启动盒子（在 `box/` 目录下，另开一个终端）：

```bash
cd box
BOX_QUERY_HANDLER=echo python -m agent.main
```

没有真实 SDK 时，云端拉取会报「SDK 不可用」但**不影响**注册、WebSocket、查询流式链路。要联调真实企业微信，把官方 `libWeWorkFinanceSdk_C.so` 放到 `SDK_PATH`，并配置 `CORP_ID` / `SECRET` / `PRIVATE_KEY_PATH`（企微后台「会话内容存档」生成的 RSA 私钥）。

## 配置

完整变量见 [`.env.example`](.env.example)。云端与盒子读取同一份环境变量（`pydantic-settings`，大小写不敏感）。

### 云端关键变量

| 变量 | 说明 | 默认 |
|---|---|---|
| `DATABASE_URL` | 云端数据库 | `sqlite:///./data/wecom_cloud.db` |
| `CLOUD_HOST` / `CLOUD_PORT` | 监听地址 | `0.0.0.0` / `8000` |
| `CLOUD_PUBLIC_URL` | 对外地址（拼接 `media_url`） | `http://127.0.0.1:8000` |
| `MEDIA_DIR` | 媒体归档目录 | `./data/media` |
| `SDK_PATH` | `libWeWorkFinanceSdk_C.so` 路径 | `/opt/WeWorkFinanceSdk/libWeWorkFinanceSdk_C.so` |
| `PRIVATE_KEY_PATH` | 企微会话存档 RSA 私钥 | `/opt/wecom_cloud/private_key.pem` |
| `REGISTER_TOKEN` | 盒子注册所需 Token（`X-Register-Token`） | 空 = 拒绝注册 |
| `PUBLIC_API_KEY` | 对外 API Key（`X-Api-Key`） | 空 = 拒绝 |
| `ADMIN_TOKEN` | 管理 API Token（`X-Admin-Token`） | 空 = 拒绝 |
| `SCHEDULER_ENABLED` | 是否启用定时拉取 | `true` |
| `PULL_INTERVAL_SECONDS` | 拉取间隔（最小 10 秒） | `60` |
| `PULL_BATCH_SIZE` | 每次拉取条数 | `100` |
| `CORS_ORIGINS` | 允许的来源，逗号分隔 | `*` |

### 盒子关键变量

| 变量 | 说明 | 默认 |
|---|---|---|
| `CLOUD_HTTP_URL` | 云端 HTTP 地址 | `http://127.0.0.1:8000` |
| `CLOUD_WS_URL` | 云端 WS 地址（留空自动由 HTTP 推导） | 空 |
| `REGISTER_TOKEN` | 与云端一致 | 空 |
| `CORP_ID` / `SECRET` | 企业微信企业 ID / 会话存档 Secret | 空 |
| `PRIVATE_KEY_PATH` | RSA 私钥路径 | `./private_key.pem` |
| `SDK_PATH` | 本地 SDK 路径 | `/opt/WeWorkFinanceSdk/libWeWorkFinanceSdk_C.so` |
| `BOX_DATABASE_URL` | 盒子本地库 | `sqlite:///./data/box.db` |
| `BOX_MEDIA_DIR` | 媒体下载目录 | `./data/downloads` |
| `BOX_CLIENT_INFO_PATH` | 设备凭证文件（首次注册后写入） | `./data/client_info.json` |
| `BOX_POLL_INTERVAL_SECONDS` | 轮询兜底间隔 | `60` |
| `BOX_QUERY_HANDLER` | `echo` / `http` / `openai` | `echo` |
| `BOX_QUERY_HTTP_URL` / `BOX_QUERY_HTTP_TOKEN` | `http` 处理器地址与 Bearer Token | 空 |
| `BOX_QUERY_OPENAI_BASE_URL` / `..._API_KEY` / `..._MODEL` | `openai` 处理器 | 空 |
| `BOX_ASR_HANDLER` | `none` / `http` | `none` |
| `BOX_ASR_HTTP_URL` / `BOX_ASR_HTTP_TOKEN` | ASR 服务地址与 Token | 空 |
| `BOX_PROJECTS` | 本盒子对外声明的项目列表，`id:name` 逗号分隔 | 空 |

## 运行

### 本地（开发 / 演示）

```bash
# 云端
cd cloud && uvicorn app.main:app --port 8000
# 盒子
cd box && python -m agent.main
```

### 云端：Docker / systemd

```bash
docker build -t wecom-cloud ./cloud
docker run -d --name wecom-cloud -p 8000:8000 \
  -e DATABASE_URL=sqlite:////data/wecom_cloud.db \
  -e REGISTER_TOKEN=... -e PUBLIC_API_KEY=... -e ADMIN_TOKEN=... \
  -v wecom-data:/data -v /opt/WeWorkFinanceSdk:/opt/WeWorkFinanceSdk:ro \
  wecom-cloud
```

systemd 示例（`/etc/systemd/system/wecom-cloud.service`）：

```ini
[Unit]
Description=WeCom Archive Sync Cloud
After=network.target

[Service]
WorkingDirectory=/opt/wecom-archive-sync/cloud
EnvironmentFile=/opt/wecom-archive-sync/.env
ExecStart=/opt/wecom-archive-sync/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

### 盒子：systemd

```ini
[Unit]
Description=WeCom Archive Sync Box
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/wecom-archive-sync/box
EnvironmentFile=/opt/wecom-archive-sync/.env
ExecStart=/opt/wecom-archive-sync/.venv/bin/python -m agent.main
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

## API 一览

所有 `/api/public/*` 需 `X-Api-Key: <PUBLIC_API_KEY>`；所有 `/api/admin/*` 需 `X-Admin-Token: <ADMIN_TOKEN>`；`/api/{client_id}/*` 与 `/api/clients` 需盒子签名头 `X-Client-Id` / `X-Timestamp` / `X-Signature`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查 |
| POST | `/register` | 盒子注册（`X-Register-Token`） |
| WS | `/ws/{client_id}` | 盒子长连接（首条消息 `{"type":"auth",...}`） |
| GET | `/api/public/projects?client_id=` | 盒子在线状态与项目列表 |
| GET | `/api/public/client_lookup?client_id=&box_uuid=&corp_id=` | 按设备标识查盒子 |
| POST | `/api/public/query` | 同步查询 |
| POST | `/api/public/query_stream` | SSE 流式查询（`chunk` / `done` / `error`） |
| POST | `/api/public/transcribe` | 音频转写（base64） |
| POST/GET | `/api/{client_id}/projects` | 登记 / 列出项目 |
| POST | `/api/{client_id}/groups/bind` | 群聊绑定项目 |
| GET | `/api/{client_id}/groups` | 群聊列表 |
| GET | `/api/{client_id}/messages` | 消息查询（按项目 / 群 / 数量） |
| GET | `/api/{client_id}/raw_messages?after_id=&limit=` | 盒子增量拉取兜底 |
| GET | `/api/{client_id}/messages_since?seq=` | 按 seq 增量 |
| GET | `/api/{client_id}/cloud_seq` | 云端已拉取 seq |
| GET | `/media/{client_id}/{msg_id}` | 媒体下载（受路径校验保护） |

### 签名规则

- HTTP：`string_to_sign = "{METHOD}|{path}|{query}|{timestamp}"`，`X-Signature = HMAC-SHA256(auth_key, string_to_sign)`（hex），时间窗 ±300 秒。
- WebSocket：`auth.signature = HMAC-SHA256(auth_key, "{client_id}{timestamp}")`，同样 ±300 秒。
- 盒子的 `client_id` / `auth_key` 由云端 `/register` 生成并写入 `client_info.json`；重新注册会返回已有凭证，**不会**在未验证 `secret` 的情况下泄露 `auth_key`。

## 数据与安全

- 仓库**不含**任何真实密钥、私钥、企业 ID、内网 IP、真实聊天记录或媒体文件；`.env.example` 全部为占位值。
- 官方 `libWeWorkFinanceSdk_C.so` 与 `private_key.pem` 属于企业微信资产，**不要提交到仓库**，由部署方自行放到服务器。
- 生产部署务必设置 `REGISTER_TOKEN`、`PUBLIC_API_KEY`、`ADMIN_TOKEN` 为随机长字符串，并把 `CORS_ORIGINS` 收敛到实际前端域名。
- 媒体下载接口会校验解析后的路径必须位于 `MEDIA_DIR` 之内，防止路径穿越。
- 默认配置下 `/api/public/*` 与 `/api/admin/*` 在未设置对应 Token 时直接拒绝（503），不会裸奔。

## 测试

```bash
pip install -r requirements-dev.txt
pytest
```

测试覆盖：HMAC 签名与时间窗、WS 认证、注册鉴权与 `auth_key` 不泄露、路径穿越防护、拉取 worker（模拟 SDK）、查询会话超时 / 断线、盒子 store 与 handler、设备 ID 生成等。

## 许可

MIT
