# 企业微信会话存档云边同步 · WeCom Archive Sync

> 一套可独立部署、即插即用的**企业微信会话存档**云边同步框架：云端负责拉取 / 解密 / 入库 / 媒体缓存，边缘盒子负责落库与**可插拔的问答 / 语音转写处理器**，两者通过带 HMAC 鉴权的 WebSocket 长连接 + HTTP 轮询兜底协同工作。

本仓库是把企业级项目里沉淀的「会话存档云边同步」能力抽离、脱敏、修 bug 后的通用版本，不包含任何业务数据、密钥或甲方代码，可直接用于你自己的项目。

## 功能概览

- **云端拉取**：按 corp 维护 `seq` 游标，定时调用企业微信会话存档 SDK 拉取消息，RSA 解密 `encrypt_random_key` → SDK 解密消息明文 → 入库；媒体文件分片下载并缓存，通过 `/media/{client_id}/{msg_id}` 鉴权下载。
- **云边长连接**：盒子通过 WebSocket 连接云端，首条消息完成 HMAC 鉴权；云端可按 `id` 下发 `query` / `asr_request` / `get_projects`，每个请求使用独立队列，流式回传 `query_chunk` / `query_done`。
- **轮询兜底**：WebSocket 不可用时盒子仍可通过 `after_id` 游标轮询 `/api/{client_id}/raw_messages`，断线不丢消息、重复消息按 `msg_id` 去重。
- **即插即用处理器**：盒子侧问答后端支持 `echo`（演示）、`http`（任意返回 JSON / SSE 的接口，例如 RAGFlow / Dify / 自研 RAG）、`openai`（OpenAI 兼容大模型接口，含 DeepSeek / 通义 / Ollama）；语音转写支持 `none` / `http`。
- **多租户与安全**：注册需 `X-Register-Token`；盒子 HTTP 接口用 `X-Client-Id / X-Timestamp / X-Signature` 做 HMAC-SHA256 鉴权（300s 时间窗）；`/api/public/*` 需 `X-Api-Key`；`/api/admin/*` 需 `X-Admin-Token`；媒体路径做穿越校验；CORS 可配置。
- **运维接口**：企业微信凭据校验（`gettoken`）、客户端列表、手动触发拉取、操作审计。
- **本地可跑**：默认 SQLite，不依赖 MySQL / Redis，克隆后按 README 即可启动；也支持 MySQL。

## 架构

```
                         ┌────────────────────────────── 云端 cloud/app ──────────────────────────────┐
  企业微信会话存档 API ──►│ pull_worker（定时子进程）──► seq_control / raw_messages / media_files (DB)    │
   (libWeWorkFinanceSdk) │        ▲                                                                    │
                         │ scheduler (APScheduler, 60s)                                                │
                         │                                                                             │
                         │ FastAPI: /register  /ws/{client_id}  /api/{client_id}/*  /media/*  /api/public/*  /api/admin/*
                         └───────────────▲───────────────────────────────────────────────▲──────────────┘
                                         │ WebSocket（HMAC auth，查询/ASR/项目列表）        │ HTTP（服务号等内部调用方）
                                         │                                               │
                         ┌───────────────┴──────────── 盒子 box/agent ─────────────────┴──────────────┐
                         │ ws_client（长连接 + 60s 轮询兜底）──► 本地 SQLite（wecom_groups / wecom_messages）│
                         │ dispatch：query → QueryHandler（echo/http/openai，流式 chunk）                │
                         │           asr_request → AsrHandler（none/http）                               │
                         │           get_projects → 本地项目列表                                         │
                         └─────────────────────────────────────────────────────────────────────────────┘
```

更详细的时序与协议说明见 [`docs/architecture.md`](docs/architecture.md)。

## 技术栈

| 层 | 技术 |
|---|---|
| 云端 API | Python 3.10+、FastAPI、Uvicorn、SQLAlchemy 2.x、Pydantic Settings |
| 云端任务 | APScheduler（子进程拉取）、PyCryptodome（RSA PKCS#1 v1.5） |
| 云边通信 | WebSocket（`websockets`）、HTTP 轮询兜底、HMAC-SHA256 |
| 盒子 | Python 3.10+、SQLAlchemy、SQLite、`requests`、`websockets` |
| 存储 | SQLite（默认）/ MySQL 8（可选） |
| 测试 | pytest（23 项：安全、注册、WS 协议、拉取 worker、盒子落库/轮询/处理器） |

## 目录结构

