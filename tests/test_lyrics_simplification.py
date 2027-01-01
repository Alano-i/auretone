"""Tests for Traditional -> Simplified Chinese lyrics conversion on download, audit backfill, and bulk library sweep."""

from __future__ import annotations

import io
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mutagen.flac import FLAC
from PIL import Image

import backend.pipeline.audio as audio_module
import backend.pipeline.audit as audit_module
from backend.app import create_app
from backend.config import AuretoneConfig
from backend.pipeline.audio import maybe_simplify_lyrics, simplify_chinese_lyrics, write_tags_and_cover
from tests.test_multi_region_pipeline import FAKE_HIRO, _generate_english_alac

QINGHUACI_TRAD_TTML = """<?xml version="1.0" encoding="UTF-8"?>
<tt xmlns="http://www.w3.org/ns/ttml">
  <body>
    <div>
      <p begin="00:00:21.610">素胚勾勒出青花筆鋒濃轉淡</p>
      <p begin="00:00:26.130">瓶身描繪的牡丹一如妳初妝</p>
      <p begin="00:01:01.570">炊煙裊裊昇起 隔江千萬里</p>
      <p begin="00:01:06.100">在瓶底書漢隸仿前朝的飄逸</p>
      <p begin="00:01:55.020">臨摹宋體落款時卻惦記著妳</p>
    </div>
  </body>
</tt>
"""


def _make_flac(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=0.25",
            "-c:a", "flac", str(path),
        ],
        check=True,
    )


