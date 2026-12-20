# hiBack

个人站点统一后端：Cloudflare Python Worker + D1 + Workers AI + Vectorize。前端位于相邻的 `hi-home` 项目，通过 `/api/*` 调用本服务。

## 环境与部署目标

同一份 `src/` 代码按配置部署到两个独立 Worker，数据和 Secret 分别管理：

| 项目 | test 测试环境 | prod 正式环境 |
|---|---|---|
| Wrangler 配置 | `env.test`，显式 `name: hiback-test` | 顶层配置，`name: hiback` |
| Worker | `hiback-test` | `hiback` |
| API 地址 | `https://hiback-test.idle-lab.workers.dev` | `https://hiback.idle-lab.workers.dev` |
| D1 / DB | `hiback-test-db` | `hiback-db` |
| Vectorize / RAG_INDEX | `hiback-rag-test` | `hiback-rag` |
| AI | 真实 Workers AI | 真实 Workers AI |
| 允许的前端 Origin | `http://localhost:5173` | `https://hi.idle-lab.workers.dev` |
| 前端使用方式 | 本地 `hi-home` 执行 `npm run dev:test` | 静态 Worker `hi` |

`--env test` 选择 `env.test`；正式脚本使用 `--env ''` 显式选择顶层配置，避免终端中的 `CLOUDFLARE_ENV` 意外改变目标。**不要写 `--env prod`，当前没有名为 prod 的 Wrangler 环境**。脚本中的 `:prod` 只是清晰的命令名称，不会给 Worker 名称添加后缀。

`test` 也调用真实云服务，消耗账户额度。部署只更新目标 Worker 的代码和配置，不复制另一环境的数据，不自动建索引、应用 D1 迁移或同步 Secret。

## 命令速查

所有以下 `npm run` 命令均在 **hi-back** 目录执行，避免误读前端 `hi-home` 的 Wrangler 配置。

```bash
cd /Users/liushan/Projects/webStation/hi-back
```

| 操作 | test | prod |
|---|---|---|
| 本地 RAG 测试 | `npm run test:rag` | 同左 |
| 检查打包，不发布 | `npm run check:test` | `npm run check:prod` |
| 应用远程数据库迁移 | `npm run db:test:remote` | `npm run db:prod:remote` |
| 部署代码与配置 | `npm run deploy:test` | `npm run deploy:prod` |
| 查看实时日志 | `npm run logs:test` | `npm run logs:prod` |

旧命令 `deploy`、`db:remote`、`logs` 保留为正式环境别名。推荐日常使用带环境名的命令。

不确定当前目录时，可直接指定后端配置，例如：

```bash
npx wrangler secret list --config /Users/liushan/Projects/webStation/hi-back/wrangler.jsonc --env test
```

如果提示创建 `hi-test`，说明读到了前端配置，应取消并改用后端目录或上述显式配置路径。

## 首次准备：两个环境分别执行

### 共同准备

使用当前支持的 Node.js LTS（建议 Node 22.12+ 或 24）及 npm。离线回归测试需要 Python 3。首次克隆安装依赖并确认 Cloudflare 账户：

```bash
cd /Users/liushan/Projects/webStation/hi-back
npm ci
npx wrangler whoami
# 未登录时再执行：npx wrangler login
npx wrangler d1 list
npx wrangler vectorize list
```

当前 `wrangler.jsonc` 已记录现有两个 D1 的 ID。已有资源不需要重新创建；如果换账户或数据库不存在，先创建对应数据库，再把输出的 `database_id` 填回对应环境，不能沿用另一账户的 ID。

`ADMIN_TOKEN` 用于管理接口，`IP_SALT` 用于限流 IP 哈希，RAG 要求两者都配置。两个值使用不同的随机长字符串，通过交互输入或 CF 控制台 Secret 保存，不写入源码或命令参数。管理页只输入 ADMIN_TOKEN 的原值，不加 Bearer 前缀。test/prod 应使用各自的值，已有 Secret 不需要每次发布重设。

### test 首次部署

