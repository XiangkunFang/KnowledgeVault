#!/usr/bin/env python3
"""
Obsidian Vault MCP Server

把存在 Google Drive 上的 Obsidian vault 以「笔记」的语义暴露给 Claude：
按路径读写、全文搜索、反向链接、标签检索 —— 而不是按 Drive 的 file ID 操作。

两种传输：
  stdio            本地 Claude Code / Claude Desktop
  streamable-http  远程（claude.ai 自定义连接器），带 OAuth 2.1

环境变量见 .env.example。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

# --- 共享库路径引导：Docker 内是 /app/lib，本地是 MCP-Service/lib ---
_HERE = Path(__file__).resolve().parent
for _candidate in (_HERE, _HERE.parent):
    if (_candidate / "lib" / "gdrive_client.py").exists():
        sys.path.insert(0, str(_candidate))
        break

from lib.gdrive_client import GoogleDriveClient  # noqa: E402
from vault_index import (  # noqa: E402
    VaultIndex,
    exclude_dirs_from_env,
    is_note_path,
    is_text_path,
)

from mcp.server.auth.settings import (  # noqa: E402
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from oauth import VaultOAuthProvider, render_login  # noqa: E402

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    stream=sys.stderr,  # stdio 模式下 stdout 只能走 JSON-RPC
)
logger = logging.getLogger("obsidian-mcp")

VAULT_NAME = os.getenv("VAULT_NAME", "Knowledge Vault")

drive = GoogleDriveClient()
index = VaultIndex(drive, exclude_dirs=exclude_dirs_from_env())


# ============================ 辅助 ============================

def _require_note(path: str):
    note = index.get(path)
    if note is None:
        near = [p for p in index.notes if path.strip("/").lower() in p.lower()][:5]
        hint = f" 相近路径: {near}" if near else " 用 list_notes 或 search_notes 确认路径。"
        raise ToolError(f"vault 里没有这个路径: {path}。{hint}")
    return note


def _fmt_size(n: int) -> str:
    return f"{n/1024:.1f}KB" if n >= 1024 else f"{n}B"


def _insert_under_heading(content: str, heading: str, addition: str) -> str:
    """把 addition 插到指定标题所属小节的末尾（下一个同级或更高级标题之前）。"""
    want = heading.strip().lstrip("#").strip().lower()
    lines = content.splitlines()
    target_idx = target_level = None
    for i, line in enumerate(lines):
        m = re.match(r"^(#{1,6})\s+(.*?)\s*$", line)
        if m and m.group(2).strip().lower() == want:
            target_idx, target_level = i, len(m.group(1))
            break
    if target_idx is None:
        headings = [re.match(r"^#{1,6}\s+(.*)$", ln).group(1)
                    for ln in lines if re.match(r"^#{1,6}\s+", ln)]
        raise ToolError(f"没找到标题 {heading!r}。该笔记的标题有: {headings[:12]}")

    insert_at = len(lines)
    for j in range(target_idx + 1, len(lines)):
        m = re.match(r"^(#{1,6})\s+", lines[j])
        if m and len(m.group(1)) <= target_level:
            insert_at = j
            break
    while insert_at > target_idx + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1

    merged = lines[:insert_at] + addition.rstrip("\n").splitlines() + lines[insert_at:]
    return "\n".join(merged) + ("\n" if content.endswith("\n") else "")


# ============================ MCP 服务 ============================

@asynccontextmanager
async def _lifespan(_server):
    if not drive.authenticate():
        raise RuntimeError(
            "Google Drive 认证失败。请在 MCP-Service 下跑 "
            "`GDRIVE_CREDS_DIR=config/gdrive python -c \"from lib.gdrive_client import GoogleDriveClient as C; C().run_auth_flow()\"`，"
            "或确认 GDRIVE_CREDS_DIR 指向有效凭证。"
        )
    logger.info("vault 根目录: %s", drive.root_folder_id or "(整个 Drive)")

    async def warm():
        try:
            await index.ensure_all_notes_loaded()
        except Exception:
            logger.exception("后台预热索引失败（不影响服务，工具调用时会重试）")

    warm_task = asyncio.create_task(warm())  # 后台预热，不阻塞第一次工具调用
    try:
        yield {}
    finally:
        warm_task.cancel()
        index.close()


# --- OAuth：配了口令哈希才启用。stdio 模式用不到（鉴权只作用于 HTTP 路由）---
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")


def _read_passphrase_hash() -> str:
    """优先从文件读 bcrypt 哈希，环境变量只作为本地开发的兜底。

    为什么以文件为主：docker compose 会对 env_file 里的值做 $ 插值，而 bcrypt 哈希
    形如 `$2b$12$abc…` —— `$1`/`$a` 之类会被当成变量吃掉，得到一个静默失效的哈希
    （表现是口令永远不对，且没有任何报错）。从文件读则完全绕开这套插值。
    """
    path = os.getenv("OAUTH_PASSPHRASE_HASH_FILE", "").strip()
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8").strip()

    env_hash = os.getenv("OAUTH_PASSPHRASE_HASH", "").strip()
    if env_hash:
        # bcrypt 哈希是 $<算法>$<成本>$<22位盐+31位摘要>，共 3 个 $、总长 60
        if env_hash.startswith("$") and (env_hash.count("$") != 3 or len(env_hash) != 60):
            logger.error(
                "OAUTH_PASSPHRASE_HASH 看起来被截断了（%d 个 $，长度 %d，应为 3 个 $、长度 60）。"
                "docker compose 会对 env_file 里的 $ 做插值 —— 请改用 OAUTH_PASSPHRASE_HASH_FILE，"
                "或把哈希里的每个 $ 写成 $$。",
                env_hash.count("$"), len(env_hash),
            )
        return env_hash
    return ""


_PASS_HASH = _read_passphrase_hash()
OAUTH_ENABLED = bool(PUBLIC_BASE_URL and _PASS_HASH)

oauth_provider = None
_auth_settings = None
if OAUTH_ENABLED:
    oauth_provider = VaultOAuthProvider(
        db_path=os.getenv("OAUTH_DB_PATH", "/data/oauth.db"),
        passphrase_hash=_PASS_HASH,
        public_base_url=PUBLIC_BASE_URL,
    )
    _auth_settings = AuthSettings(
        issuer_url=PUBLIC_BASE_URL,
        # RFC 8707 的规范资源标识符，必须与 claude.ai 里填的 MCP 端点一致
        resource_server_url=f"{PUBLIC_BASE_URL}/mcp",
        # claude.ai 靠动态客户端注册自助拿 client_id，省得手工填
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )
    logger.info("OAuth 已启用，issuer=%s", PUBLIC_BASE_URL)


mcp = MCPServer(
    name="obsidian-vault",
    instructions=(
        f"通过这些工具访问用户的 Obsidian 知识库「{VAULT_NAME}」。"
        "所有工具都按 vault 内的相对路径寻址（如 '工作与学习/AI/MCP.md'），不需要 Drive file ID。\n\n"
        "改写已有笔记时优先用 patch_note（精确替换）或 append_to_note（追加），"
        "它们只传改动部分；update_note 会重传整篇正文，仅在需要整体重写时使用。"
    ),
    lifespan=_lifespan,
    auth_server_provider=oauth_provider,
    auth=_auth_settings,
)


# ---------------------------- 读 ----------------------------

@mcp.tool()
async def list_notes(folder: str = "", limit: int = 200) -> str:
    """列出 vault 里的笔记路径。

    想知道知识库里有什么、或需要确认某篇笔记的确切路径时调用。
    folder 留空列出全部；传入目录名（如 '工作与学习'）只列该目录及其子目录。
    """
    await index.ensure_fresh()
    prefix = folder.strip().strip("/")
    paths = sorted(p for p in index.notes if not prefix or p == prefix or p.startswith(prefix + "/"))
    if not paths:
        folders = sorted(f for f in index.folders if f)
        return f"目录 {folder!r} 下没有文件。现有目录: {folders[:30]}"

    shown = paths[:limit]
    lines = [f"{p}  ({_fmt_size(index.notes[p].size)}, 改于 {index.notes[p].modified_time[:10]})"
             for p in shown]
    head = f"{VAULT_NAME}" + (f" / {prefix}" if prefix else "") + f" —— 共 {len(paths)} 个文件"
    if len(paths) > limit:
        head += f"（下面只列前 {limit} 个，用 folder 参数缩小范围）"
    return head + ":\n" + "\n".join(lines)


@mcp.tool()
async def read_note(path: str) -> str:
    """读取一篇笔记的完整正文。

    路径是 vault 内相对路径，如 '工作与学习/AI/MCP.md'。
    不确定路径时先用 search_notes 或 list_notes。
    """
    await index.ensure_fresh()
    note = _require_note(path)
    if not is_text_path(note.path):
        return (f"{note.path} 是二进制文件（{_fmt_size(note.size)}），无法作为文本读取。"
                f"改于 {note.modified_time[:10]}。")
    content = await index.read_fresh(note)  # 始终取远端最新，避免读到过期缓存
    return content if content.strip() else f"（{note.path} 是空文件）"


@mcp.tool()
async def search_notes(query: str, in_content: bool = True,
                       in_title: bool = True, max_results: int = 20) -> str:
    """在整个 vault 里搜索关键词，返回命中的笔记路径和上下文片段。

    回答任何关于用户知识库内容的问题时，先用这个找到相关笔记，再用 read_note 读全文。
    搜索是大小写不敏感的子串匹配，中英文都可以。
    """
    await index.ensure_all_notes_loaded()
    hits = index.search(query, in_content=in_content, in_title=in_title, max_results=max_results)
    if not hits:
        return f"没有笔记匹配 {query!r}。"
    out = [f"{query!r} 命中 {len(hits)} 篇:"]
    for h in hits:
        out.append(f"\n## {h['path']}" + ("  [标题命中]" if h["title_match"] else ""))
        out += [f"   {s}" for s in h["snippets"]]
    return "\n".join(out)


@mcp.tool()
async def get_backlinks(path: str) -> str:
    """查出哪些笔记用 [[wikilink]] 链接到了指定笔记。

    想了解某个主题在知识库里如何与其他笔记关联时使用 —— 这是 Obsidian 的反向链接。
    """
    await index.ensure_all_notes_loaded()
    note = _require_note(path)
    links = index.backlinks(note.path)
    if not links:
        return f"没有笔记链接到 {note.path}。"
    lines = [f"{len(links)} 篇笔记链接到 {note.path}:"]
    lines += [f"  {src}   (链接文本: {', '.join(repr(t) for t in texts)})" for src, texts in links]
    return "\n".join(lines)


@mcp.tool()
async def list_tags() -> str:
    """列出 vault 里所有标签及其使用篇数（含 frontmatter tags 和正文里的 #tag）。

    想知道知识库是按什么主题组织的时候调用。
    """
    await index.ensure_all_notes_loaded()
    tags = index.all_tags()
    if not tags:
        return "vault 里没有标签。"
    ordered = sorted(tags.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    return f"共 {len(tags)} 个标签:\n" + "\n".join(f"  #{t}  ({len(ps)} 篇)" for t, ps in ordered)


@mcp.tool()
async def find_by_tag(tag: str) -> str:
    """列出带有指定标签的所有笔记。tag 不需要带 # 前缀。"""
    await index.ensure_all_notes_loaded()
    want = tag.strip().lstrip("#")
    tags = index.all_tags()
    paths = tags.get(want)
    if not paths:
        close = [t for t in tags if want.lower() in t.lower()][:8]
        return f"没有笔记带标签 #{want}。" + (f" 相近的标签: {close}" if close else "")
    return f"#{want} —— {len(paths)} 篇:\n" + "\n".join(f"  {p}" for p in paths)


