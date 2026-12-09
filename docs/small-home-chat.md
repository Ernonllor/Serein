# 小家 Chat 接入 Serein

基线为 Serein 上游 `b79103e` 与小家仓库 `deb24dc`。第一期做多窗口、历史、带记忆的文字流式聊天和停止生成。一起听留待后续。本文描述拟议接口，验收在本地测试实例和临时测试库执行。

## 现有能力

### Serein 网关、鉴权与记忆

- `GET /v1/models` 返回 OpenAI 风格模型列表，使用 `data[].id`。模型 ID 由 Serein 管理，上游地址和厂商密钥只由服务端使用。
- `POST /v1/chat/completions` 接受 `model`、`messages`（常用 `role` 和 `content`）、`stream` 等参数。普通响应从 `choices[].message` 读取。流式响应是 `text/event-stream`，文本在 `choices[].delta.content`，正常完成有 `[DONE]`。流中错误或提前断开应显示中断。窗口 ID 可用 `X-Serein-Window-ID`，也可填 `serein.window_id`。该字段优先于请求头，两者都缺省时普通聊天回退到 `main`。小家应由服务端设置唯一窗口 ID。
- `POST /v1/responses` 也支持流式，使用 Responses 的 `input` 和事件格式，普通响应包含 `output`。它与 Chat Completions 的 SSE 解析不同，第一期沿用小家已支持的 Chat Completions。
- 对外 Node 网关在 `web/server/gateway.mjs` 区分三类入口。模型和 Hook API 走 Gateway Key Bearer，由 FastAPI 验证。管理网页走 `webAuth.mjs` 的 HTTP Basic，服务端读取用户名、盐和 scrypt 密码哈希。OAuth 为 MCP 的受保护资源发放令牌，MCP 也接受静态 Gateway Key，普通聊天 API 的 FastAPI 鉴权使用 Gateway Key。网页服务端的 `sereinBackend.mjs` 从环境或私有文件读 Key，当前 helper 读取完整 JSON，不能直接用于 SSE。
- `api/chat.py` 校验请求、获得窗口和当前用户问题，并在注入前为当前轮准备原话归档输入。符合条件时调用 `services.recall(..., mode='surface')`，以本轮问题检索并参考已交付记录冷却。记忆检索需要已配置并准备好的向量、重排和路由能力。结果与续接、功能及图片等上下文汇合，经 `chat_context.py` 写入准备后的消息，再交给 `model_runtime.py` 实际请求上游。动态材料通常拼到当前 user 消息，稳定材料可作为 system 消息。工具续轮可复用进程内快照。正常完成时 `chat_archive.py` 归档原话，`chat_state.py` 记录成功交付。小家走聊天网关即可带记忆，`POST /api/hook/recall` 是给自行调用模型的宿主使用的独立检索入口。

### 窗口与历史

`chat_archive.py` 将聊天原话写入主 SQLite 的 `raw_events`，窗口 ID 同时写入 `session_id` 和 `conversation_id`。请求仍需提供要发给模型的历史消息。窗口 ID 是归档和续接标识，传入新 ID 不会创建可管理的空窗口。`chat_state.py` 持久化交付回执和轮次相关状态，注入快照则在进程内。

`GET /api/window-shadows` 读取受功能开关控制的窗口影子记忆及其版本，用于续接材料。`GET/POST /api/search-raw` 可按会话、来源、时间等搜索原话，但只提供限量搜索，没有稳定的聊天列表游标。两者都缺少小家所需的空窗口、标题、删除和失败轮状态。新建小家专用窗口索引和历史接口，继续让 Serein 原话归档负责记忆来源。

### 小家现状

`index.html` 提供 Chat 页面、消息区和输入栏。`chat/chat.mjs` 管理渲染、草稿、重试、停止和合并发送。`chat/store.mjs` 用 IndexedDB `gcs-chat-v1` 的 `turns`、`state`、`outbox` 持久化数据。轮次包含 `id`、`user`、`assistant`、`status`、时间等，合并发送可含 `userParts`。目前是单窗口。`chat/providers/` 由已完成的本地轮次组装 OpenAI 消息，默认带最近 20 条，加可选本地 Prompt，再通过 `chat/transport.mjs` 浏览器直连用户设置的 `/v1/chat/completions`。SSE 可逐步渲染，停止使用 `AbortController`。模型配置及 Prompt 目前分开存于 localStorage。

## 小家接口

外部浏览器统一访问同源 `/api/small-home/chat/`。下表路径均相对于该前缀。服务端窗口 ID 和轮次 ID 都是不透明值，所有按 ID 的操作均检查所属范围。时间统一为 UTC，窗口和历史按稳定排序分页。

