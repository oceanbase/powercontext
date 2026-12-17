# Knowledge-base plugin

One installable business plugin owns document ingestion, Markdown/HTML/image OCR processing, chunks and retrieval.
A knowledge base is a core Scope; spaces and their membership/defaults live only in plugin storage.

- [English guide](../../docs/en/docs/workflows/knowledge-base.md)
- [中文指南](../../docs/zh/docs/workflows/knowledge-base.md)
- [Design RFC #2570](https://github.com/oceanbase/powercontext/pull/2570)

All commands run from the repository root. Rebuild the Dashboard first only if you changed `frontend/`; the checked-in
assets under `ui/` are normally used as-is:

```bash
npm ci --prefix plugins/knowledge-base/frontend
npm run build --prefix plugins/knowledge-base/frontend
```

Copy the plugin's **contents**, keeping the directory name `knowledge-base`, into the configured Server plugin
directory. Copying the contents rather than the directory itself lets a repeated run update an existing install in
place instead of nesting `knowledge-base/knowledge-base/`:

```bash
: "${POWERCONTEXT_SERVER_PLUGINS_DIR:?Set this to the Server plugin directory}"
mkdir -p "$POWERCONTEXT_SERVER_PLUGINS_DIR/knowledge-base"
cp -R plugins/knowledge-base/. "$POWERCONTEXT_SERVER_PLUGINS_DIR/knowledge-base/"
```

`.pluginignore` keeps `frontend/` out of discovery, fingerprinting and the runtime snapshot. `cp -R` still copies those
files to disk; deploy from a clean checkout, or exclude `node_modules` while copying (for example with
`rsync -a --exclude node_modules`).

Install `powercontext[server,knowledge-base]` into the same environment used by Server and Workers. The plugin is
copy-installed rather than automatically enabled by installing the Python extra.

Requires a Server version containing the framework contracts from [#2659](https://github.com/oceanbase/powercontext/pull/2659)
and [#2660](https://github.com/oceanbase/powercontext/pull/2660). The plugin does not bundle framework patches.
It uses `ctx.storage`, the framework writer, and the Dashboard `client.artifacts` bridge.

The bundled Dashboard provides a document table, separate chunk reader, retrieval testing and settings.
Frontend development and rebuild instructions are in [frontend](frontend/README.md).
