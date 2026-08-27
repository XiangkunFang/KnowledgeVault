#!/usr/bin/env python3
"""
Obsidian vault 索引层。

把 Google Drive 上的 vault 文件夹映射成「路径 -> 笔记」的视图，并在内存里维护
正文、wikilink、tag 索引，让 search / backlinks / tags 这些 Obsidian 原生概念
不必依赖 Drive API（Drive 的 fullText 对 .md 索引不可靠，反链和 frontmatter
检索它根本做不到）。

vault 只有 ~157 个 md、正文总量不到 500KB，全量放内存完全可行。

线程模型：googleapiclient 是阻塞的，Drive 调用全部丢进自建线程池（不用
asyncio.to_thread 的默认池 —— 它按 cpu_count 定大小，而这里是纯网络 I/O）。
注意 googleapiclient 的 service 对象**不是线程安全的**（底层 httplib2.Http
被共享，并发调用会导致原生堆损坏），所以每个工作线程持有自己 build 出来的
service，见 _svc()。
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

logger = logging.getLogger("obsidian-mcp.index")

FOLDER_MIME = "application/vnd.google-apps.folder"

# Obsidian / 工具链的元数据目录 —— 不是笔记，整棵跳过。
# 与 ObsidianPlugin 的 GDRIVE_SYNC_EXCLUDE_DIRS 保持同一套默认值。
DEFAULT_EXCLUDE_DIRS = {".git", ".obsidian", "plugins", ".trash", ".makemd", ".space", ".claude"}

# 按扩展名判定「能当文本读」。vault 里的 .key/.cer 是 PEM 文本，也归此类。
TEXT_EXTENSIONS = {
    ".md", ".txt", ".json", ".canvas", ".yaml", ".yml", ".csv", ".xml",
    ".key", ".cer", ".pem", ".crt", ".csr", ".certsigningrequest",
}

_WIKILINK_RE = re.compile(r"\[\[([^\]\|#]+?)(?:#[^\]\|]*?)?(?:\|[^\]]*?)?\]\]")
# 只认行首或空白后的 #tag。不能把 "(" / "[" 当合法前缀 —— 否则 markdown 目录里的
# 锚点链接 "[服务概述](#1-服务概述)" 会被当成标签。Obsidian 的标签也不能纯数字开头。
_INLINE_TAG_RE = re.compile(r"(?:^|\s)#(?!\d+(?:\s|$))([A-Za-z0-9_\-/一-鿿]*[A-Za-z_\-/一-鿿][A-Za-z0-9_\-/一-鿿]*)")
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\s*?(?:\r?\n|\Z)", re.DOTALL)
_CODE_FENCE_RE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)


def _ext(path: str) -> str:
    base = path.rsplit("/", 1)[-1]
    return ("." + base.rsplit(".", 1)[-1].lower()) if "." in base else ""


def is_text_path(path: str) -> bool:
    return _ext(path) in TEXT_EXTENSIONS


def is_note_path(path: str) -> bool:
    return _ext(path) == ".md"


def parse_frontmatter_tags(content: str) -> list[str]:
    """从 YAML frontmatter 里取 tags。支持行内列表、块列表和空格分隔三种写法。"""
    m = _FRONTMATTER_RE.match(content)
    if not m:
        return []
    block = m.group(1)
    tags: list[str] = []
    lines = block.splitlines()
    for i, line in enumerate(lines):
        key_match = re.match(r"^(tags?|标签)\s*:\s*(.*)$", line.strip(), re.IGNORECASE)
        if not key_match:
            continue
        inline = key_match.group(2).strip()
        if inline:
            # tags: [a, b]  /  tags: a, b  /  tags: a b
            inline = inline.strip("[]")
            tags += [t.strip().strip("\"'") for t in re.split(r"[,\s]+", inline) if t.strip()]
        else:
            # tags:
            #   - a
            for nxt in lines[i + 1:]:
                item = re.match(r"^\s*-\s*(.+?)\s*$", nxt)
                if not item:
                    break
                tags.append(item.group(1).strip().strip("\"'"))
    return [t for t in tags if t]


def parse_inline_tags(content: str) -> list[str]:
    """正文里的 #tag。先剔除代码块，避免把注释和 CSS 颜色当成标签。"""
    body = _FRONTMATTER_RE.sub("", content)
    body = _CODE_FENCE_RE.sub(" ", body)
    return list(dict.fromkeys(_INLINE_TAG_RE.findall(body)))