| 能力 | 接口与结果 | 判定及拟改文件 |
| --- | --- | --- |
| 模型列表 | `GET /models`，返回小家可选模型的 `data[].id`。 | **复用** `GET /v1/models`。在 `web/server/gateway.mjs` 的小家接入点做固定映射，可限制允许的模型。 |
| 窗口列表 | `GET /windows?cursor=&limit=`，返回 `items`、`nextCursor`。项含 `id`、`title`、`createdAt`、`updatedAt`，按最近活动排序。 | **新增** `small_home/routes.py`、`store.py`。 |
| 新建窗口 | `POST /windows`，可选 `title`，返回 `201` 和窗口。有独立 ID，空窗口可见。 | **新增** 同上。 |
| 改名 | `PATCH /windows/{id}`，请求 `{title}`，返回更新后的窗口。 | **新增** 同上。 |
| 删除 | `DELETE /windows/{id}`，从小家列表软删除，重复删除可返回 `204`。进行中返回 `409`，先停止该轮。 | **新增** 同上。小家首版的删除与记忆原话清除是两个操作。 |
| 历史分页 | `GET /windows/{id}/turns?before=&limit=`，返回 `items`、`nextBefore`。每轮含 ID、时间、用户文本、可选 `userParts`、助手文本及状态。最近一页先加载，翻页补到顶部。 | **新增** 同上。以小家轮次为展示来源，原话归档仍供 Serein 使用。 |
| 发送消息 | `POST /windows/{id}/turns`，接受 `{clientRequestId,text,userParts?,model?,memory?}`。服务端由本窗口历史和小家 Prompt 组装消息，指定稳定窗口 ID。返回与现有小家解析器兼容的 Chat Completions SSE，响应头提供轮次 ID。 | **新增** `small_home/routes.py`、`stream.py`、`store.py` 的小家入口和状态管理。**复用** `api/chat.py` 的聊天管线、召回、归档和 SSE。 |
| 停止当前生成 | `POST /windows/{id}/turns/{turnId}/stop`，只有启动该生成的登录会话可用。返回 `202 stopping`。关掉原 SSE 连接也会中止，历史接口可读取最终状态。 | **复用** Serein 流关闭后的清理。**新增** `small_home/stream.py` 的当前请求取消和状态保存。 |

补充接口。`POST /login` 接受 `{username,password}`，成功后用 `Set-Cookie` 设置独立会话。`GET /session` 返回登录状态，过期或无会话返回 401。`POST /windows/{id}/restore` 恢复删除未满 30 天的窗口，已过期返回 410（清理后 404）。`GET /windows?deleted=true` 查看可恢复窗口。列表或创建窗口时清理到期的小家记录。

时间戳为 UTC Unix 毫秒，历史按从旧到新返回当前页。`GET /windows/{id}/turns` 的 `nextBefore` 为不包含边界的下一页游标。发送响应含 `X-Turn-ID`。同一窗口重复提交相同 `clientRequestId` 和请求内容返回 JSON `{duplicate:true,turn}`。同 ID 内容不同返回 409。确认无记忆发送时用新的客户端请求 ID，并显式设置 `memory:false`。

错误用 HTTP 状态和 `detail.code` 区分，包括未登录、窗口不存在和并发发送冲突。开始 SSE 后用 `data: {"error":{"code":"…"}}` 表示失败。记忆未准备返回 `memory_not_ready`，检索或重排失败返回 `memory_recall_failed`。成功结束才发 `[DONE]`。历史状态为 `pending`、`streaming`、`done`、`interrupted`、`failed`。

## 实现边界

- **模块**放在 `src/serein/small_home/`，包含路由、窗口与轮次服务、独立存储。使用单独的 `small-home-chat.sqlite` 保存窗口和 UI 轮次。应用启动时只注册路由，不把小家迁移加进记忆库迁移。备份小家文件时另做一致快照。
- **聊天管线**在独立模块先记录发送意图，读取本窗口最近 10 轮有效文本，然后调用 `api/chat.py` 提供的同一内部调用点。`interrupted` 的部分回复保留在小家 SQLite 并参加后续上下文。Serein 正常完成的原话归档和记忆交付规则继续沿用。浏览器只提交本轮内容。小家接口默认启用记忆，失败后由用户决定是否明确发起无记忆请求。
- **可靠性**以窗口和 `clientRequestId` 唯一约束做幂等。同一窗口首版只允许一轮生成。轮次先写为生成中，收完正常响应再提交结果。断流或停止保存状态和已有文本，重启后未结算轮次标为中断。小家库与 Serein 原话库是两个提交边界，用稳定用户消息 ID 和完成回执做核对，失败重试前先确认是否已经完成。避免客户端因断流直接重发。测试要覆盖服务端已完成而浏览器没收到终止事件的情况。
- **前端**保留现有气泡、输入法、合并发送和局部增量渲染。新增窗口列表与历史分页，草稿和 outbox 按窗口分开，切换窗口时在途流归属原窗口。保留本地历史，直到明确旧数据处理方式。前端改动预计集中在小家的 `index.html`、`chat/chat.mjs`、`chat/store.mjs`、`chat/transport.mjs` 及 provider 层，模型配置从读取 Serein 允许的选项开始。

