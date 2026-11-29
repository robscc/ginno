"""Generate and edit images through the active Responses connection's Images API."""

from __future__ import annotations

import asyncio
import base64
import os
import re
import stat
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from langgraph.config import get_stream_writer

from .. import paths, usage_store
from ..files import get_registry
from ..files.images import encode_images_marker
from ..lang import t
from ..usage import IMAGE_GENERATION_SOURCE

IMAGE_TOOL_NAME = "generate_image"
# Magpie's image requests can take several minutes before returning a body.
_IMAGE_TIMEOUT_S = 300.0
_MAX_ENCODED_BYTES = 44 * 1024 * 1024
_MAX_REFERENCE_BYTES = 32 * 1024 * 1024
_GENERATED_NAME = re.compile(r"generated-[0-9a-f]{32}\.(?:png|jpg|webp)\Z")
_MIME_BY_SUFFIX = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}


def _image_suffix(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    return ""


def _read_reference_image(project_slug: str, session_id: str, selector: str) -> tuple[str, bytes, str]:
    """Resolve only original generated images recorded for this session."""
    session_dir = paths.session_files_dir(project_slug, session_id).resolve()
    directory = session_dir / "generated"
    entries = [
        entry for entry in get_registry(project_slug).list_session(session_id)
        if entry.get("kind") == "image"
        and _GENERATED_NAME.fullmatch(str(entry.get("name") or ""))
        and Path(entry["path"]) == directory / entry["name"]
    ]
    entries.sort(key=lambda entry: entry.get("created", 0))
    selector = selector.strip()
    if selector.lower() == "latest":
        entry = entries[-1] if entries else None
    elif re.fullmatch(r"[0-9]{1,9}", selector):
        number = int(selector)
        entry = entries[number - 1] if 1 <= number <= len(entries) else None
    else:
        entry = next((item for item in entries if selector in (item["id"], item["name"])), None)
    if entry is None:
        raise ValueError(t(
            "Reference image not found. Choose an image generated in this conversation.",
            "找不到参考图。请指定本会话生成的图片。",
        ))
    path = directory / entry["name"]
    try:
        if path.resolve(strict=True) != path:
            raise FileNotFoundError
        # O_NOFOLLOW guards the selected file against symlink substitution.
        # O_NONBLOCK keeps a substituted FIFO from holding the worker thread.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise FileNotFoundError
            image = source.read(_MAX_REFERENCE_BYTES + 1)
    except (OSError, RuntimeError):
        raise ValueError(t("The original image is unavailable.", "参考原图已丢失或无法读取。")) from None
    if len(image) > _MAX_REFERENCE_BYTES:
        raise ValueError(t("The reference image exceeds 32 MiB.", "参考原图超过 32 MiB。"))
    suffix = _image_suffix(image)
    if not suffix or suffix != path.suffix:
        raise ValueError(t("The reference image format is invalid.", "参考原图格式无效。"))
    return path.name, image, _MIME_BY_SUFFIX[suffix]


def _save_image(encoded: str | None, directory: Path) -> Path:
    invalid_image = t(
        "The Images API did not return a supported base64 image.",
        "生图接口没有返回受支持的 Base64 图片。",
    )
    if not isinstance(encoded, str) or not encoded or len(encoded) > _MAX_ENCODED_BYTES:
        raise ValueError(invalid_image)
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ValueError(invalid_image) from None
    suffix = _image_suffix(data)
    if not suffix:
        raise ValueError(invalid_image)

    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"generated-{uuid4().hex}{suffix}"
    file = tempfile.NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False)
    temp = Path(file.name)
    try:
        with file:
            file.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return path


def build_image_tools(project_slug: str | None, session_id: str | None) -> list[BaseTool]:
    if not project_slug or not session_id:
        return []

    @tool(IMAGE_TOOL_NAME)
    async def generate_image(prompt: str, config: RunnableConfig, reference_image: str | None = None) -> str:
        """Generate a new image or edit a previously generated image in this conversation.

        For a new image, omit reference_image. For edits, revisions, or variants
        based on an existing image, set reference_image to a 1-based generated
        image number ("1" for the first), "latest" for the last generated image,
        or that image's registered file ID or exact filename. Specify the changes
        in prompt. Ask the user to clarify if several images could be the source.
        The result is attached separately and leaves the reference intact.
        """
        from ..server_shared import _SESSIONS
        from ..session_meta import resolve_session_model

        session = _SESSIONS.get(session_id) or {}
        model = session.get("model")
        model_id = getattr(model, "image_generation_model", "")
        if not model_id:
            raise ValueError(t(
                "Enable image generation for this session's Responses connection in Model API settings.",
                "请在「模型 API」设置中为当前会话的 Responses 连接开启生图。",
            ))
        if not prompt.strip():
            raise ValueError(t("Enter an image prompt.", "请输入生图描述。"))

        # Reuse the connection's URL, authentication and session headers. A
        # transport failure may occur after the generation has been billed.
        client = model.root_async_client.with_options(
            timeout=max(_IMAGE_TIMEOUT_S, model.request_timeout or 0),
            max_retries=0,
        )
        provider, _ = resolve_session_model(session_id, session)
        reference = None
        if reference_image is not None:
            reference = await asyncio.to_thread(_read_reference_image, project_slug, session_id, reference_image)
        started = time.monotonic()
        if reference is None:
            reply = await client.images.generate(model=model_id, prompt=prompt, n=1)
        else:
            reply = await client.images.edit(model=model_id, prompt=prompt, image=reference, n=1)
        usage = getattr(reply, "usage", None)
        input_tokens = getattr(usage, "input_tokens", None)
        output_tokens = getattr(usage, "output_tokens", None)
        if (
            type(input_tokens) is int and input_tokens >= 0
            and type(output_tokens) is int and output_tokens >= 0
            and (input_tokens or output_tokens)
        ):
            # The provider can report usage even when the download cannot be saved.
            routing = config.get("configurable") or {}
            tokens = {"input_tokens": input_tokens, "output_tokens": output_tokens}
            usage_store.record(
                **tokens,
                source=IMAGE_GENERATION_SOURCE,
                provider=provider,
                model=getattr(reply, "model", None) or model_id,
                session_id=session_id,
                project_slug=project_slug,
                agent_id=routing.get("agent_id") or session.get("agent_id"),
                turn_id=routing.get("turn_id"),
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            # Direct tool invocation also records usage, without a graph stream.
            with suppress(KeyError, RuntimeError):
                get_stream_writer()({"ginno_image_usage": tokens})
        encoded = reply.data[0].b64_json if reply.data else None
        directory = paths.session_files_dir(project_slug, session_id) / "generated"
        path = await asyncio.to_thread(_save_image, encoded, directory)
        get_registry(project_slug).register(path.name, str(path), kind="image", session_id=session_id)
        result = (
            t("Edited image attached.", "图片已编辑并附在对话中。") if reference is not None
            else t("Image generated and attached.", "图片已生成并附在对话中。")
        )
        return f"{result}\n{encode_images_marker([str(path)])}"

    return [generate_image]