def parse_wikilinks(content: str) -> list[str]:
    """[[Target]] / [[Target|alias]] / [[Target#heading]] -> ['Target', ...]"""
    body = _CODE_FENCE_RE.sub(" ", content)
    return list(dict.fromkeys(t.strip() for t in _WIKILINK_RE.findall(body) if t.strip()))


@dataclass
class Note:
    path: str            # vault 内相对路径，如 "工作与学习/AI/MCP.md"
    file_id: str
    size: int
    modified_time: str   # RFC3339
    md5: str | None = None
    content: str | None = None          # 懒加载；md5 变化时失效
    tags: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    @property
    def stem(self) -> str:
        n = self.name
        return n.rsplit(".", 1)[0] if "." in n else n

    @property
    def folder(self) -> str:
        return self.path.rsplit("/", 1)[0] if "/" in self.path else ""


class VaultIndex:
    """vault 的内存视图。所有对外方法都是 async。"""

    def __init__(self, drive_client, *, exclude_dirs: set[str] | None = None,
                 refresh_interval: float = 60.0, concurrency: int = 16):
        self._drive = drive_client
        self.exclude_dirs = exclude_dirs if exclude_dirs is not None else set(DEFAULT_EXCLUDE_DIRS)
        self.refresh_interval = refresh_interval
        self._lock = asyncio.Lock()           # 保护目录树遍历
        self._content_lock = asyncio.Lock()   # 保护正文批量加载
        self._tls = threading.local()
        # 不用 asyncio.to_thread 的默认线程池：它的 max_workers 是 min(32, cpu_count+4)，
        # 这台机器 cpu_count=2 -> 只有 6 个线程。但这里是纯网络 I/O（单次下载 ~700ms），
        # 并发度不该受 CPU 数限制。自建线程池，每线程一个 Drive service。
        self._pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="vault-drive")

        self.notes: dict[str, Note] = {}      # path -> Note
        self.folders: dict[str, str] = {}     # folder path -> folder id（"" 表示 vault 根）
        self._last_walk: float = 0.0

    # ---------- 底层：阻塞调用包成线程 ----------

    def _svc(self):
        """当前线程专属的 Drive service。

        googleapiclient 的 Resource 对象共享一个 httplib2.Http，跨线程并发调用会
        破坏其内部状态（表现为 `malloc(): invalid size` 之类的原生崩溃）。
        asyncio.to_thread 用的是固定大小的线程池，所以每线程 build 一次即可复用。
        """
        svc = getattr(self._tls, "service", None)
        if svc is None:
            if self._drive.credentials is None:
                raise RuntimeError("Drive 客户端未认证")
            # static_discovery=True 用打包在库里的 discovery 文档，避免每个线程
            # build 时都去网络拉一次（那会让并发加载退化成串行等待）。
            svc = build("drive", "v3", credentials=self._drive.credentials,
                        cache_discovery=False, static_discovery=True)
            self._tls.service = svc
        return svc

    def _root_id(self) -> str:
        return self._drive._effective_root()

    def _blocking_list_children(self, parent_id: str) -> list[dict]:
        out, page_token = [], None
        while True:
            resp = self._svc().files().list(
                q=f"'{parent_id}' in parents and trashed=false",
                fields="nextPageToken, files(id, name, mimeType, modifiedTime, md5Checksum, size)",
                pageSize=1000,
                pageToken=page_token,
            ).execute()
            out.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                return out

    def _blocking_download_text(self, file_id: str) -> str:
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, self._svc().files().get_media(fileId=file_id))
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue().decode("utf-8", errors="replace")

    def _blocking_upload_text(self, file_id: str, text: str) -> dict:
        media = MediaIoBaseUpload(io.BytesIO(text.encode("utf-8")),
                                  mimetype="text/markdown", resumable=False)
        return self._svc().files().update(
            fileId=file_id, media_body=media,
            fields="id, name, modifiedTime, md5Checksum, size",
        ).execute()

    def _blocking_create_text(self, name: str, parent_id: str, text: str) -> dict:
        media = MediaIoBaseUpload(io.BytesIO(text.encode("utf-8")),
                                  mimetype="text/markdown", resumable=False)
        return self._svc().files().create(
            body={"name": name, "parents": [parent_id]}, media_body=media,
            fields="id, name, modifiedTime, md5Checksum, size",
        ).execute()

    def _blocking_create_folder(self, name: str, parent_id: str) -> dict:
        return self._svc().files().create(
            body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
            fields="id, name",
        ).execute()

    async def _in_thread(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    def close(self) -> None:
        self._pool.shutdown(wait=False)

    # ---------- 索引构建 ----------

    async def refresh(self, *, force: bool = False) -> None:
        """重走目录树，更新 path->Note 映射。内容按 md5 判定是否需要重新拉取。"""
        async with self._lock:
            if not force and (time.monotonic() - self._last_walk) < self.refresh_interval:
                return
            started = time.monotonic()
            notes: dict[str, Note] = {}
            folders: dict[str, str] = {"": self._root_id()}

            async def walk(folder_id: str, prefix: str) -> None:
                try:
                    children = await self._in_thread(self._blocking_list_children, folder_id)
                except HttpError as e:
                    logger.warning("列出目录失败 %s: %s", prefix or "/", e)
                    return
                subdirs = []
                for f in children:
                    name = f["name"]
                    path = f"{prefix}/{name}" if prefix else name
                    if f.get("mimeType") == FOLDER_MIME:
                        if name in self.exclude_dirs:
                            continue
                        folders[path] = f["id"]
                        subdirs.append((f["id"], path))
                    else:
                        prev = self.notes.get(path)
                        md5 = f.get("md5Checksum")
                        note = Note(
                            path=path, file_id=f["id"],
                            size=int(f.get("size") or 0),
                            modified_time=f.get("modifiedTime", ""),
                            md5=md5,
                        )
                        # 内容没变就沿用旧的缓存与派生索引
                        if prev and prev.file_id == f["id"] and prev.md5 and prev.md5 == md5:
                            note.content, note.tags, note.links = prev.content, prev.tags, prev.links
                        notes[path] = note
                # 同层子目录并发下钻
                if subdirs:
                    await asyncio.gather(*(walk(fid, p) for fid, p in subdirs))

            await walk(self._root_id(), "")
            self.notes, self.folders = notes, folders
            self._last_walk = time.monotonic()
            logger.info("索引刷新完成：%d 个文件 / %d 个目录，耗时 %.1fs",
                        len(notes), len(folders), time.monotonic() - started)

    async def ensure_fresh(self) -> None:
        if not self.notes or (time.monotonic() - self._last_walk) >= self.refresh_interval:
            await self.refresh()

    async def load_content(self, paths: list[str]) -> None:
        """并发拉取指定笔记的正文，并重建其 tag / link 派生索引。

        必须持锁：后台预热和前台工具调用会同时走到这里，各自筛出 content 为 None
        的目标，导致同一批文件被下载两遍。持锁后，后到的那次会等前一次写完 content，
        再筛 targets 时就已经是空集了。
        """
        async with self._content_lock:
            await self._load_content_locked(paths)

    async def _load_content_locked(self, paths: list[str]) -> None:
        targets = [p for p in paths if p in self.notes and self.notes[p].content is None]
        if not targets:
            return

        async def one(path: str) -> None:
            note = self.notes[path]
            try:
                text = await self._in_thread(self._blocking_download_text, note.file_id)
            except Exception as e:  # 单篇失败不应拖垮整次索引
                logger.warning("读取失败 %s: %s", path, e)
                note.content = ""
                return
            self._apply_content(note, text)

        await asyncio.gather(*(one(p) for p in targets))

    @staticmethod
    def _apply_content(note: Note, text: str) -> None:
        note.content = text
        if is_note_path(note.path):
            # 去重：同一个标签常常在 frontmatter 的 tags: 和正文末尾的 #tag 里各写一遍，
            # 直接拼接会让该笔记在 find_by_tag 里出现两次、list_tags 的篇数也虚高。
            note.tags = list(dict.fromkeys(
                parse_frontmatter_tags(text) + parse_inline_tags(text)
            ))
            note.links = parse_wikilinks(text)

    async def ensure_all_notes_loaded(self) -> None:
        """search / backlinks / tags 之前调用：确保所有 .md 的正文都在内存里。"""
        await self.ensure_fresh()
        await self.load_content([p for p in self.notes if is_note_path(p)])

    # ---------- 查询 ----------

    def get(self, path: str) -> Note | None:
        return self.notes.get(self._norm(path))

    @staticmethod
    def _norm(path: str) -> str:
        return path.strip().strip("/").replace("\\", "/")

    def resolve_link(self, target: str) -> str | None:
        """把 wikilink 目标解析成 vault 路径，遵循 Obsidian 的 basename 匹配规则。"""
        t = self._norm(target)
        for candidate in (t, f"{t}.md"):
            if candidate in self.notes:
                return candidate
        stem = t.rsplit("/", 1)[-1]
        matches = [p for p, n in self.notes.items() if is_note_path(p) and n.stem == stem]
        if len(matches) == 1:
            return matches[0]
        if matches:  # 同名多篇：取路径最短的，与 Obsidian 行为一致
            return min(matches, key=lambda p: (p.count("/"), len(p)))
        return None

    def backlinks(self, path: str) -> list[tuple[str, list[str]]]:
        """返回 [(来源路径, [命中的原始链接文本]), ...]"""
        target = self._norm(path)
        out = []
        for src, note in self.notes.items():
            if src == target or not note.links:
                continue
            hits = [ln for ln in note.links if self.resolve_link(ln) == target]
            if hits:
                out.append((src, hits))
        return sorted(out)

    def all_tags(self) -> dict[str, list[str]]:
        """标签 -> 笔记路径。用 set 收集，同一篇不会因为标签写了两处而被算两次。"""
        tags: dict[str, set[str]] = {}
        for path, note in self.notes.items():
            for t in note.tags:
                tags.setdefault(t, set()).add(path)
        return {k: sorted(v) for k, v in sorted(tags.items())}

    def search(self, query: str, *, in_content: bool = True, in_title: bool = True,
               max_results: int = 30, context_chars: int = 120) -> list[dict]:
        """大小写不敏感的子串搜索，返回命中片段。"""
        q = query.strip()
        if not q:
            return []
        ql = q.lower()
        results: list[dict] = []
        for path in sorted(self.notes):
            note = self.notes[path]
            title_hit = in_title and ql in note.stem.lower()
            snippets: list[str] = []
            if in_content and note.content:
                lowered = note.content.lower()
                start = 0
                while len(snippets) < 3:
                    idx = lowered.find(ql, start)
                    if idx < 0:
                        break
                    a = max(0, idx - context_chars // 2)
                    b = min(len(note.content), idx + len(q) + context_chars // 2)
                    snippets.append(
                        ("…" if a > 0 else "")
                        + note.content[a:b].replace("\n", " ").strip()
                        + ("…" if b < len(note.content) else "")
                    )
                    start = idx + len(q)
            if title_hit or snippets:
                results.append({"path": path, "title_match": title_hit, "snippets": snippets})
            if len(results) >= max_results:
                break
        # 标题命中排前面
        return sorted(results, key=lambda r: (not r["title_match"], r["path"]))

    # ---------- 写入 ----------

    async def ensure_folder(self, folder_path: str) -> str:
        """确保目录路径存在（逐级创建），返回最末级目录 id。"""
        folder_path = self._norm(folder_path)
        if not folder_path:
            return self._root_id()
        if folder_path in self.folders:
            return self.folders[folder_path]
        parent_id, walked = self._root_id(), ""
        for segment in folder_path.split("/"):
            walked = f"{walked}/{segment}" if walked else segment
            if walked in self.folders:
                parent_id = self.folders[walked]
                continue
            created = await self._in_thread(self._blocking_create_folder, segment, parent_id)
            parent_id = created["id"]
            self.folders[walked] = parent_id
            logger.info("已创建目录: %s", walked)
        return parent_id

    async def write_new(self, path: str, content: str) -> Note:
        path = self._norm(path)
        if path in self.notes:
            raise FileExistsError(f"已存在同路径笔记: {path}")
        folder, name = (path.rsplit("/", 1) if "/" in path else ("", path))
        parent_id = await self.ensure_folder(folder)
        meta = await self._in_thread(self._blocking_create_text, name, parent_id, content)
        note = Note(path=path, file_id=meta["id"], size=int(meta.get("size") or len(content.encode())),
                    modified_time=meta.get("modifiedTime", ""), md5=meta.get("md5Checksum"))
        self._apply_content(note, content)
        self.notes[path] = note
        return note

    async def overwrite(self, note: Note, content: str) -> Note:
        meta = await self._in_thread(self._blocking_upload_text, note.file_id, content)
        note.size = int(meta.get("size") or len(content.encode()))
        note.modified_time = meta.get("modifiedTime", "")
        note.md5 = meta.get("md5Checksum")
        self._apply_content(note, content)
        return note

    async def read_fresh(self, note: Note) -> str:
        """绕过缓存直接拉远端最新内容 —— patch 前必须用它，避免覆盖 iPhone 端的改动。"""
        text = await self._in_thread(self._blocking_download_text, note.file_id)
        self._apply_content(note, text)
        return text

    async def delete(self, note: Note) -> None:
        await self._in_thread(self._drive_delete, note.file_id)
        self.notes.pop(note.path, None)

    def _drive_delete(self, file_id: str) -> None:
        # 移到回收站而非彻底删除，30 天内可在 Drive 里恢复
        self._svc().files().update(fileId=file_id, body={"trashed": True}).execute()

    async def move(self, note: Note, new_path: str) -> Note:
        new_path = self._norm(new_path)
        if new_path in self.notes:
            raise FileExistsError(f"目标路径已存在: {new_path}")
        new_folder, new_name = (new_path.rsplit("/", 1) if "/" in new_path else ("", new_path))
        new_parent = await self.ensure_folder(new_folder)
        await self._in_thread(self._drive_move, note.file_id, new_parent, new_name)
        self.notes.pop(note.path, None)
        note.path = new_path
        self.notes[new_path] = note
        return note

    def _drive_move(self, file_id: str, new_parent: str, new_name: str) -> dict:
        current = self._svc().files().get(fileId=file_id, fields="parents").execute()
        old_parents = ",".join(current.get("parents", []))
        return self._svc().files().update(
            fileId=file_id, addParents=new_parent, removeParents=old_parents,
            body={"name": new_name}, fields="id, name, parents",
        ).execute()


def exclude_dirs_from_env() -> set[str]:
    raw = os.getenv("VAULT_EXCLUDE_DIRS", "").strip()
    if not raw:
        return set(DEFAULT_EXCLUDE_DIRS)
    return {seg.strip() for seg in raw.split(",") if seg.strip()}
