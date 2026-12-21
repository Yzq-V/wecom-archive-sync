# 架构与时序

## 1. 组件

| 组件 | 位置 | 职责 |
|---|---|---|
| API 服务 | `cloud/app/main.py` | 注册、WebSocket、公共查询接口、盒子管理接口、媒体下载 |
| 连接管理 | `cloud/app/connection_manager.py` | 维护盒子 WebSocket；按 `id` 把查询 / ASR / 项目列表请求与回包配对 |
| 拉取 worker | `cloud/app/pull_worker.py` | 调会话存档 SDK 拉取消息、RSA 解密、入库、下载媒体 |
| 调度器 | `cloud/app/scheduler.py` | APScheduler 每 60s 以子进程运行 `python -m app.pull_worker` |
| 运维接口 | `cloud/app/admin.py` | 凭据校验、客户端列表、手动触发拉取 |
| 盒子运行时 | `box/agent/ws_client.py` | WebSocket 长连接 + HTTP 轮询兜底；消息落库；插件分发 |
| 处理器 | `box/agent/handlers.py` | `QueryHandler`（echo / http / openai）、`AsrHandler`（none / http） |

## 2. 数据模型

- `clients(client_id PK, corp_id UNIQUE, secret, auth_key)`：一个企业微信 corp 对应一个盒子。
- `client_projects(id, client_id, project_id, project_name)`：盒子可绑定的项目。
- `group_project_map(id, client_id, chat_id, project_id)`：群聊 → 项目，唯一键 `(client_id, chat_id)`。
- `raw_messages(id, client_id, corp_id, project_id, msg_id, seq, chat_id, sender, create_time, msgtype, encrypt_random_key, encrypt_chat_msg, plain_text)`：唯一键 `(client_id, msg_id)`。
- `seq_control(corp_id PK, seq)`：每个 corp 的拉取游标。
- `media_files(id, client_id, msg_id, media_type, filename, relative_path, size)`：媒体缓存索引，唯一键 `(client_id, msg_id)`。
- `admin_audit(id, action, client_id, detail)`：运维审计。
- 盒子本地：`wecom_groups(chat_id UNIQUE, project_id, ...)`、`wecom_messages(msg_id UNIQUE, chat_id, sender, msg_type, content, project_id, file_path, raw_data)`。

## 3. 注册与鉴权

```mermaid
sequenceDiagram
    participant B as 盒子
    participant C as 云端
    B->>C: POST /register {corp_id, secret, client_id} + X-Register-Token
    C->>C: 校验 REGISTER_TOKEN；同 corp 校验 secret；生成/复用 auth_key
    C-->>B: {client_id, auth_key, corp_id}
    B->>B: 保存 client_info.json
    B->>C: WS /ws/{client_id}
    B->>C: {"type":"auth","client_id","timestamp","signature":HMAC(auth_key, client_id+ts)}
    C->>C: verify_ws_auth（±300s）
    C-->>B: {"type":"auth_ok"}
```

- HTTP 鉴权：`X-Client-Id` / `X-Timestamp` / `X-Signature`，签名串 `METHOD|path|query|timestamp`。
- 服务号等内部调用方：`X-Api-Key`；运维：`X-Admin-Token`。

## 4. 消息拉取

```mermaid
sequenceDiagram
    participant S as APScheduler
    participant W as pull_worker
    participant WX as 企业微信 SDK
    participant DB as 数据库 / 媒体目录
    S->>W: 子进程 python -m app.pull_worker（每 60s）
    loop 每个 client
        W->>DB: SELECT seq_control FOR UPDATE（游标）
        W->>WX: Init(corp_id, secret) → GetChatData(seq, limit)
        WX-->>W: chatdata[], next_seq
        loop 每条消息
            W->>W: RSA PKCS#1 v1.5 解 encrypt_random_key
            W->>WX: DecryptData(key, encrypt_chat_msg)
            W->>DB: savepoint 写入 raw_messages（chat_id → project_id）
            opt 含 sdkfileid
                W->>WX: GetMediaData 分片 → media_files/{client}/{project}/{msg_id}.{ext}
                W->>DB: 写 media_files
            end
        end
        W->>DB: seq = max(current, next_seq, seqs)；commit
    end
```

失败语义：SDK 初始化 / 拉取异常 → 整体 `rollback`，游标不前进；单条解密失败 → 仍保存密文（`plain_text=""`），不阻塞后续消息。

## 5. 查询 / 语音 / 项目列表

```mermaid
sequenceDiagram
    participant P as 服务号 / 调用方
    participant C as 云端
    participant B as 盒子
    P->>C: POST /api/public/query_stream (X-Api-Key)
    C->>B: WS {"type":"query","id":"q1","project_name":"p","question":"..."}
    loop 流式
        B->>C: {"type":"query_chunk","id":"q1","content":"..."}
        C-->>P: SSE data: {"event":"chunk","content":"..."}
    end
    B->>C: {"type":"query_done","id":"q1","answer":""}
    C-->>P: SSE data: {"event":"done","full_answer":"..."}
```

- 每个查询在云端有独立的 `asyncio.Queue`，`query_id` 隔离并发；回包必须来自同一 `client_id`。
- 盒子未连接 → 立即返回错误事件；90s 无 `query_done` → `Query timeout`；盒子断线 → 挂起查询收到 `Box disconnected`。
- `get_projects`：云端等待 5s，返回盒子声明的项目列表（`BOX_PROJECTS` 或本地群绑定里出现过的 `project_id`）。
- `asr_request`：`audio` 为 base64，盒子按 `BOX_ASR_HANDLER` 转写后回 `asr_response`。

## 6. 轮询兜底

盒子每 `BOX_POLL_INTERVAL_SECONDS` 秒请求 `GET /api/{client_id}/raw_messages?after_id={last_id}&limit={BOX_POLL_LIMIT}`：

- `after_id > 0`：返回 `id > after_id` 的消息（升序）；
- `after_id = 0`：返回最新 `limit` 条（升序）；
- 盒子逐条 `handle_message`（`msg_id` 去重、媒体按 `media_url` 鉴权下载），更新 `last_polled_id`。

WebSocket 与轮询可以同时工作：重复消息由盒子本地 `msg_id` 唯一约束去重。

## 7. 扩展点

- 替换问答后端：实现 `QueryHandler.stream(project_name, question)` 迭代器，或在 `.env` 切换 `BOX_QUERY_HANDLER`。
- 替换语音转写：实现 `AsrHandler.transcribe(audio_bytes, audio_format)`。
- 接入新存储 / 新前端：直接读云端表（`raw_messages`、`media_files`）或调用 `/api/{client_id}/messages` 等接口。
- 多 corp / 多盒子：当前 `clients.corp_id` 唯一；如需一 corp 多盒子，把唯一约束调整为 `(corp_id, client_id)` 并在 `pull_worker` 中按 client 循环即可（`seq_control` 以 corp 为粒度，需同步调整）。
