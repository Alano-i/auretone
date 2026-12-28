# Auretone

**Auretone** 是一台自托管、专为 Apple Music 生态打造的个人无损音乐站（单 Docker 容器），集成了**多地区 Apple Music 账号池、跨区 ISRC 自动补缺、歌手订阅追更、链接整单导入、本地曲库接管与 Apple Music 质感网页播控（含同步滚动歌词）**。

## Phase 1 核心能力
- **多地区 Apple Music 账号池**：同时绑定美区（`US`）、台区（`TW`）、港区（`HK`）、国区（`CN`）、日区（`JP`）等独立 Hiro 会话目录，自动探测 `storefront`，每个账号独立日配额（默认 500 首/天）与 HTTP 429 指数退避冷却。
- **网页登录与账号排序**：管理员可直接在「设置与多区账号」输入 Apple ID、密码和 6 位双重认证码完成登录或重新登录（密码仅经 `0600` 临时文件传给 Hiro，用后即删）；支持检测会话、拖拽或按钮调整优先级、编辑别名/标签/配额。登录超时可用 `AURETONE_LOGIN_TIMEOUT_SECS` 调整（默认 180 秒）。
- **跨区 ISRC 自动补缺**：主区遇到版权灰歌 / 不可播时，自动按 `ISRC` 切换池内其他可用区服拉取无损原版，且不误罚原账号。
- **标签语言解耦 + 完整元数据**：无论由哪个区下载，统一按设定语言（`zh-Hans-CN` / `zh-Hant-TW` / 原文）写入规范标签（遵循多艺人分隔）、自动压缩至 `≤ 1.8 MiB` 的高清封面及默认自动内嵌同步歌词（支持 Apple TTML → 标准 LRC 转换，可选开启同名外置 `.lrc`）。
- **FLAC / 原生 ALAC 按需切换**：默认输出通用 FLAC（完整保留 24-bit/44.1–192kHz Hi-Res），设置页可随时切换为零转码原生 ALAC M4A。
- **官方榜单 & 精选歌单广场**：在「发现与链接导入」按 6 个分类、5 个地区（美/台/港/国/日）浏览 Apple Music 热榜与策展歌单，点开即可预览曲目，自动标记「已在库」并批量入队其余曲目。
- **歌手订阅 + Apple Music 链接导入 + 持久化后台队列**：内置 Live / 伴奏 / Kala / 纯音乐 / 钢琴版 / 原声带 OST / 非本歌手过滤，支持直接粘贴 Apple Music 单曲/专辑/歌单/歌手链接；后台队列持久化在 SQLite 中，切页面或关闭浏览器不中断。
- **订阅定时追新**：可选开启（默认关闭），每 6–168 小时自动同步已启用的订阅歌手，并可自动把待补曲目入队；本地歌曲移走并扫盘后，会重新显示为待补。
- **元数据补全**：「曲库体检中心」第 ④ 类列出缺封面、缺内嵌歌词或缺流派·日期·轨号·ISRC 的曲目，可一键回填标签，不重新下载音频。
- **原生多用户与安全认证**：内置 `users` + `sessions`（`scrypt` 加盐密码、`HttpOnly` 会话 Cookie、`admin` / `member` 角色隔离），首次启动引导创建管理员，前端支持自助修改用户名/显示名/密码，每位用户拥有独立的红心收藏与播放历史。
- **Apple Music 质感 WebUI**：大封面墙、深浅色自适应、底部悬浮迷你播放器（HTTP Range 无损拖拽播放 + MediaSession 系统播控）与全屏毛玻璃同步滚动歌词（点击任意歌词跳转）。

## 完整无损点播与 OpenSubsonic 客户端
- **点播即入库**：在「发现」页点 ▶，未入库的歌曲会高优先级拉取完整无损音频（不再有 30 秒试听）。输出格式为 FLAC 时，下载完成即开始播放，转码、标签、封面、歌词与入库在后台继续；归档失败不影响正在听的这一首。多个客户端同时点同一首歌只会下载一次。管理员默认可用；普通成员需由管理员在「多用户管理」打开「允许库外点播入库」。
- **智能预取**：从在线专辑、榜单或歌单点播时，提前备好后面 1 首未入库的歌（可设 0–2 首），切歌基本不用等。
- **播放后补齐整张专辑**：默认关闭。可设为「仅从专辑页点播时」或「所有点播」；仅管理员点播会触发，以最低优先级排队，群星合辑和超过曲目上限（默认 20 首）的专辑自动跳过。账号池今日剩余配额低于保底值（默认 50 首）时，预取与补齐都会暂停。以上均在设置页「在线点播提速与专辑自动补全」调整。
- **原生 OpenSubsonic 1.16.1（`/rest/*`）**：Arpeggi 等第三方客户端可直接连接。点左下角账号弹窗，把服务器地址、用户名和**客户端专用口令**填入客户端即可；专用口令与网页密码相互独立，网页密码不能用于客户端，口令可随时重新生成。
- **混合搜索与在线浏览**：客户端搜索会在本地结果后附上 Apple Music 的艺人、专辑与歌曲（自动去重）。点开在线艺人可看简介与全部专辑，本地已有的艺人会另附「艺人名 (Apple Music)」入口，点开专辑可看完整曲目；已入库的曲目直接播放本地文件，未入库的点播后自动入库。所有客户端用户都能浏览，下载入库仍按点播权限控制。
- **官方榜单与精选歌单**：歌单页会出现 `[榜单]` 热门单曲 Top 50 与约 20 个 `[精选]` 官方歌单（综合、华语、欧美、日韩）。地区可在设置页「OpenSubsonic 客户端榜单映射区服」选择，也可勾选多个地区同时显示各自的 Top 50。
- Subsonic 协议要求服务端能还原客户端口令，因此它以明文存放在 `/data/auretone.db` 中；经公网访问时请务必使用 HTTPS 反向代理。

## 本地快速预览

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
./scripts/dev.sh
# 浏览器打开 http://127.0.0.1:8780/ 首次初始化管理员即可体验
```

## 运行自动化测试

```bash
.venv/bin/pytest -v
```

## Docker 一键部署（群晖 NAS / 飞牛 / Linux，支持 amd64 & arm64）

无需克隆仓库或本地构建，直接拉取 GHCR 预构建双架构镜像 **`ghcr.io/anlostyle/auretone:latest`**（参考 [docker-compose.example.yml](docker-compose.example.yml)）：

```yaml
services:
  auretone:
    image: ghcr.io/anlostyle/auretone:latest
    container_name: auretone
    restart: unless-stopped
    ports:
      - "8780:8780"
    environment:
      TZ: "Asia/Shanghai"
      AURETONE_METADATA_LANG: "zh-Hans-CN"
      AURETONE_OUTPUT_FORMAT: "flac"
    volumes:
      - ./data:/data
      - /path/to/your/music:/music
```

保存为 `docker-compose.yml` 后启动：

```bash
docker compose up -d
# 浏览器打开 http://<你的设备IP>:8780/ 首次初始化管理员即可使用
```

> 如需从源码自行构建镜像，克隆本仓库后运行 `docker compose up -d --build` 即可。
