# Knowledge-base plugin

One installable business plugin owns document ingestion, Markdown/image OCR processing, chunks and retrieval.
A knowledge base is a core Scope; spaces and their membership/defaults live only in plugin storage.

- [English guide](../../docs/en/docs/workflows/knowledge-base.md)
- [中文指南](../../docs/zh/docs/workflows/knowledge-base.md)
- [Design RFC #2570](https://github.com/oceanbase/powercontext/pull/2570)

## Build and install

The repository includes the built Dashboard in `runtime/ui/`. After editing the frontend, rebuild it from the repository
root with Node.js 22:

```sh
npm ci --prefix plugins/knowledge-base/frontend
npm run build --prefix plugins/knowledge-base/frontend
```

Server and Workers use the same Python environment with `powercontext[server,knowledge-base]` installed. Node.js is
only needed for the frontend build. To install from the repository root, copy the runtime files into a separate plugin
directory. If Server previously loaded the checkout's `plugins/` directly, start it with the new directory:

```sh
export POWERCONTEXT_SERVER_PLUGINS_DIR="$PWD/.powercontext/kb-demo/plugins"
mkdir -p "$POWERCONTEXT_SERVER_PLUGINS_DIR/knowledge-base"
cp -R plugins/knowledge-base/runtime/. "$POWERCONTEXT_SERVER_PLUGINS_DIR/knowledge-base/"
```

Server reads `knowledge-base/plugin.py` from that directory.

Requires a Server version containing the framework contracts from [#2659](https://github.com/oceanbase/powercontext/pull/2659)
and [#2660](https://github.com/oceanbase/powercontext/pull/2660). The plugin does not bundle framework patches.
It uses `ctx.storage`, the framework writer, and the Dashboard `client.artifacts` bridge.

The bundled Dashboard provides a document table, separate chunk reader, retrieval testing and settings.
Frontend development and rebuild instructions are in [frontend](frontend/README.md).
