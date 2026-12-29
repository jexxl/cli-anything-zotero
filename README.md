# cli-anything-zotero

基于 [上游项目](https://github.com/PiaoyangGuohai1/cli-anything-zotero)，仅以 **Zotero 11** 为兼容目标。

## 安装与更新

需要 Python 3.10+、uv 和运行中的 Zotero 11。在仓库根目录执行：

```powershell
uv tool install --editable .
zotero-cli app install-plugin
```

首次安装插件：在 Zotero 的“工具 → 插件”中选择“从文件安装插件”，打开命令输出的 `.xpi`，然后重启 Zotero。

```powershell
zotero-cli --json app doctor
zotero-cli --json app plugin-status
```

按 `doctor` 的 `next_steps` 处理缺失配置。更新代码后，可编辑安装直接使用本地源码；依赖或入口变化时重新运行 `uv tool install --editable . --force`。插件变化时重新执行 `app install-plugin`：命令在 profile 的 `cli-bridge` 目录生成独立安装包；Bridge 可用时自动安装，否则需在插件管理器中从文件安装输出的 `.xpi`，然后重启 Zotero。

## 日常使用

```powershell
zotero-cli --help
zotero-cli item --help
zotero-cli --json item find "关键词"
zotero-cli --json item get ITEMKEY
zotero-cli --json collection tree
zotero-cli --json add doi "10.1038/s41586-024-07871-6" --collection COLLECTIONKEY
zotero-cli --json item fetch-pdf ITEMKEY
zotero-cli item export ITEMKEY --format bibtex
zotero-cli --json item tag KEY1 KEY2 --add reviewed
zotero-cli --json batch ops.jsonl --dry-run
```

具体参数查 `zotero-cli <命令> --help`。供脚本或 AI 调用时使用 `--json`，检查退出码及返回的 `ok`、`status`；写操作记录可用 `zotero-cli audit tail` 查看。

- `item get`、`collection get` 省略引用时读取 Zotero 当前选择；其他对象操作显式传入 key。
- 群组库使用 `zotero-cli --library <ID> ...`。库范围查询和写入默认使用个人库；显式 key 的精确读取可跨库查找，遇到歧义需指定库。
- 导入使用指定合集或库根目录，不隐式使用 GUI 选择。后续操作复用返回的 key 和 libraryID。

## DOCX 引用

草稿使用真实条目 key 的占位符，如 `{{zotero:ITEMKEY}}` 或 `{{zotero:KEY1,KEY2}}`。

```powershell
zotero-cli --json docx cite draft.docx --output cited.docx --mode static
zotero-cli --json docx doctor
zotero-cli --json docx cite draft.docx --output cited.docx --mode dynamic
```

`static` 生成普通文本引用和参考文献；`dynamic` 生成可刷新的字段，额外需要 LibreOffice 及 Zotero LibreOffice 插件。`auto` 根据环境选择模式。Windows 的动态打开/保存可能需要手动操作，以实际转换结果为准；排错时使用 `--debug-dir`。

## 配置

通常自动发现本地 Zotero；需要覆盖时在 PowerShell 中用 `$env:变量名 = "值"` 设置。

| 环境变量 | 用途 / 默认值 |
| --- | --- |
| `ZOTERO_PROFILE_DIR` | 指定 Zotero profile 目录 |
| `ZOTERO_DATA_DIR` | 指定数据目录 |
| `ZOTERO_EXECUTABLE` | 指定 Zotero 可执行文件 |
| `ZOTERO_HTTP_PORT` | 本地端口，默认 `23119` |
| `ZOTERO_LOCALE` | GUI 自动化语言，默认 `en`，可选 `zh` |
| `ZOTERO_EMBED_API` | 嵌入接口，默认 `http://127.0.0.1:8080/v1/embeddings` |
| `ZOTERO_EMBED_MODEL` / `ZOTERO_EMBED_KEY` | 嵌入模型 / 密钥；模型默认 `nomic-embed-text` |
| `ZOTERO_VECTOR_DB` | 向量索引，默认 `~/Zotero/cli-anything-vectors.sqlite` |
| `OPENAI_API_KEY` | `item analyze` 使用的密钥 |
| `CLI_ANYTHING_ZOTERO_OPENAI_URL` | 分析接口，默认 OpenAI Chat Completions 地址 |

语义搜索先运行 `item build-index`，再使用 `item semantic-search` 或 `item similar`。

## 开发与测试

```powershell
uv venv
uv pip install -e ".[dev]"
uv run --no-sync pytest cli_anything/zotero/tests -q
uv run --no-sync zotero-cli --help
```

测试默认不连接真实文献库。需要真实读取测试时设置 `CLI_ANYTHING_ZOTERO_ENABLE_LIVE_E2E=1`；写入测试还需 `CLI_ANYTHING_ZOTERO_ENABLE_WRITE_E2E=1` 和 `CLI_ANYTHING_ZOTERO_IMPORT_TARGET=<测试合集key>`，会修改真实库。

运行时通过 CLI Bridge 读取目录和执行 JS，通过 Local API 渲染/导出，通过 Connector 导入；不直接读写 `zotero.sqlite`。

许可证：[Apache 2.0](LICENSE)。
