# First-party Server plugins

Each subdirectory is the source root of one first-party PowerContext Server plugin. A plugin with a separately built
Dashboard keeps its frontend sources under `frontend/` and the installable files under `runtime/`; only the contents of
`runtime/` are copied into the deployer's configured plugin directory.

- [Knowledge-base plugin](knowledge-base/README.md)
- [Write a plugin](../docs/en/docs/develop/plugins.md) · [编写插件](../docs/zh/docs/develop/plugins.md)
