# Full Command Reference

Complete command reference for `zotero-cli`. For installation and quick start, see the [README](../README.md).

> Tip: Run `zotero-cli <command> --help` for detailed usage of any command.

## Targets and library scope

```bash
zotero-cli --json item get                      # One item selected in Zotero
zotero-cli --json collection get                # Collection selected in Zotero
zotero-cli --library 2 --json item get ITEMKEY   # Explicit library and item
zotero-cli --library L2 --json item list         # Library-wide query
```

Only `item get` and `collection get` accept an omitted object reference; they read
GUI selection and fail when none is selected (or multiple items are selected).
Other object commands require an explicit reference. Exact item/collection reads
without `--library` search available libraries and reject ambiguous keys.
Library-wide queries and bridge writes default to the personal library; specify
`--library` before the command to select a group library. Semantic search and
`item similar` query the configured vector index; `--library` scopes `item build-index`.
Imports use an explicit collection, or the specified library/personal library root.
They do not use GUI selection as an implicit destination.

**Migration:** persistent CLI session, `session`, `repl`, `collection use-selected`,
and REPL aliases have been removed. Existing `session.json` files are ignored.
Use shell variables for repeated references. Python APIs accept `library_id=` in
place of the former `session=` dictionary. Zotero Connector import sessions and
word-processor integration sessions are unchanged. Running `zotero-cli` alone shows help.

---

## app -- Application Status

| Command | Description |
|---------|-------------|
| `app ping` | Check if Zotero is running |
| `app status` | Runtime and live-service status |
| `app doctor` | Aggregate health: connector + local API + plugin + bridge |
| `audit path` | Show local write-operation audit log path |
| `audit tail [--limit N]` | Show latest audit log entries |
| `app version` | Package and Zotero version |
| `app launch` | Launch Zotero if not running |
| `app enable-local-api` | Enable Local API in Zotero prefs |
| `app plugin-status` | Check JS Bridge plugin installation |
| `app install-plugin` | Install/update the JS Bridge plugin |

## item -- Item Operations

### Core (works out of the box)

| Command | Description | Backend |
|---------|-------------|---------|
| `item find <query> [--scope titleCreatorYear\|fields\|everything]` | Zotero quick search (`fields` by default, including notes; `everything` adds full content) | JS Bridge |
| `item list [--limit N]` | List recent items | JS Bridge |
| `item get [ref]` | Full details for an explicit item or one GUI-selected item | JS Bridge |
| `item children <ref>` | Child items (attachments, notes) | JS Bridge |
| `item attachments <ref>` | List attachments | JS Bridge |
| `item notes <ref>` | List notes | JS Bridge |
| `item file <ref>` | Get attachment file path | JS Bridge |
| `item fetch-pdf <key> [--sources ...] [--force]` | Zotero find-pdf + OA cascade, then attach | JS Bridge + HTTP |
| `item find-pdf <key>` | Zotero built-in Find Available PDF only | JS Bridge |
| `item duplicates [--by doi|title|zotero]` | Find duplicate groups | JS Bridge |
| `item merge KEEP OTHER... [--dry-run/--confirm]` | Merge items into keep key | JS Bridge |

| `item attach <key> <pdf>` | Attach local PDF | JS Bridge |
| `item context <ref>` | Build LLM-ready context | JS Bridge |
| `item export <ref> --format bibtex` | Export RIS/BibTeX/CSL JSON/CSV | Local API |
| `item citation <ref>` | Render inline citation | Local API |
| `item bibliography <ref>` | Render bibliography entry | Local API |
| `item search-fulltext <query>` | Search inside PDF text | JS Bridge |
| `item search-annotations <query>` | Search highlights/notes across library | JS Bridge |
| `item annotations <key>` | View annotations for an item | JS Bridge |
| `item metrics <ref> [--pmid]` | NIH iCite citation metrics | iCite API |
| `item update <key> --field k=v` | Update metadata fields | JS Bridge |
| `item tag <key> --add/--remove` | Add or remove tags | JS Bridge |
| `item trash <key>` | Move item to Trash | JS Bridge |
| `item restore <key>` | Restore item from Trash | JS Bridge |
| `item erase <key> --confirm` | Permanently delete item | JS Bridge |
| `item add-to-collection <ref> <col>` | Add item to collection | JS Bridge |
| `item move-to-collection <ref> <col>` | Move item between collections | JS Bridge |