1. 核对资源；**仅缺失时**执行下面的创建命令。已有 `hiback-test-db` 时跳过建库；已有同名向量索引时确认维度为 1024、度量为 cosine。

   ```bash
   # 仅数据库不存在时执行，并把输出 ID 填入 env.test.d1_databases
   npx wrangler d1 create hiback-test-db
   # 仅索引不存在时执行，已有 rag-index 不会自动替代此索引
   npx wrangler vectorize create hiback-rag-test --dimensions=1024 --metric=cosine
   ```

2. 查看 Secret 名称，仅补齐缺失项。命令中的配置路径明确指向后端。

   ```bash
   npx wrangler secret list --config wrangler.jsonc --env test
   npx wrangler secret put ADMIN_TOKEN --config wrangler.jsonc --env test
   npx wrangler secret put IP_SALT --config wrangler.jsonc --env test
   ```

3. 执行测试、应用测试库迁移、检查打包并发布。

   ```bash
   npm run test:rag
   npm run db:test:remote
   npm run check:test
   npm run deploy:test
   ```

4. 检查 Worker，再到本地前端验证业务。以部署输出 URL 为准，当前地址如下：

   ```bash
   curl --fail-with-body https://hiback-test.idle-lab.workers.dev/api/health
   # 需要实时排查时另开终端运行；Ctrl+C 结束日志跟踪
   npm run logs:test
   ```

   前端在 `hi-home` 执行 `npm run dev:test`，访问 `http://localhost:5173/rag/admin`，输入 test 的 ADMIN_TOKEN。导入少量公开文本，试检索、提问核对来源，再验证删除。健康接口成功不代表 AI/Vectorize/D1 全链路已正常。

### prod 首次部署

先完成 test 验收。正式资源、Secret 和资料单独准备，测试文档不会自动同步。

1. **仅缺失时**创建正式数据库/索引；新数据库 ID 填入顶层 `d1_databases`。

   ```bash
   npx wrangler d1 create hiback-db
   npx wrangler vectorize create hiback-rag --dimensions=1024 --metric=cosine
   ```

2. 确认顶层 `ALLOWED_ORIGINS` 包含实际正式前端来源，目前是 `https://hi.idle-lab.workers.dev`；多个来源用逗号分隔，不带路径。查看并补齐正式 Secret：

   ```bash
   npx wrangler secret list --config wrangler.jsonc --env ''
   npx wrangler secret put ADMIN_TOKEN --config wrangler.jsonc --env ''
   npx wrangler secret put IP_SALT --config wrangler.jsonc --env ''
   ```

3. 应用正式迁移并发布正式后端。数据库变更较大时先按现有备份流程备份。

   ```bash
   npm run test:rag
   npm run db:prod:remote
   npm run check:prod
   npm run deploy:prod
   curl --fail-with-body https://hiback.idle-lab.workers.dev/api/health
   ```

4. 再按 [hi-home README](../hi-home/README.md) 发布正式前端。管理页使用正式 ADMIN_TOKEN，必要时用 `npm run logs:prod` 排查。

## 后端修改后的日常操作

普通代码变更不需要重新建库、建索引或重设 Secret。按改动类型处理：

| 改动 | 需要执行的额外操作 |
|---|---|
| 只修改 `src/` 代码 | RAG 回归测试 → 打包检查 → 部署目标环境 → 真实接口验收 |
| 新增数据库迁移 | 给 `migrations/` 新增递增 SQL，先迁移目标数据库再部署；不修改已执行迁移来期待重复应用 |
| 修改 bindings、模型、限额、CORS 等配置 | 修改正确的顶层或 `env.test`，检查并重新部署；新增资源先创建 |
| 新增或轮换 Secret | 在对应环境执行 `secret put`；不改另一环境，不放进前端构建变量 |
| 更换 embedding 模型/维度 | 创建兼容的新索引并重新导入；不能与旧向量混用 |
| 修改接口契约或后端域名 | 同步修改前端，后端先提供兼容接口，前端验收后重新构建发布 |

### 先发布 test

```bash
cd /Users/liushan/Projects/webStation/hi-back
npm run test:rag
# 有新增迁移时执行；没有待执行迁移时也可安全检查
npm run db:test:remote
npm run check:test
npm run deploy:test
```

随后切到 `hi-home` 执行 `npm run dev:test` 验证。仅后端逻辑变化且接口兼容时，无需重建或部署前端。

### test 通过后发布 prod

