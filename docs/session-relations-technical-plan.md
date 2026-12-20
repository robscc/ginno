# 会话关联管理技术方案

## 数据投影

后端以 `GET /api/sessions/{session_id}/linked` 返回 `relations` 为主投影。每行包含完整 `id`、标题、类型、`watching`、`watching_me`、`assigned`、`assigned_me`、订阅模式、`live_status`、`state`、`readonly`、`stale_watch` 和 `actions`。前端按完整 ID 聚合，不按标题合并。

持久化继续使用 session meta 的 `subscribers`、`linked_auto` 和 `in_links`。手动挂载字段仅在启动迁移时处理。终态订阅在回传完成后消耗，只有没有其他订阅时才清除对应 watching stamp。

## API

- `GET /linked` 读取关系投影
- `POST /subscriptions` 创建 digest 或 terminal 订阅
- `DELETE /subscriptions/{target}` 同时移除两种订阅
- `DELETE /relations/{target}/{relation}` 定向解除四种关系
- `POST /sessions/{id}/stop` 请求停止运行任务或清理 stale worker

所有写操作由服务端校验只读状态、目标状态、项目边界、关系版本和索引版本。409 保留关系，不做乐观删除。前端写入期间暂停轮询，完成后重新拉取投影。

## 状态和权限

`live_status` 允许 `working`、`waiting`、`done`、`failed`、`stopped`、`idle`、`stale`、`unknown`、`missing`。`stale` 是失联中间态。`state` 描述索引目标是否 available、unavailable 或 missing。

只读渠道、同步副本、接管状态和索引不可用时由后端生成 actions 和原因。前端不自行放宽权限。停止任务只对明确可停止的 working、waiting 或 stale 对象展示。

## 前端并发

组件使用 revision 序号丢弃迟到的读取响应，writing/reading 互斥防止重复操作。取消订阅成功后使用服务端返回的关系和回传模式创建撤销请求。确认条替代原生 `window.confirm`，避免 WKWebView 下原生对话框被禁用。

## 测试

API 测试覆盖四方向解除、只读、渠道、orphan、stale_only、索引冲突和写失败回滚。前端测试覆盖状态矩阵、原因文案和关系契约。真实 packaged E2E 覆盖订阅、digest、terminal、取消、派活解除、停止任务、stale 恢复、失效清理、中文英文、深浅色、窄屏和键盘。
