# Ginno 消息修改路径与 Checkpoint 指纹审计

2026-12-26 · 工作树 HEAD `b00ff0f9`，含并行开发中的本地修改。路径相对 `packages/runtime/src/ginno_runtime/`，框架相对 `packages/runtime/.venv/lib/python3.12/site-packages/`。行号对应审计时工作树。

## 结论与边界

在真实 `StateGraph` 配合 `FileCheckpointer`、合成节点、同步持久化的测试中，先同 ID 替换使保存退回 full，再原地改嵌套参数并追加，独立进程恢复时丢失了参数更新。业务代码有同 ID 替换和共享引用，尚未证实生产节点会执行该完整组合。不要根据 ID、对象身份、节点名、消息数量或 `updated_channels` 直接跳过比较。应先修复父快照隔离，再评估增量优化。

本次扫描 Runtime 504 个 Python 文件，用 AST 和文本检索交叉查找消息构造、属性赋值、嵌套容器变更、`model_copy`、状态更新、直接写入和日志生命周期，并沿当前实际安装的依赖追踪。AST 找到 12 处 `aupdate_state` 调用、5 处 `RemoveMessage` 构造表达式。表中按写入语义合并同类分支。框架范围为 LangGraph 1.2.19、checkpoint 4.3.1、prebuilt 1.1.0、langchain-core 1.7.3、OpenAI 1.7.3、Anthropic 1.7.7。动态插件、任意工具内部行为、未安装的 provider 和任意并发交错无法靠静态扫描穷尽。

## 1. 从状态写入到保存

| 层 | 入口 | 对历史的实际影响 |
|---|---|---|
| Ginno 消息通道 | `state.py:20` | `Annotated[list[BaseMessage], add_messages]`，节点返回的是更新量。权限节点的 `Command(update=...)` 也走这个通道。 |
| 图调度和外部注入 | `langgraph/pregel/_algo.py:233,318`、`pregel/main.py:2116,2562,2626` | 节点输出、恢复时待处理写入、外部 `aupdate_state` 合并到通道。恢复未必会再次运行原节点。 |
| 二元聚合通道 | `langgraph/channels/binop.py:127–159` | 正常调用 reducer；框架支持 `Overwrite` 整体覆盖，本仓 AST 未见显式调用。`get()` 和 `checkpoint()` 返回当前值引用。 |
| 转换与归并 | `langgraph/graph/message.py:193–240`、`langchain_core/messages/utils.py:573,719–799` | 标准消息直接复用，chunk 转普通消息。左右缺 ID 的对象会被就地赋 UUID。普通合并复制列表，保留未变消息引用，新 ID 追加、同 ID 按位置替换。RemoveMessage 按 ID 删除，后续同 ID 重加可撤销删除。框架还支持 remove-all 后仅保留尾部。未知 ID 删除抛错。Ginno 未启用可选的 OpenAI 格式化 reducer。 |
| 流事件 | `langgraph/pregel/_messages.py:124–129,372,609,615` | 发射时也可能直接补 ID。检查无 ID 输入时不能假设对象只由 reducer 写入。 |
| 建立快照 | `langgraph/pregel/_checkpoint.py:268,328,537–549`、`pregel/_loop.py:1237,1371,1712,1968` | 通道快照和外层字典浅复制保留内层列表及消息引用。串行安排持久化不提供对象深隔离。 |
| 写入和回放 | `checkpointer.py:1133–1290,1460–1545` | `put/aput` 选择 full/delta。先核对历史长度和逐条 ID，再比较逐消息序列化字节。其他通道随 delta 完整保存。`put_writes/aput_writes` 保存任务写入，`_fold_events:209` 处理早到写入，不能单凭 writes 推断最终历史。 |

## 2. Ginno 主图、外部更新和直写路径

