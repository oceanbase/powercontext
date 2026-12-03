# First-party Server plugins

Each subdirectory is the source root of one first-party PowerContext Server plugin. A plugin with a separately built
Dashboard keeps its frontend sources under `frontend/` and the installable files under `runtime/`; only the contents of
`runtime/` are copied into `<configured-plugins-dir>/<plugin-name>/`, so `plugin.py` is directly inside the named
directory. For example, the knowledge-base runtime is installed at `<configured-plugins-dir>/knowledge-base/`.

- [Knowledge-base plugin](knowledge-base/README.md)
- [Write a plugin](../docs/en/docs/develop/plugins.md) · [编写插件](../docs/zh/docs/develop/plugins.md)