# ---------------------------- 写 ----------------------------

@mcp.tool()
async def create_note(path: str, content: str) -> str:
    """新建一篇笔记。缺失的父目录会自动创建。

    path 要带 .md 后缀，如 '工作与学习/新主题.md'。路径已存在会报错 —— 那种情况请改用
    update_note 或 append_to_note。
    """
    await index.ensure_fresh()
    p = path.strip().strip("/")
    if not p:
        raise ToolError("path 不能为空")
    if not is_note_path(p):
        p += ".md"
    try:
        note = await index.write_new(p, content)
    except FileExistsError as e:
        raise ToolError(f"{e}。要改内容请用 patch_note / append_to_note，要整篇重写请用 update_note。") from e
    return f"已创建 {note.path}（{_fmt_size(note.size)}）"


@mcp.tool()
async def update_note(path: str, content: str) -> str:
    """用新正文整篇覆盖一篇已有笔记。

    只在需要重写整篇时使用。改一处内容请用 patch_note，往末尾加内容请用 append_to_note ——
    那两个不需要重传全文。
    """
    await index.ensure_fresh()
    note = _require_note(path)
    before = note.size
    await index.overwrite(note, content)
    return f"已更新 {note.path}（{_fmt_size(before)} -> {_fmt_size(note.size)}）"