## 同源与鉴权

选 **同域 HTTPS 反向代理**。可将小家页面部署到同一域名的 `/home/`，将固定的 `/api/small-home/chat/` 交给 Serein Node 网关，避免 CORS 和跨站登录状态，SSE 原样转发。代理应关闭 SSE 缓冲、允许足够的流式超时并将浏览器断开传给上游。

小家使用独立登录。Node 网关按小家前缀转发到 FastAPI，并去掉浏览器传入的 Authorization。FastAPI 验证小家会话 Cookie，写操作校验 Origin。Cookie 设置 HttpOnly、SameSite=Strict，HTTPS 时设置 Secure，12 小时到期，浏览器只拿到随机小家会话。Gateway Key、模型厂商密钥和上游配置均留在服务端。

### 部署配置

在现有实例配置中新增 `[small_home]` 可启用，仅用于可写服务。本地测试可设回环 HTTP，线上使用浏览器访问小家的 HTTPS Origin，值末尾无需斜杠。文件路径相对于配置文件解析，需要单独的可写 SQLite 路径和持久卷。每个小家数据库由一个 Serein 服务进程负责，停止请求只发给对应进程。反向代理需转发 Cookie、Origin 与 SSE，关掉缓冲。直接运行 FastAPI 或使用自带 Node 网关都采用同一路径。

```toml
[small_home]
database = "./runtime/small-home-chat.sqlite"
origin = "https://home.example.invalid"
username = "home-owner"
password_env = "SEREIN_SMALL_HOME_PASSWORD"
default_model = "provider/default"
models = ["provider/default", "provider/alternative"]
prompt = "在此填写统一的提示词"
```

给 Python 服务进程注入 `SEREIN_SMALL_HOME_PASSWORD`，使用 12–1024 字符的独立高强度密码。容器部署需在服务环境中显式传入。模型填 Serein `/v1/models` 返回的 ID。启用前准备好 Serein 的向量、重排模型与索引。小家窗口和会话数据随独立文件备份。

## 分阶段验收

1. **连接与协议。** 本地同源接入测试网关和模拟模型。验证未认证被拒绝，授权用户可取模型、收到多段 SSE，浏览器请求、响应、缓存和日志均无模型密钥或 Gateway Key。验证普通响应、断网和停止时上游连接释放。
2. **窗口与历史。** 先接空窗口、新建、改名、软删除和分页，再接 UI。用同时间戳、快速切换及多页历史测试无重复无遗漏，刷新后窗口和历史一致。用越权 ID 检查每个入口都拒绝跨所属范围访问。用独立临时库确认主题、相册及原有记忆库数据均未被迁移操作改写。
3. **流式聊天与记忆。** 用本地虚构记忆和测试向量／重排、模拟上游验证本轮被选中的记忆确实进入请求。验证历史隔离、窗口草稿、切页、错误、中断、重试幂等，以及完成后原话可读、成功交付被记录。模拟完成后断网和重启，核对 UI 与归档。最终在本地部署做 Chrome 与 iPhone WebKit 交互验证，真机与模拟分开记录。

## 已决定

1. 首版只有疏月一个账号。所有窗口共用同一份 Serein 记忆。
2. 从空窗口开始。旧小家聊天记录和已有 Serein 会话均留在原处。
3. Prompt 统一在服务端配置，窗口没有覆盖设置。服务端配置默认模型及一个或多个可选模型，前端从列表选择。
4. 删除窗口只从小家隐藏。30 天内可以恢复，期满可清理小家窗口与轮次记录。Serein 原话和记忆继续保留。
5. 召回失败返回明确的错误码。用户确认「本次不带记忆发送」后可重试。停止只作用于当前请求。中途停止的回复以 `interrupted` 保留已生成内容，并进入下一轮上下文。