```bash
cd /Users/liushan/Projects/webStation/hi-back
npm run test:rag
# 有新增迁移时执行
npm run db:prod:remote
npm run check:prod
npm run deploy:prod
```

部署不自动迁移数据库。后端和前端都改动时，顺序是“test 后端 → 本地前端联调 → prod 后端 → prod 前端”。当前没有独立前端 test Worker，不在 hi-home 执行 `wrangler deploy --env test`。

### 如果使用 Cloudflare Workers Git 自动部署

每个目标 Worker 分别设置仓库根目录为 `hi-back`（独立仓库则为根目录），明确测试/正式发布分支，避免同一分支意外同时更新两个环境。

| Worker | 构建命令 | 部署命令 |
|---|---|---|
| `hiback-test` | `npm run check:test` | `npm run deploy:test` |
| `hiback` | `npm run check:prod` | `npm run deploy:prod` |

Cloudflare 构建环境需安装项目依赖。数据库迁移仍由维护者在发布前执行，或另设明确的 CI 迁移步骤；上述命令不会自动迁移。已配置 Git 自动发布时，推送目标分支会触发发布，不必再手动执行同一环境的部署命令。

## 本地验证与运行限制

`npm run test:rag` 使用标准库 unittest 运行分块、真实 SQLite 仓储事务、服务故障、上游适配器和路由契约测试，不初始化 Worker、不连接远端数据库、模型或索引。替身将写入受理与向量可见性分开，所有凭据样本运行时随机生成。真实 Cloudflare 运行时、最终一致性和模型质量仍需在 test 环境单独验收。`npm run test:agent` 运行 Agent 模块的循环、工具与路由契约测试，同样全部离线；`npm run test` 依次运行两者。

当前 macOS 13.3 无法启动要求 macOS 13.5+ 的 workerd，但 CLI 配置检查和打包 dry-run 已能执行。推荐在本地运行前端、将后端部署到 test。支持 workerd 的机器可以使用 `npm run dev:test`，但 test 的 DB 有 `remote:true`，会连接远端测试数据，不是离线沙箱。

本地 `.dev.vars`、`.dev.vars.test` 只供开发运行时读取，不会替代已部署 Worker 的 Secret。需要这些文件时自行创建被 Git 忽略的本地文件，仅填写开发配置；不要把真实值加入版本管理，也不要依赖未跟踪的模板文件完成云端部署。

## 接口
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/health | 健康检查 |
| GET | /api/stats | 总访问 / 今日 / 留言数 |
| POST | /api/visit | 访问 +1，返回统计 |
| GET | /api/messages | 最新 50 条留言 |
| POST | /api/messages | `{name, content}` 提交留言 |
| DELETE | /api/messages/{id} | 管理员删除，需 `Authorization: Bearer <ADMIN_TOKEN>` |
| GET | /api/agent/agents | 公开 Agent 摘要列表 |
| POST | /api/agent/{slug}/chat | `{question, session_id?}` 发起运行，立即返回 `{run_id}` |
| GET | /api/agent/{slug}/runs/{run_id}/events | SSE 订阅运行进度 |
| GET | /api/agent/{slug}/sessions | 按调用方 IP 哈希列会话摘要 |
| GET | /api/agent/{slug}/sessions/{session_id} | 会话详情（turns + running 运行摘要） |

## 目录
```
src/
  entry.py          入口：CORS、路由、错误处理
  core/             通用能力：router / http / db / auth
  modules/          每个功能一个文件，各自 register(router)
migrations/         D1 迁移，按序号递增
```

## 新增一个功能（以博客为例）
1. `npx wrangler d1 migrations create hiback-db add_posts` 写建表 SQL，再执行 `npm run db:local`
2. 新建 `src/modules/blog.py`：
   ```python
   from core.db import all_rows
   def register(r):
       @r.get("/api/posts")
       async def list_posts(ctx):
           return {"posts": await all_rows(ctx.env, "SELECT slug, title FROM posts ORDER BY id DESC")}
   ```
3. 在 `entry.py` 的 `MODULES` 里加上 `blog`

写操作用 `require_admin(ctx)` 保护；抛 `HttpError(状态码, 提示)` 返回错误；处理函数返回 `data` 即 200，返回 `(data, 201)` 可指定状态码。

