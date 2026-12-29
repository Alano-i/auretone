"""Offline matching accuracy tests calibrated against real Netease/QQ + Apple Music samples."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from backend.apple.amp_client import AmpCatalogClient
from backend.config import AuretoneConfig
from backend.db import Database
from backend.imports.itunes import ItunesSearchClient
from backend.imports.matcher import (
    SongMatchEngine,
    base_title,
    decide_match,
    extract_version_tags,
    match_source_songs_in_library,
)


def _amp_song(
    sid: str,
    title: str,
    artist: str,
    album: str,
    duration_ms: int,
    *,
    isrc: str = "",
    storefront: str = "CN",
    release_date: str = "2020-01-01",
    album_artist: str = "",
    is_compilation: bool = False,
) -> dict[str, Any]:
    return {
        "ref_id": f"am:{storefront}:{sid}",
        "apple_song_id": sid,
        "storefront": storefront,
        "lang": "zh-Hans-CN",
        "title": title,
        "artist": artist,
        "artists": [artist],
        "artist_id": "100",
        "album": album,
        "album_id": "200",
        "album_artist": album_artist or artist,
        "isrc": isrc,
        "release_date": release_date,
        "track_no": 1,
        "disc_no": 1,
        "duration_ms": duration_ms,
        "genre": "Pop",
        "audio_traits": ["lossless"],
        "has_lyrics": True,
        "cover_url": "https://is1-ssl.mzstatic.com/image/thumb/a/600x600bb.jpg",
        "view_url": f"https://music.apple.com/{storefront.lower()}/album/x/200?i={sid}",
        "is_compilation": is_compilation,
    }


def _raw_amp_item(
    sid: str,
    name: str,
    artist: str,
    album: str,
    duration_ms: int,
    *,
    isrc: str = "",
    artist_ids: list[str] | None = None,
    playable: bool = True,
    release_date: str = "2020-01-01",
) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "name": name,
        "artistName": artist,
        "albumName": album,
        "durationInMillis": duration_ms,
        "isrc": isrc,
        "releaseDate": release_date,
        "url": f"https://music.apple.com/cn/album/x/1?i={sid}",
        "artwork": {"url": "https://is1-ssl.mzstatic.com/image/thumb/a/{w}x{h}bb.jpg", "width": 1200, "height": 1200},
        "audioTraits": ["lossless"],
    }
    if playable:
        attrs["playParams"] = {"id": sid, "kind": "song"}
    item: dict[str, Any] = {"id": sid, "type": "songs", "attributes": attrs}
    if artist_ids:
        item["relationships"] = {"artists": {"data": [{"id": aid, "type": "artists"} for aid in artist_ids]}}
    return item


# ---- Version keyword & normalization unit tests ---------------------------


def test_version_detection_runs_after_t2s_and_ignores_ost_and_substrings() -> None:
    # Traditional "(現場)" must be detected as live after t2s
    assert "live" in extract_version_tags("歌頌者 (現場)")
    assert "live" in extract_version_tags("十七歲的雨季 (初舞台 Live)")
    # OST annotations must NOT be treated as version keywords
    assert extract_version_tags("心跳的證明 (電影《一吻定情》心動版主題曲)") == frozenset()
    assert extract_version_tags("念想 (电影《少年的你》电影情感曲)") == frozenset()
    assert extract_version_tags("叮嚀 (電視劇《都挺好》片尾曲)") == frozenset()
    # Whole-word guards: DEMON'S SHOT is NOT demo; Every Summertime / 4EVER or Never are NOT ver.
    assert extract_version_tags("DEMON'S SHOT (feat. DEMONDICE)") == frozenset()
    assert extract_version_tags("Every Summertime") == frozenset()
    assert extract_version_tags("4EVER or Never（零或无限）") == frozenset()
    # Real version markers ARE detected
    assert "ver" in extract_version_tags("会社、辞めます。 (Japanese ver.)")
    assert "acoustic" in extract_version_tags("晴天 (吉他版)")
    assert "acoustic" in extract_version_tags("夜曲 (鋼琴版)")
    assert "instrumental" in extract_version_tags("体面 (伴奏)")
    assert "remix" in extract_version_tags("老人与海 (Remix)")
    assert "remix" in extract_version_tags("热歌 (DJ加速版)")
    assert "cover" in extract_version_tags("十年 (翻唱)")
    assert "demo" in extract_version_tags("晴天 (Demo)")
    assert base_title("鏽") == base_title("锈 (我们两个都拉过勾)")


# ---- Calibration decision tests (from m2.json / cn_us.json / cn_miss.json) ----


@pytest.mark.parametrize(
    "source,candidate,expected_id",
    [
        # Traditional/Simplified & subtitle stripping
        (
            {"title": "锈 (我们两个都拉过勾)", "artists": ["江辰"], "album": "瘾", "duration_ms": 221544},
            _amp_song("1862306856", "鏽", "江辰", "癮", 221544, storefront="US"),
            "1862306856",
        ),
        # Multi-artist split (& vs array)
        (
            {"title": "春娇与志明", "artists": ["街道办GDC", "欧阳耀莹"], "album": "春娇与志明", "duration_ms": 204000},
            _amp_song("1770687709", "春嬌與志明", "街道辦GDC & 歐陽耀瑩", "春嬌與志明 - Single", 204999, storefront="CN"),
            "1770687709",
        ),
        # OST annotation in Apple title must still match cleanly
        (
            {"title": "心跳的证明", "artists": ["刘人语"], "album": "心跳的证明", "duration_ms": 230000},
            _amp_song("1452981267", "心跳的證明 (電影《一吻定情》心動版主題曲)", "劉人語", "心跳的證明 - Single", 230591, storefront="US"),
            "1452981267",
        ),
        (
            {"title": "叮咛", "artists": ["毛不易"], "album": "《都挺好》影视歌曲精选", "duration_ms": 220158},
            _amp_song("1454507203", "叮嚀 (電視劇《都挺好》片尾曲)", "毛不易", "都挺好 (影視歌曲精選)", 220159, storefront="US"),
            "1454507203",
        ),
        # Artist containment: G.E.M.邓紫棋 <-> 鄧紫棋
        (
            {"title": "泡沫", "artists": ["G.E.M.邓紫棋"], "album": "Xposed", "duration_ms": 258000},
            _amp_song("900001", "泡沫", "鄧紫棋", "Xposed", 258400, storefront="CN"),
            "900001",
        ),
        # 3-10s diff WITH same album -> matched
        (
            {"title": "一剪梅", "artists": ["费玉清"], "album": "一剪梅", "duration_ms": 226200},
            _amp_song("369109281", "一剪梅", "費玉清", "一剪梅", 234000, storefront="CN"),
            "369109281",
        ),
    ],
)
def test_calibration_known_good_matches_exact_song(
    source: dict[str, Any], candidate: dict[str, Any], expected_id: str
) -> None:
    decision = decide_match(source, [candidate], primary_storefront="CN")
    assert decision.state == "matched", decision
    assert decision.match is not None
    assert decision.match["apple_song_id"] == expected_id


@pytest.mark.parametrize(
    "source,candidate,reason_hint",
    [
        # 《一剪梅》: 8.64s diff and different album ('一剪梅' vs '天之大') -> review!
        (
            {"title": "一剪梅", "artists": ["费玉清"], "album": "一剪梅", "duration_ms": 226200},
            _amp_song("369109280", "一剪梅", "費玉清", "天之大", 234840, storefront="CN"),
            "时长差",
        ),
        # 《思念是一种病》: 4.8s diff and compilation album ('OK' vs '滾石三十...') -> review!
        (
            {"title": "思念是一种病", "artists": ["张震岳", "蔡健雅"], "album": "OK", "duration_ms": 259693},
            _amp_song("640415988", "思念是一種病 (feat. 蔡健雅)", "張震嶽", "滾石三十青春音樂記事簿: 再見初戀", 254920, storefront="CN"),
            "时长差",
        ),
        # Live version (Traditional 現場 / Live) -> review!
        (
            {"title": "歌颂者", "artists": ["吴青峰"], "album": "歌颂者", "duration_ms": 309340},
            _amp_song("888001", "歌頌者 (現場)", "吳青峰", "歌手2019 (歌王之戰)", 310000, storefront="CN"),
            "现场",
        ),
        (
            {"title": "十七岁的雨季", "artists": ["林志颖"], "album": "别了，晴雨的回忆", "duration_ms": 314332},
            _amp_song("1732636810", "十七歲的雨季 (初舞台 Live)", "林志穎, 藍正龍 & 唐禹哲", "《披荊斬棘3》 (初舞台 live)", 172695, storefront="CN"),
            "现场",
        ),
        # Guitar/Acoustic version vs Studio -> review!
        (
            {"title": "晴天", "artists": ["周杰伦"], "album": "叶惠美", "duration_ms": 269000},
            _amp_song("888002", "晴天 (吉他版)", "周杰倫", "晴天 - Single", 269500, storefront="CN"),
            "吉他",
        ),
        # Real calibration cases from m2.json that old script missed:
        # 1) Traditional "(現場)" after t2s -> review
        (
            {"title": "在我成为井井有条的大人之前", "artists": ["郭采洁"], "album": "2021最美的夜", "duration_ms": 215163},
            _amp_song("888003", "在我成為井井有條的大人之前 (現場)", "郭采潔", "2021最美的夜bilibili晚會(Live)", 215160, storefront="CN"),
            "现场",
        ),
        # 2) "(Guitar Ver.)" vs regular studio -> review
        (
            {"title": "旅行的意义(Guitar Ver.)", "artists": ["陈绮贞"], "album": "旅行的意义", "duration_ms": 244000},
            _amp_song("888004", "旅行的意義", "陳綺貞", "旅行的意義 - Single", 244080, storefront="CN"),
            "版本",
        ),
        # >10s duration diff (`红` by 罗言 vs 罗言R) -> review!
        (
            {"title": "红", "artists": ["罗言"], "album": "When the world is came", "duration_ms": 161585},
            _amp_song("1765756176", "紅 (愛上了一個人眼睛不說謊)", "罗言R", "紅 - Single", 173509, storefront="CN"),
            "时长差",
        ),
    ],
)
def test_calibration_version_or_duration_mismatch_is_review(
    source: dict[str, Any], candidate: dict[str, Any], reason_hint: str
) -> None:
    decision = decide_match(source, [candidate], primary_storefront="CN")
    assert decision.state == "review", decision
    assert decision.match is None
    assert len(decision.candidates) == 1
    assert reason_hint in decision.reason


@pytest.mark.parametrize(
    "source,candidate",
    [
        # Same title, different artist: MUST NEVER auto-select (must be not_found with candidate shown)
        (
            {"title": "于是", "artists": ["郑润泽"], "album": "于是", "duration_ms": 232835},
            _amp_song("1053568849", "於是", "鄧紫棋", "新的心跳", 229879, storefront="CN"),
        ),
        (
            {"title": "心如止水", "artists": ["Ice Paper"], "album": "成语接龙", "duration_ms": 185390},
            _amp_song("1667021987", "心如止水", "周星星", "心如止水 - Single", 189795, storefront="CN"),
        ),
        (
            {"title": "算了吧", "artists": ["Aioz", "张天枢", "刘思达"], "album": "算了吧", "duration_ms": 186000},
            _amp_song("1670468352", "算了吧", "米小慫", "算了吧 - Single", 204000, storefront="CN"),
        ),
        (
            {"title": "甲乙丙丁 (你我怎么两清)", "artists": ["李佳薇"], "album": "甲乙丙丁", "duration_ms": 210461},
            _amp_song("6804051161", "甲乙丙丁 (你我怎麼兩清) [Live]", "張碧晨 & 侯明昊", "天賜的聲音", 240428, storefront="CN"),
        ),
    ],
)
def test_calibration_same_title_different_artist_never_auto_matched(
    source: dict[str, Any], candidate: dict[str, Any]
) -> None:
    decision = decide_match(source, [candidate], primary_storefront="CN")
    assert decision.state == "not_found", decision
    assert decision.match is None
    assert len(decision.candidates) == 1
    assert decision.candidates[0]["apple_song_id"] == candidate["apple_song_id"]


def test_text_paste_without_duration_dedupes_recordings() -> None:
    src = {"title": "晴天", "artists": ["周杰伦"], "album": "", "duration_ms": 0}
    # Same ISRC on two releases -> 1 distinct recording -> matched
    c1 = _amp_song("101", "晴天", "周杰伦", "叶惠美", 269000, isrc="TWK970300503", release_date="2003-07-31")
    c2 = _amp_song("102", "晴天", "周杰伦", "精选合辑", 269500, isrc="TWK970300503", release_date="2010-01-01", is_compilation=True)
    d1 = decide_match(src, [c2, c1], primary_storefront="CN")
    assert d1.state == "matched"
    assert d1.match is not None and d1.match["apple_song_id"] == "101"

    # Two distinct recordings (different ISRCs and durations >3s apart) -> review
    c3 = _amp_song("103", "晴天", "周杰伦", "重录版", 290000, isrc="TWK979999999", release_date="2020-01-01")
    d2 = decide_match(src, [c1, c3], primary_storefront="CN")
    assert d2.state == "review"
    assert d2.match is None and len(d2.candidates) == 2


def test_tie_breaking_prefers_album_non_compilation_non_live_earliest() -> None:
    src = {"title": "十年", "artists": ["陈奕迅"], "album": "黑·白·灰", "duration_ms": 205000}
    comp = _amp_song("1", "十年", "陈奕迅", "精选集", 205000, release_date="2005-01-01", is_compilation=True)
    later = _amp_song("2", "十年", "陈奕迅", "其他专辑", 205000, release_date="2008-01-01")
    early = _amp_song("3", "十年", "陈奕迅", "其他专辑", 205000, release_date="2003-04-01")
    exact_alb = _amp_song("4", "十年", "陈奕迅", "黑·白·灰", 205000, release_date="2003-04-15")

    assert decide_match(src, [comp, later, early, exact_alb]).match["apple_song_id"] == "4"
    # Without album match: non-compilation earliest beats compilation and later
    src_no_alb = {**src, "album": "未收录"}
    assert decide_match(src_no_alb, [comp, later, early]).match["apple_song_id"] == "3"


# ---- Multi-region CN artist fallback & zero /search calls -----------------


def test_engine_cn_artist_fallback_finds_different_isrc_and_never_calls_apple_search(tmp_path: Path) -> None:
    cfg = AuretoneConfig(data_dir=tmp_path / "d", music_dir=tmp_path / "m", start_worker=False)
    db = Database(cfg.db_path)
    amp = AmpCatalogClient(cfg)

    amp_calls: list[tuple[str, dict[str, Any]]] = []

    def fake_amp_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        amp_calls.append((path, params))
        assert "/search" not in path, f"Forbidden Apple /search call: {path}"
        if path == "/v1/catalog/tw/songs" and params.get("ids") == "1862285621":
            return {
                "data": [
                    _raw_amp_item(
                        "1862285621", "懸溺", "葛東琪", "懸溺 - Single", 197083,
                        isrc="TW_ISRC_ONLY", artist_ids=["1172278870"],
                    )
                ]
            }
        if path == "/v1/catalog/cn/songs" and params.get("filter[isrc]"):
            return {"data": []}  # ISRC missing in CN!
        if path == "/v1/catalog/us/songs" and params.get("filter[isrc]") == "TW_ISRC_ONLY":
            return {
                "data": [
                    _raw_amp_item("1862285621", "悬溺", "葛东琪", "悬溺 - Single", 197083, isrc="TW_ISRC_ONLY")
                ]
            }
        if path == "/v1/catalog/cn/artists/1172278870/songs":
            # CN has the exact song under a DIFFERENT ISRC!
            return {
                "data": [
                    _raw_amp_item("999001", "悬溺", "葛东琪", "第二街区", 197000, isrc="CN_ISRC_999")
                ]
            }
        if path == "/v1/catalog/tw/songs" and params.get("ids") == "6848699898":
            return {
                "data": [
                    _raw_amp_item("6848699898", "年上男", "迪諾哥", "我是凡凡呀", 123987, isrc="US_ONLY_ISRC", artist_ids=["1761139316"])
                ]
            }
        if path == "/v1/catalog/us/songs" and params.get("filter[isrc]") == "US_ONLY_ISRC":
            return {
                "data": [
                    _raw_amp_item("6848699898", "年上男", "迪诺哥", "我是凡凡呀", 123987, isrc="US_ONLY_ISRC")
                ]
            }
        if path == "/v1/catalog/cn/artists/1761139316/songs":
            return {"data": []}
        return {"data": []}

    amp._get_json = fake_amp_get  # type: ignore[method-assign]

    def fake_itunes_http(url: str, _timeout: float) -> tuple[int, bytes]:
        if "%E6%82%AC%E6%BA%BA" in url:  # 悬溺
            return 200, json.dumps({
                "results": [
                    {"trackId": 1862285621, "trackName": "懸溺", "artistName": "葛東琪", "collectionName": "懸溺 - Single", "trackTimeMillis": 197083}
                ]
            }).encode("utf-8")
        if "%E5%B9%B4%E4%B8%8A%E7%94%B7" in url:  # 年上男
            return 200, json.dumps({
                "results": [
                    {"trackId": 6848699898, "trackName": "年上男", "artistName": "迪諾哥", "collectionName": "我是凡凡呀", "trackTimeMillis": 123987}
                ]
            }).encode("utf-8")
        return 200, b'{"results":[]}'

    itunes = ItunesSearchClient(min_interval_secs=0.0, http_get=fake_itunes_http)
    engine = SongMatchEngine(db, amp, itunes=itunes)

    # 1. 《悬溺》: ISRC missing in CN, recovered via CN artist songs -> matched in CN!
    d_cn = engine.match_song(
        {"title": "悬溺", "artists": ["葛东琪"], "album": "第二街区", "duration_ms": 197000},
        storefronts=["CN", "US"],
        lang="zh-Hans-CN",
    )
    assert d_cn.state == "matched"
    assert d_cn.match is not None
    assert d_cn.match["storefront"] == "CN"
    assert d_cn.match["apple_song_id"] == "999001"
    assert d_cn.reason == ""

    # 2. 《年上男》: Not in CN at all, available in US -> matched in US with "只有美区有"
    d_us = engine.match_song(
        {"title": "年上男", "artists": ["迪诺哥"], "album": "我是凡凡呀", "duration_ms": 123986},
        storefronts=["CN", "US"],
        lang="zh-Hans-CN",
    )
    assert d_us.state == "matched"
    assert d_us.match is not None
    assert d_us.match["storefront"] == "US"
    assert d_us.reason == "只有美区有"

    # Confirm zero /search calls were ever made
    assert all("/search" not in p for p, _ in amp_calls)


def test_engine_us_studio_beats_cn_live_from_calibration(tmp_path: Path) -> None:
    """Calibration case 《短发》: CN artist only has a Live version (94s), US has studio (280s) -> pick US studio!"""
    cfg = AuretoneConfig(data_dir=tmp_path / "d", music_dir=tmp_path / "m", start_worker=False)
    db = Database(cfg.db_path)
    amp = AmpCatalogClient(cfg)

    def fake_amp_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        assert "/search" not in path
        if path == "/v1/catalog/tw/songs" and params.get("ids") == "1724719678":
            return {"data": [_raw_amp_item("1724719678", "短髮", "梁詠琪", "短髮", 280960, isrc="TW_DF", artist_ids=["137938636"])]}
        if path == "/v1/catalog/cn/songs":
            return {"data": []}
        if path == "/v1/catalog/us/songs" and params.get("filter[isrc]") == "TW_DF":
            return {"data": [_raw_amp_item("1724719678", "短发", "梁咏琪", "短发", 280960, isrc="TW_DF")]}
        if path == "/v1/catalog/cn/artists/137938636/songs":
            return {"data": [_raw_amp_item("55555", "短发(Live)", "梁咏琪", "江苏卫视2018跨年演唱会", 94000, isrc="CN_LIVE")]}
        return {"data": []}

    amp._get_json = fake_amp_get  # type: ignore[method-assign]
    itunes = ItunesSearchClient(
        min_interval_secs=0.0,
        http_get=lambda _u, _t: (
            200,
            json.dumps({"results": [{"trackId": 1724719678, "trackName": "短髮", "artistName": "梁詠琪", "collectionName": "短髮", "trackTimeMillis": 280960}]}).encode(),
        ),
    )
    engine = SongMatchEngine(db, amp, itunes=itunes)
    d = engine.match_song(
        {"title": "短发", "artists": ["梁咏琪"], "album": "短发", "duration_ms": 280960},
        storefronts=["CN", "US"],
        lang="zh-Hans-CN",
    )
    assert d.state == "matched"
    assert d.match is not None
    assert d.match["storefront"] == "US"
    assert d.match["apple_song_id"] == "1724719678"
    assert d.reason == "只有美区有"


def test_cn_artist_lookup_only_for_score_ge_2(tmp_path: Path) -> None:
    """Item 6: Do not paginate CN artist songs for score==1 hits (different artist AND >3s duration diff)."""
    cfg = AuretoneConfig(data_dir=tmp_path / "d", music_dir=tmp_path / "m", start_worker=False)
    db = Database(cfg.db_path)
    amp = AmpCatalogClient(cfg)
    cn_artist_calls: list[str] = []

    def fake_amp_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        assert "/search" not in path
        if "/artists/" in path:
            cn_artist_calls.append(path)
            if "/88888/" in path:
                return {"data": [_raw_amp_item("66688", "有缘无份", "文夫", "有缘无份 - EP", 231000, isrc="CN_WF")]}
            return {"data": []}
        if path == "/v1/catalog/tw/songs" and params.get("ids") == "526965818":
            return {"data": [_raw_amp_item("526965818", "One Last Run", "Original Cast Recording", "OST", 157157, isrc="US_OCR", artist_ids=["99999"])]}
        if path == "/v1/catalog/tw/songs" and params.get("ids") == "6805021300":
            return {"data": [_raw_amp_item("6805021300", "有緣無份", "文伕", "有緣無份 - Single", 231634, isrc="TW_WF", artist_ids=["88888"])]}
        return {"data": []}

    amp._get_json = fake_amp_get  # type: ignore[method-assign]

    def fake_itunes(url: str, _t: float) -> tuple[int, bytes]:
        if "One+Last+Run" in url:
            return 200, json.dumps({
                "results": [{"trackId": 526965818, "trackName": "One Last Run", "artistName": "Original Cast Recording", "collectionName": "OST", "trackTimeMillis": 157157}]
            }).encode()
        return 200, json.dumps({
            "results": [{"trackId": 6805021300, "trackName": "有緣無份", "artistName": "文伕", "collectionName": "有緣無份 - Single", "trackTimeMillis": 231634}]
        }).encode()

    engine = SongMatchEngine(db, amp, itunes=ItunesSearchClient(min_interval_secs=0.0, http_get=fake_itunes))

    # score==1 hit (different artist AND 44s duration diff) -> must NOT call CN artist songs!
    d1 = engine.match_song(
        {"title": "One Last Run", "artists": ["马嘉祺"], "album": "One Last Run", "duration_ms": 201000},
        storefronts=["CN", "US"],
        lang="zh-Hans-CN",
    )
    assert d1.state == "not_found"
    assert cn_artist_calls == []

    # score==2 hit (different artist spelling 文夫 vs 文伕, <=3s duration diff) -> DOES check CN artist songs and recovers!
    d2 = engine.match_song(
        {"title": "有缘无份", "artists": ["文夫"], "album": "有缘无份", "duration_ms": 231000},
        storefronts=["CN", "US"],
        lang="zh-Hans-CN",
    )
    assert d2.state == "matched"
    assert d2.match is not None and d2.match["apple_song_id"] == "66688"
    assert cn_artist_calls == ["/v1/catalog/cn/artists/88888/songs"]


@pytest.mark.parametrize(
    "source,candidate",
    [
        # 1) 到底要怎么样
        (
            {"title": "到底要怎么样", "artists": ["Ghost (王琳凯)"], "album": "从M到W的高速公路", "duration_ms": 210_000},
            _amp_song("7001", "到底要怎么样", "Lil Ghost小鬼", "从m到w的高速公路 - EP", 210_000, storefront="CN"),
        ),
        # 2) 别叫我达芬奇
        (
            {"title": "别叫我达芬奇", "artists": ["Ghost (王琳凯)"], "album": "Lil Ghost 2.0", "duration_ms": 245_000},
            _amp_song("7002", "别叫我达芬奇", "Lil Ghost小鬼", "Lil Ghost 2.0 - EP", 245_000, storefront="CN"),
        ),
        # 3) GOOD NIGHT
        (
            {"title": "GOOD NIGHT", "artists": ["Ghost (王琳凯)"], "album": "GOOD NIGHT", "duration_ms": 177_000},
            _amp_song("7003", "Good Night", "Lil Ghost小鬼", "Good Night - Single", 177_000, storefront="CN"),
        ),
    ],
)
def test_calibration_different_artist_spelling_same_album_and_duration_is_review(
    source: dict[str, Any], candidate: dict[str, Any]
) -> None:
    decision = decide_match(source, [candidate], primary_storefront="CN")
    assert decision.state == "review", decision
    assert decision.match is None  # MUST NEVER auto-match!
    assert decision.reason == "歌手写法不同，请确认"
    assert len(decision.candidates) == 1 and decision.candidates[0]["apple_song_id"] == candidate["apple_song_id"]


@pytest.mark.parametrize(
    "source,candidate",
    [
        # Different album AND different duration -> remains not_found
        (
            {"title": "心如止水", "artists": ["Ice Paper"], "album": "成语接龙", "duration_ms": 185_000},
            _amp_song("7010", "心如止水", "刘德华", "相思成灾", 241_000, storefront="CN"),
        ),
        # Same album but duration diff > 3s -> remains not_found
        (
            {"title": "到底要怎么样", "artists": ["Ghost (王琳凯)"], "album": "从M到W的高速公路", "duration_ms": 210_000},
            _amp_song("7011", "到底要怎么样", "其他歌手", "从m到w的高速公路 - EP", 215_000, storefront="CN"),
        ),
        # Same album & <= 3s but version tag differs (studio vs live) -> remains not_found
        (
            {"title": "到底要怎么样", "artists": ["Ghost (王琳凯)"], "album": "从M到W的高速公路", "duration_ms": 210_000},
            _amp_song("7012", "到底要怎么样 (Live)", "其他歌手", "从m到w的高速公路 - EP", 210_000, storefront="CN"),
        ),
    ],
)
def test_calibration_different_artist_without_exact_album_version_duration_stays_not_found(
    source: dict[str, Any], candidate: dict[str, Any]
) -> None:
    decision = decide_match(source, [candidate], primary_storefront="CN")
    assert decision.state == "not_found", decision
    assert decision.match is None


def test_local_library_match_respects_t2s_and_rejects_live_for_studio(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    with db.write() as conn:
        conn.execute(
            """
            INSERT INTO tracks (
                id, title, title_norm, artist, artists_json, album, album_artist, album_artist_norm,
                duration_ms, file_path, created_at, updated_at
            ) VALUES
                ('trk_1', '懸溺', '懸溺', '葛東琪', '["葛東琪"]', '第二街區', '葛東琪', '葛東琪', 197000, 'G/a.flac', 1, 1),
                ('trk_2', '歌頌者 (現場)', '歌頌者 (現場)', '吳青峰', '["吳青峰"]', 'Live', '吳青峰', '吳青峰', 309340, 'W/b.flac', 1, 1)
            """
        )

    hits = match_source_songs_in_library(
        db,
        [
            {"title": "悬溺", "artists": ["葛东琪"], "album": "第二街区", "duration_ms": 197000},
            {"title": "歌颂者", "artists": ["吴青峰"], "album": "歌颂者", "duration_ms": 309340},
        ],
    )
    assert hits[0] is not None and hits[0]["id"] == "trk_1"
    # Local library only has Live version, so studio request must NOT match as in_library
    assert hits[1] is None


def test_cn_artist_songs_keep_spelling_variants_for_review(tmp_path: Path) -> None:
    """The CN copy has its own ISRC, so it is only reachable through the artist's CN songs."""
    cfg = AuretoneConfig(data_dir=tmp_path / "d", music_dir=tmp_path / "m", start_worker=False)
    db = Database(cfg.db_path)
    amp = AmpCatalogClient(cfg)
    name, singer, album = "到底要怎么样", "Lil Ghost小鬼", "从m到w的高速公路 - EP"

    def fake_amp_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        if path == "/v1/catalog/tw/songs" and params.get("ids") == "8001":
            return {"data": [_raw_amp_item("8001", name, singer, album, 210000, isrc="TW_GHOST", artist_ids=["99001"])]}
        if path == "/v1/catalog/cn/artists/99001/songs":
            return {
                "data": [
                    _raw_amp_item("8002", name, singer, album, 210000, isrc="CN_GHOST"),
                    _raw_amp_item("8003", "另一首歌", singer, album, 210000, isrc="CN_OTHER"),
                ]
            }
        return {"data": []}

    amp._get_json = fake_amp_get  # type: ignore[method-assign]
    hit = {"trackId": 8001, "trackName": name, "artistName": singer, "collectionName": album, "trackTimeMillis": 210000}
    itunes = ItunesSearchClient(
        min_interval_secs=0.0, http_get=lambda _u, _t: (200, json.dumps({"results": [hit]}).encode())
    )
    d = SongMatchEngine(db, amp, itunes=itunes).match_song(
        {"title": name, "artists": ["Ghost (王琳凯)"], "album": "从M到W的高速公路", "duration_ms": 210_000},
        storefronts=["CN"],
        lang="zh-Hans-CN",
    )
    assert d.state == "review" and d.match is None
    assert d.reason == "歌手写法不同，请确认"
    assert [c["apple_song_id"] for c in d.candidates] == ["8002"]
