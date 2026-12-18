"use client";

import { useGinno } from "@/lib/store";
import { DelegatedInboxView } from "@/components/chat/delegated/DelegatedInbox";
import { useDelegatedInbox } from "@/components/chat/delegated/delegatedInboxStore";

/** The inbox is project-wide; the project is the one the open session belongs to
 *  (the web app otherwise hard-codes "default", see useSessions.ts). */
function useInboxProject() {
  const g = useGinno();
  const session = g.sessions.find((s) => s.id === g.activeSessionId);
  return session?.project_slug ?? "default";
}

/** 全局代聊收件箱（feat/delegated-inbox），入口在侧边栏 footer nav。
 *  AppShell 把非工作区路由装进一个 flex 子项，根节点要自己占满 flex 空间。 */
export default function DelegatedInboxPage() {
  const project = useInboxProject();
  const inbox = useDelegatedInbox(project);
  return (
    <div className="min-h-0 min-w-0 flex-1 overflow-y-auto">
      <DelegatedInboxView project={project} items={inbox.items} loaded={inbox.loaded} error={inbox.error}
        onChanged={() => void inbox.refresh()} />
    </div>
  );
}
