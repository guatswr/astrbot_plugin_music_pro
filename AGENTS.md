# Repository Guidelines

## Project Structure & Module Organization

`main.py` is the AstrBot plugin entry point. It registers `MusicPlugin`, handles commands and guided sessions, manages user selection, and chooses between card, voice, and file delivery. Keep reusable integrations in `core/`: `music_api.py` wraps the NetEase API, `card_signer.py` signs cards, and `local_library.py` owns the SQLite-backed uploaded library. `_conf_schema.json` defines settings exposed by AstrBot; keep its defaults consistent with `README.md`. Release metadata lives in `metadata.yaml`, and user-facing changes belong in `CHANGELOG.md`.

## Build, Test, and Development Commands

This plugin has no separate build step. Use Python 3.10+ in an AstrBot-compatible environment.

```bash
python -m pip install -r requirements-dev.txt
python -m pytest
python -m compileall main.py core
```

These commands install development dependencies, run the test suite, and catch syntax errors. For integration testing, install or link this directory under AstrBot's plugin directory, restart AstrBot, and exercise `/点歌 歌名` on a supported platform (`aiocqhttp` or `qq_official`).

## Coding Style & Naming Conventions

Follow PEP 8 with four-space indentation and UTF-8 source files. Use `snake_case` for functions and variables, `PascalCase` for classes, and uppercase names for constants such as `OIAPI_URL`. Keep network operations asynchronous with `aiohttp`; reuse the lazily created session and close it from `terminate()`. Add type hints to public helpers and concise docstrings where behavior or fallback order is not obvious. Use AstrBot's `logger` instead of `print`, and preserve card-plus-voice delivery with text-link fallback.

## Testing Guidelines

Tests use `pytest` and live in `tests/`; name files `test_*.py`. Mock HTTP responses and AstrBot event objects so tests do not depend on public services. There is no coverage threshold, but changes should cover malformed API data and fallback behavior. Also manually verify search, numeric selection, upload limits, timeout handling, card signing, and session cleanup.

## Commit & Pull Request Guidelines

Recent commits use short, imperative Chinese summaries (for example, `修复语音发送`) and release commits such as `v1.3.0: ...`. Keep each commit focused. Pull requests should explain the user-visible behavior, configuration changes, supported platforms tested, and fallback paths exercised. Link relevant issues and include logs or screenshots when message rendering changes. Update `metadata.yaml`, the registration version in `main.py`, and `CHANGELOG.md` together for releases.

## Security & Configuration

Do not commit tokens, private endpoints, `.env`, or `local_config.json`. Treat music and signing responses as untrusted: use timeouts, validate response shapes, and avoid logging secrets or full credentials.
