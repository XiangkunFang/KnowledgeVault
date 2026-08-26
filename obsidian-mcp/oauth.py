#!/usr/bin/env python3
"""
单用户 OAuth 2.1 授权服务器。

MCP 规范（2025-06-18）要求远程服务器用 OAuth 做鉴权，而 claude.ai 的自定义连接器
只支持 OAuth 或完全不鉴权 —— 它的 UI 里没有自定义 header 的位置。所以要让公网端点
不等于公开，就得自己当一次授权服务器。

好在 MCP SDK 已经把协议层做完了：元数据端点（RFC 9728 / RFC 8414）、动态客户端注册
（RFC 7591）、PKCE S256 校验、redirect_uri 精确匹配、code 过期、401 的
WWW-Authenticate 头 —— 全部由 SDK 的 handlers 负责。这里只需要：

  1. 存取 client / code / token（SQLite，容器重启后 claude.ai 的连接不掉）
  2. 一个登录闸门：authorize() 不直接发 code，而是把请求挂起、跳到 /login 让人输口令

口令用 bcrypt 校验。token 是不透明随机串 + 服务端存储（比 JWT 好撤销）。
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import bcrypt
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

logger = logging.getLogger("obsidian-mcp.oauth")

ACCESS_TOKEN_TTL = 3600            # 1 小时
REFRESH_TOKEN_TTL = 30 * 24 * 3600  # 30 天
AUTH_CODE_TTL = 60                  # 授权码 60 秒内必须换走
PENDING_TTL = 600                   # 登录页 10 分钟内有效

# 登录失败节流：同一进程内累计失败次数越多，每次校验前的延迟越长
_MAX_DELAY = 5.0


class VaultOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, db_path: str | Path, passphrase_hash: str, public_base_url: str):
        self._db_path = str(db_path)
        self._passphrase_hash = passphrase_hash.encode() if isinstance(passphrase_hash, str) else passphrase_hash
        self._base = public_base_url.rstrip("/")
        self._lock = threading.Lock()
        self._failures = 0
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    # ---------------- SQLite ----------------

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS clients (
                    client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS auth_codes (
                    code TEXT PRIMARY KEY, data TEXT NOT NULL, expires_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS tokens (
                    token TEXT PRIMARY KEY, kind TEXT NOT NULL, data TEXT NOT NULL,
                    expires_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS pending (
                    rid TEXT PRIMARY KEY, data TEXT NOT NULL, expires_at REAL NOT NULL);
                """
            )

    def _gc(self, c: sqlite3.Connection) -> None:
        now = time.time()
        for table in ("auth_codes", "tokens", "pending"):
            c.execute(f"DELETE FROM {table} WHERE expires_at < ?", (now,))

    def _put(self, table: str, key_col: str, key: str, payload: dict, expires_at: float,
             extra: dict[str, Any] | None = None) -> None:
        cols = [key_col, "data", "expires_at"] + list(extra or {})
        vals = [key, json.dumps(payload), expires_at] + list((extra or {}).values())
        with self._lock, self._conn() as c:
            self._gc(c)
            c.execute(
                f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                vals,
            )

    def _get(self, table: str, key_col: str, key: str) -> dict | None:
        with self._lock, self._conn() as c:
            row = c.execute(
                f"SELECT data, expires_at FROM {table} WHERE {key_col} = ?", (key,)
            ).fetchone()
        if row is None or row[1] < time.time():
            return None
        return json.loads(row[0])

    def _delete(self, table: str, key_col: str, key: str) -> None:
        with self._lock, self._conn() as c:
            c.execute(f"DELETE FROM {table} WHERE {key_col} = ?", (key,))

    # ---------------- 客户端注册 ----------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT info FROM clients WHERE client_id = ?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(row[0]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO clients (client_id, info, created_at) VALUES (?,?,?)",
                (client_info.client_id, client_info.model_dump_json(), time.time()),
            )
        logger.info("已注册 OAuth 客户端: %s (%s)",
                    client_info.client_id, client_info.client_name or "未命名")

    # ---------------- 授权：先挂起，跳登录页 ----------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """不直接签发授权码 —— 先把请求挂起，把人送到 /login 输口令。"""
        rid = secrets.token_urlsafe(32)
        self._put("pending", "rid", rid, {
            "client_id": client.client_id,
            "client_name": client.client_name or client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "code_challenge": params.code_challenge,
            "state": params.state,
            "scopes": params.scopes or [],
            "resource": params.resource,
        }, time.time() + PENDING_TTL)
        return f"{self._base}/login?rid={rid}"

    # ---------------- 登录页调用：校验口令并签发授权码 ----------------

    def get_pending(self, rid: str) -> dict | None:
        return self._get("pending", "rid", rid)

    def verify_passphrase(self, passphrase: str) -> bool:
        # 失败越多等越久，挡住暴力尝试（单用户场景不需要更复杂的方案）
        delay = min(_MAX_DELAY, 0.25 * self._failures)
        if delay:
            time.sleep(delay)
        ok = bcrypt.checkpw(passphrase.encode(), self._passphrase_hash)
        self._failures = 0 if ok else self._failures + 1
        if not ok:
            logger.warning("登录口令校验失败（累计 %d 次）", self._failures)
        return ok

    def complete_login(self, rid: str) -> str:
        """口令校验通过后调用：签发一次性授权码，返回该跳转回客户端的 URL。"""
        pend = self.get_pending(rid)
        if pend is None:
            raise KeyError("授权请求已过期，请回到 Claude 重新发起连接")
        self._delete("pending", "rid", rid)

        code = secrets.token_urlsafe(32)
        self._put("auth_codes", "code", code, {
            "client_id": pend["client_id"],
            "redirect_uri": pend["redirect_uri"],
            "redirect_uri_provided_explicitly": pend["redirect_uri_provided_explicitly"],
            "code_challenge": pend["code_challenge"],
            "scopes": pend["scopes"],
            "resource": pend["resource"],
        }, time.time() + AUTH_CODE_TTL)

        logger.info("已为客户端 %s 签发授权码", pend["client_id"])
        return construct_redirect_uri(pend["redirect_uri"], code=code, state=pend["state"])

    # ---------------- 授权码 -> token ----------------

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        data = self._get("auth_codes", "code", authorization_code)
        if data is None or data["client_id"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=data["scopes"],
            expires_at=time.time() + AUTH_CODE_TTL,
            client_id=data["client_id"],
            code_challenge=data["code_challenge"],
            redirect_uri=data["redirect_uri"],
            redirect_uri_provided_explicitly=data["redirect_uri_provided_explicitly"],
            resource=data["resource"],
        )

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        # 授权码一次性：先删掉，重放就失败
        self._delete("auth_codes", "code", authorization_code.code)
        return self._issue_tokens(client.client_id, authorization_code.scopes,
                                  authorization_code.resource)

    # ---------------- refresh ----------------

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        data = self._get("tokens", "token", refresh_token)
        if data is None or data.get("kind") != "refresh" or data["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=data["client_id"],
                            scopes=data["scopes"], expires_at=int(data["expires_at"]))

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        old = self._get("tokens", "token", refresh_token.token) or {}
        # OAuth 2.1 要求公开客户端的 refresh token 轮换：旧的立即作废
        self._delete("tokens", "token", refresh_token.token)
        return self._issue_tokens(client.client_id, scopes or refresh_token.scopes,
                                  old.get("resource"))

    # ---------------- access token 校验 ----------------

    async def load_access_token(self, token: str) -> AccessToken | None:
        data = self._get("tokens", "token", token)
        if data is None or data.get("kind") != "access":
            return None
        return AccessToken(token=token, client_id=data["client_id"], scopes=data["scopes"],
                           expires_at=int(data["expires_at"]), resource=data.get("resource"))

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._delete("tokens", "token", token.token)

    async def exchange_identity_assertion(self, client, params) -> OAuthToken:  # pragma: no cover
        # AuthSettings.identity_assertion_enabled 默认 False，此路径不会被调用
        raise NotImplementedError("本服务不支持 identity assertion 换 token")

    # ---------------- 内部 ----------------

    def _issue_tokens(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = time.time()
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        for tok, kind, ttl in ((access, "access", ACCESS_TOKEN_TTL),
                               (refresh, "refresh", REFRESH_TOKEN_TTL)):
            self._put("tokens", "token", tok,
                      {"kind": kind, "client_id": client_id, "scopes": scopes,
                       "resource": resource, "expires_at": now + ttl},
                      now + ttl, extra={"kind": kind})
        return OAuthToken(access_token=access, token_type="Bearer",
                          expires_in=ACCESS_TOKEN_TTL, refresh_token=refresh,
                          scope=" ".join(scopes) if scopes else None)


# ============================ 登录页 ============================

_LOGIN_HTML = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>连接到 {vault}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font: 15px/1.6 -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
         display: grid; place-items: center; min-height: 100vh; margin: 0;
         background: Canvas; color: CanvasText; }}
  form {{ width: min(92vw, 27rem); padding: 2rem; border: 1px solid color-mix(in srgb, CanvasText 18%, transparent);
          border-radius: 14px; }}
  h1 {{ font-size: 1.15rem; margin: 0 0 .35rem; }}
  p {{ margin: 0 0 1.4rem; opacity: .7; font-size: .9rem; }}
  input {{ width: 100%; box-sizing: border-box; padding: .7rem .8rem; font-size: 1rem;
           border: 1px solid color-mix(in srgb, CanvasText 28%, transparent);
           border-radius: 9px; background: Canvas; color: CanvasText; }}
  button {{ width: 100%; margin-top: .9rem; padding: .7rem; font-size: 1rem; font-weight: 600;
            border: 0; border-radius: 9px; background: CanvasText; color: Canvas; cursor: pointer; }}
  .err {{ margin: 0 0 1rem; padding: .6rem .8rem; border-radius: 8px; font-size: .88rem;
          background: color-mix(in srgb, #d33 16%, transparent); color: #d33; }}
</style>
<form method="post" action="/login">
  <h1>{client} 请求访问「{vault}」</h1>
  <p>授权后它将能读取和修改你的知识库。</p>
  {error}
  <input type="hidden" name="rid" value="{rid}">
  <input type="password" name="passphrase" placeholder="口令" autofocus autocomplete="current-password" required>
  <button type="submit">授权</button>
</form>
"""


def render_login(rid: str, client_name: str, vault_name: str, error: str = "") -> str:
    err_html = f'<p class="err">{error}</p>' if error else ""
    return _LOGIN_HTML.format(rid=rid, client=_esc(client_name), vault=_esc(vault_name), error=err_html)


def _esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))
