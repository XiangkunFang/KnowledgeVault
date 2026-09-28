# Obsidian Vault MCP Server

把存放在 Google Drive 上的 Obsidian 知识库，以「笔记」的语义暴露给 Claude —— 按路径读写、
全文搜索、反向链接、标签检索，而不是按 Drive 的 file ID 操作。

支持两种传输：

| 传输 | 用途 | 鉴权 |
|---|---|---|
| `stdio` | 本机 Claude Code / Claude Desktop | 不需要（本地进程） |
| `streamable-http` | claude.ai 网页与手机 App 的自定义连接器 | OAuth 2.1（自建授权服务器） |

使用同仓库的 `lib/gdrive_client.py` 和 `config/gdrive/` 里的 Drive 凭证；
与 `ObsidianPlugin`（iPhone 端同步服务，:8015）指向同一个 Drive 文件夹。

---

## 工具

按路径寻址，路径是 vault 内相对路径，如 `工作与学习/AI/MCP.md`。

**读**

| 工具 | 说明 |
|---|---|
| `list_notes(folder?, limit?)` | 列出笔记路径、大小、修改时间 |
| `read_note(path)` | 读全文（每次都取远端最新，不吃缓存） |
| `search_notes(query, in_content?, in_title?, max_results?)` | 全文/标题搜索，返回命中片段 |
| `get_backlinks(path)` | 哪些笔记用 `[[wikilink]]` 链到这篇 |
| `list_tags()` | 全库标签及使用篇数 |
| `find_by_tag(tag)` | 按标签检索 |

**写**

| 工具 | 说明 |
|---|---|
| `create_note(path, content)` | 新建，自动创建缺失的父目录 |
| `update_note(path, content)` | 整篇覆盖 |
| `append_to_note(path, content, under_heading?)` | 追加到文末或指定标题小节末尾 |
| `patch_note(path, old_text, new_text)` | 精确替换；`old_text` 必须唯一命中 |
| `delete_note(path)` | 移入 Drive 回收站（30 天可恢复） |
| `move_note(path, new_path)` | 移动 / 重命名 |

改已有笔记优先用 `patch_note` / `append_to_note` —— 它们只传改动部分，`update_note` 会重传全文。
`patch_note` 和 `append_to_note` 在写入前都会重新拉取远端内容，避免覆盖 iPhone 端刚同步上来的改动。

---

## 设计要点

**内存索引，不依赖 Drive 的全文搜索。** Drive 的 `fullText contains` 对 `.md` 索引质量不可靠，
而反向链接和 frontmatter 标签检索它根本做不到。vault 规模很小（~157 个 md、正文不到 500KB），
启动时全量拉进内存、之后按 `modifiedTime` 增量刷新，搜索/反链/标签全在内存里做。
冷启动约 9 秒（后台预热，不阻塞第一次工具调用），预热后搜索是毫秒级。

**每线程一个 Drive service。** googleapiclient 的 `Resource` 对象共享一个 `httplib2.Http`，
跨线程并发调用会破坏其内部状态（表现为 `malloc(): invalid size` 之类的原生崩溃）。
索引层为每个工作线程单独 `build()` 一个 service。

**自建线程池。** `asyncio.to_thread` 的默认线程池按 `cpu_count` 定大小，这台机器只有 6 个线程，
而这里是纯网络 I/O（单次下载约 700ms）。改用 16 线程的专用池后，全量加载从 19s 降到 7s。

**错误必须用 `ToolError`。** mcp 2.x 只把 `ToolError` 的文案传给客户端，其他异常一律当成崩溃、
消息留在服务端。工具里所有面向用户的校验错误都用 `ToolError`，Claude 才能看到提示自我纠正。

---

## 一、本机 Claude Code（stdio）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env          # 填 GDRIVE_ROOT_FOLDER_ID
claude mcp add obsidian-vault --scope user -- "$PWD/run-stdio.sh"
claude mcp list               # 应显示 ✔ Connected
```

Drive 凭证沿用 `../config/gdrive/`。若尚未认证，在本目录下跑
`cd .. && GDRIVE_CREDS_DIR=config/gdrive python -c "from lib.gdrive_client import GoogleDriveClient as C; C().run_auth_flow()"`。

---

## 二、claude.ai 网页 / 手机 App（remote + OAuth）

### 1. 设置登录口令

```bash
mkdir -p secrets
python3 -c "import bcrypt;print(bcrypt.hashpw(b'你的口令', bcrypt.gensalt()).decode())" \
  > secrets/passphrase.hash
