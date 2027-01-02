# 原子记忆选中情况报告

[English](README.md)

使用 Python 3.11 及以上版本的标准库，在本地统计同一请求 Scope 的一个或两个观察窗口。生成报告无需联网、数据库或模型凭证。

## 回放脱敏样本

从仓库根目录执行以下命令。

```sh
suite=evaluation/memory/receipt_concentration
python3 -S -m evaluation.memory.receipt_concentration \
  "$suite/fixtures/before.jsonl" "$suite/fixtures/after.jsonl" \
  --output .powercontext/receipt-comparison
```

省略第二个输入即可分析单个窗口。用 `report.md` 查看排名，用 `report.json` 读取数值。每次运行请选择新的输出目录，工具会保留已有报告。格式错误时退出码为 2，提示窗口序号和行号，不打印原始内容或文件名。

| 窗口 | 有效请求 | 选中次数 | 渲染字节数 | 截断次数 |
| --- | ---: | ---: | ---: | ---: |
| [调整前](fixtures/before.jsonl) | 3 | 6 | 1,943 | 0 |
| [调整后](fixtures/after.jsonl) | 2 | 2 | 531 | 1 |

如需重新采集样本并运行测试，请使用仓库环境。

```sh
uv run --frozen python -m evaluation.memory.receipt_concentration.capture_fixture .powercontext/receipt-sample
uv run --frozen pytest -q tests/evaluation/test_memory_receipt_concentration.py
```

采集脚本启动启用访问控制的临时 SQLite 服务，保存两条关于发布和回滚的记忆。第一窗口用 4,096 字节预算重复提问两次，更新发布步骤后再问一次。第二窗口将预算降至 900 字节，再用无关问题获得一次有效空结果。脚本以别名替换标识符，关闭服务后才保存两份文件。服务端渲染方式变化可能影响实测字节数。

## 保存自己的请求

使用已获授权的客户端调用 `POST /v1/context/prepare`，每次设置 `include_receipt: true`。下方命令默认读取 `.receipt`，启用 `include_reuse: true` 时读取 `.context.receipt`。将 `SCOPE_ID` 设置为该请求的 Scope，把每次成功响应通过管道传给下列命令。每个请求一行，每个窗口一个文件。

```sh
umask 077
jq -c --arg scope "$SCOPE_ID" '
  {scope_id: $scope, receipt: ((.receipt // .context.receipt) | if . == null then null else
    {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") |
      {kind, artifact_address, rendered_bytes, truncated}]}
  end)}
' >> window-1.jsonl
```

使用已有授权诊断导出时，保留请求的 `scope_id`，将 `receipt` 换成 `receipt_payload`。一行只能有一种回执字段。请在本地保存导出文件，裁剪后的输入仍可能包含原始标识符。对外分享样本前须使用跨窗口一致的别名替换标识符。

## 统计口径

- 各窗口按回执 ID 去重。重复 ID 对应的原子记忆选中字段和顺序须一致，否则报错。相同问题的不同回执各算一次。缺失或为 null 的回执单列，不计入有效请求。选中列表为空或仅有其他类别时仍计一次请求。
- 来源 Scope 与记忆 ID 共同标识一条记忆。每次选中只累计一次 `rendered_bytes`，具体版本另列明细。一次请求选中同一记忆两次，计两次选中、一次独立请求。
- 两个窗口按来源 Scope 和记忆 ID 排序后共用一套别名，请求 Scope 固定为 S1。别名仅在本次运行内有效。同分时按标识符顺序排名。两份前十榜单分别按请求并集计算覆盖数。
- 字节占比的分母为本窗口所有选中原子记忆的渲染字节总和。变化量用第二窗口减去第一窗口，缺席的记忆按零字节计算。某窗口总字节数为零时，该窗口的占比和依赖它的百分点变化均不可用，JSON 为 `null`，Markdown 为 `n/a`。
- 百分点变化根据原始字节数通分计算。对绝对值小于 0.01 的非零变化，Markdown 保留三位有效数字，避免误显示为零。
- 选中情况无法证明内容相关性、会话是否实际收到上下文或节省了多少 Token。
