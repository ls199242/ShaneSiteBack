# hiBack

个人站点的统一后端：Cloudflare Python Worker + D1。前端是另一个项目，通过 `/api/*` 调用本服务。

## 本地开发
```bash
npm install
cp .dev.vars.example .dev.vars        # 本地用的密钥
npx wrangler d1 create hiback-db      # 把输出的 database_id 填进 wrangler.jsonc
npm run db:local                      # 本地建表
npm run dev                           # http://localhost:8787
curl http://localhost:8787/api/health
```

## 部署
```bash
npm run db:remote                     # 线上建表（首次及之后每次新增迁移都要执行）
npx wrangler secret put ADMIN_TOKEN   # 管理接口口令，随便设一串长随机字符
npx wrangler secret put IP_SALT       # 可选，IP 哈希加盐
npm run deploy
```
上线后把前端的正式地址加进 `wrangler.jsonc` 的 `ALLOWED_ORIGINS`，再重新部署。

## 接口
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/health | 健康检查 |
| GET | /api/stats | 总访问 / 今日 / 留言数 |
| POST | /api/visit | 访问 +1，返回统计 |
| GET | /api/messages | 最新 50 条留言 |
| POST | /api/messages | `{name, content}` 提交留言 |
| DELETE | /api/messages/{id} | 管理员删除，需 `Authorization: Bearer <ADMIN_TOKEN>` |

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

## 后续路线
- **博客**：posts 表 + 管理员增删改；或文章仍放前端仓库的 Markdown，后端只管评论和阅读量
- **Agent**：`modules/agent.py` 里用 `fetch` 调大模型 API，密钥用 `wrangler secret put` 保存，对话历史存 D1