## RAG 知识库

RAG 复用现有 `core/auth.py`、`core/db.py`、`core/http.py`、`core/router.py`，实现位于 `src/modules/rag/`，由 `entry.py` 注册。文档的唯一事实来源是 `rag_documents`：保存原文切片、三状态（ingesting/indexed/deleting）、错误文本、创建/更新/状态变更和最后同步时间。`rag_usage` 仅负责限流。Vectorize metadata 只保存 `doc_id/chunk_index`。迁移整合为 `0001_init.sql`（基础表）与 `0002_rag.sql`（RAG 表）两个文件，历史演进迁移已删除；全新环境一次得到最终表结构，不保留旧数据转换路径。

### 接口

普通 `/rag` 页面无需管理员 token 即可问答、查看文档列表与切片详情、执行测试检索。公开接口不提供文档写操作；导入、同步和删除仅限管理员。管理接口统一在 `/api/rag/admin` 下，必须带 `Authorization: Bearer <ADMIN_TOKEN>`；所有错误均返回 `{error: string}`。

| 方法 | 完整路径 | 请求与响应 |
|---|---|---|
| POST | `/api/rag/chat` | `{question}` → `{answer, sources:[{id:number,doc_id,chunk_index,title,score,snippet}]}` |
| GET | `/api/rag/docs` | `{docs:PublicRagDocument[],used_chunks,max_chunks}`，仅查询 D1 |
| GET | `/api/rag/docs/{id}` | PublicRagDocument 字段和 `chunks:string[]`，不触发同步；删除中返回 409，不存在返回 404 |
| POST | `/api/rag/search` | `{query}` → `{matches:[{doc_id,chunk_index,title,score,text}]}`，先扣 search 配额再读取正文 |
| GET | `/api/rag/admin/docs` | `{docs:RagDocument[],used_chunks,max_chunks}`，仅查询 D1 |
| POST | `/api/rag/admin/docs` | `{title,text,request_id:UUID}` → `{ok:true,id,chunks:number,status:'processing'}`；同键重发返回已有状态 |
| GET | `/api/rag/admin/docs/{id}` | RagDocument 字段和 `chunks:string[]`；删除中返回 409，不存在返回 404 |
| POST | `/api/rag/admin/docs/{id}/sync` | `{ok:true,id,status,document?:RagDocument}`；一次远端核验，成功确认删除时 status 为 `deleted`；请求时文档不存在返回 404 |
| DELETE | `/api/rag/admin/docs/{id}` | `{ok:true,id,status:'deleting'\|'deleted'}`；提交删除成功为 202/deleting，本地不存在时幂等返回 200/deleted |
| POST | `/api/rag/admin/search` | `{query}` → `{matches:[{doc_id,chunk_index,title,score,text}]}` |

`PublicRagDocument` 只包含 `id,title,char_count,chunk_count,status,created_at,updated_at,operation_version`，其中 `operation_version` 供前端识别并丢弃过期详情响应。公开列表和详情不暴露 `error,last_synced_at`，详情额外返回 `chunks`。

`RagDocument` 包含 `id,title,char_count,chunk_count,status,error,created_at,updated_at,last_synced_at,operation_version`。时间使用 UTC ISO 字符串；`last_synced_at` 可为 null。列表响应仅有 `docs/used_chunks/max_chunks`；同步和删除不返回额外的远端清理字段。

索引 retry 与 cleanup 路由已删除，调用返回 404。DELETE 只要携带 `force` 查询参数（包括 false 或空值）就返回 400；没有强删、等待时限或单独清理功能。所有管理接口先鉴权，才解析参数或操作数据。

标题 1–120 字符，文档最多 10,000 字符 / 32 片，问题最多 1,000 字符。每片最多 500 个 Python 字符，按 Markdown ATX 标题（`#` 至 `######`，按层级）→ 空行段落 → 换行 → 中英文句末标点（含分号、省略号）→ 逗号/顿号 → 水平空白递归切分；没有可用分隔符时按字符长度兜底。代码围栏内的 `#` 不作为标题，数字中的小数点不作为句末。每一级合并能放进同一片的相邻短段，仅对超长段继续递归；标题作为所属章节的开头参与切分，不重复附加父标题。取消固定 overlap，原文中的标题、标点、换行及空白全部保留，直接拼接切片即可还原原文。结构特殊的文档仍可能超过 32 片，此时返回 413，请拆分后上传。后端是片数权威；正文流实际累计最多 98,304 字节，缺少或伪造 Content-Length 也无法绕过限制。

