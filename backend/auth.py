"""Multi-user authentication and session management (scrypt + HttpOnly cookie)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
import uuid
from typing import Any

from backend.config import AuretoneConfig
from backend.db import Database

USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,31}$")
MIN_PASSWORD_LEN = 6
MAX_PASSWORD_LEN = 128
SESSION_COOKIE_NAME = "auretone_session"
RO_TOKEN_PREFIX = "at_ro_"
RW_TOKEN_PREFIX = "at_rw_"
VALID_TOKEN_SCOPES = {"read_only", "library_write"}
SUBSONIC_PASSWORD_LEN = 22
# No look-alikes (0/O, 1/l/I): the password may have to be typed on a phone.
SUBSONIC_PASSWORD_ALPHABET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class AuthError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2**14, 8, 1
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode('ascii')}${base64.b64encode(derived).decode('ascii')}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n_s, r_s, p_s, salt_b64, dk_b64 = stored.split("$", 5)
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(dk_b64.encode("ascii"))
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def validate_username(username: str) -> str:
    cleaned = (username or "").strip()
    if not USERNAME_RE.match(cleaned):
        raise AuthError("invalid_username", "用户名需为 2–32 位字母、数字、点、下划线或短横线，且以字母或数字开头", 400)
    return cleaned


def validate_password(password: str) -> str:
    pw = str(password or "")
    if len(pw) < MIN_PASSWORD_LEN or len(pw) > MAX_PASSWORD_LEN:
        raise AuthError("invalid_password", f"密码长度需在 {MIN_PASSWORD_LEN}–{MAX_PASSWORD_LEN} 个字符之间", 400)
    return pw


def _public_user(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"] or row["username"],
        "role": row["role"],
        "is_active": bool(row["is_active"]),
        "can_ondemand_download": bool(row["can_ondemand_download"]),
        "effective_can_ondemand_download": row["role"] == "admin" or bool(row["can_ondemand_download"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _new_subsonic_password() -> str:
    return "".join(secrets.choice(SUBSONIC_PASSWORD_ALPHABET) for _ in range(SUBSONIC_PASSWORD_LEN))


class AuthService:
    def __init__(self, db: Database, cfg: AuretoneConfig) -> None:
        self.db = db
        self.cfg = cfg

    def needs_setup(self) -> bool:
        with self.db.read() as conn:
            count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        return int(count) == 0

    def seed_from_env(self) -> bool:
        if not self.needs_setup():
            return False
        if not self.cfg.admin_user or not self.cfg.admin_password:
            return False
        self.setup_first_admin(self.cfg.admin_user, self.cfg.admin_password, self.cfg.admin_user)
        return True

    def setup_first_admin(self, username: str, password: str, display_name: str = "") -> dict[str, Any]:
        uname = validate_username(username)
        pw = validate_password(password)
        dname = (display_name or uname).strip()[:64] or uname
        now = int(time.time())
        uid = f"usr_{uuid.uuid4().hex[:16]}"
        with self.db.write() as conn:
            count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if int(count) > 0:
                raise AuthError("already_initialized", "系统已初始化管理员账号，请直接登录", 409)
            conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, role, is_active, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'admin', 1, ?, ?)",
                (uid, uname, dname, hash_password(pw), now, now),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        return _public_user(row)

    def create_session(self, user_id: str, user_agent: str = "") -> str:
        raw_token = secrets.token_urlsafe(32)
        tok_hash = hash_session_token(raw_token)
        now = int(time.time())
        expires_at = now + self.cfg.session_ttl_days * 86400
        with self.db.write() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO sessions (token_hash, user_id, created_at, expires_at, last_seen_at, user_agent) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (tok_hash, user_id, now, expires_at, now, (user_agent or "")[:200]),
            )
        return raw_token

    def login(self, username: str, password: str, user_agent: str = "") -> tuple[dict[str, Any], str]:
        uname = (username or "").strip()
        pw = str(password or "")
        if not uname or not pw:
            raise AuthError("invalid_credentials", "请输入用户名和密码", 401)
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
        if not row or not verify_password(pw, row["password_hash"]):
            raise AuthError("invalid_credentials", "用户名或密码错误", 401)
        if not row["is_active"]:
            raise AuthError("account_disabled", "该账号已被停用，请联系管理员", 403)
        token = self.create_session(row["id"], user_agent)
        return _public_user(row), token

    def authenticate_token(self, raw_token: str | None) -> dict[str, Any] | None:
        if not raw_token:
            return None
        tok_hash = hash_session_token(raw_token)
        now = int(time.time())
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT u.*, s.expires_at FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.token_hash = ?",
                (tok_hash,),
            ).fetchone()
        if not row or int(row["expires_at"]) <= now or not row["is_active"]:
            return None
        return _public_user(row)

    def logout(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        tok_hash = hash_session_token(raw_token)
        with self.db.write() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (tok_hash,))

    def update_self(
        self,
        user_id: str,
        *,
        current_password: str | None = None,
        new_username: str | None = None,
        new_display_name: str | None = None,
        new_password: str | None = None,
        current_token: str | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise AuthError("not_found", "用户不存在", 404)

            changing_creds = bool(
                (new_username is not None and new_username.strip().lower() != row["username"].lower())
                or (new_password is not None and new_password != "")
            )
            if changing_creds:
                if not current_password or not verify_password(current_password, row["password_hash"]):
                    raise AuthError("invalid_credentials", "修改用户名或密码需要验证当前密码", 401)

            final_username = row["username"]
            if new_username is not None and new_username.strip():
                candidate = validate_username(new_username)
                conflict = conn.execute(
                    "SELECT id FROM users WHERE username = ? AND id != ?", (candidate, user_id)
                ).fetchone()
                if conflict:
                    raise AuthError("username_taken", "该用户名已被占用", 409)
                final_username = candidate

            final_display = row["display_name"]
            if new_display_name is not None:
                final_display = new_display_name.strip()[:64] or final_username

            final_hash = row["password_hash"]
            pw_changed = False
            if new_password is not None and new_password != "":
                final_hash = hash_password(validate_password(new_password))
                pw_changed = True

            conn.execute(
                "UPDATE users SET username = ?, display_name = ?, password_hash = ?, updated_at = ? WHERE id = ?",
                (final_username, final_display, final_hash, now, user_id),
            )
            if pw_changed:
                keep_hash = hash_session_token(current_token) if current_token else ""
                if keep_hash:
                    conn.execute(
                        "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep_hash)
                    )
                else:
                    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                conn.execute("DELETE FROM subsonic_credentials WHERE user_id = ?", (user_id,))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _public_user(updated)

    # ---- Admin multi-user management -------------------------------------

    def list_users(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY created_at ASC").fetchall()
        return [_public_user(r) for r in rows]

    def create_user(
        self,
        username: str,
        password: str,
        *,
        display_name: str = "",
        role: str = "member",
        can_ondemand_download: bool = False,
    ) -> dict[str, Any]:
        uname = validate_username(username)
        pw = validate_password(password)
        if role not in ("admin", "member"):
            raise AuthError("invalid_role", "角色仅支持 admin 或 member", 400)
        dname = (display_name or uname).strip()[:64] or uname
        now = int(time.time())
        uid = f"usr_{uuid.uuid4().hex[:16]}"
        with self.db.write() as conn:
            exists = conn.execute("SELECT id FROM users WHERE username = ?", (uname,)).fetchone()
            if exists:
                raise AuthError("username_taken", "该用户名已存在", 409)
            conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, role, is_active, can_ondemand_download, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
                (uid, uname, dname, hash_password(pw), role, 1 if can_ondemand_download else 0, now, now),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        return _public_user(row)

    def update_user_admin(
        self,
        target_user_id: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        is_active: bool | None = None,
        reset_password: str | None = None,
        can_ondemand_download: bool | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (target_user_id,)).fetchone()
            if not row:
                raise AuthError("not_found", "用户不存在", 404)

            new_role = row["role"] if role is None else role
            if new_role not in ("admin", "member"):
                raise AuthError("invalid_role", "角色仅支持 admin 或 member", 400)
            new_active = bool(row["is_active"]) if is_active is None else bool(is_active)

            # Prevent locking out the last active admin
            if row["role"] == "admin" and row["is_active"] and (new_role != "admin" or not new_active):
                other_admins = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1 AND id != ?",
                    (target_user_id,),
                ).fetchone()[0]
                if int(other_admins) == 0:
                    raise AuthError("last_admin", "系统至少需要保留一位启用中的管理员", 400)

            new_display = row["display_name"] if display_name is None else (display_name.strip()[:64] or row["username"])
            new_ondemand = bool(row["can_ondemand_download"]) if can_ondemand_download is None else can_ondemand_download
            new_hash = row["password_hash"]
            revoke_sessions = not new_active
            if reset_password is not None and reset_password != "":
                new_hash = hash_password(validate_password(reset_password))
                revoke_sessions = True

            conn.execute(
                "UPDATE users SET display_name = ?, role = ?, is_active = ?, can_ondemand_download = ?, password_hash = ?, "
                "updated_at = ? WHERE id = ?",
                (new_display, new_role, 1 if new_active else 0, 1 if new_ondemand else 0, new_hash, now, target_user_id),
            )
            if revoke_sessions:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (target_user_id,))
                conn.execute("DELETE FROM subsonic_credentials WHERE user_id = ?", (target_user_id,))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (target_user_id,)).fetchone()
        return _public_user(updated)

    def delete_user(self, target_user_id: str, *, actor_user_id: str) -> None:
        if target_user_id == actor_user_id:
            raise AuthError("cannot_delete_self", "不能删除当前正在登录的账号", 400)
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (target_user_id,)).fetchone()
            if not row:
                raise AuthError("not_found", "用户不存在", 404)
            if row["role"] == "admin" and row["is_active"]:
                other_admins = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1 AND id != ?",
                    (target_user_id,),
                ).fetchone()[0]
                if int(other_admins) == 0:
                    raise AuthError("last_admin", "不能删除最后一位管理员", 400)
            conn.execute("DELETE FROM users WHERE id = ?", (target_user_id,))

    # ---- OpenSubsonic client credentials ----------------------------------

    @staticmethod
    def _public_subsonic_credential(row: Any) -> dict[str, Any]:
        return {
            "username": row["username"],
            "password": row["subsonic_password"],
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    def _write_subsonic_credential(self, user_id: str, *, replace: bool) -> dict[str, Any]:
        now = int(time.time())
        on_conflict = (
            "DO UPDATE SET subsonic_password = excluded.subsonic_password, updated_at = excluded.updated_at"
            if replace
            else "DO NOTHING"
        )
        with self.db.write() as conn:
            if not conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
                raise AuthError("not_found", "用户不存在", 404)
            conn.execute(
                "INSERT INTO subsonic_credentials (user_id, subsonic_password, created_at, updated_at) "
                f"VALUES (?, ?, ?, ?) ON CONFLICT(user_id) {on_conflict}",
                (user_id, _new_subsonic_password(), now, now),
            )
            row = conn.execute(
                "SELECT c.*, u.username FROM subsonic_credentials c JOIN users u ON u.id = c.user_id WHERE c.user_id = ?",
                (user_id,),
            ).fetchone()
        return self._public_subsonic_credential(row)

    def get_or_create_subsonic_credential(self, user_id: str) -> dict[str, Any]:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT c.*, u.username FROM subsonic_credentials c JOIN users u ON u.id = c.user_id WHERE c.user_id = ?",
                (user_id,),
            ).fetchone()
        return self._public_subsonic_credential(row) if row else self._write_subsonic_credential(user_id, replace=False)

    def has_subsonic_users(self) -> bool:
        with self.db.read() as conn:
            return conn.execute("SELECT 1 FROM subsonic_credentials LIMIT 1").fetchone() is not None

    def reset_subsonic_credential(self, user_id: str) -> dict[str, Any]:
        return self._write_subsonic_credential(user_id, replace=True)

    def authenticate_subsonic(
        self,
        username: str,
        *,
        password: str | None = None,
        token: str | None = None,
        salt: str | None = None,
    ) -> dict[str, Any] | None:
        """Check Subsonic `t`+`s` or `p` (plain or `enc:<hex>`) against the dedicated client password only."""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT u.*, c.subsonic_password FROM users u JOIN subsonic_credentials c ON c.user_id = u.id "
                "WHERE u.username = ?",
                ((username or "").strip(),),
            ).fetchone()
        # Unknown users go through the same comparison with a throwaway secret.
        secret = row["subsonic_password"] if row else _new_subsonic_password()
        if token and salt:
            expected = hashlib.md5((secret + salt).encode("utf-8"), usedforsecurity=False).hexdigest()
            supplied = token.strip().lower()
        elif password:
            expected, supplied = secret, password
            if password.startswith("enc:"):
                try:
                    supplied = bytes.fromhex(password[4:]).decode("utf-8")
                except ValueError:
                    return None
        else:
            return None
        matches = hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8", "replace"))
        return _public_user(row) if (matches and row and row["is_active"]) else None

    # ---- Read-only API tokens (at_ro_) -----------------------------------

    @staticmethod
    def _public_api_token(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "label": row["label"],
            "token_prefix": row["token_prefix"],
            "scope": row["scope"],
            "created_by_user_id": row["created_by_user_id"],
            "last_used_at": int(row["last_used_at"] or 0),
            "revoked_at": int(row["revoked_at"] or 0),
            "is_revoked": bool(row["revoked_at"]),
            "created_at": int(row["created_at"]),
        }

    def create_api_token(
        self,
        label: str,
        *,
        created_by_user_id: str,
        scope: str = "read_only",
    ) -> tuple[dict[str, Any], str]:
        clean_label = (label or "").strip()[:80]
        if not clean_label:
            raise AuthError("invalid_label", "请填写令牌用途说明（例如：音乐管家建库令牌）", 400)
        clean_scope = (scope or "read_only").strip().lower()
        if clean_scope not in VALID_TOKEN_SCOPES:
            raise AuthError("invalid_scope", "令牌权限仅支持 read_only 或 library_write", 400)
        prefix = RW_TOKEN_PREFIX if clean_scope == "library_write" else RO_TOKEN_PREFIX
        raw_token = prefix + secrets.token_urlsafe(32)
        tok_hash = hash_session_token(raw_token)
        tok_prefix = raw_token[:12] + "…"
        tid = f"tok_{uuid.uuid4().hex[:14]}"
        now = int(time.time())
        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO api_tokens (id, label, token_prefix, token_hash, scope, created_by_user_id, last_used_at, revoked_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?)
                """,
                (tid, clean_label, tok_prefix, tok_hash, clean_scope, created_by_user_id, now),
            )
            row = conn.execute("SELECT * FROM api_tokens WHERE id = ?", (tid,)).fetchone()
        return self._public_api_token(row), raw_token

    def create_read_only_token(self, label: str, *, created_by_user_id: str) -> tuple[dict[str, Any], str]:
        return self.create_api_token(label, created_by_user_id=created_by_user_id, scope="read_only")

    def list_api_tokens(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM api_tokens ORDER BY created_at DESC").fetchall()
        return [self._public_api_token(r) for r in rows]

    def revoke_api_token(self, token_id: str) -> dict[str, Any]:
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM api_tokens WHERE id = ?", (token_id,)).fetchone()
            if not row:
                raise AuthError("not_found", "API 令牌不存在", 404)
            conn.execute("UPDATE api_tokens SET revoked_at = ? WHERE id = ?", (now, token_id))
            updated = conn.execute("SELECT * FROM api_tokens WHERE id = ?", (token_id,)).fetchone()
        return self._public_api_token(updated)

    def authenticate_api_token(self, raw_token: str | None) -> dict[str, Any] | None:
        tok = (raw_token or "").strip()
        if not tok or not (tok.startswith(RO_TOKEN_PREFIX) or tok.startswith(RW_TOKEN_PREFIX)):
            return None
        tok_hash = hash_session_token(tok)
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM api_tokens WHERE token_hash = ? AND revoked_at = 0",
                (tok_hash,),
            ).fetchone()
        if not row:
            return None
        now = int(time.time())
        if now - int(row["last_used_at"] or 0) >= 60:
            try:
                with self.db.write() as conn:
                    conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now, row["id"]))
            except Exception:
                pass
        scope = str(row["scope"] or "read_only")
        return {
            "id": f"tok:{row['id']}",
            "username": f"token:{row['label']}",
            "display_name": row["label"],
            "role": "library_write" if scope == "library_write" else "read_only",
            "scope": scope,
            "is_active": True,
            "is_api_token": True,
        }
