# Sonora

Self-hosted, multi-region Apple Music lossless library builder, artist subscription tracker, and lightweight web music player.

## Highlights (Phase 1)
- **Multi-Region Apple Music Account Pool**: Connect multiple Apple Music accounts across storefronts (`US`, `TW`, `HK`, `CN`, `JP`, …) with independent Hiro state directories, per-account daily quotas, and automatic 429 cooldowns.
- **ISRC Cross-Region Routing**: Automatically falls back to another available storefront in your pool by ISRC when a track is unavailable in the primary region.
- **Language-Decoupled Metadata**: Always writes clean localized tags (`zh-Hans-CN` / `zh-Hant-TW` / original), ≤ 1.8 MiB embedded cover art, embedded synced lyrics, and sidecar `.lrc` files—regardless of account storefront.
- **FLAC or Native ALAC**: Switchable between universal FLAC (preserving 24-bit Hi-Res) and zero-transcode ALAC M4A.
- **Existing Library Takeover**: Non-destructively scans existing `/music` folders (`{initial}/{album_artist}/{album}/{artist} - {title}.{ext}`) and streams via HTTP Range.
- **Multi-User Authentication**: Built-in `users` + `sessions` (`scrypt` salted password hashing, `HttpOnly` session cookies, `admin`/`member` roles, first-boot setup, and self-service username/password updates).

## Quick Start (Local Development)

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/pytest -v
```