def _sample_cover() -> bytes:
    img = Image.new("RGB", (400, 400), color=(40, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def test_simplify_chinese_lyrics_accuracy_kana_guard_and_hk_variants() -> None:
    raw = (
        "[00:21.61]素胚勾勒出青花筆鋒濃轉淡\n"
        "[01:01.57]炊煙裊裊昇起 隔江千萬里\n"
        "[01:55.02]臨摹宋體落款時卻惦記著妳\n"
        "[02:00.00]皇后在後面理頭髮再出發，乾隆把衣服晾乾，名著裏寫著故事\n"
        "[02:10.00]衞星連線化新粧，幾時喺度見過嗰個人\n"
        "[02:20.00]桜が咲く頃、風の中で夢を見る\n"
        "[02:20.00]櫻花盛開之時 在風中做著夢\n"
    )
    out = simplify_chinese_lyrics(raw)
    lines = out.splitlines()
    assert lines[0] == "[00:21.61]素胚勾勒出青花笔锋浓转淡"
    assert lines[1] == "[01:01.57]炊烟袅袅升起 隔江千万里"
    assert lines[2] == "[01:55.02]临摹宋体落款时却惦记着妳"
    assert lines[3] == "[02:00.00]皇后在后面理头发再出发，乾隆把衣服晾干，名著里写着故事"
    assert lines[4] == "[02:10.00]卫星连线化新妆，几时喺度见过嗰个人"
    # Japanese line containing kana MUST remain untouched, while its Chinese translation line IS simplified!
    assert lines[5] == "[02:20.00]桜が咲く頃、風の中で夢を見る"
    assert lines[6] == "[02:20.00]樱花盛开之时 在风中做着梦"

    # Pure Japanese song (>55% kana lines) with a kanji-only line ("最終電車") and Korean Hangul line MUST NOT be simplified
    pure_jp_and_ko = (
        "[00:05.00]沈むように溶けてゆくように\n"
        "[00:10.00]二人だけの空が広がる夜に\n"
        "[00:15.00]最終電車\n"
        "[00:20.00]さよならだけだった\n"
        "[00:25.00]사랑 (愛)\n"
    )
    assert simplify_chinese_lyrics(pure_jp_and_ko) == pure_jp_and_ko

    # Pure Simplified Chinese with CRLF (\r\n) and trailing blank lines (\n\n) MUST return exact identical string (0 churn)
    crlf_simp = "[00:01.00]窗外的麻雀\r\n[00:05.00]在电线杆上多嘴\r\n\r\n"
    assert simplify_chinese_lyrics(crlf_simp) == crlf_simp

    # Off by default; converts only when explicitly enabled
    assert "筆鋒" in maybe_simplify_lyrics(raw)
    assert "筆鋒" in maybe_simplify_lyrics(raw, enabled=False)
    assert "筆鋒" not in maybe_simplify_lyrics(raw, enabled=True)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Already simplified lyrics stay as they are.
        ("什么 怎么 那么 这么 多么 要么", None),
        ("抬头 抬起手 抬眼", None),
        ("显著 原著 土著 专著 编著 译著 遗著 论著 巨著 卓著 拙著 名著 著名 著作 著称 著者 伏案著述 著书立说", None),
        ("老幺 幺妹 那幺妹 幺儿 一零幺", None),
        ("看着 睡着 着急 着迷 翻译着 合着眼 编着理由", None),
        # Traditional input.
        ("什麼 甚麼 怎麼 為什麼", "什么 甚么 怎么 为什么"),
        ("抬頭 抬起頭", "抬头 抬起头"),
        ("顯著 專著 遺著 著稱 著書立說", "显著 专著 遗著 著称 著书立说"),
        ("看著我 執著 附著 著急 著迷 爭論著 翻譯著 編著理由 合著眼 還原著", "看着我 执着 附着 着急 着迷 争论着 翻译着 编着理由 合着眼 还原着"),
        ("寫著名字 跳著名為青春的舞 寫著作業 看著書 莫名著迷", "写着名字 跳着名为青春的舞 写着作业 看着书 莫名着迷"),
        ("騎著白馬 凝視著白球 隔著海", "骑着白马 凝视着白球 隔着海"),
        ("屋簷 麻痺", "屋檐 麻痹"),
        # Lyrics that versions before 0.8.5 had already damaged.
        ("为什幺 怎幺 那幺 这幺 多幺 愿意幺 一呀幺一杯", "为什么 怎么 那么 这么 多么 愿意么 一呀么一杯"),
        ("擡头 把手擡起来", "抬头 把手抬起来"),
        ("骑著白马 自我执著作怪", "骑着白马 自我执着作怪"),
    ],
)
def test_simplify_chinese_lyrics_keeps_simplified_words_and_repairs_old_damage(raw: str, expected: str | None) -> None:
    out = simplify_chinese_lyrics(f"[00:01.00]{raw}\n")
    assert out == f"[00:01.00]{expected or raw}\n"
    assert simplify_chinese_lyrics(out) == out