新切分规则只用于新导入；同 `request_id` 重发先校验幂等，复用保存的切片，不重新切分。要重建失败文档或应用新切分规则，保存原文后删除旧文档，手动同步确认删除，再重新导入。

前端每次新导入生成完整 UUID `request_id`，响应丢失重发时保留该 UUID。同键同 payload 只返回现存文档，不再次调用 embedding/upsert；同键异内容返回 409。幂等只在文档存在期间有效（包括 failed/deleting）。物理删除后不保留请求墓碑，同一 `request_id` 可重新导入相同或不同内容，并生成新的文档 UUID。稳定 vector ID 为完整文档 UUID 加 `:片号`。D1 在调用 AI 前原子检查容量并落 `processing`；所有未删文档，包括历史删除占位，均计入额度。

embedding/upsert 受理后仍为 `processing`，mutation 响应只做即时格式校验，不写入 D1。导入出错则通过版本/状态 CAS 记录 `failed` 和安全阶段错误（如 embedding、upsert、D1 写入结果保存），不保存上游异常正文。单次上游默认超时 10 秒，整体操作默认 60 秒；取消本地等待不代表远端写入已停止。

管理员手动同步时，服务只调用一次 `get_vectors` 读取全部预期 ID，不提交写入或删除：

| 原状态 | 当前远端读取结果 | 同步后 |
|---|---|---|
| processing / failed / indexed | 全部预期 ID、doc_id、整数 chunk_index 和 operation_version 匹配，模型兼容 | indexed，清除 error |
| processing | 缺片或 metadata/版本不匹配 | 保持 processing |
| indexed | 缺片或 metadata/版本不匹配 | failed |
| failed | 缺片或 metadata/版本不匹配 | 保持 failed，并保留原失败阶段信息 |
| deleting | 成功查询且所有预期 ID 均不存在（返回 `[]`） | CAS 物理删除 D1，释放容量 |
| deleting | 仍有任一目标向量 | 保持 deleting，提示重试删除后同步 |
| 任意状态 | 读取超时、异常或格式非法 | 保持状态，记录安全阶段错误，返回错误响应 |

查询异常、null、对象、重复/意外 ID 均不能当成空数组。删除完成不需要 mutation 凭据或历史写入观察记录。GET 与等待本身不会完成索引，确认只发生在显式同步。

DELETE 每次先在 D1 保存 `deleting` 并将 `operation_version` 加一，立即排除检索，再实际调用 `deleteByIds`。重复 DELETE 也重新提交，允许第一次失败后重试，并使旧删除回调或旧空查询失效。提交成功仍返回 deleting，用户通过 sync 收尾；提交失败保留 deleting 和删除提交/D1 阶段错误。本地已不存在的 DELETE 幂等返回 deleted，表示本地没有该记录，**不承诺远端状态**；随后 GET/sync 均返回 404。

embedding 结束、向量写入前执行 CAS 再检查；所有异步回调只条件 UPDATE，删除确认只条件 DELETE，绝不插入或恢复被删 D1。检索每次回查 D1 的 indexed 状态和操作版本，原文只从 D1 读取。没有后台轮询、cron、队列或额外审计表。

### 数据库迁移

迁移已整合为 `0001_init.sql`（留言板/访问量）与 `0002_rag.sql`（RAG 表）两个文件；早期的加列、重建与重写迁移已删除。已应用旧迁移链的库（如 test）按文件名记录在 `d1_migrations`，文件删除后旧记录成为孤儿条目，不影响后续迁移；全新库直接得到最终结构。限流表 `rag_usage` 始终原样保留，已有请求额度不会重置。

公开回答先按 0.6 相关性阈值过滤、最多使用 3 片，试检索最多 5 片（0.35 兜底阈值），只接受达到阈值且可回查的内容；没有达标内容不调用生成模型。模型只解析明确的 response / choices 正文，隐藏 think 段，未知引用编号退回拒答。相关度阈值是启发式过滤，真实模型质量需要另行验收。