```
wecom-archive-sync/
├── cloud/                     # 云端服务
│   ├── app/
│   │   ├── main.py            # FastAPI 入口：注册 / WS / 公共接口 / 盒子接口 / 媒体
│   │   ├── config.py          # 环境变量配置（无硬编码密钥）
│   │   ├── database.py        # SQLAlchemy 引擎与会话
│   │   ├── models.py          # clients / projects / group_project_map / raw_messages / media_files / seq_control / admin_audit
│   │   ├── security.py        # HMAC 签名、时间窗、常量时间比较
│   │   ├── wecom_sdk.py       # 会话存档 C SDK 的 ctypes 封装
│   │   ├── pull_worker.py     # 拉取、RSA 解密、入库、媒体下载
│   │   ├── scheduler.py       # 定时调度（子进程执行 pull_worker）
│   │   ├── connection_manager.py  # WS 连接与 per-query 队列
│   │   └── admin.py           # 运维接口（凭据校验 / 客户端列表 / 手动拉取）
│   ├── requirements.txt
│   └── Dockerfile
├── box/                       # 边缘盒子
│   ├── agent/
│   │   ├── main.py            # 入口：注册 → 启动 WS + 轮询线程
│   │   ├── ws_client.py       # 运行时、消息落库、WS 循环、轮询
│   │   ├── handlers.py        # 可插拔 QueryHandler / AsrHandler
│   │   ├── sdk.py             # 会话存档 SDK 封装（盒子侧）
│   │   ├── store.py           # 本地群聊 / 消息存储
│   │   ├── device_id.py       # 无 sudo 的稳定设备 ID
│   │   ├── models.py / database.py / config.py
│   ├── requirements.txt
│   └── Dockerfile
├── docs/architecture.md       # 时序、协议、数据模型
├── tests/                     # pytest 测试
├── .env.example               # 全部环境变量示例（云端 + 盒子）
└── README.md
```

## 快速开始

### 0. 准备

- Python 3.10+
- 企业微信会话存档的 `corpid`、`secret`、SDK 动态库（`libWeWorkFinanceSdk_C.so`，Linux）与 RSA 私钥文件
- 若只体验流程，**不需要**企业微信 SDK 也能跑测试（测试用假 SDK）；运行完整云端拉取才需要真实 SDK 与私钥

### 1. 安装依赖

```bash
python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows PowerShell
# .venv\Scripts\Activate.ps1

pip install -r cloud/requirements.txt -r box/requirements.txt
pip install pytest   # 仅运行测试需要
```

### 2. 配置环境变量

```bash
cp .env.example .env
```

至少修改：

| 变量 | 说明 |
|---|---|
| `REGISTER_TOKEN` | 盒子注册共享密钥（必填，随机长字符串） |
| `PUBLIC_API_KEY` | 内部调用方访问 `/api/public/*` 的 `X-Api-Key` |
| `ADMIN_TOKEN` | 运维接口 `/api/admin/*` 的 `X-Admin-Token` |
| `SDK_PATH` | 会话存档 SDK `.so` 路径 |
| `PRIVATE_KEY_PATH` | 会话存档 RSA 私钥路径 |
| `CORP_ID` / `SECRET` | 盒子注册用的企业微信 corp_id / 会话存档 secret（盒子侧配置，见 `.env.example` 底部） |

> 云端与盒子默认都读取仓库根目录的 `.env`；也可用 `ENV_FILE=/path/to/.env` 分别指定。

### 3. 启动云端

```bash
cd cloud
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或：python -m uvicorn app.main:app --app-dir cloud --host 0.0.0.0 --port 8000
```

启动后：

- `GET http://127.0.0.1:8000/healthz` → `{"ok": true, ...}`
- 默认每 60s 触发一次 `python -m app.pull_worker`；设置 `SCHEDULER_ENABLED=false` 可关闭定时拉取（仍可手动触发或调用 `/api/admin/pull`）

### 4. 启动盒子

```bash
cd box
python -m agent
```

首次启动会：

1. 读取 `BOX_CLIENT_INFO_PATH`（默认 `./box_data/client_info.json`），不存在则用硬件指纹生成设备 ID，调用 `POST /register`（带 `X-Register-Token`）获取 `client_id` 与 `auth_key` 并保存；
2. 建立 WebSocket 长连接 `/ws/{client_id}` 并发送 `auth`；
3. 启动 60s 一次的 HTTP 轮询兜底线程。

### 5. 体验问答链路（echo 处理器）

```bash
# 1) 用管理员令牌触发一次拉取（或等待定时任务）
curl -X POST http://127.0.0.1:8000/api/admin/pull -H "X-Admin-Token: <ADMIN_TOKEN>"

# 2) 非流式提问
curl -X POST http://127.0.0.1:8000/api/public/query \
  -H "Content-Type: application/json" -H "X-Api-Key: <PUBLIC_API_KEY>" \
  -d '{"client_id":"<client_id>","project_name":"demo","question":"你好"}'

# 3) 流式提问（SSE：data: {"event":"chunk","content":"..."} / {"event":"done","full_answer":"..."}）
curl -N -X POST http://127.0.0.1:8000/api/public/query_stream \
  -H "Content-Type: application/json" -H "X-Api-Key: <PUBLIC_API_KEY>" \
  -d '{"client_id":"<client_id>","project_name":"demo","question":"你好"}'
```

