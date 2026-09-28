#!/usr/bin/env python3
"""
Google Drive API 客户端 —— MCP-Service 各服务共用。

原本内联在 gdrive-mcp/gdrive_mcp_server.py 里，抽出来供 gdrive-mcp 和
obsidian-mcp 共用同一份实现与同一份凭证（config/gdrive/）。

环境变量：
  GDRIVE_CREDS_DIR        凭证目录，默认 ~/.config/gdrive-mcp
  GDRIVE_ROOT_FOLDER_ID   限定根目录；不设则整个 Drive
"""

import json
import logging
import os
import sys
from pathlib import Path

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# stdio 模式下日志必须走 stderr，否则会污染 JSON-RPC 流
logger = logging.getLogger("gdrive-client")
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        stream=sys.stderr,
    )

# Google Drive API 配置 —— 完整 drive 权限以支持读写
SCOPES = ["https://www.googleapis.com/auth/drive"]

# 凭证文件路径（可通过环境变量配置）
CREDENTIALS_DIR = Path(os.getenv("GDRIVE_CREDS_DIR", Path.home() / ".config" / "gdrive-mcp"))
OAUTH_KEYS_FILE = CREDENTIALS_DIR / "gcp-oauth.keys.json"
CREDENTIALS_FILE = CREDENTIALS_DIR / "credentials.json"

# 可选：将操作限定到指定文件夹，所有操作仅在该文件夹及其子文件夹内生效
GDRIVE_ROOT_FOLDER_ID = os.getenv("GDRIVE_ROOT_FOLDER_ID", "").strip() or None