@mcp.tool()
async def append_to_note(path: str, content: str, under_heading: str = "") -> str:
    """往一篇已有笔记里追加内容，不重传全文。

    往笔记里加新条目、新记录、新想法时用这个。
    under_heading 留空则追加到文末；传入标题文本（如 '待办' 或 '## 待办'）则插到该小节末尾。
    """
    await index.ensure_fresh()
    note = _require_note(path)
    current = await index.read_fresh(note)  # 先拉最新，避免覆盖 iPhone 端刚同步上来的改动

    if under_heading.strip():
        merged = _insert_under_heading(current, under_heading, content)
        where = f"「{under_heading.strip().lstrip('#').strip()}」小节末尾"
    else:
        sep = "" if current.endswith("\n") or not current else "\n"
        merged = current + sep + content.rstrip("\n") + "\n"
        where = "文末"

    await index.overwrite(note, merged)
    return f"已追加到 {note.path} 的{where}（现 {_fmt_size(note.size)}）"


@mcp.tool()
async def patch_note(path: str, old_text: str, new_text: str) -> str:
    """把笔记里的一段文字精确替换成另一段，不重传全文。

    修改已有笔记的首选方式。old_text 必须在文中**唯一**出现 —— 如果出现 0 次或多次会报错，
    这时请带上更多上下文让它唯一。删除一段内容就把 new_text 传空字符串。
    """
    if not old_text:
        raise ToolError("old_text 不能为空")
    await index.ensure_fresh()
    note = _require_note(path)
    current = await index.read_fresh(note)  # 基于远端最新内容替换

    count = current.count(old_text)
    if count == 0:
        raise ToolError(f"{note.path} 里找不到这段文字。请先 read_note 确认原文（注意空白和换行）。")
    if count > 1:
        raise ToolError(f"这段文字在 {note.path} 里出现了 {count} 次，无法确定改哪一处。"
                         f"请在 old_text 里带上更多上下文使其唯一。")

    await index.overwrite(note, current.replace(old_text, new_text, 1))
    verb = "删除" if not new_text else "替换"
    return f"已在 {note.path} 中{verb} 1 处（现 {_fmt_size(note.size)}）"


