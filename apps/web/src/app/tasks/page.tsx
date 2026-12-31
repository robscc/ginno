"use client";

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import { TaskCenter } from "@/components/tasks/TaskCenter";

/** 后台任务中心（background-tasks-design.md §6.2），入口在侧边栏 footer nav。
 *  AppShell 把非工作区路由装进一个 flex 子项，根节点要自己占满 flex 空间。 */
export default function BackgroundTasksPage() {
  return (
    <div className="min-h-0 min-w-0 flex-1 overflow-y-auto">
      <Suspense fallback={null}><TaskDestination /></Suspense>
    </div>
  );
}

function TaskDestination() {
  const id = useSearchParams().get("task_id");
  const target = id && /^[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}$/.test(id) ? id : null;
  return <TaskCenter key={target} target={target} />;
}