| 触发来源 | 实现位置 | 分类及限制 |
|---|---|---|
| 用户输入、附件、世界状态、压缩后回注、Mod 上下文 | `api/stream/turn.py:988–1035` | 构建 HumanMessage 序列；用户用 turn ID，Mod 用 `modctx-{turn_id}`，同轮重试可覆盖原位置。 |
| 模型返回、用户中途追加、空回复续跑 | `graph.py:303–322,595–629,748–816`、`model_history.py:46–53`、`reasoning_mode.py:104` | 给新回复写来源、持续推理、角色、图片、Code Mode 元数据及 ID，随后提交 steered、empty_tail、response。重复 ID 仍可能替换。`graph.py:602–606` 注释称仅比 ID，已落后于实际实现。 |
| 权限、Mod 改参、接管及拒绝 | `permission/evaluate.py:39–114`、`graph.py:890–987` | 拒绝追加工具结果；接管删除 AI 中对应调用并补结果；改参替换调用；同 ID 的 AI 副本通过 Command 重新提交。注入消息也会合并。审批恢复后继续走这些路径。 |
| 普通工具、技能、披露搜索及错误 | `graph.py:1300–1491`、`tools/read_snapshot.py:317` | 汇总 ToolMessage，截断、外置正文或保存证据后返回；工具调用 ID 用于关联，消息自身 ID 才是 reducer 键。独立的 pending、sticky 通道并不证明历史未变。 |
| Code Mode | `graph.py:1625–1634,1722–1836` | 提交拒绝、执行结果及注入。1816 的临时单调用视图仅用于执行；1825–1829 仅在有效参数变化时重新提交同 ID AI。 |
| 中断自愈、停止 | `api/stream/heal.py:71–180` | 对悬空调用补收据或 interrupted 工具消息，可补残留 AI 文本并清 pending。区别于仅在请求中补齐。 |
| 远端会话、遗言恢复 | `api/stream/remote_turn.py:157–179`、`lastwords.py:1391–1417` | 远端问答落地，恢复消息有稳定 ID，按重入处理。 |
| 团队消息 | `teams/deliver.py:240–342,375–432` | 回复和广场消息使用确定 ID，首次追加，重复提交可替换。 |
| 清空 | `commands/session_cmds.py:272–274` | 批量删除旧消息。 |
| 回合外压缩及冲突重试 | `compaction.py:240–269,580–590,629–638` | 删除原消息、插入摘要、保留段用新 ID 复制。冲突时按新历史重建。 |
| 回合内压缩 | `compaction.py:1231–1245` | 删除选定旧段，保留受保护消息和尾部，在 reducer 末尾加摘要。 |
| 微压缩 | `microcompact.py:105–176` | 删除后使用新 ID 重建，历史工具正文可被缩短。 |
| 分叉与副本 | `commands/session_cmds.py:302–425`、`subagent_scheduler/fork.py:24–179` | 从边界读取、重铸 ID、修复尾部后写目标会话，不能继承源会话缓存。 |
| 会话同步 | `session_sync/snapshot.py:169,339–377,398–488` | 导入新副本或对比前缀后补齐、追加。同步使用的记录指纹不能替代存储层字节比较。 |
| 外部委派与工作流镜像 | `delegation_sessions.py:40–100,173–187,225–234,365–387`、`workflows/transcript.py:93–118` | 直接 `put/aput`，覆盖组装的转录或追加一轮，绕过 add_messages。仅改 reducer 会漏掉这些入口。 |
| 工作流克隆、重新执行及文件生命周期 | `api/workflows.py:811,879`、`api/workflows_runs.py:868–925`、`checkpointer.py:136,187,525,1496`、`checkpoint_segment.py:91,137` | 克隆、截断、删除、迁移、分段不一定修改单条消息，但可能改变父链或文件身份，缓存要重新验证。 |

## 3. 容易误判的变换和引用风险

- `graph_messages.py:72–179,244–326`、`graph_models.py:153–202`、`tools/read_snapshot.py:302–314`、`model_history.py:157–202`、`models.py:111–235,276,416–427,453–465` 负责模型侧图片和工具标记、转向提示、缓存标记、工具正文还原、跨模型转换、请求补齐与推理重放。返回请求列表或载荷，扫描中未发现这些转换本身重新提交旧历史。浅拷贝未更新的嵌套字段仍能共享。
- `api/stream/side_question.py:197–288,402` 的侧问图会过滤工具调用并合并消息，使用 InMemorySaver，不写主图。`api/messages_ui.py`、`history_index.py` 及前端 Markdown 处理的是展示结果。
- `langchain_core/language_models/chat_models.py:839–840,976–977,2081–2086,2238–2243` 补 chunk/生成消息的 ID 和响应元数据。`messages/ai.py:651`、`messages/base.py:366` 合并流式内容。`langchain_openai/chat_models/base.py:381,472,1679,2124–2155` 和 `langchain_anthropic/chat_models.py:329–387,716,2522,2583` 做请求格式转换或构造输出。通常处理当前请求或新响应，不能据此断言旧消息被改写。
- `langgraph/prebuilt/tool_node.py:1363,1426–1442,1499,1522–1554` 对工具调用及参数顶层做拷贝，规范化返回内容和 Command 工具名称，不保证嵌套参数深隔离。`graph.py:791,815–816,896,916–922` 的 `pending_tool_calls` 与 AI 工具列表来自同一引用，浅复制列表后仍共享调用字典。浏览器 `browser/access.py:202–207` 和 `tools/browser_tools.py:201–202` 会改执行参数，未证实是历史对象本身。需要对具体 hook、工具及参数传递边界作定向验证。