### 配置和环境

`wrangler.jsonc` 顶层为生产环境，`env.test` 显式重复不可继承绑定与变量。

| 配置 | 生产 | test |
|---|---|---|
| D1 / DB | hiback-db | hiback-test-db |
| Vectorize / RAG_INDEX | hiback-rag | hiback-rag-test |
| AI | Workers AI binding | Workers AI binding |
| 容量 | 2,000 片 | 2,000 片 |
| embedding | `@cf/baai/bge-m3`，1024 维，cosine | 同左 |
| 生成模型 | `@cf/zai-org/glm-4.7-flash` | 同左 |

生成调用为非流式，GLM 使用 `max_completion_tokens:512`，不发送未文档化的 reasoning 配置。可通过 `RAG_LLM_MODEL` 切换模型，其他模型默认 `max_tokens`，必要时用 `RAG_TOKEN_FIELD=max_completion_tokens` 指定其已支持的字段；响应必须有 `response` 或 `choices` 正文。D1 保存固定 embedding 模型和维度，sync 不将不兼容记录标为 indexed，search 排除不兼容记录；更换 embedding 必须重建索引并重新导入。

可配置边界由 `config.py` 严格校验，非法配置返回 503：

| 变量 | 默认值 | 合法范围 |
|---|---:|---|
| `RAG_MAX_CHUNKS` | 2000 | 1–2000 |
| `RAG_MAX_TOKENS` | 512 | 64–2048 |
| `RAG_MIN_SCORE` | 0.35 | 0–1，有限数 |
| `RAG_TOP_K` | 5 | 1–10，公开回答仍最多 4 片 |
| `RAG_EMBEDDING_BATCH` | 4 | 1–8 |
| `RAG_PROVIDER_TIMEOUT` | 10 | 1–30 秒 |
| `RAG_OPERATION_TIMEOUT` | 60 | 5–120 秒 |
| `RAG_CHAT_PER_MIN` / `RAG_CHAT_PER_DAY` | 5 / 100 | 分钟 1–60，每日 1–1000 |
| `RAG_IMPORT_PER_MIN` / `RAG_IMPORT_PER_DAY` | 2 / 20 | 同上，仅导入 |
| `RAG_SEARCH_PER_MIN` / `RAG_SEARCH_PER_DAY` | 10 / 100 | 同上，公开和管理试检索共用 search 配额 |

单次上游超时必须小于整体操作超时；租约及删除等待配置已移除。

分钟额度按 `CF-Connecting-IP` 加 `IP_SALT` 的 SHA-256 hash 计数，每日额度按全站 scope 计数。必须设置强随机 `IP_SALT`，未设置返回 503；只保存 hash，不保存 IP。D1 原子固定窗口限流在模型调用前执行，失败调用消耗计数；分钟额度已超限的拒绝不再消耗全站每日额度。每小时至多一次清理最多 500 条过期窗口，使用 expires_at 索引。生产和 test 的额度、D1、Vectorize 隔离。

### 发布与验收

按本文开头的“首次准备”和“后端修改后的日常操作”执行目标环境命令。RAG 只使用真实 Cloudflare 绑定；健康检查后还需验证导入、试检索、问答来源和删除，调用会消耗账户额度。

### 错误恢复与一致性限制

失败导入先同步：如果远端实际已有当前版本的完整向量，即使先前超时、mutationId 缺失或本地保存失败，也可恢复 indexed。缺片则保留 failed；保存原文后删除、同步确认删除，再重新导入。删除失败可直接重试 DELETE；远端成功查询为空就能完成 D1 删除，不会被历史 unknown 标记卡住。

空查询只表示该次读取时没有可见向量。Vectorize 最终一致，已经在途的旧写入仍可能在 D1 删除后出现；本方案不再永久追踪这类结果，也无法承诺远端零残留。迟到回调不会恢复 D1，残留向量无法通过 D1 indexed/版本过滤进入搜索，但可能继续占用远端索引空间。本地不存在的 DELETE 不发起远端操作。此边界需要在实际环境验收时纳入考虑。

### 测试覆盖

