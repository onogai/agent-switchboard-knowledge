# Switchboard Knowledge — SilverBullet 3 add-on

Standalone [Switchboard](https://github.com/onogai/agent-switchboard) add-on built on the official **SilverBullet 3.0 edge-slim** image. It provides two private, human-readable Markdown spaces (Knowledge and Reports) and a bearer-authenticated MCP endpoint.

Existing add-on ID **silverbullet** and instance names are intentionally unchanged. Upgrading an installed SilverBullet 3 add-on does **not** migrate, rename or rewrite the Markdown files.

## Components and storage

Three Compose services, with no published host ports in integrated mode. App and bootstrap join only a project-private bridge (outbound access remains available for local model downloads); the adapter also joins the Switchboard network.

- **silverbulletapp:** official image pinned by digest, with upstream MCP and shell disabled.
- **silverbulletbootstrap:** idempotently provisions SilverBullet 3 and its search model using the authenticated admin API, then exits.
- **silverbulletadapter:** FastMCP server with a dedicated bearer token, a non-admin SilverBullet API token, and read-only local Markdown visibility for browsing.

The add-on owns persistent state at `server/` (accounts, model, indexes), `space/` (Knowledge notes and attachments), `reports/` (operational documents), and private `secrets/`. Bootstrap stores the SilverBullet-issued agent token atomically under `credentials/token`; only bootstrap can write that directory. The add-on generates only the administrator password and MCP bearer as installer secrets, mounted individually and read-only. The non-admin agent receives a random password at account creation; it is never persisted because the agent authenticates exclusively by its API token. An obsolete retained agentpass file is ignored, not deleted. Containers have read-only roots, no Linux capabilities, and only private-network access. The agent's upstream account is restricted to write access to the private Knowledge and Reports spaces, **without Runtime API**. The adapter never proxies arbitrary SilverBullet shell, runtime or admin methods.

## Automatic semantic search

On the first install **and on subsequent bootstrap runs**, the bootstrap selects a search model via the supported SilverBullet Admin API. Default:

`KNOWLEDGE_SEMANTIC_MODEL=granite-embedding-97m-multilingual-r2`

The other supported values are `multilingual-e5-small` or `off`. Native deployment reads the optional private state file `settings.json` (0600), e.g. `{"semantic_model":"off"}`, and passes the selected model to bootstrap. Default remains unchanged. Existing matching configuration is left untouched: **no repeated download and no index rebuild**. Changing the model deliberately rebuilds embeddings; existing Markdown content is unaffected.

SilverBullet downloads the chosen model and indexes pages asynchronously. Check `notes_search_status` before expecting `mode="natural"` and `notes_related_pages` to give semantic results. While the index is building, `natural` may fall back to lexical results with a `partial` flag/notice. Once idle, SilverBullet unloads the model from RAM after five minutes; indexes remain on disk. No external embedding API is used.

## MCP tool catalog (17 tools)

| Capability | Tools |
| --- | --- |
| Browse | `notes_overview`, `notes_list_pages`, `notes_read_page`, `notes_backlinks`, `notes_query_pages` |
| Search | `notes_search`, `notes_search_ranked`, `notes_search_status`, `notes_related_pages` |
| Create | `notes_capture`, `notes_create_wiki_page` |
| Edit | `notes_update_page`, `notes_edit_page` |
| Organize | `notes_move_page`, `notes_delete_page` |
| Feedback | `notes_list_agent_feedback`, `notes_resolve_agent_feedback` |

**Important contracts:**

- `notes_search` remains the legacy local keyword scan. Prefer `notes_search_ranked` for indexed `words`, `phrase`, or `natural` searches.
- Ranked search uses the available index by default, without requesting catch-up. Recent writes may be missing. Set `await_index=True` for bounded catch-up; `index_status` (when returned) is not a guarantee of embedding freshness. Related, status and overview requests never request catch-up. SilverBullet may still report busy independently.
- `notes_list_pages` returns bounded paths with prefix/offset pagination, not entire documents; `notes_backlinks` finds **explicit** `[[wiki links]]`, not inferred semantic references.
- Knowledge writes are confined to `Inbox/` and `Wiki/`; Reports writes can use ordinary document paths outside protected Library/ and CONFIG. Content writes reject executable SilverBullet Markdown.
- Existing-page operations require the **ETag from `notes_read_page`**. `notes_edit_page` replaces exactly one occurrence, `notes_update_page` replaces the whole document, and `notes_delete_page` additionally requires `confirm=true`.
- `notes_move_page` copies to a new path, then deletes the source under its ETag. It attempts to remove the new copy if the source revision changes. This is not an atomic server-side rename, and **links pointing to the old page are not rewritten**.
- Transient SilverBullet `SearchError::Busy` HTTP 429 is retried at most twice for search/related reads (respecting a bounded `Retry-After`). Persistent busy errors are reported as busy, not as account quotas.

## Recurring documents

Store separate immutable reports under a dedicated folder, for example
`News/2026-11-27-morning`, with YAML frontmatter:

```markdown
---
date: 2026-11-27
tags: [news, morning]
---
# Morning news
Report text.
```

Use `notes_create_wiki_page(page, content, space="reports", idempotent=true)` with a stable
path per scheduled occurrence. An identical retry succeeds without rewriting;
different content is a conflict, never silently overwritten.

`notes_query_pages(space="reports", prefix="News", date_from="2026-11-26",
date_to="2026-11-27", fields=["date", "tags"], include_content=true)`
retrieves matching documents in one call, newest date first with path as a
tie-breaker. The inclusive date range uses the frontmatter `date` field
(or a custom `date_field`), not modification time. `metadata_equals` filters
scalar values or list membership. Metadata-only queries read bounded headers
rather than bodies. Missing/invalid dated headers are counted as
`skipped_invalid`. YAML aliases are not supported. Bodies are returned
without frontmatter. Follow `next_offset` when truncated; the count and
serialized JSON size are bounded (default 30 documents and 60 KB).
The filesystem is scanned only within the selected subtree; this does not
require index catch-up or create an additional index. Offset pagination is
not a snapshot: retry if concurrent writes change the result set.

All tools default to `space="knowledge"`; explicitly use `space="reports"`
for operational documents. Reports is a second native SilverBullet space at
`/reports/` with independent full-text search and semantic search disabled.
Knowledge is served at `/knowledge/` and the root URL opens the Dashboard.
The first upgrade changes the existing Knowledge URL binding in place via the
Admin API; its ID, files and membership are retained. No exclusion lists are needed. The same agent token is authorized in both
spaces. Bootstrap creates Reports if missing and otherwise verifies its
settings, preserving existing Knowledge documents, ID and token.
Both spaces have separate persistent bind mounts owned by the add-on.

## Install and update

Install through a native Switchboard checkout:

```sh
./switchboard addon install https://github.com/onogai/agent-switchboard-knowledge.git --name knowledge
```

Standalone: clone with `git clone --recurse-submodules https://github.com/onogai/agent-switchboard-knowledge.git`, then run `./install_standalone.sh` as a non-root Docker operator. Its bearer-authenticated MCP endpoint listens on host loopback port 8773; no SilverBullet admin port is published. Both entry points use the same deployment code. After updating a checkout run `git submodule update --init --recursive`.

State is `<deployment-root>/addons/<instance>/state` in integrated mode. Retain `server/`, `space/`, `reports/`, `credentials/`, `secrets/` and optional `settings.json`. The add-on provisions missing credentials only on first bootstrap; later deployment verifies retained identity and does not rotate existing keys. The old layout is migrated separately, not silently adopted by the installer.

For a genuinely old 2.12 installation, see [docs/silverbullet-3-migration.md](docs/silverbullet-3-migration.md); that migration is a separate, one-time task.

## Verification

GitHub Actions runs compile and unit tests and the native installer acceptance test:

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -p 'test_*.py'
```

An optional disposable Docker acceptance test exercises the actual official server and private MCP transport without touching production. It explicitly turns **semantic search off** during that smoke test to avoid downloading a model solely for infrastructure verification; bootstrap model selection is covered by dedicated unit tests.

```sh
python -m scripts.silverbullet_full_addon_compose_e2e --confirm-disposable-test
```

Never paste generated admin passwords or bearer tokens into chats or issue reports. An administrator can inspect the password from the private add-on secrets directory on the Docker host.