## 接入企业微信会话存档

1. 企业微信管理后台 → 管理工具 → **会话内容存档**，开启并配置可见范围，获取该应用的 `corpid` 与 `secret`。
2. 下载对应平台（Linux x86_64）的 SDK 动态库 `libWeWorkFinanceSdk_C.so`，放到 `SDK_PATH`。
3. 生成 RSA 密钥对：公钥上传到企业微信后台，私钥放到云端 `PRIVATE_KEY_PATH`（权限 600）。
4. 把 `corpid` / `secret` 填到 `.env` 的 `CORP_ID` / `SECRET`（盒子注册用；云端拉取使用 `clients` 表里保存的 corp 凭据）。
5. 在云端通过 `POST /api/{client_id}/projects` 创建项目，`POST /api/{client_id}/groups/bind` 将群聊 `chat_id` 绑定到项目；之后该群的消息会带上 `project_id`。

> 注意：会话存档属于合规敏感能力，请在获得企业授权、告知员工并符合当地法律法规的前提下使用。

## 即插即用：接入你自己的问答 / 语音后端

盒子侧只需改 `.env` 中的处理器类型，不用动一行云端代码：

### HTTP 问答后端（RAGFlow / Dify / 自研 RAG）

```dotenv
BOX_QUERY_HANDLER=http
BOX_QUERY_HTTP_URL=http://127.0.0.1:9000/ask
BOX_QUERY_HTTP_TOKEN=optional-bearer-token
```

盒子会 `POST {"project_name": "...", "question": "..."}`：

- 若响应是 `application/json`：读取 `answer` / `content` / `text` 字段；
- 若响应是 `text/event-stream`：逐行读取 `data: {...}`，取 `content` / `delta` / `answer` / `text` 字段，`data: [DONE]` 结束。

### OpenAI 兼容大模型

```dotenv
BOX_QUERY_HANDLER=openai
BOX_QUERY_OPENAI_BASE_URL=https://api.deepseek.com/v1
BOX_QUERY_OPENAI_API_KEY=sk-...
BOX_QUERY_OPENAI_MODEL=deepseek-chat
```

### 语音转写

```dotenv
BOX_ASR_HANDLER=http
BOX_ASR_HTTP_URL=http://127.0.0.1:9100/transcribe
BOX_ASR_HTTP_TOKEN=optional-bearer-token
```

`POST {"audio": "<base64>", "format": "wav"}` → 返回 `{"text": "..."}`。

### 自定义处理器

实现协议后传给 `BoxRuntime` 即可：

```python
class QueryHandler(Protocol):
    def stream(self, project_name: str, question: str) -> Iterator[str]: ...

class AsrHandler(Protocol):
    def transcribe(self, audio_bytes: bytes, audio_format: str = "wav") -> str: ...
```

## 接口一览（云端）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `/healthz` | 无 | 健康检查 |
| POST | `/register` | `X-Register-Token` | 盒子注册 / 凭据迁移（同 corp 需相同 secret） |
| WS | `/ws/{client_id}` | 首条 `auth` 消息 HMAC | 盒子长连接 |
| GET | `/api/public/projects?client_id=` | `X-Api-Key` | 返回 `{connected, projects}`（离线时 `connected=false`） |
| GET | `/api/public/client_lookup` | `X-Api-Key` | 按 client_id / box_uuid / corp_id 查盒子 |
| POST | `/api/public/query` | `X-Api-Key` | 非流式问答 |
| POST | `/api/public/query_stream` | `X-Api-Key` | SSE 流式问答 |
| POST | `/api/public/transcribe` | `X-Api-Key` | 语音转写 |
| GET | `/api/clients` | HMAC | 仅返回当前 client 自身 |
| POST/GET | `/api/{client_id}/projects` | HMAC | 新增/列出项目 |
| POST | `/api/{client_id}/groups/bind` | HMAC | 群聊绑定项目（项目不存在 404） |
| GET | `/api/{client_id}/groups` | HMAC | 群绑定列表 |
| GET | `/api/{client_id}/messages` | HMAC | 按项目 / 群查消息（limit ≤ 1000） |
| GET | `/api/{client_id}/raw_messages` | HMAC | 盒子轮询：`after_id` + `limit`（≤ 500） |
| GET | `/api/{client_id}/messages_since?seq=` | HMAC | 按 seq 拉取（升序） |
| GET | `/api/{client_id}/cloud_seq` | HMAC | 云端当前 seq |
| GET | `/media/{client_id}/{msg_id}` | HMAC | 媒体下载（校验路径在 `MEDIA_DIR` 内） |
| POST/GET | `/api/admin/verify`、`/api/admin/clients`、`/api/admin/pull` | `X-Admin-Token` | 凭据校验 / 客户端列表 / 手动拉取 |

