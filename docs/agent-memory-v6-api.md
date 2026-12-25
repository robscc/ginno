# Agent Studio V6 记忆接口

以下 `A` 代表 `/api/agents/{agent_id}`。路径参数需逐段 URL 编码。请求体与响应均为 JSON。时间为 Unix 秒。以下写操作在用户保存时提交，草稿和对比保留在前端。不同资源之间没有联合事务。

## 智能体配置版本

`GET /api/agents` 每行和 `GET A` 均返回整数 `revision`。`PUT A` 在 JSON 中带 `expected_revision`，成功返回新 `revision` 和 `agent.revision`。同一 Runtime 进程内，两个请求持同一版本并发保存同一个智能体，仅一个成功。另一个返回 409 `AGENT_REVISION_CONFLICT`，附 `current_revision` 和 `current`，请保留编辑内容并核对差异。旧客户端省略该字段时跳过版本比较。配置版本与记忆列表、条目和文档版本独立。

## 私有全文

1. `GET A/memories?limit=200&offset=0` 返回 `{ok,agent_id,revision,total,entries,pool_entries}`。limit 为 1–200。按返回条数增加 offset，直到达到 total。分页期间 revision 或 total 变化就重新加载。每条含 `id,text,revision,created,updated,pinned,actor,source_session,turn_id,summary,legacy,kind,state,sources,reason,reason_ref,archived_at,last_used,dedupe_key`。只编辑 `!legacy && state === 'effective'` 的条目。不要拆分 Markdown 推测条目边界。
2. `PATCH A/memories` 必传 `If-Match: "12"`，其中 12 是列表 revision 整数，不能用列表缓存 ETag。只发变更的条目，可跨页一次提交。每项都带自己的整数 revision。示例请求体如下。

```json
{"entries":[{"id":"abc123","revision":2,"text":"更新后的内容"}]}
```

成功返回 `{ok:true,revision,entries}`，entries 仅含本次更新行，按请求顺序排列。列表版本增加一次，各行版本分别增加一次，来源和置顶保留。刷新全表以重排。文本上限 4000 字符，去首尾空白后不能为空。重复 ID 或非法输入返回 422。先校验全部版本，失败不写入。写入异常回滚，500 `write_failed` 表示已回滚，`rollback_failed` 的 `files` 列出无法还原的文件名，须重新加载检查。事务限同一 Runtime 进程，进程崩溃和外部直接改文件不在锁内。

原有操作继续用 `POST A/memories` 传 `{text,pinned?}`，`PATCH A/memories/{id}` 传 `{text?,pinned?}`，`DELETE A/memories/{id}`，`POST A/memories/{id}/share` 传 `{confirm:true}`。后三项传条目 revision 作 If-Match。分享是一次性复制，刷新全局文档。旧文件先 `POST A/memories/{id}/import`。`POST A/memories/{id}/archive` 和 `/restore` 使用列表 revision。每次写后刷新。

## 私有索引

`GET A/memory/index` 返回 `{ok,content,revision,editable,before,generated,after}`。content 是完整原文，仅供查看。三个片段按顺序拼接即原文，generated 包含保留标记。editable 为 false 表示已有标记异常，只读。`PUT A/memory/index` 必传 If-Match 为读取的 revision，并且只传 `{before,after}` 两个字符串，包括未改段原有的换行和空格。无自动区时只编辑 before，after 传空串。拒绝手写标记、额外字段及异常结构，成功返回同 GET。条目更新会改变索引，索引写入会推进列表版本，两个编辑器同时变更时应刷新并让用户核对再提交。

允许完全没有标记，或仅有一对按顺序出现的 `<!-- ginno:entries:start -->` 和 `<!-- ginno:entries:end -->`。标记颠倒、缺半、重复或使用保留标记变体时，GET 保留完整原文并返回 `editable:false`。索引保存和需要重建索引的操作（新增、编辑、删除、导入、接受草稿、接受或合并或替代提案）在首次写入前返回 422 `invalid_index`。原件、版本、墓碑、提案状态及审计记录不变。修复标记后重新读取。

## 全局文档

`GET /api/memory/document` 仅返回 `{ok,content,revision,versions:[{id,at,bytes}]}`，按备份时间倒序，沿用原有备份目录，保留最近 10 份。`GET /api/memory/document?version_id=...` 返回 `{ok,id,content,revision}`，content 是旧版，revision 是此刻的现行文档版本。请求只读。重新起草时把旧版 content 放入编辑框，保留打开现行文档时的 revision，如版本不同先提示冲突。`PUT /api/memory/document` 必传该 If-Match，正文 `{content}`，返回 `{ok,revision,content}`。沿用全局过滤规则，显示以返回值为准。去除过滤内容和首尾空白后正文为空时返回 422 `invalid_text`，保留原文且不创建备份。旧设置页 `/api/memory` 仍兼容无条件写入，V6 使用上述强制版本接口。

两类文档 revision 都是全文 UTF-8 SHA-256 字符串，作为不透明值用双引号包裹传给 If-Match。三个新写接口缺版本返回 428，版本冲突返回 409 `revision_conflict`，保留草稿并重新获取，禁止自动覆盖。归档智能体写入返回 409 `AGENT_ARCHIVED`，不存在返回 404。业务错误通常为顶层 `{code,message,...}`，参数校验错误为 422。

## 审核与记录

- `GET A/memory/proposals?status=pending` 返回 `{ok,pending,proposals}`，每项含 `id,text,kind,fact_kind,trigger,confidence,status,base_revision,created_at,related_entry_ids,sources`。来源含 `session_id,turn_id,message_id,role,excerpt`，可能为空。`POST A/memory/proposals/{id}/review` 传 `{action:"accept",text,request_id}`，原文接受可省 text，拒绝使用 `action:"reject"`。同一操作重试用相同 request_id。成功返回 `{ok,proposal,entry,superseded_ids,revision}`。409 `memory_changed` 需重新审阅，勿自动 force。
- 旧私有样本草稿独立用 `GET A/drafts?status=pending`，返回 `{ok,drafts}`。待审行的 `sources` 仅从本智能体仍在池内的关联样本提取，字段为 `session_id,message_id,role,excerpt`，样本已清理时可能为空。`POST A/drafts/{id}/accept` 必传 `{content}` 人工审阅文本，`POST A/drafts/{id}/reject` 拒绝。检查响应 ok，处理 `error`。不要把样本全文自动作为记忆接受。
- `GET A/memory/changes?limit=50&before_id=...` 返回 `{ok,changes,has_more}`，下一页用末行 id。行含 `id,at,action,entry_id,proposal_id,session_id,detail` 等。新增可选 `target` 为 entry、index 或 share。before、after 为可空字符串，索引为 `[前段,后段]`。旧记录可能没有对比内容。手建用 capture，修改用 edit，置顶用 pin，删除用 delete，分享用 edit + share。新分享的 after 保存分享当时的正文。旧记录没有快照时仅展示事件，不从全局文件猜测正文边界。接受后可用 `GET A/memories/{id}/sources` 追溯。

## 注入预览

`GET A/memory/preview` 返回 `{ok,simulation:true,agent_id,mode:"native",read_private,read_global,text,budget,truncated,selected_ids,skipped}`。按已保存配置模拟该角色的原生个人会话，无会话参数，不读取历史请求、不调用模型、不写入会话清单。text 为最终渲染文本。selected_ids 表示预算初筛入选，最终文本可能再次截断。skipped 含 `{entry_id?,scope?,reason}`。策略修改后保存再刷新。不要用旧 `/api/memory/status` 的预览替代此接口。