```

> ⚠️ 口令哈希必须走文件，**不能**写进 `.env`。docker compose 会对 `env_file` 里的 `$` 做插值，
> 而 bcrypt 哈希形如 `$2b$12$…` 必然含 `$`，用环境变量传会被静默截断成一个永远校验不过的哈希，
> 且没有任何报错。服务端对这种截断有检测并会打日志，但最稳妥的还是用文件。

### 2. 起容器

```bash
docker compose up -d
curl -s http://127.0.0.1:8030/health     # auth 应为 "oauth"
```

`.env` 里的 `PUBLIC_BASE_URL` 必须与 claude.ai 里填的 URL 同源。

**没配 OAuth 时 HTTP 模式会拒绝启动**,而不是带着警告跑。这些工具对 vault 有完整读写删权限,
一旦前面挂了反向代理,「忘了设口令」就等于把整个知识库连同 `Account & Key/` 里的私钥公开到互联网。
让它起不来（表现为 502）比让它裸奔安全得多。真要无鉴权本地调试,显式设 `ALLOW_NO_AUTH=1`。
stdio 模式不受此限制 —— 它是本地进程,没有网络暴露面。

### 3. DNS + 证书 + nginx

```bash
# 先加 A 记录：mcp.infohub-ai.com -> 本机公网 IP，确认生效
getent hosts mcp.infohub-ai.com

sudo cp ../config/nginx/mcp-obsidian.conf /etc/nginx/sites-available/
# 证书必须先申请、软链后建（原因见下）
sudo certbot certonly --webroot -w /var/www/html -d mcp.infohub-ai.com
sudo ln -s /etc/nginx/sites-available/mcp-obsidian.conf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

> ⚠️ **顺序不能反。** 配置里的 443 块引用的证书此刻还不存在，先建软链会让 `nginx -t` 直接失败；
> 而 `certbot --nginx` 自身要先跑 `nginx -t`，于是成了死循环。用 `--webroot` 申请则全程不碰
> nginx 配置 —— ACME 挑战由 `default.conf` 那个 `listen 80 default_server` + `root /var/www/html`
> 的块提供，任何未匹配的域名都落到它。
>
> 万一已经先建了软链：`sudo rm /etc/nginx/sites-enabled/mcp-obsidian.conf` 即可恢复。
> 此时运行中的 nginx 用的还是加载在内存里的旧配置、站点没挂，但**任何一次重启都会起不来**，
> 所以要立刻拆掉。

必须是**整个域名**代理到后端，不能挂子路径 —— OAuth 元数据端点按 RFC 9728/8414 必须位于域名根。
nginx 配置里 `proxy_buffering off` 和 `Connection ""` 是必需的：MCP 用 SSE 回传响应，
缓冲会让事件攒在 nginx 里不下发。

### 4. 在 claude.ai 里添加

Settings → Connectors → Add custom connector → `https://mcp.infohub-ai.com/mcp`

点 Connect 会弹出登录页让你输口令。claude.ai 通过动态客户端注册（RFC 7591）自助拿 client_id，
不需要手工填。

---

## OAuth 实现

MCP SDK 负责协议层：元数据端点、动态注册、PKCE S256 校验、redirect_uri 精确匹配、
授权码过期、401 的 `WWW-Authenticate` 头。`oauth.py` 只做两件事：

1. SQLite 存取 client / code / token（挂在 `/data` 持久卷，容器重启后连接不掉）
2. 登录闸门 —— `authorize()` 不直接发授权码，而是把请求挂起、跳到 `/login` 让人输口令

其他性质：授权码 60 秒有效且一次性；access token 1 小时；refresh token 30 天且每次使用后轮换
（OAuth 2.1 对公开客户端的要求）；登录失败按次数递增延迟。

---

## 端口

| 服务 | 宿主机端口 |
|---|---|
| obsidian-gdrive-sync（ObsidianPlugin） | 8015 |
| gcal-mcp | 8020 |
| **obsidian-mcp** | **8030** |

---

## 已知边界

- `move_note` 不会自动更新其他笔记里指向它的 `[[wikilink]]`，改完可用 `get_backlinks` 查引用。
- 索引默认 60 秒刷新一次；iPhone 端刚同步上来的改动最多晚 60 秒出现在 `list_notes` 里
  （`read_note` / `patch_note` / `append_to_note` 不受影响，它们每次都取远端最新）。
- `.obsidian`、`.trash`、`.makemd` 等工具链元数据目录不纳入索引，可用 `VAULT_EXCLUDE_DIRS` 覆盖。