### HMAC 签名规则

```
HTTP:  string_to_sign = f"{METHOD}|{path}|{query}|{timestamp}"
       signature      = HMAC_SHA256(auth_key, string_to_sign).hexdigest()
       请求头：X-Client-Id / X-Timestamp / X-Signature（时间窗 ±300s）
WS:    signature      = HMAC_SHA256(auth_key, f"{client_id}{timestamp}").hexdigest()
       {"type":"auth","client_id":...,"timestamp":...,"signature":...}
```

### 盒子侧 WebSocket 消息

云端 → 盒子：`query {id, project_name, question}`、`asr_request {id, audio, format}`、`get_projects {id}`、`ping`、`auth_ok`。
盒子 → 云端：`auth`、`query_chunk {id, content}`、`query_done {id, answer?}`、`query_response {id, answer, error?}`、`asr_response {id, success, text/error}`、`projects_response {id, projects}`、`pong`。

## 安全设计（相对原始内部版本的修复）

| 原始问题 | 本仓库做法 |
|---|---|
| `/register` 无鉴权，且知道 corp_id 就能拿回已有 `auth_key` | 必须携带 `X-Register-Token`；重复注册需 secret 匹配（常量时间比较） |
| WS 只校验 client 存在，`auth` 失败才断开 | 连接后先等 `auth`，验 HMAC + 时间窗（±300s），失败立即关闭（4003） |
| `/api/public/*` 无鉴权 | 统一 `X-Api-Key` |
| `/api/clients` 任一 client 可列全部 | 只返回当前认证 client 自身；全量列表仅在 `/api/admin/clients` |
| 媒体下载路径拼接无校验 | 按 `MediaFile` 记录查库 + `resolve()` 校验必须在 `MEDIA_DIR` 下 |
| CORS `*` + credentials | 可配置来源；`*` 时不带 credentials |
| 所有查询共享 Event / 结果字典，并发互相覆盖 | 每个查询独立 `asyncio.Queue` + `query_id`，并校验回包来自同一 client |
| `group_project_map` 以 `chat_id` 为主键，多租户串数据 | 复合唯一 `(client_id, chat_id)` |
| 拉取 worker 硬编码数据库密码、异常不回滚、不用 `next_seq` | 全走环境变量 + ORM；异常 `rollback`；`seq` 取 `max(current, next_seq, seqs)`，无前进时兜底 `+len(messages)`；单条消息 savepoint |
| 媒体目录未创建导致下载失败 | 下载前 `mkdir(parents=True)` |
| 盒子 `get_or_create_group` 新建分支返回 None | 修复为返回新建的群对象 |
| 盒子只处理 `message` / `ping`，查询 / ASR / 项目列表链路缺失 | 补全 `query` / `asr_request` / `get_projects` 及流式回包 |
| 设备 ID 依赖 `sudo dmidecode/nvme/hdparm` | 纯读取 `/etc/machine-id`、DMI、MAC 等，无 sudo、无 shell |
| 轮询无游标、重复拉取 | `after_id` 游标 + 本地 `msg_id` 去重 |
| 配置文件硬编码密钥 / 内网 IP / 证书 | 全部移除，改为环境变量或占位符；仓库内不含任何真实密钥、`.env`、`.pem`、媒体文件 |

## 运行测试

```bash
pytest -q
```

测试不依赖真实企业微信 SDK：`tests/test_pull_worker.py` 使用 `FakeSDK` 模拟拉取 / 解密 / 媒体分片，`tests/test_cloud_ws.py` 用 TestClient 的 WebSocket 扮演盒子完成端到端协议测试。

## 已知限制

- 会话存档 SDK 仅提供 Linux x86_64 动态库，云端拉取 worker 需在 Linux 上运行（API 本身跨平台）。
- 企业微信的媒体下载接口 `GetMediaData` 的 ctypes 签名按官方 C 头文件实现，**未在真实 corp 上联调**；如你的 SDK 版本参数顺序不同，请对照 `WeWorkFinanceSdk_C.h` 调整 `cloud/app/wecom_sdk.py` / `box/agent/sdk.py`。
- 本仓库只负责“同步 + 路由 + 可插拔问答”，不包含前端管理界面；消息检索 / 导出可直接调用表格接口。
- 多盒子场景：`clients.corp_id` 唯一，一个 corp 对应一个盒子；如需一 corp 多盒子可自行把唯一约束调整为 `(corp_id, client_id)`。

## 许可证

MIT，见 [`LICENSE`](LICENSE)。