## 4. 已复现的父快照污染

`checkpointer.py:899–923` 的 `_seed_parent` 在 full 分支复制通道列表，消息对象依旧共享。首次 full 的 seed 没有 `new_fp`。`_parent_view:867–873` 在命中父视图但无指纹时，从当前内存对象补算。若旧消息在此之前原地变动，父子两个指纹会同时包含新值，而磁盘 full 还是旧值。`_try_messages_delta:1185–1205` 误判纯追加，只写尾部。`_parent_store:883–895` 的 32 MiB 是单项指纹准入条件，不能当成整个进程的硬上限。

| 隔离对照 | 保存模式 | 独立进程读回参数 |
|---|---|---|
| full 后原地修改嵌套参数再追加 | delta | `[1]`，丢失修改 |
| 相同操作但先清掉父缓存 | full | `[1, 2]` |
| 先追加形成带指纹的 delta，再改参数 | full | `[1, 2]` |
| 同上，人工清掉缓存中的指纹但保留父视图 | delta | `[1]`，丢失修改 |
| full 后深复制消息再改参数 | full | `[1, 2]` |

另在直接读取磁盘事件重建时复现 `ToolMessage.artifact` 嵌套字段修改丢失。`tests/unit/test_checkpoint_hotpath.py:125` 的 in-place 用例实际构造了新 HumanMessage，覆盖同 ID 替换而非原对象嵌套写。运行 hotpath、concurrency、segment 三套既有测试共 32 项通过。

### 复现

从 `packages/runtime` 运行下方命令，使用临时 HOME、合成 StateGraph 和独立 Python 进程，无模型请求。第一行为普通追加对照，第二行先做同 ID 替换形成 full。审计时第二行内存 `[1, 2]`，恢复 `[1]`。修复后两行都应恢复 `[1, 2]`。

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python - <<'PY'
import os, sys, subprocess, tempfile, uuid
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import START, END, StateGraph
from langgraph.graph.message import add_messages
from typing import Annotated, TypedDict

class S(TypedDict):
    messages: Annotated[list, add_messages]

def replace(state):
    return {"messages": [state["messages"][0].model_copy(update={"content": "revised"})]}

def step(state):
    state["messages"][0].tool_calls[0]["args"]["items"].append(2)
    return {"messages": [HumanMessage(content="next")]}

with tempfile.TemporaryDirectory() as d:
    os.environ.update(HOME=d, GINNO_HOME=d)
    from ginno_runtime.checkpointer import FileCheckpointer, existing_checkpoint_path, _read_log
    for rewrite in (False, True):
        b = StateGraph(S)
        b.add_node("step", step)
        if rewrite:
            b.add_node("replace", replace)
            b.add_edge(START, "replace")
            b.add_edge("replace", "step")
        else:
            b.add_edge(START, "step")
        b.add_edge("step", END)
        g = b.compile(checkpointer=FileCheckpointer("default"))
        sid = uuid.uuid4().hex
        cfg = {"configurable": {"thread_id": sid}}
        msg = AIMessage(content="initial", tool_calls=[
            {"id":"tc", "name":"demo", "args":{"items":[1]}}])
        out = g.invoke({"messages":[msg]}, cfg, durability="sync")
        modes = [e["mode"] for e in _read_log(existing_checkpoint_path("default", sid))]
        child = ("from ginno_runtime.checkpointer import FileCheckpointer; "
                 f"t=FileCheckpointer('default').get_tuple({cfg!r}); "
                 "print(t.checkpoint['channel_values']['messages'][0].tool_calls[0]['args'])")
        print(modes, out["messages"][0].tool_calls[0]["args"],
              subprocess.check_output([sys.executable, '-c', child], text=True).strip())
PY
```

## 5. 建议实施顺序

1. 先补 full 后嵌套改写、缺失指纹、独立进程读取、工具 artifact、同 ID 替换、消息列表块、异步保存和并发分支回归。缺指纹时从已提交的序列化记录还原父基线，禁止从调用方仍持有的对象补算。确保缓存父视图也与磁盘一致。不要只在 full 时多算一次指纹，超预算与淘汰仍会触发缺失路径。
2. 为可变工具参数和状态写入入口建立写时复制约定，验证节点实际收到的引用。保留所有绕过 reducer 的直写路径校验。普通 delta 仅在能证明父链、内容与变更范围时复用。未知来源、可变嵌套、重写、分支切换、版本不匹配都走安全回退。
3. 对照全量持久化与新方案的逐条回放结果，分别测冷父、热父、超预算、长工具结果和并发写入。保留 fsync、旧格式与中断恢复。此文仅为审计，未改动存储实现。