def test_download_pipeline_simplifies_lyrics_only_when_switch_is_enabled(
    tmp_path: Path,
    monkeypatch,
) -> None:
    os.chmod(FAKE_HIRO, 0o755)
    src_alac = tmp_path / "src.m4a"
    _generate_english_alac(src_alac)
    ttml_file = tmp_path / "qinghuaci.ttml"
    ttml_file.write_text(QINGHUACI_TRAD_TTML, encoding="utf-8")
    monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_alac))
    monkeypatch.setenv("FAKE_HIRO_TTML_FILE", str(ttml_file))

    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        hiro_bin=str(FAKE_HIRO),
        amp_token_override="fake-jwt",
        start_worker=False,
    )
    cn_dir = cfg.accounts_dir / "cn-main"
    cn_dir.mkdir(parents=True, exist_ok=True)
    (cn_dir / "session.json").write_text(json.dumps({"storefront": "143465-19,29"}), encoding="utf-8")

    app = create_app(cfg)
    rt = app.state.rt
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        js = client.get("/static/app.js").text
        assert 'id="cfgSimplifyLyrics"' in js
        assert "simplify_lyrics" in js

        # 1) Default setting is OFF -> original Traditional Chinese lyrics are preserved as-is!
        init_settings = client.get("/api/settings").json()["settings"]
        assert init_settings["simplify_lyrics"] is False

        enq1 = client.post(
            "/api/jobs/download",
            json={
                "items": [
                    {
                        "title": "青花瓷 (原词版)",
                        "artist": "周杰伦",
                        "artists": ["周杰伦"],
                        "album": "我很忙",
                        "album_artist": "周杰伦",
                        "isrc": "TWK970701303-ORIG",
                        "apple_song_id": "536030999",
                        "storefront": "CN",
                        "genre": "国语流行",
                        "release_date": "2007-11-02",
                        "track_no": 3,
                        "view_url": "https://music.apple.com/cn/album/on-the-run/536030690?i=536030999",
                    }
                ]
            },
        ).json()
        res1 = rt.queue.process_job(enq1["job_ids"][0])
        assert res1["ok"] is True, res1
        fl1 = FLAC(str(cfg.music_dir / res1["file_path"]))
        assert "素胚勾勒出青花筆鋒濃轉淡" in fl1["lyrics"][0]

        # 2) Turning ON simplify_lyrics in settings -> embedded (and optional sidecar) lyrics are simplified on write!
        patched = client.patch("/api/settings", json={"simplify_lyrics": True})
        assert patched.status_code == 200
        assert patched.json()["settings"]["simplify_lyrics"] is True

        enq2 = client.post(
            "/api/jobs/download",
            json={
                "items": [
                    {
                        "title": "青花瓷",
                        "artist": "周杰伦",
                        "artists": ["周杰伦"],
                        "album": "我很忙",
                        "album_artist": "周杰伦",
                        "isrc": "TWK970701303",
                        "apple_song_id": "536030695",
                        "storefront": "CN",
                        "genre": "国语流行",
                        "release_date": "2007-11-02",
                        "track_no": 3,
                        "view_url": "https://music.apple.com/cn/album/on-the-run/536030690?i=536030695",
                    }
                ]
            },
        ).json()
        res2 = rt.queue.process_job(enq2["job_ids"][0])
        assert res2["ok"] is True, res2
        fl2 = FLAC(str(cfg.music_dir / res2["file_path"]))
        embedded2 = fl2["lyrics"][0]
        assert "[00:21.61]素胚勾勒出青花笔锋浓转淡" in embedded2
        assert "[01:01.57]炊烟袅袅升起 隔江千万里" in embedded2
        assert "[01:55.02]临摹宋体落款时却惦记着妳" in embedded2
        assert "筆鋒" not in embedded2