`npm run test:rag` 运行 `tests/test_rag*.py`，保留递归分块、原文无损还原、超过 32 片拒绝，以及 embedding/存储/同步/检索切片一致性的回归。真实 SQLite 应用全部迁移文件，覆盖 D1 先落库、后台索引与同步确认、残留向量保持 deleting、容量计数与限流窗口清理。

服务测试覆盖 D1 先落库、受理保持 processing、同步状态矩阵、一次查询不隐式写入、remote empty 删除、残留提示与重复删除重试、unknown 恢复、物理删除后请求 ID 可重用、容量仅释放一次、迟到回调/并发版本 CAS、删除期间不读正文、检索排除旧版本、取消传播、整体与单次超时、安全阶段错误及不泄露异常正文。上游测试检查严格数组格式和 mutation 响应校验；路由测试保留鉴权优先、公开字段白名单、请求大小/读取超时/取消流、限流先于正文及 429 阻断，并验证旧路由移除和 force 参数 400。

`tests/rag_helpers.py` 的 `SQLiteD1/FakeProviders/Harness` 可复用做离线联调；替身将受理与可见性分开，不调用 Cloudflare，SQLite 连接随替身释放。测试凭据全部由标准库运行时随机生成，不读取开发者真实凭据。

本地 SQLite 无法证明 D1 的 JS/Pyodide 桥接、真实 Worker 运行时、Vectorize 最终一致性及模型质量。本次删除流程使用单条条件 SQL，不依赖通用 `core.db.batch`。打包 dry-run、Python 编译和离线测试不能替代真实环境验收；未执行远端数据库操作或部署时，不将本地检查描述为云端验收通过。

## Agent

Agent 复用 core 与 `rag.providers` 的绑定调用，实现位于 `src/modules/agent/`，由 `entry.py` 注册。核心是通用执行循环 `loop.py`：模型（Workers AI，GLM 原生 function calling，流式）→ 工具 → 再模型，直到给出最终回答。新增 Agent 只需在 `agents.py` 加一条 `AgentSpec`（提示词 + 工具名单），需要新能力时在 `tools.py`/`mocks.py` 加工具函数，不改循环、路由和配置。

**请求与响应分离（Durable Object 单通道）**：`POST …/chat` 只做校验/限流/会话建行，同步把题面 start 事件写入该运行的 Durable Object 后立即返回 `{run_id, session_id}`；循环在 `ctx.wait_until` 后台任务执行，每个 delta/step 事件经 RPC 追加进 `AgentRunDO`（`run_do.py`，每运行一个实例，实例名 `user_hash:run_id` —— 不同用户算出不同名字，天然隔离）。订阅端 `GET …/runs/{run_id}/events` 转发 DO 的 SSE：先回放 DO SQLite 日志（实例被逐出后复活也能回放），再实时跟随到终态；600s 无事件报错关流。终态事件落 D1 之后才发布，订阅端拿到 done/error 即已持久化。发送后刷新/断开不影响后台执行，重新订阅即可找回进度；DO 事件日志终态 24 小时后由 alarm 清空（业务数据只以 D1 为准）。

SSE 事件（`data: {json}\n\n`，前端忽略未知 type）：`{"type":"delta","text"}` 模型文本增量（含中间轮思考）；`{"type":"step","tool","args","result","thought"}` 工具完成（result 已截断）；`{"type":"done","answer","steps"}` 最终负载；`{"type":"error","message"}` 运行失败。POST 之前的错误（限流 429、参数 400、slug/run 404）仍是 JSON 错误信封。

限制：单次问答最多 `AGENT_MAX_STEPS` 轮模型调用（末轮强制 `tool_choice="none"` 直接作答）、总时长预算 `AGENT_TIME_BUDGET`（超时 504）、喂回模型的单条工具结果截断 `AGENT_TOOL_RESULT_CHARS`、连续两次无效输出报 502、工具不存在或执行异常转为错误文本回喂模型。

