/**
 * Where the in-app back button leads: a trail of the pages that were left to open an album or artist page.
 * Kept free of the DOM so that it can be tested on its own.
 */

export const DETAIL_VIEWS = new Set(["albumDetail", "artistDetail"]);

const TRAIL_LIMIT = 50;
const DETAIL_HOME = { albumDetail: "albums", artistDetail: "artists" };
const SUB_PAGES = new Set(["audit", "jobs", "settings"]); // opened from the "more" page

const VIEW_LABELS = {
  home: "首页",
  albums: "专辑",
  albumDetail: "专辑",
  artists: "艺人",
  artistDetail: "艺人",
  tracks: "歌曲",
  favorites: "收藏",
  discover: "发现",
  subscriptions: "订阅",
  more: "更多",
};

function samePage(a, b) {
  if (a.view !== b.view) return false;
  const x = a.param || {};
  const y = b.param || {};
  return a.view === "albumDetail" ? x.album === y.album && x.album_artist === y.album_artist : x.name === y.name;
}

export class NavTrail {
  constructor() {
    this._pages = [];
  }

  clear() {
    this._pages = [];
  }

  /** `from` is left for `to`; both are { view, param }, `from` may carry its scrollTop. */
  leave(from, to) {
    if (!DETAIL_VIEWS.has(to.view)) {
      this.clear(); // a main page starts a new trail
    } else if (!DETAIL_VIEWS.has(from.view) || !samePage(from, to)) {
      this._pages.push(from);
      if (this._pages.length > TRAIL_LIMIT) this._pages.shift();
    }
  }

  /** Where "back" leads from `view`, or null when it has no back button. */
  target(view) {
    if (SUB_PAGES.has(view)) return { view: "more", param: null };
    if (!DETAIL_VIEWS.has(view)) return null;
    return this._pages[this._pages.length - 1] || { view: DETAIL_HOME[view], param: null };
  }

  /** Like target(), and takes that page off the trail. */
  back(view) {
    const page = this.target(view);
    if (DETAIL_VIEWS.has(view)) this._pages.pop();
    return page;
  }
}

export function viewLabel(view) {
  return VIEW_LABELS[view] || "返回";
}