@mcp.tool()
async def delete_note(path: str) -> str:
    """删除一篇笔记。文件会进 Google Drive 回收站，30 天内可恢复。"""
    await index.ensure_fresh()
    note = _require_note(path)
    await index.delete(note)
    return f"已删除 {note.path}（在 Google Drive 回收站里，30 天内可恢复）"


@mcp.tool()
async def move_note(path: str, new_path: str) -> str:
    """移动或重命名一篇笔记。缺失的目标目录会自动创建。

    注意：这不会自动更新其他笔记里指向它的 [[wikilink]]。改完可以用 get_backlinks
    查一下有哪些笔记引用了它。
    """
    await index.ensure_fresh()
    note = _require_note(path)
    old = note.path
    target = new_path.strip().strip("/")
    if not target:
        raise ToolError("new_path 不能为空")
    if is_note_path(old) and not is_note_path(target):
        target += ".md"
    try:
        await index.move(note, target)
    except FileExistsError as e:
        raise ToolError(str(e)) from e
    return f"已移动: {old} -> {note.path}"


# ======================== 健康检查 ========================
# MCP 端点要鉴权，容器 healthcheck 用不了它，所以单开一个。
# 只报活，不暴露 vault 的任何信息。

@mcp.custom_route("/health", methods=["GET"])
async def health(_request):
    from starlette.responses import JSONResponse
    return JSONResponse({
        "status": "healthy",
        "server": "obsidian-mcp",
        "auth": "oauth" if OAUTH_ENABLED else "none",
        "index_ready": bool(index.notes),
    })


