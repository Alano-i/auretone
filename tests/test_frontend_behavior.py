"""Run the real frontend modules in Node: back navigation trail and play queue decisions."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

PLAYER_STUB = """
const node = () => new Proxy(function () {}, {
  get: (t, k) => {
    if (k === Symbol.toPrimitive) return () => "";
    if (k === Symbol.iterator) return [][Symbol.iterator];
    if (k in t.own) return t.own[k];
    if (k === "querySelectorAll") return () => [];
    if (k === "play") return () => Promise.resolve();
    return node();
  },
  set: (t, k, v) => { t.own[k] = v; return true; },
  has: () => true,
  apply: () => node(),
});
Object.defineProperty(Function.prototype, "own", { get() { return (this._own ??= Object.create(null)); } });
const byId = new Map();
globalThis.document = {
  createElement: () => node(),
  addEventListener: () => {},
  getElementById: (id) => { if (!byId.has(id)) byId.set(id, node()); return byId.get(id); },
};
globalThis.requestAnimationFrame = () => 0;
const { AuretonePlayer } = await import("./player.mjs");
const player = () => new AuretonePlayer({ apiFetch: async () => ({ lyrics: "" }) });
const songs = (n) => Array.from({ length: n }, (_, i) => ({ id: `t${i}`, title: `Song ${i}`, artist: "A" }));
"""


def run_js(tmp_path: Path, body: str) -> None:
    for name in ("nav", "player"):
        (tmp_path / f"{name}.mjs").write_text((FRONTEND / f"{name}.js").read_text(encoding="utf-8"), encoding="utf-8")
    script = tmp_path / "case.mjs"
    script.write_text('import assert from "node:assert/strict";\n' + body, encoding="utf-8")
    proc = subprocess.run([NODE, str(script)], capture_output=True, text=True, check=False, timeout=60)
    assert proc.returncode == 0, proc.stderr


def test_back_walks_the_whole_trail_with_its_pages_and_positions(tmp_path: Path) -> None:
    run_js(
        tmp_path,
        """
        import { NavTrail, viewLabel } from "./nav.mjs";
        const trail = new NavTrail();
        const artist = { view: "artistDetail", param: { name: "A" } };
        const album = { view: "albumDetail", param: { album: "X", album_artist: "A" } };

        // artists -> artist -> album -> back -> back
        trail.leave({ view: "artists", param: null, scrollTop: 300 }, artist);
        trail.leave({ ...artist, scrollTop: 150 }, album);
        assert.equal(viewLabel(trail.target("albumDetail").view), "艺人");
        assert.deepEqual(trail.back("albumDetail"), { ...artist, scrollTop: 150 });
        assert.deepEqual(trail.back("artistDetail"), { view: "artists", param: null, scrollTop: 300 });

        // tracks -> album -> artist (track menu) -> back -> back
        trail.leave({ view: "tracks", param: null }, album);
        trail.leave(album, artist);
        assert.deepEqual(trail.back("artistDetail").param, album.param);
        assert.equal(viewLabel(trail.target("albumDetail").view), "歌曲");
        """,
    )


def test_trail_restarts_on_main_pages_and_never_lacks_a_target(tmp_path: Path) -> None:
    run_js(
        tmp_path,
        """
        import { NavTrail } from "./nav.mjs";
        const trail = new NavTrail();
        const album = (n) => ({ view: "albumDetail", param: { album: `X${n}`, album_artist: "A" } });

        trail.leave({ view: "home", param: null }, album(1));
        trail.leave(album(1), { view: "albums", param: null }); // e.g. the tab bar
        assert.deepEqual(trail.back("albumDetail"), { view: "albums", param: null });
        assert.deepEqual(trail.back("artistDetail"), { view: "artists", param: null });

        trail.leave({ view: "albums", param: null }, album(1));
        trail.leave(album(1), album(1)); // the page that is open already
        assert.equal(trail.back("albumDetail").view, "albums");

        for (const page of ["audit", "jobs", "settings"]) assert.equal(trail.back(page).view, "more");
        for (const page of ["home", "albums", "tracks", "more"]) assert.equal(trail.target(page), null);

        for (let i = 0; i < 200; i += 1) trail.leave(album(i), album(i + 1));
        let steps = 0;
        while (trail.back("albumDetail").param) steps += 1;
        assert.equal(steps, 50);
        """,
    )


def test_play_next_is_honoured_while_shuffling(tmp_path: Path) -> None:
    run_js(
        tmp_path,
        PLAYER_STUB
        + """
        for (let round = 0; round < 30; round += 1) {
          const p = player();
          p.playList(songs(40), 7);
          p.toggleShuffle();
          p.playNext({ id: "late", title: "Late", artist: "A" });
          p.playNext({ id: "t30", title: "Song 30", artist: "A" });
          assert.equal(p.queue.filter((t) => t.id === "t30").length, 1);
          p.next();
          assert.equal(p.currentTrack.id, "t30"); // asked for last, so it comes first
          p.next(true);
          assert.equal(p.currentTrack.id, "late");
          assert.ok(p.queue.every((t) => !t.up_next)); // each only once, then shuffling goes on
        }
        """,
    )


def test_play_next_without_shuffle_keeps_the_order(tmp_path: Path) -> None:
    run_js(
        tmp_path,
        PLAYER_STUB
        + """
        const p = player();
        p.playList(songs(5), 1);
        p.playNext({ id: "x", title: "X", artist: "A" });
        const heard = [];
        for (let i = 0; i < 4; i += 1) { p.next(true); heard.push(p.currentTrack.id); }
        assert.deepEqual(heard, ["x", "t2", "t3", "t4"]);
        """,
    )


def test_play_next_marks_do_not_outlive_a_jump_past_them(tmp_path: Path) -> None:
    run_js(
        tmp_path,
        PLAYER_STUB
        + """
        const jump = (p, i) => { p.index = i; p._loadCurrent(); }; // what a click in the queue does
        const late = (id) => ({ id, title: id, artist: "A" });
        for (let round = 0; round < 30; round += 1) {
          const p = player();
          p.playList(songs(40), 0);
          p.toggleShuffle();
          p.playNext(late("t39"));
          jump(p, 20);
          p.playNext(late("fresh"));
          p.next();
          assert.equal(p.currentTrack.id, "fresh"); // not the one that was skipped earlier

          jump(p, 5);
          p.playNext(late("t39"));
          jump(p, 30);
          p.playNext(late("t39"));
          assert.equal(p.queue.filter((t) => t.up_next).length, 1); // so it cannot be played twice in a row
          p.next();
          assert.equal(p.currentTrack.id, "t39");
        }

        // Skipped while playing in order: turning shuffle on later must not bring it back.
        const p = player();
        p.playList(songs(10), 0);
        p.playNext(late("old"));
        jump(p, 6);
        p.toggleShuffle();
        assert.ok(p.queue.every((t) => !t.up_next));
        """,
    )
