"""Apple Music storefront ID <-> ISO country code helpers."""

from __future__ import annotations

import json
import re
from pathlib import Path

STOREFRONT_COUNTRY_CODES: dict[str, str] = {
    "143441": "US", "143442": "FR", "143443": "DE", "143444": "GB", "143445": "AT",
    "143446": "BE", "143447": "FI", "143448": "GR", "143449": "IE", "143450": "IT",
    "143451": "LU", "143452": "NL", "143453": "PT", "143454": "ES", "143455": "CA",
    "143456": "SE", "143457": "NO", "143458": "DK", "143459": "CH", "143460": "AU",
    "143461": "NZ", "143462": "JP", "143463": "HK", "143464": "SG", "143465": "CN",
    "143466": "KR", "143467": "IN", "143468": "MX", "143469": "RU", "143470": "TW",
    "143471": "VN", "143472": "ZA", "143473": "MY", "143474": "PH", "143475": "TH",
    "143476": "ID", "143478": "PL", "143479": "SA", "143480": "TR", "143481": "AE",
    "143482": "HU", "143483": "CL", "143489": "CZ", "143491": "IL", "143492": "UA",
    "143501": "CO", "143503": "BR", "143505": "AR", "143507": "PE", "143515": "MO",
    "143516": "EG", "143561": "NG",
}


def normalize_storefront(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    m = re.match(r"^(\d{6})\b", text)
    if m and m.group(1) in STOREFRONT_COUNTRY_CODES:
        return STOREFRONT_COUNTRY_CODES[m.group(1)]
    letters = re.sub(r"[^A-Za-z]", "", text).upper()
    return letters[:2] if len(letters) == 2 else ""


def detect_storefront_from_state_dir(state_dir: Path) -> str:
    """Inspect Hiro's persisted state directory (session.json) to detect the account storefront."""
    session_file = Path(state_dir) / "session.json"
    if not session_file.is_file():
        return ""
    try:
        data = json.loads(session_file.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    candidates: list[object] = [data.get("storefront"), data.get("store_front"), data.get("country")]
    for sub in data.values():
        if isinstance(sub, dict):
            candidates.extend([sub.get("storefront"), sub.get("store_front"), sub.get("country")])
    for cand in candidates:
        cc = normalize_storefront(cand)
        if cc:
            return cc
    return ""


def is_state_ready(state_dir: Path) -> bool:
    sf = Path(state_dir) / "session.json"
    return sf.is_file() and sf.stat().st_size > 2