### Optional (requires extra services)

| Command | Description | Requires |
|---------|-------------|----------|
| `item semantic-search <query>` | AI semantic search (embedding-based) | Embedding API + `item build-index` |
| `item similar <key>` | Find similar items | Embedding API + `item build-index` |
| `item build-index` | Build vector index for semantic search | Embedding API |
| `item analyze <ref> --question Q` | AI analysis of a paper | `OPENAI_API_KEY` |

## collection -- Collection Management

| Command | Description | Backend |
|---------|-------------|---------|
| `collection list` | List all collections | JS Bridge |
| `collection find <query>` | Search collections by name | JS Bridge |
| `collection tree` | Display collection hierarchy | JS Bridge |
| `collection get [ref]` | Details for an explicit collection or GUI-selected collection | JS Bridge |
| `collection items <ref>` | List items in collection (includes `DOI`, `hasPdf`, `date`) | JS Bridge |
| `collection create <name>` | Create new collection | JS Bridge |
| `collection stats <key>` | Statistics (item count, PDF coverage, year/journal distribution) | JS Bridge |
| `collection find-pdfs <key> [--timeout-per-item N] [--limit N]` | Zotero Find Available PDF only (per item) | JS Bridge |
| `collection fetch-pdfs <key> [--sources ...] [--limit N] [--jsonl-progress] [--resume]` | Zotero + OA cascade; optional resume state | JS Bridge + HTTP |
| `collection remove-item <col_key> <item_key>` | Remove item from collection (keeps item) | JS Bridge |
| `collection rename <key> --name/--parent` | Rename or move collection | JS Bridge |
| `collection delete <key> --confirm` | Move collection to Trash | JS Bridge |

## trash -- Trash Management

| Command | Description | Backend |
|---------|-------------|---------|
| `trash list [--type all\|item\|collection\|search]` | List deleted objects | JS Bridge |
| `trash restore <item\|collection\|search> <key>` | Restore a deleted object | JS Bridge |
| `trash empty --confirm` | Permanently erase all deleted objects in the current library | JS Bridge |

## add -- Unified Ingest (preferred for agents)

| Command | Description | Backend |
|---------|-------------|---------|
| `add doi <doi> [--collection K] [--tag T] [--if-exists ...] [--fetch-pdf]` | Import DOI; optional PDF cascade | Bridge + Connector + OA |
| `add arxiv <id> [--collection K] [--tag T] [--fetch-pdf/--no-fetch-pdf]` | Import arXiv preprint (+ PDF by default) | Bridge + Connector + OA |
| `add url <url> [--collection K] [--tag T] [--fetch-pdf]` | arXiv/DOI/webpage URL ingest | Bridge + Connector + OA |
| `add file <path> [--collection K] [--tag T]` | Bib/RIS/JSON(CSL) import or PDF attach/import | Connector / Bridge |
| `add bibtex <path> [--collection K] [--tag T]` | BibTeX file import | Connector |

## import -- Import Items

| Command | Description | Backend |
|---------|-------------|---------|
| `import doi <doi> [--tag T] [--collection K] [--if-exists file\|skip\|duplicate] [--translator/--no-translator]` | Import by DOI (dedupe/file → translator → Crossref) | JS Bridge + Connector |
| `import pmid <pmid> [--tag T] [--collection K]` | Import by PMID with auto-metadata | JS Bridge |
| `import file <path> [--collection K] [--connector-timeout N] [--split-bib/--no-split-bib]` | Import from RIS/BibTeX file (multi-entry BibTeX auto-splits) | Connector |
| `import json <path> [--collection K]` | Import from JSON | Connector |

