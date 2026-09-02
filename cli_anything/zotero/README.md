# Zotero package (`cli_anything.zotero`)

Python package behind **`zotero-cli`** / **`cli-anything-zotero`**.

## Docs

| Doc | Purpose |
|-----|---------|
| [../../README.md](../../README.md) | Install, quick start, positioning |
| [../../docs/README_zh.md](../../docs/README_zh.md) | 中文说明 |
| [../../docs/COMMANDS.md](../../docs/COMMANDS.md) | Command reference |
| [../../docs/ROADMAP.md](../../docs/ROADMAP.md) | Product roadmap (1.2–1.5) |
| [../../docs/TODO.md](../../docs/TODO.md) | Active implementation checklist |
| [skills/SKILL.md](skills/SKILL.md) | Agent skill brief |
| [tests/TEST.md](tests/TEST.md) | Test layout notes |

## Architecture (current)

Local agent runtime for the **Zotero desktop app**:

1. **CLI Bridge plugin** — live catalog reads and privileged JS operations
2. **Local API** (`localhost:23119/api`) — CSL and export
3. **Connector** — official import / save session writes

Zotero and the CLI Bridge must be running; the package never reads `zotero.sqlite` directly.

## Develop

```bash
pip install -e ".[dev]"
pytest cli_anything/zotero/tests -q
zotero-cli --json app doctor
```