def test_bulk_simplify_existing_library_lyrics_in_place_and_idempotency(tmp_path: Path) -> None:
    music = tmp_path / "music"
    cov = _sample_cover()

    # Track 1: Existing downloaded FLAC with Traditional Chinese embedded lyrics
    trad_song = music / "Z" / "周杰伦" / "我很忙" / "周杰伦 - 青花瓷.flac"
    _make_flac(trad_song)
    write_tags_and_cover(
        trad_song,
        meta={
            "title": "青花瓷",
            "artists": ["周杰伦"],
            "album": "我很忙",
            "album_artist": "周杰伦",
            "genre": "国语流行",
            "release_date": "2007-11-02",
            "track_no": 3,
            "isrc": "TWK970701303",
            "source_storefront": "CN",
        },
        cover_bytes=cov,
        lyrics_lrc="[00:21.61]素胚勾勒出青花筆鋒濃轉淡\n[01:55.02]臨摹宋體落款時卻惦記著妳\n",
    )

    # Track 2: Japanese track with kana lyrics -> MUST NOT be touched
    jp_song = music / "Y" / "YOASOBI" / "THE BOOK" / "YOASOBI - 夜に駆ける.flac"
    _make_flac(jp_song)
    jp_lyrics = "[00:01.00]沈むように溶けてゆくように\n[00:05.00]風の中で夢を見る\n"
    write_tags_and_cover(
        jp_song,
        meta={"title": "夜に駆ける", "artists": ["YOASOBI"], "album": "THE BOOK", "album_artist": "YOASOBI"},
        cover_bytes=cov,
        lyrics_lrc=jp_lyrics,
    )

    # Track 3: Already-simplified Chinese lyrics -> MUST NOT be rewritten
    simp_song = music / "Z" / "周杰伦" / "七里香" / "周杰伦 - 七里香.flac"
    _make_flac(simp_song)
    write_tags_and_cover(
        simp_song,
        meta={"title": "七里香", "artists": ["周杰伦"], "album": "七里香", "album_artist": "周杰伦"},
        cover_bytes=cov,
        lyrics_lrc="[00:12.50]窗外的麻雀 在电线杆上多嘴\n",
    )

    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=music,
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app = create_app(cfg)
    with TestClient(app) as admin_cli, TestClient(app) as bot_cli:
        assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        assert admin_cli.post("/api/library/scan").json()["scan"]["added_or_updated"] == 3

        # API tokens are forbidden from bulk tag mutation
        rw_tok = admin_cli.post("/api/api-tokens", json={"label": "bot", "scope": "library_write"}).json()["raw_token"]
        assert bot_cli.post(
            "/api/audit/simplify-lyrics",
            json={},
            headers={"Authorization": f"Bearer {rw_tok}"},
        ).status_code == 403

        jp_mtime_before = jp_song.stat().st_mtime_ns
        simp_mtime_before = simp_song.stat().st_mtime_ns

        # First run: converts ONLY 青花瓷, leaving Japanese and already-simplified files untouched on disk!
        r1 = admin_cli.post("/api/audit/simplify-lyrics", json={})
        assert r1.status_code == 200, r1.text
        b1 = r1.json()
        assert b1["scanned"] == 3
        assert b1["converted"] == 1
        assert b1["unchanged"] == 2
        assert b1["errors"] == []

        assert jp_song.stat().st_mtime_ns == jp_mtime_before
        assert simp_song.stat().st_mtime_ns == simp_mtime_before

        fl_qhc = FLAC(str(trad_song))
        assert fl_qhc["lyrics"][0] == "[00:21.61]素胚勾勒出青花笔锋浓转淡\n[01:55.02]临摹宋体落款时却惦记着妳\n"
        # Existing cover art and tags remain completely intact
        assert len(fl_qhc.pictures) == 1
        assert fl_qhc["genre"] == ["国语流行"]
        assert fl_qhc["isrc"] == ["TWK970701303"]

        # Second run: strictly idempotent (0 writes)
        r2 = admin_cli.post("/api/audit/simplify-lyrics", json={}).json()
        assert r2["converted"] == 0
        assert r2["unchanged"] == 3