## Other Commands

| Command | Description |
|---------|-------------|
| `docx inspect-citations <file.docx>` | Detect Zotero, EndNote, CSL/Mendeley-like fields and static citation text in a DOCX |
| `docx inspect-placeholders <file.docx>` | Detect AI-authored Zotero placeholders such as `{{zotero:ITEMKEY}}` |
| `docx validate-placeholders <file.docx>` | Verify placeholder keys resolve to real local Zotero items |
| `docx render-citations <file.docx> --output out.docx [--bibliography auto]` | Convert `{{zotero:KEY}}` placeholders into static citation text and a static bibliography |
| `docx doctor [--backend libreoffice]` | Check optional dynamic DOCX citation requirements, dependency status, and upgrade steps |
| `docx zoterify-preflight <file.docx>` | Check placeholder validity plus local Java/LibreOffice/Zotero/plugin readiness |
| `docx zoterify-probe [--backend libreoffice]` | Probe CLI Bridge, Zotero integration, LibreOffice integration, and active document readiness |
| `docx cite <file.docx> --output out.docx [--mode auto\|static\|dynamic]` | **One-shot pipeline**: validate → doctor → convert (preferred for agents) |
| `docx insert-citations <file.docx> --output out.docx [--bibliography auto] [--debug-dir dir]` | AI-friendly command for converting `{{zotero:KEY}}` placeholders into final Zotero citation and bibliography fields |
| `docx zoterify <file.docx> --output out.docx --backend libreoffice [--bibliography auto] [--debug-dir dir]` | Lower-level alias for the same conversion; debug artifacts are opt-in |
| `docx prepare-zotero-import <file.docx> --experimental --output transfer.docx` | Experimental only: create a Zotero transfer DOCX for debugging import behavior |
| `export bib --items KEY1,KEY2 --output refs.bib` | Export selected Zotero items to a standalone BibTeX/BibLaTeX file |
| `export bib --collection COLLKEY --output refs.bib` | Export top-level items in a collection to a standalone BibTeX/BibLaTeX file |
| `sync` | Trigger Zotero sync |
| `js <code> [--wait N]` | Execute arbitrary Zotero JavaScript |
| `tag list` | List all tags |
| `tag items <tag>` | Items with a specific tag |
| `note get <ref>` | Read a note |
| `note add <ref> --text T` | Add note to item |
| `search list` | List saved searches |
| `search items <ref>` | Run a saved search |
| `style list` | List installed CSL citation styles |

## Configuration

| Environment Variable | Default | Description |
|---------------------|---------|-------------|
| `ZOTERO_LOCALE` | `en` | Zotero UI language (`en` or `zh`) |
| `ZOTERO_EMBED_API` | `http://127.0.0.1:8080/v1/embeddings` | OpenAI-compatible embedding API endpoint |
| `ZOTERO_EMBED_MODEL` | `nomic-embed-text` | Embedding model name |
| `ZOTERO_EMBED_KEY` | *(empty)* | API key for embedding service |
| `ZOTERO_VECTOR_DB` | `~/Zotero/cli-anything-vectors.sqlite` | Path to vector database for semantic search |

## Backend Architecture

Three live integration layers, selected per command:

| Layer | Endpoint | Operations | Speed |
|-------|----------|-----------|-------|
| **Connector API** | `localhost:23119/connector/*` | Import items + attachments | ~1s |
| **Local API** | `localhost:23119/api/*` | Citation rendering, BibTeX export | ~1s |
| **JS Bridge** | `localhost:23119/cli-bridge/eval` | Catalog reads, attach PDF, find PDF, update, tags, sync | ~0.5s |
