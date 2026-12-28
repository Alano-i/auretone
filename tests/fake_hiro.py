#!/usr/bin/env python3
"""Fake Hiro CLI for Auretone tests: storefront-aware downloads, real ALAC audio, TTML lyrics, and PTY login.

``login`` and ``session`` mirror the Hiro commit pinned in the Dockerfile: the 2FA prompt goes to stderr without a
newline and is answered on stdin, and ``session`` requires a ``show``/``check`` subcommand.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path


STOREFRONT_IDS = {"us": "143441-1,29", "hk": "143463-1,29", "tw": "143470-1,29", "jp": "143462-9,29"}


def _opt(args: list[str], name: str) -> str:
    return args[args.index(name) + 1] if name in args else ""


def _login(args: list[str]) -> int:
    """Behavior is scripted by the email's local part, e.g. ``2fa.hk@example.com`` or ``hang@example.com``."""
    email, state, pw_path = _opt(args, "--email"), Path(_opt(args, "--state")), Path(_opt(args, "--password-file"))
    traits = email.split("@")[0].split(".")
    password = pw_path.read_text(encoding="utf-8")
    log = os.environ.get("FAKE_HIRO_LOGIN_LOG")
    if log:
        entry = {
            "pid": os.getpid(),
            "argv": sys.argv[1:],
            "isatty": sys.stdin.isatty() and sys.stderr.isatty(),
            "pw_file": str(pw_path),
            "pw_mode": pw_path.stat().st_mode & 0o777,
            "pw_ok": password == "correct horse",
            "env_leak": "AURETONE_ADMIN_PASSWORD" in os.environ,
        }
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    print("[hiro] login: signing in to store (mode=direct)", file=sys.stderr, flush=True)
    (state / "device.json").write_text("{}", encoding="utf-8")
    if "hang" in traits:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        (state / "session.json").write_text('{"half": "written"', encoding="utf-8")
        time.sleep(60)
    if password != "correct horse":
        print(f"\x1b[31m[ERROR] rejected password={password} ({password})\x1b[0m", file=sys.stderr)
        print('[ERROR] store authentication rejected: failure -5000, {"passwordToken": "tok-secret-1"}', file=sys.stderr)
        return 2
    if "2fa" in traits:
        code = _opt(args, "--two-factor")
        if not code:
            if "zh" in traits:
                print("请输入验证码：", file=sys.stderr, flush=True)
            else:
                print("Six-digit verification code: ", end="", file=sys.stderr, flush=True)
            code = input().strip()
        time.sleep(0.3)
        if code != "123456":
            print(f"[ERROR] store login verification code rejected (errorCode=-22947) {code}", file=sys.stderr)
            return 2
    sid = next((STOREFRONT_IDS[t] for t in traits if t in STOREFRONT_IDS), STOREFRONT_IDS["us"])
    (state / "session.json").write_text(
        json.dumps({"dsid": "1", "passwordToken": "tok-secret-1", "storefront": sid}), encoding="utf-8"
    )
    print("login: ok")
    return 0


def _session(args: list[str]) -> int:
    if len(args) < 2 or args[1] not in ("show", "check"):
        print("usage: hiro session [-h] {show,check} ...\nhiro session: error: invalid choice", file=sys.stderr)
        return 2
    data = json.loads((Path(_opt(args, "--state")) / "session.json").read_text(encoding="utf-8"))
    status = data.get("fake_status", "valid")
    if args[1] == "check":
        print(json.dumps({"valid": status == "valid", "status": status, "storefront": data.get("storefront")}))
        return 0 if status == "valid" else 1
    return 0


def main() -> int:
    args = sys.argv[1:]
    if "--version" in args:
        print("hiro fake 0.1.1")
        return 0
    if args and args[0] == "login":
        return _login(args)
    if args and args[0] == "session":
        return _session(args)
    if not args or args[0] != "run":
        print("unsupported command", file=sys.stderr)
        return 2

    url = args[1] if len(args) > 1 else ""
    out = ""
    state_dir = ""
    quality = "alac"
    for i, a in enumerate(args):
        if a == "-o" and i + 1 < len(args):
            out = args[i + 1]
        elif a == "--state" and i + 1 < len(args):
            state_dir = args[i + 1]
        elif a == "--quality" and i + 1 < len(args):
            quality = args[i + 1]

    # Inspect state_dir session.json to know which storefront account is executing
    storefront = ""
    sf_file = Path(state_dir) / "session.json" if state_dir else None
    if sf_file and sf_file.is_file():
        try:
            storefront = str(json.loads(sf_file.read_text(encoding="utf-8")).get("storefront") or "")
        except Exception:
            pass

    # Optional behavior rules JSON pointed by FAKE_HIRO_RULES
    rules_path = os.environ.get("FAKE_HIRO_RULES")
    if rules_path and Path(rules_path).is_file():
        rules = json.loads(Path(rules_path).read_text(encoding="utf-8"))
        for rule in rules:
            if rule.get("storefront") and rule["storefront"] not in storefront:
                continue
            if rule.get("url_contains") and rule["url_contains"] not in url:
                continue
            if rule.get("quality") and rule["quality"] != quality:
                continue
            action = rule.get("action")
            if action == "unavailable":
                print("This song is currently unavailable in this territory", file=sys.stderr)
                return 2
            if action == "rate_limit":
                print("HTTP 429 Too Many Requests: rate limit exceeded", file=sys.stderr)
                return 2
            if action == "no_variant":
                print("no variant matches requested quality", file=sys.stderr)
                return 2

    if not out:
        print("missing -o", file=sys.stderr)
        return 2
    out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    src_audio = os.environ.get("FAKE_HIRO_AUDIO_FILE")
    if src_audio and Path(src_audio).is_file():
        out_path.write_bytes(Path(src_audio).read_bytes())
    else:
        out_path.write_bytes(b"FAKE-AUDIO:" + quality.encode())

    ttml_file = os.environ.get("FAKE_HIRO_TTML_FILE")
    if ttml_file and Path(ttml_file).is_file():
        out_path.with_suffix(".ttml").write_text(Path(ttml_file).read_text(encoding="utf-8"), encoding="utf-8")

    print(json.dumps({"ok": True, "quality": quality, "storefront": storefront}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
