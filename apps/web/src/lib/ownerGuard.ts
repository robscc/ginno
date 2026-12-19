/**
 * 管理对象作用域守卫（P12：切换角色时异步回包不得串人）。
 *
 * 问题：React 组件里 `await api.x(agentId)` 之后 `setState`——如果等待期间
 * `agentId` 从 A 切到 B，A 的迟到回包会把 A 的数据/保存结果写进 B 的界面
 * （规则列表串人、策略开关显示成别人的保存值）。`useEffect` 的 `alive` 标志
 * 只保护「卸载」，不保护「同一组件换 props」。
 *
 * 用法（组件里）：
 *
 *   const guard = useRef(new OwnerGuard()).current;   // 实例稳定
 *   if (guard.current !== agentId) guard.bind(agentId); // 渲染期绑定（同 id 不递增）
 *   async function load() {
 *     const live = guard.scope();                      // 发起时快照
 *     const rows = await api.list(agentId);
 *     if (!live()) return;                             // 切走了 → 丢弃
 *     setRows(rows);
 *   }
 *
 * `scope()` 返回的判定函数同时绑定「对象 id」和「绑定代数」，所以 A→B→A
 * 切回同一个对象时，A 第一轮的旧回包仍会被丢弃（按 id 判定做不到这一点）。
 *
 * 纯 TS、无 React 依赖，vitest 直接测（ownerGuard.test.ts）；真浏览器的
 * 切换竞速由 packaged UI e2e 覆盖（test_packaged_ui_instincts.py）。
 */
export class OwnerGuard {
  private latest = "";
  private epoch = 0;

  /** 管理对象切换（或首次绑定）。空串 = 没有管理对象，一切回包都丢弃。 */
  bind(agentId: string): void {
    const id = String(agentId ?? "");
    if (id === this.latest) return; // 同一对象重复绑定不递增代数
    this.latest = id;
    this.epoch += 1;
  }

  /** 当前管理对象。 */
  get current(): string {
    return this.latest;
  }

  /** 发起异步调用时取快照；返回的函数在「对象与代数都未变」时才为 true。 */
  scope(): () => boolean {
    const id = this.latest;
    const epoch = this.epoch;
    return () => id !== "" && id === this.latest && epoch === this.epoch;
  }
}
