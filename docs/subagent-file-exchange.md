# 子代理文件交付使用说明

在父会话里告诉主代理要交给谁、允许读取哪些文件、最终需要哪些文件。打开右侧「运行」面板，展开任务清单，点击列表条目或依赖图节点，在详情中点文件名预览。单独委派的子代理在委派分组里，完成后展开成功分组即可查看文件。点子代理标题会进入子会话。

## 单代理整理一份报告

可以直接对主代理说「请用本地 implementer 读取本会话的 notes.md，整理为 review.md，必须交付文件。若有待确认事项，另写 questions.md。」先确认 notes.md 已放在父会话私有目录。上传附件可能带有随机前缀，请以实际相对路径为准，例如 `uploads/12345678-notes.md`。

主代理调用 `spawn_subagent` 时可以使用以下参数。

```json
{
  "agent_type": "implementer",
  "goal": "从只读输入读取 notes.md，在 output_dir 写 review.md。有待确认事项时另写 questions.md。",
  "input_files": ["notes.md"],
  "expected_outputs": [{"path":"review.md"}, {"path":"questions.md","required":false}]
}
```

Runtime 在任务简报中给出只读输入和 `output_dir` 的绝对路径。子代理应按这些路径读写，尤其是挂载了主目录时。输入在启动时复制，后续父会话的编辑不会同步到本次尝试。

`required` 默认为 `true`。缺少必交文件或已声明的文件为空，整次交付失败。可选文件可以省略。显式列表只发布列出的文件。已启用文件交换时，省略 `expected_outputs` 会收集输出目录的所有普通文件，传 `[]` 则不发布文件。未指定两个字段且没有上游文件交换依赖的普通委派保持原行为。

## 五章并行，全部完成后汇总

把提纲放入父会话私有目录 `outline.md`。让主代理用 `create_subagent_plan` 创建下面的清单。五个章节互不依赖，可在并发额度内分别执行。汇总任务等五项都成功，直接从只读输入中读取各章。

```json
{
  "title": "五章使用手册",
  "items": [
    {"item_id":"c1","agent_type":"implementer","goal":"按提纲撰写第一章概述，输出 01.md","input_files":["outline.md"],"expected_outputs":[{"path":"01.md"}]},
    {"item_id":"c2","agent_type":"implementer","goal":"按提纲撰写第二章安装，输出 02.md","input_files":["outline.md"],"expected_outputs":[{"path":"02.md"}]},
    {"item_id":"c3","agent_type":"implementer","goal":"按提纲撰写第三章配置，输出 03.md","input_files":["outline.md"],"expected_outputs":[{"path":"03.md"}]},
    {"item_id":"c4","agent_type":"implementer","goal":"按提纲撰写第四章操作，输出 04.md","input_files":["outline.md"],"expected_outputs":[{"path":"04.md"}]},
    {"item_id":"c5","agent_type":"implementer","goal":"按提纲撰写第五章排障，输出 05.md","input_files":["outline.md"],"expected_outputs":[{"path":"05.md"}]},
    {"item_id":"book","agent_type":"implementer","goal":"依次读取 01.md 至 05.md，统一术语、添加目录，在 output_dir 写 manual.md","depends_on":["c1","c2","c3","c4","c5"],"expected_outputs":[{"path":"manual.md"}]}
  ]
}
```

只有直接依赖传递已发布文件，保留相对路径。即使前置任务交付了零个文件（例如设置了 `expected_outputs: []`），成功回执仍会让下游进入文件交换模式，获得独立的 `output_dir` 并沿用文件工具限制。若汇总也需要提纲，给 `book` 添加 `input_files`，填入 `outline.md`。各前置任务的输出路径和本任务的输入路径不能冲突，大小写差异也可能冲突。同名文件可按章节分目录，例如 `c1/report.md`、`c2/report.md`。

## 失败和重试

如果第三章漏交，展开 `c3` 查看缺少的文件名。请主代理修正任务说明后重试这一项。汇总会等它成功再启动。主代理调用 `amend_plan` 时，把示例的 `plan_id` 换成创建清单时返回的实际值。

```json
{
  "plan_id":"pl_manual",
  "reset_items":["c3"],
  "update_items":{"c3":{"goal":"按 outline.md 写第三章配置。用 write_file 将非空正文写到 output_dir 下的 03.md，检查文件后再结束。"}}
}
```

条目启动期间请稍后再改清单。重置文件交换任务前，需等它和所有下游运行中的条目结束。已完成清单可通过重置失败、停止或已成功交付的交换任务重新启动。已取消的清单需重新创建。独立子代理失败时请主代理重新委派。

对于 A → B → C，重置 A 会同时将已完成的 B、C 恢复为待调度，清除这些条目的旧交付记录。失败或停止的下游仍需显式重置。每次尝试使用独立目录，已发布的历史文件保留。下游发布前再次核对直接上游的会话、成功状态和尝试编号，失效的尝试不能发布。

收集、校验或登记失败，以及收集期间被取消时，Runtime 清理本次未发布的父侧文件和清单。若发现目录或文件被替换，会停止清理并报错，避免误删。子会话工作目录保留。

## 安全和适用范围

- 仅适用于本地 Ginno 子代理。远端 peer 和外部委托后端不支持此交接。使用具有所需读写权限的代理类型。交换任务仅能使用获准的内置文件工具，不能调用 Shell、MCP 或继续委派。原有挂载权限仍然适用。
- 子会话的内置文件工具在任务结束后仍会保护本次尝试的只读输入。普通会话的同名路径不受此限制。这项保护不限制同一系统用户在应用外修改文件。
- 只传任务需要的普通文件。使用相对路径，避免绝对路径、`..`、链接和受保护文件。每批输入或输出最多 128 个文件，单文件最多 32 MiB，每批合计最多 128 MiB。
- 父会话在 `collaboration/` 下按任务和尝试保存文件及清单。通过 `depends_on` 复用前序产物，不能把 `collaboration/` 下的路径填入 `input_files`。交接前 Runtime 校验前序清单与文件摘要，改动已发布文件可能导致后续任务失败。
- 点击预览时会检查父会话的产物记录、文件登记及文件是否存在。若文件已移动、删除或登记不匹配，刷新后仍无法打开时，请让主代理核对交付记录。预览读取当前文件，内容完整性校验由 Runtime 在依赖交接时执行。