class GoogleDriveClient:
    """Google Drive API 客户端封装"""

    def __init__(self):
        self.service = None
        self.credentials = None
        self.root_folder_id = GDRIVE_ROOT_FOLDER_ID  # 限定根目录，None 表示整个 Drive

    def _effective_root(self) -> str:
        """当前生效的「根目录」ID：若配置了 GDRIVE_ROOT_FOLDER_ID 则用该文件夹，否则用 Drive 的 root"""
        return self.root_folder_id if self.root_folder_id else "root"

    def authenticate(self) -> bool:
        """加载或刷新凭证"""
        creds = None

        # 尝试加载已保存的凭证
        if CREDENTIALS_FILE.exists():
            try:
                with open(CREDENTIALS_FILE, "r") as f:
                    creds_data = json.load(f)
                creds = Credentials.from_authorized_user_info(creds_data, SCOPES)
                logger.info("已加载保存的凭证")
            except Exception as e:
                logger.warning(f"加载凭证失败: {e}")

        # 如果凭证无效，需要重新认证
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                try:
                    from google.auth.transport.requests import Request
                    creds.refresh(Request())
                    logger.info("凭证已刷新")
                except Exception as e:
                    logger.warning(f"刷新凭证失败: {e}")
                    creds = None

            if not creds:
                logger.error("凭证无效，请先调用 GoogleDriveClient().run_auth_flow() 进行认证")
                return False

            # 保存刷新后的凭证
            self._save_credentials(creds)

        # 保留 credentials：googleapiclient 的 service 不是线程安全的（底层 httplib2.Http
        # 被共享），需要并发调用的使用方要用这份凭证各自 build 一个 thread-local service。
        self.credentials = creds
        self.service = build("drive", "v3", credentials=creds)
        logger.info("Google Drive 客户端初始化成功")
        return True

    def run_auth_flow(self) -> bool:
        """运行 OAuth 认证流程（支持无浏览器的服务器环境）"""
        if not OAUTH_KEYS_FILE.exists():
            logger.error(f"OAuth 密钥文件不存在: {OAUTH_KEYS_FILE}")
            logger.error("请从 Google Cloud Console 下载 OAuth 2.0 凭证并保存到该路径")
            return False

        try:
            # 确保目录存在
            CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)

            # 使用 localhost 回调（用户需要从重定向 URL 中复制授权码）
            flow = InstalledAppFlow.from_client_secrets_file(
                str(OAUTH_KEYS_FILE), SCOPES,
                redirect_uri='http://localhost'
            )
            
            # 生成授权 URL
            auth_url, _ = flow.authorization_url(prompt='consent', access_type='offline')
            
            print("\n" + "="*60)
            print("服务器环境认证模式")
            print("="*60)
            print("1. 复制下面的 URL 到浏览器打开：")
            print()
            print(auth_url)
            print()
            print("2. 登录 Google 账号并授权")
            print("3. 授权后浏览器会跳转到一个打不开的页面（这是正常的）")
            print("4. 从浏览器地址栏复制完整的 URL（以 http://localhost:8085/?... 开头）")
            print("5. 将完整 URL 粘贴到下面")
            print("="*60)
            
            redirect_url = input("\n请粘贴完整的重定向 URL: ").strip()
            
            # 从 URL 中提取授权码
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(redirect_url)
            code = parse_qs(parsed.query).get('code', [None])[0]
            
            if not code:
                logger.error("无法从 URL 中提取授权码")
                return False
            
            # 交换授权码获取凭证
            flow.fetch_token(code=code)
            creds = flow.credentials
            
            self._save_credentials(creds)
            logger.info("认证成功！凭证已保存")
            return True
        except Exception as e:
            logger.error(f"认证失败: {e}")
            return False

    def _save_credentials(self, creds: Credentials):
        """保存凭证到文件"""
        CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
        with open(CREDENTIALS_FILE, "w") as f:
            f.write(creds.to_json())
        logger.info(f"凭证已保存到: {CREDENTIALS_FILE}")

    async def list_files(self, page_token: str | None = None, page_size: int = 10, folder_id: str | None = None) -> dict:
        """列出文件。folder_id 传 None 且未配置 GDRIVE_ROOT_FOLDER_ID 时列整个 Drive；否则只列指定/配置的文件夹下"""
        try:
            params = {
                "pageSize": page_size,
                "fields": "nextPageToken, files(id, name, mimeType)",
            }
            if page_token:
                params["pageToken"] = page_token
            # 仅当限定根目录或显式传入 folder_id 时按「某文件夹下」过滤
            if folder_id is not None or self.root_folder_id:
                parent_id = folder_id if folder_id is not None else self._effective_root()
                params["q"] = f"'{parent_id}' in parents and trashed = false"
            result = self.service.files().list(**params).execute()
            return result
        except HttpError as e:
            logger.error(f"列出文件失败: {e}")
            raise

    async def list_folder(self, folder_id: str | None = None, page_size: int = 50) -> list[dict]:
        """
        列出指定文件夹中的文件和子文件夹
        
        Args:
            folder_id: 文件夹ID，None或"root"表示根目录
            page_size: 返回的最大文件数
            
        Returns:
            文件列表，每个文件包含 id, name, mimeType, 以及是否为文件夹的标识
        """
        try:
            # 如果没有指定 folder_id 或为 "root"，则列出当前生效的根目录（可能为配置的限定文件夹）
            if not folder_id or folder_id == "root":
                root_id = self._effective_root()
                query = f"'{root_id}' in parents and trashed = false"
            else:
                query = f"'{folder_id}' in parents and trashed = false"
            
            result = self.service.files().list(
                q=query,
                pageSize=page_size,
                fields="files(id, name, mimeType, size, modifiedTime)",
                orderBy="folder, name",  # 文件夹优先，然后按名称排序
            ).execute()
            
            files = result.get("files", [])
            
            # 添加是否为文件夹的标识
            for f in files:
                f["isFolder"] = f.get("mimeType") == "application/vnd.google-apps.folder"
            
            return files
        except HttpError as e:
            logger.error(f"列出文件夹内容失败: {e}")
            raise

    async def get_file_metadata(self, file_id: str) -> dict:
        """获取文件元数据"""
        try:
            return self.service.files().get(
                fileId=file_id, fields="mimeType, name"
            ).execute()
        except HttpError as e:
            logger.error(f"获取文件元数据失败: {e}")
            raise

    async def read_file(self, file_id: str) -> tuple[str, str | bytes]:
        """
        读取文件内容

        Returns:
            tuple: (mime_type, content)
        """
        try:
            # 获取文件元数据
            metadata = await self.get_file_metadata(file_id)
            mime_type = metadata.get("mimeType", "application/octet-stream")

            # Google Workspace 文件需要导出
            if mime_type.startswith("application/vnd.google-apps"):
                return await self._export_google_file(file_id, mime_type)

            # 普通文件直接下载
            return await self._download_file(file_id, mime_type)

        except HttpError as e:
            logger.error(f"读取文件失败: {e}")
            raise

    async def _export_google_file(self, file_id: str, mime_type: str) -> tuple[str, str]:
        """导出 Google Workspace 文件"""
        # 根据文件类型选择导出格式
        export_mime_map = {
            "application/vnd.google-apps.document": "text/markdown",
            "application/vnd.google-apps.spreadsheet": "text/csv",
            "application/vnd.google-apps.presentation": "text/plain",
            "application/vnd.google-apps.drawing": "image/png",
        }
        export_mime = export_mime_map.get(mime_type, "text/plain")

        result = self.service.files().export(
            fileId=file_id, mimeType=export_mime
        ).execute()

        # 结果可能是 bytes 或 str
        if isinstance(result, bytes):
            result = result.decode("utf-8")

        return export_mime, result

    async def _download_file(self, file_id: str, mime_type: str) -> tuple[str, str | bytes]:
        """下载普通文件"""
        result = self.service.files().get_media(fileId=file_id).execute()

        # 文本文件返回字符串
        if mime_type.startswith("text/") or mime_type == "application/json":
            if isinstance(result, bytes):
                return mime_type, result.decode("utf-8")
            return mime_type, result

        # 二进制文件返回 base64
        if isinstance(result, bytes):
            return mime_type, base64.b64encode(result).decode("utf-8")
        return mime_type, result

    async def _get_file_tree_from_folder(self, folder_id: str, max_files: int, _collected: list) -> list:
        """
        从指定文件夹起递归构建树（用于限定根目录时的 get_file_tree）。
        _collected 用于累计已收集文件数并受 max_files 限制。
        """
        if len(_collected) >= max_files:
            return []
        children = await self.list_folder(folder_id=folder_id, page_size=max_files - len(_collected))
        if not children:
            return []
        nodes = []
        for f in sorted(children, key=lambda x: (not x.get("isFolder"), x.get("name", ""))):
            if len(_collected) >= max_files:
                break
            _collected.append(f)
            node = {
                "name": f["name"],
                "id": f["id"],
                "type": "folder" if f.get("isFolder") else "file",
            }
            if not f.get("isFolder"):
                node["mimeType"] = f.get("mimeType", "unknown")
                if f.get("size"):
                    node["size"] = f["size"]
            if f.get("isFolder"):
                node["children"] = await self._get_file_tree_from_folder(f["id"], max_files, _collected)
            else:
                node["children"] = []
            nodes.append(node)
        return nodes

    async def get_file_tree(self, max_files: int = 500) -> dict:
        """
        获取完整的文件系统树状结构快照。
        若配置了 GDRIVE_ROOT_FOLDER_ID，则只返回该文件夹及其子项；否则返回整个 Drive。
        
        Args:
            max_files: 最大获取文件数（避免超大Drive耗时过长）
            
        Returns:
            树状结构的字典，包含完整的目录层级
        """
        try:
            # 限定根目录时：只从该文件夹递归构建树
            if self.root_folder_id:
                root_info = self.service.files().get(
                    fileId=self.root_folder_id,
                    fields="id, name, mimeType"
                ).execute()
                root_name = root_info.get("name", "根目录")
                _collected = []
                tree = await self._get_file_tree_from_folder(self.root_folder_id, max_files, _collected)
                folder_count = sum(1 for n in _collected if n.get("mimeType") == "application/vnd.google-apps.folder")
                file_count = len(_collected) - folder_count
                return {
                    "tree": [{"name": root_name, "id": self.root_folder_id, "type": "folder", "children": tree}],
                    "stats": {
                        "total_items": len(_collected) + 1,
                        "folders": folder_count + 1,
                        "files": file_count,
                        "truncated": len(_collected) >= max_files,
                    }
                }

            all_files = []
            page_token = None

            # 获取所有文件和文件夹（包含parents信息）
            while len(all_files) < max_files:
                params = {
                    "pageSize": min(100, max_files - len(all_files)),
                    "fields": "nextPageToken, files(id, name, mimeType, parents, size, modifiedTime)",
                    "q": "trashed = false",
                }
                if page_token:
                    params["pageToken"] = page_token

                result = self.service.files().list(**params).execute()
                files = result.get("files", [])
                all_files.extend(files)

                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            # 构建 id -> file 的映射
            file_map = {f["id"]: f for f in all_files}

            # 构建树状结构
            root_children = []
            children_map = {}  # parent_id -> [children]

            for f in all_files:
                f["isFolder"] = f.get("mimeType") == "application/vnd.google-apps.folder"
                parents = f.get("parents", [])

                if not parents or "root" in [p for p in parents if p not in file_map]:
                    root_children.append(f)
                else:
                    for parent_id in parents:
                        if parent_id not in children_map:
                            children_map[parent_id] = []
                        children_map[parent_id].append(f)

            def build_tree(file_list: list, depth: int = 0, max_depth: int = 10) -> list:
                if depth > max_depth:
                    return []
                result = []
                sorted_files = sorted(file_list, key=lambda x: (not x.get("isFolder"), x.get("name", "")))
                for f in sorted_files:
                    node = {
                        "name": f["name"],
                        "id": f["id"],
                        "type": "folder" if f.get("isFolder") else "file",
                    }
                    if not f.get("isFolder"):
                        node["mimeType"] = f.get("mimeType", "unknown")
                        if f.get("size"):
                            node["size"] = f["size"]
                    if f.get("isFolder") and f["id"] in children_map:
                        node["children"] = build_tree(children_map[f["id"]], depth + 1, max_depth)
                    result.append(node)
                return result

            tree = build_tree(root_children)
            folder_count = sum(1 for f in all_files if f.get("isFolder"))
            file_count = len(all_files) - folder_count

            return {
                "tree": tree,
                "stats": {
                    "total_items": len(all_files),
                    "folders": folder_count,
                    "files": file_count,
                    "truncated": len(all_files) >= max_files,
                }
            }

        except HttpError as e:
            logger.error(f"获取文件树失败: {e}")
            raise

    async def search_files(self, query: str, folder_id: str | None = None, page_size: int = 10) -> list[dict]:
        """
        搜索文件
        
        Args:
            query: 搜索关键词
            folder_id: 可选，限制搜索范围到指定文件夹；未指定且配置了 GDRIVE_ROOT_FOLDER_ID 时限定在该文件夹内
            page_size: 返回的最大文件数
        """
        try:
            if folder_id is None and self.root_folder_id:
                folder_id = self.root_folder_id
            # 转义查询字符串
            escaped_query = query.replace("\\", "\\\\").replace("'", "\\'")
            formatted_query = f"fullText contains '{escaped_query}'"
            
            # 如果指定了文件夹，添加父文件夹限制
            if folder_id:
                if folder_id == "root":
                    formatted_query += " and 'root' in parents"
                else:
                    formatted_query += f" and '{folder_id}' in parents"
            
            # 排除已删除的文件
            formatted_query += " and trashed = false"

            result = self.service.files().list(
                q=formatted_query,
                pageSize=page_size,
                fields="files(id, name, mimeType, modifiedTime, size)",
            ).execute()

            return result.get("files", [])
        except HttpError as e:
            logger.error(f"搜索文件失败: {e}")
            raise

    async def create_file(self, name: str, content: str, folder_id: str | None = None, mime_type: str = "text/plain") -> dict:
        """
        创建新文件
        
        Args:
            name: 文件名
            content: 文件内容
            folder_id: 父文件夹ID，None 表示根目录
            mime_type: 文件MIME类型，默认为纯文本
            
        Returns:
            创建的文件信息
        """
        try:
            from googleapiclient.http import MediaInMemoryUpload
            
            if folder_id is None and self.root_folder_id:
                folder_id = self.root_folder_id
            file_metadata = {"name": name}
            if folder_id and folder_id != "root":
                file_metadata["parents"] = [folder_id]
            
            # 根据文件扩展名自动设置 MIME 类型
            if name.endswith(".md"):
                mime_type = "text/markdown"
            elif name.endswith(".json"):
                mime_type = "application/json"
            elif name.endswith(".html"):
                mime_type = "text/html"
            elif name.endswith(".csv"):
                mime_type = "text/csv"
            
            media = MediaInMemoryUpload(
                content.encode("utf-8"),
                mimetype=mime_type,
                resumable=True
            )
            
            file = self.service.files().create(
                body=file_metadata,
                media_body=media,
                fields="id, name, mimeType, webViewLink"
            ).execute()
            
            logger.info(f"文件创建成功: {file['name']} (ID: {file['id']})")
            return file
        except HttpError as e:
            logger.error(f"创建文件失败: {e}")
            raise

    async def update_file(self, file_id: str, content: str, mime_type: str | None = None) -> dict:
        """
        更新文件内容
        
        Args:
            file_id: 文件ID
            content: 新的文件内容
            mime_type: 可选，文件MIME类型
            
        Returns:
            更新后的文件信息
        """
        try:
            from googleapiclient.http import MediaInMemoryUpload
            
            # 先获取文件信息以确定 MIME 类型
            if not mime_type:
                file_info = await self.get_file_metadata(file_id)
                mime_type = file_info.get("mimeType", "text/plain")
            
            media = MediaInMemoryUpload(
                content.encode("utf-8"),
                mimetype=mime_type,
                resumable=True
            )
            
            file = self.service.files().update(
                fileId=file_id,
                media_body=media,
                fields="id, name, mimeType, modifiedTime"
            ).execute()
            
            logger.info(f"文件更新成功: {file['name']} (ID: {file['id']})")
            return file
        except HttpError as e:
            logger.error(f"更新文件失败: {e}")
            raise

    async def create_folder(self, name: str, parent_folder_id: str | None = None) -> dict:
        """
        创建新文件夹
        
        Args:
            name: 文件夹名称
            parent_folder_id: 父文件夹ID，None 表示根目录
            
        Returns:
            创建的文件夹信息
        """
        try:
            if parent_folder_id is None and self.root_folder_id:
                parent_folder_id = self.root_folder_id
            file_metadata = {
                "name": name,
                "mimeType": "application/vnd.google-apps.folder"
            }
            if parent_folder_id and parent_folder_id != "root":
                file_metadata["parents"] = [parent_folder_id]
            
            folder = self.service.files().create(
                body=file_metadata,
                fields="id, name, webViewLink"
            ).execute()
            
            logger.info(f"文件夹创建成功: {folder['name']} (ID: {folder['id']})")
            return folder
        except HttpError as e:
            logger.error(f"创建文件夹失败: {e}")
            raise

    async def delete_file(self, file_id: str) -> bool:
        """
        删除文件或文件夹（移动到回收站）
        
        Args:
            file_id: 文件或文件夹ID
            
        Returns:
            是否删除成功
        """
        try:
            # 使用 trash 而不是永久删除，更安全
            self.service.files().update(
                fileId=file_id,
                body={"trashed": True}
            ).execute()
            
            logger.info(f"文件已移至回收站: {file_id}")
            return True
        except HttpError as e:
            logger.error(f"删除文件失败: {e}")
            raise

    async def move_file(self, file_id: str, new_parent_id: str) -> dict:
        """
        移动文件到新文件夹
        
        Args:
            file_id: 文件ID
            new_parent_id: 新的父文件夹ID
            
        Returns:
            更新后的文件信息
        """
        try:
            # 获取当前父文件夹
            file = self.service.files().get(
                fileId=file_id,
                fields="parents"
            ).execute()
            
            previous_parents = ",".join(file.get("parents", []))
            
            # 移动文件
            file = self.service.files().update(
                fileId=file_id,
                addParents=new_parent_id,
                removeParents=previous_parents,
                fields="id, name, parents"
            ).execute()
            
            logger.info(f"文件移动成功: {file['name']}")
            return file
        except HttpError as e:
            logger.error(f"移动文件失败: {e}")
            raise