**会话记忆（D1，迁移 0004）**：`agent_sessions` 表（主键 `{slug, user_hash, session_id}`，`title`/`running_run_id` 锚点/`updated_at`，首题入题作标题）；每轮对话独立成行写 `agent_turns`（`run_id` 主键，永不覆盖，`steps` 存 JSON，仓储层裁剪仅保留最近 50 轮）。D1 强一致：服务端直读最近 10 轮拼 LLM 上下文，客户端无需携带历史；新会话/新轮次发出后列表与详情即时可见，前端不再需要 KV 补偿。用户身份 = `CF-Connecting-IP` 加 `IP_SALT` 的 SHA-256（与限流同款，只存 hash）。已知取舍：换 IP 即新用户；不做删除/改名接口；前端「取消」只断订阅，后台 run 继续跑完并落库。

当前工具：`query_order` / `query_ticketing_logs` / `query_reservation` 为内存 mock 数据（001 复刻首页"出票失败排查"演示场景、002 为正常对照；接入真实供应商系统时只替换 `mocks.py`），`search_knowledge` 复用 RAG 公开检索并格式化前 3 条。当前 Agent：`sup-agent`（SupAgent，国际机票业务咨询与订单出票排查）。

### 接口

| 方法 | 完整路径 | 请求与响应 |
|---|---|---|
| POST | `/api/agent/{slug}/chat` | `{question, session_id?}` → 立即 `{run_id, session_id}`；上下文由服务端从 D1 直读 |
| GET | `/api/agent/{slug}/runs/{run_id}/events` | SSE 流：转发运行 DO 的事件日志（回放+实时跟随，含 `start` 事件，前端忽略未知 type），终态 done/error 后关闭；未知运行 404 |
| GET | `/api/agent/{slug}/sessions` | `{sessions:[{session_id,title,updated_at,running}]}`，按调用方 IP 哈希过滤，不扣配额 |
| GET | `/api/agent/{slug}/sessions/{session_id}` | `{session_id,title,updated_at,turns:[{question,answer,steps,at}],running}`；running 为进行中运行摘要 `{run_id,question,steps}`，供刷新恢复；不存在 404 |
| GET | `/api/agent/agents` | `{agents:[{slug,name,description,tools}]}`，公开 Agent 摘要 |

问题 1–1,000 字符；会话 ID / 运行 ID 格式 `^[A-Za-z0-9_-]{8,64}$`（前端生成 UUID）。所有错误均返回 `{error: string}`。

### 配置

| 变量 | 默认值 | 合法范围 |
|---|---:|---|
| `AGENT_MAX_STEPS` | 6 | 1–12 |
| `AGENT_MAX_TOKENS` | 512 | 64–2048 |
| `AGENT_LLM_MODEL` | `@cf/zai-org/glm-4.7-flash` | `@cf/` 前缀模型 |
| `AGENT_TIME_BUDGET` | 60 | 10–300 秒 |
| `AGENT_TOOL_RESULT_CHARS` | 2000 | 200–8000 |
| `AGENT_CHAT_PER_MIN` / `AGENT_CHAT_PER_DAY` | 3 / 30 | 分钟 1–60，每日 1–1000 |

无新增 Secret，模型调用复用 AI 绑定。运行事件通道是 Durable Object：`wrangler.jsonc` 声明 `durable_objects.bindings`（`AGENT_RUN` → `AgentRunDO`）与新式 `exports`（sqlite 存储），DO 类经 `entry.py` 顶层导出。会话/轮次表见 `migrations/0004_agent_sessions.sql`。

### 测试覆盖

`npm run test:agent` 运行 `tests/test_agent*.py`：循环的轮数上限、末轮强制作答、时间预算、空回答重试、思考段剥离、结果截断与事件顺序；`StreamParser` 两种流式 chunk 形状与按 index 累积；`EventLog` 追加/回放/跟随/断开/静默超时/复活重放、`SqlEventStorage` 往返、`AgentRunDO` 终态 alarm 与 fetch 404；service 的运行生命周期（会话建行/事件推送/turns 追加与裁剪/失败落库/订阅定位/推送降级）与校验矩阵；路由的限流先于正文、DO 转发次序、会话只读接口。全部离线执行，不连接模型、D1 或真实 runtime；DO RPC/fetch/SQLite 的真实桥接与 GLM 流式已在 test 环境实测确认。

## 后续路线
- **博客**：posts 表 + 管理员增删改；或文章仍放前端仓库的 Markdown，后端只管评论和阅读量
- **Agent**：DO 事件通道 + D1 会话已上线并实测流式；下一步接入更多 Agent 与真实供应商工具
