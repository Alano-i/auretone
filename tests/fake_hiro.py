#!/usr/bin/env python3
"""Fake Hiro CLI for Auretone tests: supports storefront-aware behavior, real ALAC audio, and TTML lyrics."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    args = sys.argv[1:]
    if "--version" in args:
        print("hiro fake 0.1.1")
        return 0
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