# ======================== OAuth 登录页 ========================
# SDK 负责协议层（元数据端点、动态注册、PKCE 校验、401 的 WWW-Authenticate）；
# 这里只提供人来输口令的那一步。

if OAUTH_ENABLED:
    from starlette.requests import Request  # noqa: E402
    from starlette.responses import HTMLResponse, RedirectResponse  # noqa: E402

    _EXPIRED = ("<!doctype html><meta charset=utf-8><h1>授权请求已过期</h1>"
                "<p>请回到 Claude 重新发起连接。</p>")

    @mcp.custom_route("/login", methods=["GET"])
    async def login_form(request: Request):
        rid = request.query_params.get("rid", "")
        pend = oauth_provider.get_pending(rid)
        if pend is None:
            return HTMLResponse(_EXPIRED, status_code=400)
        return HTMLResponse(render_login(rid, pend["client_name"], VAULT_NAME))

    @mcp.custom_route("/login", methods=["POST"])
    async def login_submit(request: Request):
        form = await request.form()
        rid, passphrase = str(form.get("rid", "")), str(form.get("passphrase", ""))
        pend = oauth_provider.get_pending(rid)
        if pend is None:
            return HTMLResponse(_EXPIRED, status_code=400)
        # bcrypt 校验和失败节流都是阻塞的，丢线程里跑，别卡住事件循环
        if not await asyncio.to_thread(oauth_provider.verify_passphrase, passphrase):
            return HTMLResponse(
                render_login(rid, pend["client_name"], VAULT_NAME, "口令不正确"),
                status_code=401,
            )
        return RedirectResponse(oauth_provider.complete_login(rid), status_code=302)


# ============================ 入口 ============================

def build_http_app():
    """Streamable HTTP 应用。OAuth 路由和 /login 由 SDK 与上面的 custom_route 一起挂上。

    没配 OAuth 就直接拒绝启动，而不是打个警告继续跑。这些工具对 vault 有完整的
    读写删权限，一旦前面挂上反向代理，"忘了设口令" 就等于把整个知识库连同
    Account & Key/ 里的私钥公开到互联网上。让它起不来，比让它带着警告跑要安全得多。
    真要无鉴权本地调试，显式设 ALLOW_NO_AUTH=1。
    """
    if not OAUTH_ENABLED:
        if os.getenv("ALLOW_NO_AUTH", "").strip() not in ("1", "true", "yes"):
            missing = []
            if not PUBLIC_BASE_URL:
                missing.append("PUBLIC_BASE_URL")
            if not _PASS_HASH:
                missing.append("口令哈希（secrets/passphrase.hash 或 OAUTH_PASSPHRASE_HASH）")
            raise SystemExit(
                "拒绝以无鉴权方式启动 HTTP 服务：缺少 " + "、".join(missing) + "。\n"
                "这些工具能读写和删除整个 vault。设置方式：\n"
                "  mkdir -p secrets && python3 - > secrets/passphrase.hash <<'PY'\n"
                "  import bcrypt, getpass\n"
                "  print(bcrypt.hashpw(getpass.getpass('口令: ').encode(), bcrypt.gensalt()).decode())\n"
                "  PY\n"
                "确实要无鉴权本地调试则设 ALLOW_NO_AUTH=1。"
            )
        logger.warning("⚠️  ALLOW_NO_AUTH=1 —— 无鉴权提供 vault 完整读写删权限，切勿对公网暴露。")
    return mcp.streamable_http_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="Obsidian Vault MCP Server")
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    args = parser.parse_args()

    if args.transport == "stdio":
        asyncio.run(mcp.run_stdio_async())
    else:
        import uvicorn
        uvicorn.run(build_http_app(), host=args.host, port=args.port,
                    log_level=os.getenv("LOG_LEVEL", "info").lower())


if __name__ == "__main__":
    main()
