"""Interactive two-step (password + 2FA) Hiro login sessions driven through a PTY.

Security invariants:
- the password only ever touches a 0600 temp file handed to ``--password-file``; never argv, DB, logs or API output;
- each session's worker thread exclusively owns its PTY, child process and temp files, and releases all of them in
  one ``finally`` block whatever the outcome (success, failure, cancel, timeout or service shutdown);
- everything reported to the frontend goes through ``_redact``.
"""

from __future__ import annotations

import json
import logging
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import termios
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.apple.account_pool import AccountPool, AccountPoolError
from backend.apple.hiro_runner import HiroRunner
from backend.apple.storefronts import detect_storefront_from_state_dir, is_state_ready
from backend.config import AuretoneConfig

logger = logging.getLogger("auretone.hiro_login")

STAGING_PREFIX = ".login_"
ACTIVE_STATUSES = ("starting", "awaiting_2fa", "verifying")
MAX_ACTIVE_SESSIONS = 4
FINISHED_RETENTION_SECS = 600
CHECK_TIMEOUT_SECS = 15.0
TERMINATE_GRACE_SECS = 2.0
MAX_TRANSCRIPT_BYTES = 64_000
# A relogin that does not succeed must not leave the previously working session half-written.
SESSION_FILES = ("session.json", "store.json")

EMAIL_RE = re.compile(r"[^\s@\-][^\s@]*@[^\s@]+\.[^\s@]+")
ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
PROMPT_RE = re.compile(
    r"two[\s-]?factor|\b2fa\b|(?:verification|security)\s+code|6[\s-]?digit|six[\s-]?digit|enter\s+(?:the\s+)?code|验证码|驗證碼",
    re.IGNORECASE,
)
SECRET_FIELD_RE = re.compile(
    r"(?i)([\"']?[\w-]*(?:token|cookie|passwd|password|secret|dsid|authorization)[\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}]+)"
)
LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_\-.]{32,}")

# First match wins; hints are deliberately specific so unknown errors fall through to the redacted CLI text.
ERROR_HINTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-22947|(?:verification|security|2fa|two-factor) code[^\n]*(?:reject|invalid|incorrect|wrong|expired)|(?:invalid|incorrect|wrong) (?:verification|security|2fa|two-factor) code", re.I),
        "双重认证验证码不正确或已失效，请重新登录并使用最新验证码",
    ),
    (re.compile(r"\b429\b|too many requests|rate limit", re.I), "Apple 登录请求过于频繁，请稍后再试"),
    (re.compile(r"account[^\n]*(?:locked|disabled)", re.I), "该 Apple 账号已被锁定或停用，请先在 Apple 官网处理"),
    (re.compile(r"-5000\b|badlogin|(?:incorrect|invalid|wrong)[^\n]*password|password[^\n]*(?:incorrect|invalid|wrong)", re.I), "Apple ID 或密码不正确"),
    (re.compile(r"transport failure|timed out|connection (?:refused|reset)|name resolution|network is unreachable", re.I), "无法连接 Apple 登录服务，请检查网络后重试"),
)


@dataclass
class LoginSession:
    id: str
    label: str
    account_id: str | None
    deadline: float  # monotonic
    created_at: int
    expires_at: int
    status: str = "starting"
    error: str = ""
    error_detail: str = ""
    account: dict[str, Any] | None = None
    finished_at: int = 0
    secrets: list[str] = field(default_factory=list, repr=False)
    pending_code: str = field(default="", repr=False)
    transcript: str = field(default="", repr=False)
    stop_reason: str = ""  # "cancelled" once a cancel/shutdown was requested
    thread: threading.Thread | None = field(default=None, repr=False)


def _redact(text: str, secrets: list[str]) -> str:
    out = ANSI_RE.sub("", text).replace("\r", "\n")
    out = "".join(ch for ch in out if ch in "\n\t" or ch.isprintable())
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        # repr/JSON-escaped forms can appear in tracebacks or structured errors
        for form in {secret, repr(secret)[1:-1], json.dumps(secret)[1:-1]}:
            out = out.replace(form, "•••")
    out = SECRET_FIELD_RE.sub(r"\1•••", out)
    return LONG_TOKEN_RE.sub("•••", out)