def test_bulk_simplify_cursor_pagination_concurrency_lock_and_symlink_escape_guard(tmp_path: Path) -> None:
    music = tmp_path / "music"
    outside_secret = tmp_path / "outside_secret.lrc"
    outside_secret.write_text("[00:01.00]外部機密繁體文件絕不可被改寫\n", encoding="utf-8")

    s1 = music / "Z" / "周杰伦" / "我很忙" / "周杰伦 - 彩虹.flac"
    s2 = music / "Z" / "周杰伦" / "我很忙" / "周杰伦 - 甜甜的.flac"
    _make_flac(s1)
    _make_flac(s2)
    write_tags_and_cover(
        s1,
        meta={"title": "彩虹", "artists": ["周杰伦"], "album": "我很忙", "album_artist": "周杰伦"},
        lyrics_lrc="[00:10.00]哪裡有彩虹告訴我\n",
    )
    write_tags_and_cover(
        s2,
        meta={"title": "甜甜的", "artists": ["周杰伦"], "album": "我很忙", "album_artist": "周杰伦"},
        lyrics_lrc="[00:12.00]我輕輕地嚐一口妳說的愛我\n",
    )
    # Plant a symlink sidecar escaping music_dir next to s1
    s1.with_suffix(".lrc").symlink_to(outside_secret)

    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=music,
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app = create_app(cfg)
    rt = app.state.rt
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        assert client.post("/api/library/scan").json()["scan"]["added_or_updated"] == 2

        # 1) Concurrent re-entrancy guard returns 409 immediately when lock is held
        assert rt.audit._simplify_lock.acquire(blocking=False)
        try:
            conflict = client.post("/api/audit/simplify-lyrics", json={})
            assert conflict.status_code == 409
        finally:
            rt.audit._simplify_lock.release()

        # 2) Cursor pagination with max_writes=1 processes 1 write per request without timing out
        page1 = client.post("/api/audit/simplify-lyrics", json={"max_writes": 1}).json()
        assert page1["converted"] == 1
        assert page1["has_more"] is True
        assert page1["next_after_id"] != ""

        page2 = client.post(
            "/api/audit/simplify-lyrics",
            json={"after_id": page1["next_after_id"], "max_writes": 1},
        ).json()
        assert page2["converted"] == 1
        assert page2["has_more"] is False

        # Both library tracks are now simplified, and no leftover hidden .auretone.* temp files exist
        assert "哪里有彩虹告诉我" in FLAC(str(s1))["lyrics"][0]
        assert "我轻轻地尝一口妳说的爱我" in FLAC(str(s2))["lyrics"][0]
        assert list(music.rglob(".auretone.*")) == []

        # 3) Symlink outside music_dir was NEVER modified!
        assert outside_secret.read_text(encoding="utf-8") == "[00:01.00]外部機密繁體文件絕不可被改寫\n"


def test_tag_rewrite_never_overwrites_a_file_replaced_meanwhile(tmp_path: Path, monkeypatch) -> None:
    song, upgraded = tmp_path / "song.flac", tmp_path / "upgraded.flac"
    _make_flac(song)
    _make_flac(upgraded)
    write_tags_and_cover(upgraded, meta={"title": "升级后的版本"})
    real_write = audio_module.write_tags_and_cover

    def write_while_upgrade_lands(path: Path, **kwargs) -> None:
        real_write(path, **kwargs)
        os.replace(upgraded, song)

    monkeypatch.setattr(audio_module, "write_tags_and_cover", write_while_upgrade_lands)
    with pytest.raises(RuntimeError, match="其他任务更新"):
        audio_module.atomic_write_tags_and_cover(song, meta={}, lyrics_lrc="[00:01.00]旧文件的歌词\n")
    assert FLAC(str(song))["title"] == ["升级后的版本"]
    assert list(tmp_path.glob(".auretone.*")) == []


def test_bulk_simplify_pages_through_a_library_that_needs_no_change(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(audit_module, "SIMPLIFY_MAX_SCAN", 2)
    music = tmp_path / "music"
    for i in range(5):
        song = music / "Z" / "歌手" / "专辑" / f"歌手 - 歌{i}.flac"
        _make_flac(song)
        write_tags_and_cover(
            song,
            meta={"title": f"歌{i}", "artists": ["歌手"], "album": "专辑", "album_artist": "歌手"},
            lyrics_lrc="[00:01.00]窗外的麻雀\n",
        )
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data", music_dir=music, admin_user="admin", admin_password="admin-password", start_worker=False
    )
    rt = create_app(cfg).state.rt
    rt.scanner.scan()
    pages, after_id = [], ""
    while True:
        res = rt.audit.simplify_library_lyrics(after_id=after_id)
        pages.append(res["scanned"])
        if not res["has_more"]:
            break
        after_id = res["next_after_id"]
    assert pages == [2, 2, 1]


