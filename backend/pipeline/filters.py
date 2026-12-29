"""Track/album filtering, normalization, and FN-compliant path builders."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

# Latin letters (including accented) + combining diacritics for word boundaries.
# Digits, punctuation, and CJK characters count as boundaries.
_LATIN = r"a-z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f\u1e00-\u1eff\u0300-\u036f"
_LB = rf"(?<![{_LATIN}])"
_RB = rf"(?![{_LATIN}])"

LIVE_CJK_WORDS = ("演唱会", "演唱會", "巡演", "不插电", "不插電")
# Whole-word Latin live markers (evaluated after NFKC + lowercase).
# Known trade-off: "live" used as a verb in studio titles (e.g. "Long Live",
# "Live Your Life") will still match and is intentionally kept as-is.
LIVE_WORD_RE = re.compile(rf"{_LB}(?:live|concerts?|unplugged){_RB}")

# Tour markers: require explicit, immediately adjacent live/venue/year context
# around "tour" / "ツアー" (no unbounded ".*?" wildcards) so ambiguous studio
# titles like "Magical Mystery Tour", "Tour de France", "Tour in My Head",
# "Grand Tour", and remaster editions are never mistakenly skipped.
_TOUR = rf"(?:{_LB}tour{_RB}|ツアー)"
_TOUR_RE = re.compile(_TOUR)
_YEAR = r"(?<!\d)(?:19|20)\d{2}(?!\d)"
_REMASTER_WORD = rf"{_LB}(?:remaster(?:ed)?|reissue){_RB}"
# Strip remaster/reissue annotations before checking tour-year adjacency so
# "(Remastered in 2009)", "Tour (2009 Remaster)", "Tour (2009) Remaster", and
# "2009 Remaster - Tour de France" do not trigger Rule B.
# Trade-off: "Tour 2012 - Remastered" still matches Rule B because "2012" is
# attached directly to "Tour" rather than to "Remastered".
_REMASTER_NOTE_RE = re.compile(
    rf"[(\[][^()\[\]]*{_REMASTER_WORD}[^()\[\]]*[)\]]"
    rf"|[(\[]\s*{_YEAR}\s*[)\]]\s*{_REMASTER_WORD}"
    rf"|(?:{_YEAR}\s+)?{_REMASTER_WORD}(?:\s+(?:in\s+)?{_YEAR})?"
)
_WORD_CHAR_RE = re.compile(rf"[{_LATIN}0-9\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_TOUR_PREFIX = (
    rf"(?:{_LB}(?:world|dome|arena|stadium|hall|asia|asian|japan|korea|china|taiwan|"
    rf"national|global|live|concert|budokan|theater|theatre){_RB}[\s・\-/]*"
    r"|(?:ワールド|ドーム|アリーナ|スタジアム|ホール|アジア|ジャパン|日本|全国|ライブ|ライヴ|コンサート|単独)[\s・\-/]*)"
)
# Rule A excludes "Tour Edition / Version / 版" studio reissues and requires
# preceding text (letter/digit/CJK) so bare titles like "World Tour - EP" or
# "•world tour•" without a year are kept.
_TOUR_EDITION_GUARD = rf"(?![\s\-:]*(?:{_LB}(?:edition|version){_RB}|版))"
TOUR_PREFIX_LIVE_RE = re.compile(rf"{_TOUR_PREFIX}{_TOUR}{_TOUR_EDITION_GUARD}")
_TOUR_SEP = r"[\s:\-–—/~〜·•・()\[\]'\"「」『』]+"
_TOUR_SEP_OPT = r"[\s:\-–—/~〜·•・()\[\]'\"「」『』]*"
_TOUR_PLACE = (
    rf"(?:{_LB}(?:seoul|tokyo|osaka|nagoya|fukuoka|sapporo|yokohama|japan|korea|asia|"
    rf"taipei|hong\s+kong|macau|shanghai|beijing|guangzhou|singapore|bangkok|"
    rf"london|paris|new\s+york|budokan|dome|arena|stadium){_RB}"
    r"|東京|大阪|名古屋|福岡|札幌|横浜|日本|韓国|台北|香港|澳門|上海|北京|広州|武道館|ドーム|アリーナ|スタジアム)"
)
_TOUR_SUFFIX = (
    rf"(?:{_TOUR_SEP}{_LB}(?:(?:the\s+)?final(?!\s+(?:mix|cut|edit|version){_RB})|encore){_RB}"
    rf"|{_TOUR_SEP_OPT}(?:ファイナル|アンコール)"
    rf"|{_TOUR_SEP_OPT}(?:{_LB}(?:in|at){_RB}|@)\s*{_TOUR_PLACE})"
)
TOUR_LIVE_RE = re.compile(
    rf"{_TOUR}{_TOUR_SEP_OPT}{_YEAR}"
    rf"|{_TOUR}{_TOUR_SUFFIX}"
)

INSTRUMENTAL_WORDS = (
    "伴奏",
    "instrumental",
    "karaoke",
    "ktv",
    "卡拉",
    "纯音乐",
    "純音樂",
    "piano version",
    "钢琴版",
    "鋼琴版",
)
DEMO_WORDS = (
    "demo",
    "翻唱",
)
NON_STUDIO_WORDS = INSTRUMENTAL_WORDS + DEMO_WORDS
KALA_RE = re.compile(rf"{_LB}kala{_RB}")
REMIX_WORDS = ("remix", "dj版", "dj 版")
SOUNDTRACK_WORDS = (
    "原声带",
    "原聲帶",
    "电影原声",
    "電影原聲",
    "影视原声",
    "影視原聲",
    "电视原声",
    "電視原聲",
    "配乐",
    "配樂",
    "soundtrack",
    "original motion picture",
    "original score",
    "motion picture",
)
OST_RE = re.compile(r"(?<![a-z])ost(?![a-z])")

FILTER_CATEGORIES: tuple[str, ...] = (
    "live",
    "instrumental",
    "demo",
    "remix",
    "ost",
    "compilation",
    "single",
    "other_artist",
)
DEFAULT_FILTER_RULES: dict[str, bool] = {
    "live": False,
    "instrumental": False,
    "demo": False,
    "remix": False,
    "ost": False,
    "compilation": False,
    "single": True,
    "other_artist": False,
}
# Trailing notes that name a guest or where a song was used. Other notes, e.g. "(Live)" or "(粤语版)", mean another recording.
TITLE_CREDIT_RE = re.compile(
    r"\s*[(\[](?:(?:feat|ft|featuring)\b|with\s|from\s)[^()\[\]]*[)\]]$"
    r"|\s+(?:feat\.|ft\.|featuring\s).+$"
    r"|\s*[(\[][^()\[\]]*(?:主题曲|主題曲|片头曲|片頭曲|片尾曲|插曲|推广曲|推廣曲|宣传曲|宣傳曲)[)\]]$"
)
ARTIST_NORM_RE = re.compile(r"[\s·•・\-\u3000()（）\[\]【】'\"`]+")
FILENAME_STRIP_RE = re.compile(r'[?*"<>|\x00-\x1f]+')
FILENAME_SPACE_RE = re.compile(r'[\\/:]+')
CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")

# Minimal GB2312 pinyin initial boundaries for fast CJK A-Z directory bucketing (no external dependency).
_PINYIN_BOUNDARIES = (
    (0xB0A1, "A"), (0xB0C5, "B"), (0xB2C1, "C"), (0xB4EE, "D"), (0xB6EA, "E"),
    (0xB7A2, "F"), (0xB8C1, "G"), (0xB9FE, "H"), (0xBBF7, "J"), (0xBFA6, "K"),
    (0xC0AC, "L"), (0xC2E8, "M"), (0xC4C3, "N"), (0xC5B6, "O"), (0xC5BE, "P"),
    (0xC6DA, "Q"), (0xC8BB, "R"), (0xC8F6, "S"), (0xCBFA, "T"), (0xCDDA, "W"),
    (0xCEF4, "X"), (0xD1B9, "Y"), (0xD4D1, "Z"),
)


def clean_one_line(raw: object, max_chars: int = 300) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip()[:max_chars]


def has_cjk(raw: object) -> bool:
    return bool(CJK_RE.search(str(raw or "")))


def normalize_title(raw: object) -> str:
    text = unicodedata.normalize("NFKC", str(raw or ""))
    text = text.replace("（", "(").replace("）", ")").replace("【", "[").replace("】", "]")
    return re.sub(r"\s+", " ", text).strip().lower()


def strip_title_credits(raw: object) -> str:
    """Normalized title without trailing credits such as "(feat. X)" or "(电影《…》主题曲)"."""
    title = normalize_title(raw)
    while (shorter := TITLE_CREDIT_RE.sub("", title)) and shorter != title:
        title = shorter
    return title


def normalize_artist_token(raw: object) -> str:
    text = unicodedata.normalize("NFKC", str(raw or ""))
    return ARTIST_NORM_RE.sub("", text.strip().lower())


VARIOUS_ARTISTS = {normalize_artist_token(n) for n in ("Various Artists", "Various", "V.A.", "V/A", "VA", "合辑", "合輯", "ヴァリアス・アーティスト")}
VARIOUS_ARTISTS_WORDS = ("群星", "眾星", "variousartists")


def is_various_artists(name: object) -> bool:
    norm = normalize_artist_token(name)
    return norm in VARIOUS_ARTISTS or any(word in norm for word in VARIOUS_ARTISTS_WORDS)


def _has_live_tour(low: str) -> bool:
    if not _TOUR_RE.search(low):
        return False
    stripped = _REMASTER_NOTE_RE.sub(" ", low)
    if TOUR_LIVE_RE.search(stripped):
        return True
    first_word = _WORD_CHAR_RE.search(stripped)
    if not first_word:
        return False
    return any(m.start() > first_word.start() for m in TOUR_PREFIX_LIVE_RE.finditer(stripped))


def is_live(text: str) -> bool:
    low = normalize_title(text)
    return (
        any(w in low for w in LIVE_CJK_WORDS)
        or bool(LIVE_WORD_RE.search(low))
        or _has_live_tour(low)
    )


def is_instrumental(text: str) -> bool:
    low = normalize_title(text)
    return any(w in low for w in INSTRUMENTAL_WORDS) or bool(KALA_RE.search(low))


def is_demo(text: str) -> bool:
    low = normalize_title(text)
    return any(w in low for w in DEMO_WORDS)


def is_non_studio(text: str) -> bool:
    return is_live(text) or is_instrumental(text) or is_demo(text)


def is_remix(text: str) -> bool:
    low = (text or "").lower()
    return any(w in low for w in REMIX_WORDS)


def is_soundtrack(text: str) -> bool:
    low = (text or "").lower()
    return any(w in low for w in SOUNDTRACK_WORDS) or bool(OST_RE.search(low))


def track_version_flags(title: str, album: str = "") -> tuple[bool, bool, bool, bool]:
    """Version-type signature (live, instrumental, demo, remix) evaluated across title and album."""
    t = str(title or "")
    a = str(album or "")
    return (
        is_live(t) or is_live(a),
        is_instrumental(t) or is_instrumental(a),
        is_demo(t) or is_demo(a),
        is_remix(t) or is_remix(a),
    )


def artist_matches(sub_name: str, track_artist: str) -> bool:
    target = normalize_artist_token(sub_name)
    if not target or target.isdigit():
        return True
    actual = normalize_artist_token(track_artist)
    if not actual:
        return False
    return target in actual or actual in target


def classify_filter_categories(
    *,
    title: str = "",
    album: str = "",
    artist: str = "",
    sub_artist_name: str = "",
    is_single: bool = False,
    is_compilation: bool = False,
) -> set[str]:
    """Return the set of filter categories matched by a track/album entry."""
    cats: set[str] = set()
    if is_live(title) or is_live(album):
        cats.add("live")
    if is_instrumental(title) or is_instrumental(album):
        cats.add("instrumental")
    if is_demo(title) or is_demo(album):
        cats.add("demo")
    if is_remix(title) or is_remix(album):
        cats.add("remix")
    if is_soundtrack(title) or is_soundtrack(album):
        cats.add("ost")
    if is_compilation:
        cats.add("compilation")
    if is_single:
        cats.add("single")
    if sub_artist_name and not artist_matches(sub_artist_name, artist):
        cats.add("other_artist")
    return cats


def ordered_filter_categories(categories: set[str] | list[str] | tuple[str, ...]) -> list[str]:
    """Order category codes canonically."""
    cat_set = set(categories)
    return [c for c in FILTER_CATEGORIES if c in cat_set]


def sanitize_path_segment(raw: object, fallback: str = "Unknown", max_chars: int = 120) -> str:
    text = clean_one_line(raw, max_chars * 2)
    text = FILENAME_STRIP_RE.sub("", text)
    text = FILENAME_SPACE_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if text in ("", ".", ".."):
        return fallback
    return text[:max_chars].strip(" .") or fallback


def compute_initial(name: str) -> str:
    text = clean_one_line(name, 100)
    if not text:
        return "#"
    ch = text[0]
    if ch.isascii() and ch.isalpha():
        return ch.upper()
    if ch.isdigit():
        return "#"
    try:
        gb = ch.encode("gbk")
        if len(gb) == 2:
            code = (gb[0] << 8) + gb[1]
            if 0xB0A1 <= code <= 0xD7F9:
                letter = "A"
                for boundary, initial in _PINYIN_BOUNDARIES:
                    if code >= boundary:
                        letter = initial
                    else:
                        break
                return letter
    except Exception:
        pass
    decomp = unicodedata.normalize("NFKD", ch)
    for c in decomp:
        if c.isascii() and c.isalpha():
            return c.upper()
    return "#"


def build_target_relpath(
    *,
    artist: str,
    album_artist: str,
    album: str,
    title: str,
    ext: str,
) -> Path:
    """Build `{initial}/{album_artist}/{album}/{artist} - {title}.{ext}` matching FN/Yuki default layout."""
    aa = sanitize_path_segment(album_artist or artist, "Unknown Artist")
    alb = sanitize_path_segment(album, "Singles")
    art = sanitize_path_segment(artist or album_artist, "Unknown Artist", max_chars=80)
    ttl = sanitize_path_segment(title, "Untitled", max_chars=100)
    clean_ext = ext.lstrip(".").lower() or "flac"
    initial = compute_initial(aa)
    filename = sanitize_path_segment(f"{art} - {ttl}", "track", max_chars=150) + f".{clean_ext}"
    return Path(initial) / aa / alb / filename