def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("AURETONE_ADMIN_PASSWORD", "AURETONE_AMP_TOKEN")}
    env.update(TERM="dumb", NO_COLOR="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    return env


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """SIGTERM the child's whole process group, then SIGKILL whatever is left."""
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=TERMINATE_GRACE_SECS)
        except subprocess.TimeoutExpired:
            pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


class HiroLoginManager:
    def __init__(self, cfg: AuretoneConfig, pool: AccountPool, hiro: HiroRunner) -> None:
        self.cfg = cfg
        self.pool = pool
        self.hiro = hiro
        self._lock = threading.RLock()
        self._sessions: dict[str, LoginSession] = {}
        self._closed = False
        self._sweep_leftovers()

    def _sweep_leftovers(self) -> None:
        """Remove staging dirs and password files orphaned by a hard-killed previous process."""
        for path in self.cfg.accounts_dir.glob(f"{STAGING_PREFIX}*"):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)

    # ---- public API ------------------------------------------------------

    def start(
        self,
        *,
        email: str,
        password: str,
        label: str = "",
        account_id: str | None = None,
        two_factor_code: str | None = None,
        no_library_init: bool = True,
    ) -> dict[str, Any]:
        clean_email = (email or "").strip()
        if len(clean_email) > 254 or not EMAIL_RE.fullmatch(clean_email):
            raise AccountPoolError("invalid_email", "请填写有效的 Apple ID 邮箱")
        if not password or len(password) > 256 or any(c in password for c in "\r\n\0"):
            raise AccountPoolError("invalid_password", "请填写有效的 Apple ID 密码")
        code = self._validate_code(two_factor_code) if (two_factor_code or "").strip() else ""
        clean_label = (label or "").strip()[:80]
        state_dir: Path | None = None
        if account_id:
            existing = self.pool.get_account(account_id)
            if not existing:
                raise AccountPoolError("not_found", "账号不存在", 404)
            clean_label = existing["label"]
            state_dir = Path(existing["state_dir"])
        elif not clean_label:
            raise AccountPoolError("invalid_label", "请填写账号别名（例如：美区主号 / 港区备用）")
        if not self.hiro.is_available():
            raise AccountPoolError("hiro_unavailable", "找不到 Hiro 可执行文件，无法登录", 503)

        timeout = self.cfg.login_timeout_secs
        now = int(time.time())
        sess = LoginSession(
            id=f"lgn_{uuid.uuid4().hex}",
            label=clean_label,
            account_id=account_id or None,
            deadline=time.monotonic() + timeout,
            created_at=now,
            expires_at=now + int(timeout),
            secrets=[password, code],
        )
        sess.thread = threading.Thread(
            target=self._run,
            args=(sess, clean_email, password, code, no_library_init, state_dir),
            name=f"hiro-login-{sess.id[-6:]}",
            daemon=True,
        )
        with self._lock:
            self._purge_finished()
            if self._closed:
                raise AccountPoolError("shutting_down", "服务正在关闭，请稍后再试", 503)
            active = [s for s in self._sessions.values() if s.status in ACTIVE_STATUSES]
            if account_id and any(s.account_id == account_id for s in active):
                raise AccountPoolError("login_in_progress", "该账号已有进行中的登录，请先完成或取消", 409)
            if len(active) >= MAX_ACTIVE_SESSIONS:
                raise AccountPoolError("too_many_logins", "同时进行的登录过多，请先完成或取消其他登录", 429)
            self._sessions[sess.id] = sess
            sess.thread.start()
            return self._snapshot(sess)

    def get(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            self._purge_finished()
            return self._snapshot(self._require(session_id))

    def submit_2fa(self, session_id: str, code: str) -> dict[str, Any]:
        with self._lock:
            sess = self._require(session_id)
            clean = self._validate_code(code)
            if sess.status != "awaiting_2fa" or sess.stop_reason:
                raise AccountPoolError("not_awaiting_2fa", "当前登录会话不在等待验证码的状态", 409)
            sess.secrets.append(clean)
            sess.pending_code = clean
            sess.status = "verifying"
            return self._snapshot(sess)

    def cancel(self, session_id: str) -> dict[str, Any]:
        """Stop a session and return only after its process and temp files are gone. Idempotent."""
        with self._lock:
            sess = self._require(session_id)
        self._stop(sess)
        with self._lock:
            return self._snapshot(sess)

    def cancel_for_account(self, account_id: str) -> None:
        with self._lock:
            targets = [s for s in self._sessions.values() if s.account_id == account_id]
        for sess in targets:
            self._stop(sess)

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            targets = list(self._sessions.values())
            for sess in targets:
                self._request_stop(sess)
        for sess in targets:
            self._stop(sess)

    def check_session(self, account_id: str) -> dict[str, Any]:
        """Probe one account's session online. ``status`` separates expired from could-not-verify."""
        account = self.pool.get_account(account_id)
        if not account:
            raise AccountPoolError("not_found", "账号不存在", 404)
        state_dir = Path(account["state_dir"])
        ready = is_state_ready(state_dir)
        if not ready:
            status, summary = "not_ready", "尚未登录：会话目录中没有可用的 session.json"
        elif not self.hiro.is_available():
            status, summary = "unknown", "找不到 Hiro 可执行文件，无法检测"
        else:
            status, summary = self._probe_session(state_dir)
        storefront = detect_storefront_from_state_dir(state_dir)
        if storefront:
            self.pool.update_account(account_id, storefront=storefront)
        return {
            "ok": True,
            "valid": status == "valid",
            "status": status,
            "state_ready": ready,
            "storefront": storefront or account["storefront"],
            "summary": summary,
            "checked_at": int(time.time()),
        }

    # ---- session bookkeeping ---------------------------------------------

    @staticmethod
    def _validate_code(code: str | None) -> str:
        clean = re.sub(r"[\s-]", "", str(code or ""))
        if not re.fullmatch(r"[0-9]{6}", clean):
            raise AccountPoolError("invalid_code", "请输入 6 位数字验证码")
        return clean

    def _require(self, session_id: str) -> LoginSession:
        sess = self._sessions.get(session_id)
        if not sess:
            raise AccountPoolError("login_session_not_found", "登录会话不存在或已过期", 404)
        return sess

    def _purge_finished(self) -> None:
        cutoff = int(time.time()) - FINISHED_RETENTION_SECS
        for sid in [s.id for s in self._sessions.values() if s.finished_at and s.finished_at < cutoff]:
            del self._sessions[sid]

    @staticmethod
    def _snapshot(sess: LoginSession) -> dict[str, Any]:
        return {
            "id": sess.id,
            "status": sess.status,
            "label": sess.label,
            "account_id": sess.account_id,
            "is_relogin": sess.account_id is not None,
            "error": sess.error,
            "error_detail": sess.error_detail,
            "account": sess.account,
            "created_at": sess.created_at,
            "expires_at": sess.expires_at,
        }

    @staticmethod
    def _request_stop(sess: LoginSession) -> None:
        if sess.status in ACTIVE_STATUSES:
            sess.stop_reason = "cancelled"

    def _stop(self, sess: LoginSession) -> None:
        with self._lock:
            self._request_stop(sess)
        if sess.thread and sess.thread is not threading.current_thread():
            sess.thread.join(timeout=TERMINATE_GRACE_SECS + 5)

    # ---- worker ----------------------------------------------------------

    def _run(
        self,
        sess: LoginSession,
        email: str,
        password: str,
        code: str,
        no_library_init: bool,
        relogin_dir: Path | None,
    ) -> None:
        base = self.cfg.accounts_dir / f"{STAGING_PREFIX}{sess.id}"
        staging = relogin_dir or base
        pw_file = base.with_name(base.name + ".pw")
        backup: dict[str, bytes | None] = {}
        proc: subprocess.Popen[bytes] | None = None
        fds: list[int] = []
        outcome, error, detail = "failed", "登录失败，请重试", ""
        account: dict[str, Any] | None = None
        try:
            staging.mkdir(mode=0o700, parents=True, exist_ok=relogin_dir is not None)
            if relogin_dir is not None:
                backup = {n: self._read_optional(staging / n) for n in SESSION_FILES}
            pw_fd = os.open(pw_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(pw_fd, "w", encoding="utf-8") as fh:
                fh.write(password)

            cmd = [self.cfg.hiro_bin, "login", "--email", email, "--password-file", str(pw_file), "--state", str(staging)]
            if no_library_init:
                cmd.append("--no-library-init")
            if code:
                cmd += ["--two-factor", code]
            master, slave = pty.openpty()
            fds += [master, slave]
            attrs = termios.tcgetattr(slave)
            attrs[3] &= ~termios.ECHO  # never echo the 2FA code back into the transcript
            termios.tcsetattr(slave, termios.TCSANOW, attrs)
            os.set_blocking(master, False)
            proc = subprocess.Popen(
                cmd, stdin=slave, stdout=slave, stderr=slave, env=_clean_env(), start_new_session=True
            )
            stopped = self._pump(sess, proc, master, pw_file)
            if stopped:
                outcome = stopped
            elif proc.returncode == 0 and is_state_ready(staging):
                with self._lock:
                    # Past this point a concurrent cancel is too late: the account is being committed.
                    if sess.stop_reason:
                        outcome = "cancelled"
                    else:
                        account = self._commit(sess, staging)
                        outcome = "succeeded"
            else:
                error, detail = self._describe_failure(sess, proc.returncode)
        except AccountPoolError as exc:
            outcome, error = "failed", exc.message
        except Exception as exc:  # boundary: worker threads must always reach a terminal state
            logger.warning("login session %s crashed: %s", sess.id[-6:], type(exc).__name__)
            outcome, error = "failed", f"登录过程出现内部错误（{type(exc).__name__}）"
        finally:
            try:
                if proc is not None:
                    _kill_group(proc)
            finally:
                for fd in fds:
                    os.close(fd)
                pw_file.unlink(missing_ok=True)
                if relogin_dir is None:
                    shutil.rmtree(base, ignore_errors=True)  # already renamed away on success
                elif outcome != "succeeded":
                    try:
                        self._restore(staging, backup)
                    except OSError as exc:
                        logger.warning("login session %s: session restore failed: %s", sess.id[-6:], type(exc).__name__)
                with self._lock:
                    sess.account = account
                    if outcome == "failed":
                        sess.error, sess.error_detail = error, detail
                    elif outcome == "expired":
                        sess.error = "登录超时，请重新发起登录"
                    sess.secrets.clear()
                    sess.pending_code = sess.transcript = ""
                    sess.finished_at = int(time.time())
                    sess.status = outcome
                logger.info("login session %s finished: %s", sess.id[-6:], outcome)

    def _pump(self, sess: LoginSession, proc: subprocess.Popen[bytes], master: int, pw_file: Path) -> str:
        """Drive the PTY dialogue until the child exits ("") or must be stopped ("cancelled"/"expired").

        Exit is detected by poll(), not by the platform-dependent EOF/EIO of PTY masters; the parent keeps
        its slave fd open so trailing output stays readable after the child is gone.
        """
        raw = b""
        submitted = False
        last_output = time.monotonic()
        while True:
            exited = proc.poll() is not None
            readable, _, _ = select.select([master], [], [], 0 if exited else 0.1)
            if readable:
                try:
                    chunk = os.read(master, 65536)
                except OSError:  # EIO is how Linux reports a hung-up PTY
                    chunk = b""
                if chunk:
                    last_output = time.monotonic()
                    raw = (raw + chunk)[-MAX_TRANSCRIPT_BYTES:]
                    sess.transcript = raw.decode("utf-8", "replace")
                else:
                    readable = []
                    if not exited:
                        time.sleep(0.05)  # hung up but still alive: don't spin until it exits
            if exited and not readable:
                return ""
            if sess.stop_reason:
                return "cancelled"
            if time.monotonic() >= sess.deadline:
                return "expired"
            if exited:
                continue

            with self._lock:
                code, sess.pending_code = sess.pending_code, ""
            if code:
                raw = b""  # only output after the submission can be a new prompt or the relevant error
                submitted = True
                os.write(master, code.encode("ascii") + b"\n")
                last_output = time.monotonic()
                continue

            quiet = time.monotonic() - last_output
            text = ANSI_RE.sub("", raw.decode("utf-8", "replace"))
            if sess.status != "awaiting_2fa" and quiet >= 0.15 and self._is_prompting(text, submitted, quiet):
                pw_file.unlink(missing_ok=True)  # Hiro has read it before talking to Apple
                with self._lock:
                    sess.status = "awaiting_2fa"

    @staticmethod
    def _is_prompting(text: str, submitted: bool, quiet: float) -> bool:
        """The child stopped on an input prompt: an unterminated line, or a line ending in a prompt mark."""
        lines = [ln for ln in re.split(r"[\r\n]+", text) if ln.strip()]
        if not lines:
            return False
        last = lines[-1].rstrip()
        looks_open = not text.endswith(("\n", "\r")) or last.endswith((":", "：", "?", "？", ">"))
        if looks_open and PROMPT_RE.search(last):
            return True
        # Some CLIs announce 2FA on a full line and then read stdin silently (or behind a bare "> ").
        return not submitted and quiet >= 1.0 and any(PROMPT_RE.search(ln) for ln in lines[-4:])

    def _commit(self, sess: LoginSession, staging: Path) -> dict[str, Any]:
        if sess.account_id is None:
            return self.pool.adopt_state_dir(staging, sess.label)
        return self.pool.update_account(
            sess.account_id, storefront=detect_storefront_from_state_dir(staging), clear_cooldown=True
        )

    def _describe_failure(self, sess: LoginSession, returncode: int | None) -> tuple[str, str]:
        text = _redact(sess.transcript, sess.secrets)
        lines = [" ".join(ln.split()) for ln in text.split("\n") if ln.strip()]
        flagged = [ln for ln in lines if re.search(r"error|fail|reject|invalid|incorrect|denied|错误|失败", ln, re.I)]
        detail = (flagged or lines or [""])[-1][:240]
        # Hints look at raw text: error codes may sit next to fields the redactor blanks out.
        for pattern, hint in ERROR_HINTS:
            if pattern.search(sess.transcript):
                return hint, detail
        if returncode == 0:
            return "Hiro 已退出但未生成有效会话，请重试", detail
        return f"登录失败（Hiro 退出码 {returncode}）", detail

    @staticmethod
    def _read_optional(path: Path) -> bytes | None:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    def _restore(self, state_dir: Path, backup: dict[str, bytes | None]) -> None:
        for name, content in backup.items():
            target = state_dir / name
            if self._read_optional(target) == content:
                continue
            if content is None:
                target.unlink(missing_ok=True)
                continue
            tmp = state_dir / f".{name}.restore"
            tmp.unlink(missing_ok=True)
            with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as fh:
                fh.write(content)
            os.replace(tmp, target)

    # ---- session probe ---------------------------------------------------

    def _probe_session(self, state_dir: Path) -> tuple[str, str]:
        deadline = time.monotonic() + CHECK_TIMEOUT_SECS

        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [self.cfg.hiro_bin, "session", *args, "--state", str(state_dir)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=max(1.0, deadline - time.monotonic()),
                env=_clean_env(),
            )

        try:
            # The pinned Hiro requires a subcommand; "check" verifies online while "show" only reads the file.
            proc = run("check", "--json")
            usage = proc.returncode == 2 and re.search(r"usage:|unrecognized|invalid choice|unsupported", proc.stderr + proc.stdout, re.I)
            if usage:  # builds where `hiro session --state` has no subcommands
                proc = run()
        except subprocess.TimeoutExpired:
            return "unknown", f"检测超时（{int(CHECK_TIMEOUT_SECS)} 秒），暂时无法确认会话状态"
        except OSError:
            return "unknown", "无法启动 Hiro，暂时无法确认会话状态"

        try:
            report = json.loads(proc.stdout)
        except ValueError:
            report = {}
        if not isinstance(report, dict):
            report = {}
        if proc.returncode == 0 and report.get("valid", True) is True:
            return "valid", "会话有效"
        # Hiro reports connectivity problems as "error" and non-expiry refusals as "rejected": neither proves expiry.
        if report.get("status") == "error":
            return "unknown", "无法连接 Apple 服务，暂时无法确认会话状态"
        if report.get("status") == "rejected":
            return "unknown", "Apple 拒绝了本次检测，但未说明会话过期，请稍后重试"
        return "expired", "会话已失效，请重新登录"
