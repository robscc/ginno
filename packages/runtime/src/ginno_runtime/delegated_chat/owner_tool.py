"""Natural-language entry point. The desktop remains the source of approvals."""

import hashlib
import json

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from .coordinator import DelegatedChatError
from .runtime import owner_identity, service
from .shim import ShimError


def build_owner_tools(project_slug: str, session_id: str) -> list:
    @tool
    async def prepare_delegated_chat(contact: str, goal: str, scope: str, config: RunnableConfig,
                                     account: str = "") -> str:
        """Prepare a pending chat delegation when the user asks you to talk to a contact.

        Use the user's exact contact name, goal and communication boundaries. Supply the
        account label if the user specified one. Ask the user to clarify ambiguous matches.
        The user reviews the opening draft in the desktop delegation card to start sending.
        The tool grants no file access and makes no external delivery.
        """
        instance = service()
        turn = config.get("configurable", {})
        identity = owner_identity(project_slug, session_id)
        if (identity is None or turn.get("thread_id") != session_id
            or turn.get("delegated_chat_owner_turn") is not True or not turn.get("turn_id")):
            return "只能在本地普通会话的用户回合里准备代聊委托。"
        if instance is None:
            return "未连接代聊绑定。请检查本机 shim 配置，也可在「委托代聊」查看可用联系人。"
        try:
            matches = [binding for binding in await instance.list_bindings()
                       if binding["peer_label"] == contact.strip()
                       and (not account or binding["account_label"] == account.strip())]
            if len(matches) != 1:
                return "无法唯一确定收件人。请让用户指定发送账号，或在「委托代聊」中选择具体绑定。"
            if owner_identity(project_slug, session_id) != identity:
                return "宿主会话已变化，请重新交办。"
            binding = matches[0]
            intent = [turn["turn_id"], binding["instance_id"], binding["binding_ref"], goal, scope]
            request_id = "agent-" + hashlib.sha256(json.dumps(intent).encode()).hexdigest()
            snapshot = await instance.create(
                request_id=request_id, project_slug=project_slug, session_id=session_id,
                instance_id=binding["instance_id"], binding_ref=binding["binding_ref"],
                goal=goal, scope=scope, mode="review",
            )
        except (DelegatedChatError, ShimError) as error:
            return f"代聊准备失败：{error}"
        return (f"代聊委托 {snapshot['id']} 已准备，联系人为「{snapshot['peer_label']}」。"
                "请引导用户在委托卡核对首句并明确启动。")

    return [prepare_delegated_chat]
