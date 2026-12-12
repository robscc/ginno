/**
 * remoteGuard — 远端会话前端守卫的单一判定源（2026-11-18 远程特性审计 C2）。
 *
 * 背景：remote 会话（session.remote_peer 非空，如 97b8c71e→ginno-node-vps）
 * 执行在远端节点——api/stream 的 remote 转发只送 user_text，附件 / @mention
 * / slash skill 全部到不了对端（后端 fail-loud 归审计单 C1）。前端先堵入口：
 * composer 附件与 slash 按钮、@ 菜单、文件/计划面板的空列表，全部以本函数
 * 为判据。判据必须是 **remote_peer 字段本身**：session.type === "channel"
 * 是「渠道只读会话」，与「执行方在远端节点」是两个正交概念，绝不互推。
 *
 * 与既有守卫的关系：ModelChipMenu（chip 禁用 + tooltip）与 useModelPick
 * （pick 前 fail-closed）直接内联判 session?.remote_peer；新守卫集中到
 * 本函数，旧两处不回改（行为一致，改动面最小）。
 */

export interface RemoteGuardSessionLike {
  /** 对端节点 slug（PeerStore 注册名）；非空 = 本会话在远端执行。 */
  remote_peer?: string | null;
  /** 对端显示名（后端 PeerStore 解析，#199 随 session 载荷下发）。 */
  remote_peer_name?: string | null;
  /** 会话类型；仅用于防混淆的负例，判定本身不看它。 */
  type?: string | null;
  /** 跨设备同步来的只读副本（执行权在另一台设备）。由运行时在会话载荷里
   *  派生；旧运行时不下发时恒 false（等同现状）。 */
  sync_readonly?: boolean | null;
  /** 交接后的持有方：这段对话现在在那台设备上执行（只读镜像没有这一项）。 */
  sync_readonly_holder?: string | null;
}

/**
 * 会话是否为另一台设备上会话的只读副本（session sync）。
 *
 * 与 isRemoteSession 正交：远端会话是「在别处执行、这里能发起」，只读镜像是
 * 「在别处执行、这里不能发起」。真正的拦截在服务端（回合与 /compact、/clear
 * 都会拒）；这里只负责在用户打字之前就把输入区置灰并说明原因。严格 true：
 * 损坏的载荷不得把普通会话锁住。
 */
export function isSyncReadonly(session: RemoteGuardSessionLike | null | undefined): boolean {
  return session?.sync_readonly === true;
}

/** 交接后的持有方名称；只读镜像（没有交接）返回空串。 */
export function syncReadonlyHolder(session: RemoteGuardSessionLike | null | undefined): string {
  return isSyncReadonly(session) && typeof session?.sync_readonly_holder === "string"
    ? session.sync_readonly_holder
    : "";
}

/**
 * 会话是否执行在远端节点。truthy 检查兼容 null/undefined/空串载荷；
 * 旧 sidecar 不下发 remote_peer 时恒 false（fail-open 是安全的：等同
 * 现状，本地会话不受影响）。
 */
export function isRemoteSession(session: RemoteGuardSessionLike | null | undefined): boolean {
  return typeof session?.remote_peer === "string" && session.remote_peer.length > 0;
}

/**
 * 对端显示名：session 载荷真源（后端 PeerStore 就地解析，#199 随载荷下发）
 * → slug 回退。与 ModelChipMenu 的三级回退相比少了本地 peers 查找——面板
 * 说明条非身份徽标，slug 兜底可接受，避免每个面板都挂 useA2aPeers 订阅。
 */
export function remotePeerDisplayName(
  session: RemoteGuardSessionLike | null | undefined,
): string {
  if (!isRemoteSession(session)) return "";
  return session?.remote_peer_name || session?.remote_peer || "";
}