def _background_app(tmp_path: Path, songs: int) -> tuple[Any, Path]:
    music = tmp_path / "music"
    for i in range(songs):
        song = music / "Z" / "歌手" / "专辑" / f"歌手 - 歌{i}.flac"
        _make_flac(song)
        write_tags_and_cover(
            song,
            meta={"title": f"歌{i}", "artists": ["歌手"], "album": "专辑", "album_artist": "歌手"},
            lyrics_lrc="[00:01.00]窗外的麻雀在電線桿上多嘴\n",
        )
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data", music_dir=music, admin_user="admin", admin_password="admin-password", start_worker=False
    )
    app = create_app(cfg)
    app.state.rt.scanner.scan()
    return app, music


def _wait_simplified(rt: Any) -> dict[str, Any]:
    deadline = time.time() + 10
    while (st := rt.audit.simplify_status())["running"]:
        assert time.time() < deadline, st
        time.sleep(0.02)
    return st


def test_background_simplify_runs_to_the_end_without_further_requests(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(audit_module, "SIMPLIFY_MAX_SCAN", 2)
    app, music = _background_app(tmp_path, 5)
    with TestClient(app) as admin, TestClient(app) as bot:
        assert admin.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        tokens = {
            scope: {"Authorization": "Bearer " + admin.post("/api/api-tokens", json={"label": scope, "scope": scope}).json()["raw_token"]}
            for scope in ("library_write", "read_only")
        }
        # Only an admin may start it; observers may watch it
        assert bot.post("/api/audit/simplify-lyrics/start", headers=tokens["library_write"]).status_code == 403
        idle = bot.get("/api/audit/simplify-lyrics/status", headers=tokens["read_only"]).json()["simplify"]
        assert (idle["running"], idle["finished_at"]) == (False, 0)

        first = admin.post("/api/audit/simplify-lyrics/start").json()["simplify"]
        assert (first["running"], first["total"], first["scanned"]) == (True, 5, 0)
        done = _wait_simplified(app.state.rt)
        assert {k: done[k] for k in ("scanned", "converted", "failed", "error")} == {"scanned": 5, "converted": 5, "failed": 0, "error": ""}
        assert done["finished_at"] >= done["started_at"] > 0
        assert all(FLAC(str(p))["lyrics"][0] == "[00:01.00]窗外的麻雀在电线杆上多嘴\n" for p in music.rglob("*.flac"))

        admin.post("/api/audit/simplify-lyrics/start")
        again = _wait_simplified(app.state.rt)
        assert (again["scanned"], again["converted"]) == (5, 0)


def test_background_simplify_starts_once_and_waits_for_a_batch_in_progress(tmp_path: Path) -> None:
    app, _ = _background_app(tmp_path, 1)
    audit = app.state.rt.audit
    assert audit._simplify_lock.acquire(blocking=False)
    try:
        audit.start_simplify_library()
        thread = audit._simplify_thread
        assert audit.start_simplify_library()["running"] is True
        assert audit._simplify_thread is thread
        time.sleep(0.1)
        assert audit.simplify_status()["scanned"] == 0
    finally:
        audit._simplify_lock.release()
    assert _wait_simplified(app.state.rt)["converted"] == 1


def test_background_simplify_reports_why_it_stopped_early(tmp_path: Path, monkeypatch) -> None:
    app, _ = _background_app(tmp_path, 3)
    rt = app.state.rt
    real_probe = audit_module.probe_audio_file

    def probe_then_shut_down(path: Path, *args: Any) -> dict[str, Any]:
        rt.audit._simplify_stop.set()
        return real_probe(path, *args)

    monkeypatch.setattr(audit_module, "probe_audio_file", probe_then_shut_down)
    rt.audit.start_simplify_library()
    st = _wait_simplified(rt)
    assert (st["scanned"], st["converted"]) == (1, 1)
    assert "没有做完" in st["error"]

    def broken(**_kwargs: Any) -> dict[str, Any]:
        raise OSError("磁盘不可用")

    monkeypatch.setattr(rt.audit, "simplify_library_lyrics", broken)
    rt.audit.start_simplify_library()
    st = _wait_simplified(rt)
    assert st["error"] == "磁盘不可用"
    assert st["finished_at"] > 0
