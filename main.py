"""DSH 远程子代理插件。

把 AstrBot 的主模型（或管理员命令）接到管理员 Windows 电脑上的
DeepSeek Harness 子代理：主模型负责聊天与判断，子代理通过 SSH 操作
AstrBot 服务器（读写文件、改配置/插件/主题、查日志、查改数据库、启停容器等）。

触发方式：
- LLM 工具 ``dsh_agent``：主模型在管理员提出“查/改 AstrBot”类请求时自动调用。
- 管理员命令 ``/agent <任务>``（也支持 ``/agent 只读 <任务>``）。
- 仅管理员可用（``event.is_admin()``）。

链路：AstrBot 插件（124）→ 本机桥接（经反向 SSH 隧道映射到 124 的
127.0.0.1:8787）→ dsh headless 子代理 → ssh astrbot → 124。

文件回传：子代理把生成物保存到 AstrBot 数据目录的 ``generated/<任务>/``
下（宿主机 ``/home/server/astrbot/generated/``）；任务完成后插件从输出里
识别这些路径，把本次任务期间新生成/修改的图片、视频、文档自动发到会话里。
"""

from __future__ import annotations

import asyncio
import os
import re
import time

import httpx

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import File as FileComp
from astrbot.api.message_components import Image as ImageComp
from astrbot.api.message_components import Node as NodeComp
from astrbot.api.message_components import Nodes as NodesComp
from astrbot.api.message_components import Video as VideoComp
from astrbot.api.star import Context, Star, register
from astrbot.core.star.filter.command import GreedyStr

PLUGIN_NAME = "astrbot_plugin_dsh_agent"
LOG_TAG = "[dsh_agent]"

# Subagent outputs live under the AstrBot data dir (host /home/server/astrbot
# is mounted at /AstrBot/data inside the container).
DATA_ROOT = "/AstrBot/data"
GENERATED_ROOT = DATA_ROOT + "/generated"
HOST_PREFIX = "/home/server/astrbot"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
FILE_EXTS = {
    ".pdf", ".zip", ".7z", ".rar", ".docx", ".doc", ".xlsx", ".xls",
    ".pptx", ".ppt", ".txt", ".md", ".csv", ".mp3", ".wav", ".ogg", ".flac",
}
PATH_RE = re.compile(
    r"(?:/home/server/astrbot|/AstrBot/data)/[A-Za-z0-9][A-Za-z0-9._/\-]*"
)


@register(
    PLUGIN_NAME,
    "dsh",
    "DSH 远程子代理：管理员可让 DeepSeek Harness 子代理操作 AstrBot 服务器",
    "1.3.0",
)
class DshAgentPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config or {}
        self._bg: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ config
    def _cfg(self, key: str, default):
        try:
            value = self.config.get(key, default)
        except Exception:
            value = default
        return default if value is None else value

    def _bridge(self) -> str:
        return str(self._cfg("bridge_url", "http://127.0.0.1:8787")).rstrip("/")

    def _headers(self) -> dict:
        return {"Authorization": "Bearer " + str(self._cfg("bridge_token", ""))}

    def _max_chars(self) -> int:
        """Max chat-visible chars: keep group replies short by default."""
        raw = self._cfg("reply_max_chars", None)
        if raw is None:
            raw = self._cfg("max_output_chars", 600)
        try:
            return max(80, min(4000, int(raw)))
        except Exception:
            return 600

    def _max_files(self) -> int:
        try:
            return max(0, min(12, int(self._cfg("max_files", 6))))
        except Exception:
            return 6

    def _max_file_bytes(self) -> int:
        try:
            return max(1, int(self._cfg("max_file_mb", 30))) * 1024 * 1024
        except Exception:
            return 30 * 1024 * 1024

    def _media_base_url(self) -> str:
        base = str(self._cfg("media_base_url", "") or "").strip()
        if not base:
            try:
                cfg = self.context.get_config()
                base = str(cfg.get("callback_api_base", "") or "").strip()
            except Exception:
                base = ""
        return base.rstrip("/")

    def _group_bundle_enabled(self) -> bool:
        raw = self._cfg("group_bundle", True)
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "yes", "on", "是")
        return bool(raw)

    def _group_reply_chars(self) -> int:
        try:
            return max(20, min(400, int(self._cfg("group_reply_max_chars", 100))))
        except Exception:
            return 100

    @staticmethod
    def _is_admin(event: AstrMessageEvent) -> bool:
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    @staticmethod
    def _requester(event: AstrMessageEvent) -> str:
        try:
            return f"{event.get_sender_id()}:{event.get_sender_name()}"[:100]
        except Exception:
            return "unknown"

    # ------------------------------------------------------------------ bridge
    def _truncate(self, text: str, limit: int | None = None) -> str:
        limit = limit or self._max_chars()
        text = (text or "").strip()
        if len(text) <= limit:
            return text
        return text[:limit] + f"\n…（已截断，共 {len(text)} 字）"

    def _format(self, data: dict) -> str:
        status = data.get("status")
        output = (data.get("output") or "").strip()
        error = (data.get("error") or "").strip()
        elapsed = data.get("elapsed", 0)
        if status == "done":
            body = output or "（子代理未返回文本）"
            return f"✅ 完成（{elapsed}s）\n{self._truncate(body)}"
        detail = error or output or "未知错误"
        return f"⚠️ 子代理失败\n{self._truncate(detail, min(400, self._max_chars()))}"

    async def _post_run(self, event: AstrMessageEvent, task: str, mode: str) -> dict:
        wait = float(self._cfg("inline_wait_sec", 95))
        payload = {
            "task": task,
            "mode": mode,
            "requester": self._requester(event),
            "wait": wait,
        }
        timeout = wait + 30
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                self._bridge() + "/run", json=payload, headers=self._headers()
            )
            return resp.json()

    async def _poll_task(self, task_id: str) -> dict:
        deadline = time.time() + float(self._cfg("task_timeout_sec", 600)) + 60
        async with httpx.AsyncClient(timeout=20) as client:
            while time.time() < deadline:
                await asyncio.sleep(5)
                try:
                    resp = await client.get(
                        self._bridge() + "/task/" + task_id, headers=self._headers()
                    )
                    data = resp.json()
                except Exception as exc:  # bridge may be briefly unreachable
                    logger.debug("%s poll failed: %s", LOG_TAG, exc)
                    continue
                if data.get("status") in ("done", "error"):
                    return data
        return {"status": "error", "error": "等待子代理结果超时", "task_id": task_id}

    async def _health_note(self) -> str:
        """Return a warning suffix when AstrBot's own WebUI is unreachable."""
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get("http://127.0.0.1:6185/")
                if resp.status_code < 500:
                    return ""
                return f"\n⚠️ 自检：AstrBot WebUI 返回 {resp.status_code}"
        except Exception as exc:
            return f"\n⚠️ 自检：AstrBot WebUI 不可达（{type(exc).__name__}）——请确认服务是否已恢复"

    # -------------------------------------------------------- generated files
    def _map_generated_path(self, raw: str) -> str | None:
        """Map an output path to a container path inside generated/."""
        raw = raw.rstrip(".,;:")
        if raw.startswith(HOST_PREFIX + "/"):
            local = DATA_ROOT + raw[len(HOST_PREFIX):]
        elif raw.startswith(DATA_ROOT + "/"):
            local = raw
        else:
            return None
        try:
            real = os.path.realpath(local)
            root = os.path.realpath(GENERATED_ROOT)
        except OSError:
            return None
        if not (real == root or real.startswith(root + os.sep)):
            return None
        return real

    def _extract_generated_files(self, text: str, started_at: float) -> list[str]:
        """Find files created/modified during this task under generated/."""
        out: list[str] = []
        seen: set[str] = set()
        limit = self._max_files()
        if limit <= 0:
            return out
        max_bytes = self._max_file_bytes()
        for match in PATH_RE.finditer(text or ""):
            path = self._map_generated_path(match.group(0))
            if not path or path in seen or not os.path.isfile(path):
                continue
            ext = os.path.splitext(path)[1].lower()
            if ext not in IMAGE_EXTS | VIDEO_EXTS | FILE_EXTS:
                continue
            try:
                size = os.path.getsize(path)
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if size <= 0 or size > max_bytes or mtime < started_at - 15:
                continue
            seen.add(path)
            out.append(path)
            if len(out) >= limit:
                break
        return out

    async def _file_url(self, path: str) -> str | None:
        """Register a file with AstrBot's token file service and return its URL."""
        base = self._media_base_url()
        if not base:
            return None
        try:
            from astrbot.core import file_token_service

            token = await file_token_service.register_file(
                path, timeout=900, single_use=False
            )
        except Exception as exc:
            logger.warning("%s register file url failed: %s", LOG_TAG, exc)
            return None
        return f"{base}/api/file/{token}"

    async def _send_generated_files(self, umo: str, files: list[str]) -> list[str]:
        """Send files to the session: images as base64, video/files as URL."""
        sent: list[str] = []
        for path in files:
            name = os.path.basename(path)
            ext = os.path.splitext(path)[1].lower()
            try:
                if ext in IMAGE_EXTS:
                    comp = ImageComp.fromFileSystem(path)
                elif ext in VIDEO_EXTS:
                    url = await self._file_url(path)
                    if not url:
                        logger.warning(
                            "%s skip video %s: set media_base_url (or callback_api_base)",
                            LOG_TAG, name,
                        )
                        continue
                    comp = VideoComp(file=url)
                else:
                    url = await self._file_url(path)
                    if not url:
                        logger.warning(
                            "%s skip file %s: set media_base_url (or callback_api_base)",
                            LOG_TAG, name,
                        )
                        continue
                    comp = FileComp(name=name, url=url)
                ok = await self.context.send_message(umo, MessageChain(chain=[comp]))
                if ok:
                    sent.append(name)
                    await asyncio.sleep(0.6)
                else:
                    logger.warning("%s send file %s: no matching platform", LOG_TAG, name)
            except Exception as exc:
                logger.warning("%s send file %s failed: %s", LOG_TAG, name, exc)
        return sent

    async def _forward_media_component(self, path: str):
        """Build a forward-node component for one generated file."""
        ext = os.path.splitext(path)[1].lower()
        if ext in IMAGE_EXTS:
            return ImageComp.fromFileSystem(path)
        url = await self._file_url(path)
        if not url:
            return None
        if ext in VIDEO_EXTS:
            return VideoComp(file=url)
        return FileComp(name=os.path.basename(path), url=url)

    async def _send_group_bundle(
        self, umo: str, files: list[str], self_id: str
    ) -> bool:
        """Pack ONLY the deliverables into one merged-forward chat record.

        No text / summary / paths / filenames are put inside the record, so the
        group only sees the products themselves.
        """
        uin = str(self_id or "0")
        nodes = []
        for path in files:
            comp = await self._forward_media_component(path)
            if comp is None:
                logger.warning(
                    "%s skip %s in group bundle: no url", LOG_TAG, os.path.basename(path)
                )
                continue
            nodes.append(NodeComp(content=[comp], name="DSH 子代理", uin=uin))
        if not nodes:
            return False
        try:
            ok = await self.context.send_message(
                umo, MessageChain(chain=[NodesComp(nodes=nodes)])
            )
            logger.info("%s group bundle sent ok=%s files=%s", LOG_TAG, ok, len(nodes))
            return bool(ok)
        except Exception as exc:
            logger.warning("%s group bundle failed: %s", LOG_TAG, exc)
            return False

    async def _llm_group_summary(
        self, umo: str, task: str, output: str, count: int
    ) -> str:
        """Let the bot's own chat model write the short group-facing summary."""
        fallback = f"搞定啦，{count} 个产物已放到上面的聊天记录里，点开看看～"
        prompt = (
            "你是 QQ 群里的聊天机器人。管理员刚刚让你办完一件事，产物已经由子代理生成，"
            "并打包成一条合并转发聊天记录发到群里了（聊天记录里只有产物，没有文字说明）。\n"
            f"管理员的任务：{task[:300]}\n"
            f"执行结果（仅供你理解，不要复述、不要贴到群里）：{output[:500]}\n"
            "请用 1–2 句自然、口语化的中文向管理员汇报（总长不超过 60 字）；"
            "不要写文件路径、文件名清单或内部细节，不要复述执行过程，不要提子代理或工具，"
            "也不要写“已打包到聊天记录”这类机械说明，自然说一句“放上面了/点开看”即可。"
            "只输出要发到群里的那句话本身。"
        )
        text = ""
        try:
            provider = self.context.get_using_provider(umo=umo)
            if provider is not None:
                resp = await provider.text_chat(prompt=prompt, contexts=[])
                text = str(getattr(resp, "completion_text", "") or "").strip()
        except Exception as exc:
            logger.warning("%s group summary llm failed: %s", LOG_TAG, exc)
        text = text.strip().strip('"“”').replace("\r", " ").replace("\n", " ").strip()
        if not text or "/" in text or "generated" in text or len(text) > 160:
            text = fallback
        return self._truncate(text, self._group_reply_chars())

    async def _deliver_generated(
        self,
        umo: str,
        data: dict,
        started_at: float,
        text: str,
        task: str = "",
        via: str = "command",
        is_group: bool = False,
        self_id: str = "",
    ) -> str:
        files = self._extract_generated_files(str(data.get("output") or ""), started_at)
        if not files:
            return text
        output = str(data.get("output") or "")
        if is_group and self._group_bundle_enabled():
            if await self._send_group_bundle(umo, files, self_id):
                if via == "tool":
                    # The main model writes the group-facing reply itself.
                    return (
                        f"【群聊产物已打包】{len(files)} 个产物已放进一条合并转发聊天记录发到群里"
                        "（聊天记录里只有产物本身，没有文字/路径）。\n"
                        f"子代理结果参考（仅供你理解，不要复述、不要贴到群里）：{output}\n"
                        "请用 1–2 句自然口语化的中文向管理员汇报结果（总长 ≤60 字）；"
                        "不要写文件路径、文件名清单、执行过程或注意事项长清单，不要提子代理/工具。"
                        "只输出要发到群里的那句话。"
                    )
                return await self._llm_group_summary(umo, task, output, len(files))
            logger.warning(
                "%s group bundle failed; falling back to individual files", LOG_TAG
            )
        sent = await self._send_generated_files(umo, files)
        if sent:
            return text + "\n📎 已自动发送本次生成的文件：" + "、".join(sent)
        return text

    async def _run(
        self, event: AstrMessageEvent, task: str, mode: str, via: str = "command"
    ) -> str:
        mode = (
            "read"
            if str(mode).strip().lower() in ("read", "readonly", "read-only", "只读")
            else "write"
        )
        started_at = time.time()
        try:
            is_group = bool(event.get_group_id())
            self_id = str(event.get_self_id() or "")
        except Exception:
            is_group, self_id = False, ""
        try:
            data = await self._post_run(event, task, mode)
        except Exception as exc:
            logger.warning("%s bridge error: %s", LOG_TAG, exc)
            return (
                f"⚠️ 无法连接 DSH 桥接（{self._bridge()}）：{type(exc).__name__}: {exc}\n"
                "请检查：本机桥接是否在运行、反向 SSH 隧道是否在线。"
            )
        if data.get("pending") or data.get("status") in ("queued", "running"):
            task_id = data.get("task_id", "")
            self._spawn_followup(
                event, task_id, started_at, mode, is_group, self_id, task, via
            )
            return "⏳ 任务运行中，完成后在这里汇报结果。"
        text = self._format(data)
        if mode == "write" and data.get("status") == "done":
            text += await self._health_note()
            text = await self._deliver_generated(
                event.unified_msg_origin, data, started_at, text,
                task=task, via=via, is_group=is_group, self_id=self_id,
            )
        return text

    def _spawn_followup(
        self,
        event: AstrMessageEvent,
        task_id: str,
        started_at: float,
        mode: str,
        is_group: bool,
        self_id: str,
        task: str = "",
        via: str = "command",
    ) -> None:
        umo = event.unified_msg_origin
        logger.info("%s spawn followup %s umo=%s", LOG_TAG, task_id, umo)
        bg_task = asyncio.create_task(
            self._followup(
                umo, task_id, started_at, mode, is_group, self_id, task, via
            )
        )
        self._bg.add(bg_task)
        bg_task.add_done_callback(self._bg.discard)

    async def _followup(
        self,
        umo: str,
        task_id: str,
        started_at: float,
        mode: str,
        is_group: bool,
        self_id: str,
        task: str = "",
        via: str = "command",
    ) -> None:
        try:
            data = await self._poll_task(task_id)
            logger.info(
                "%s followup done %s status=%s", LOG_TAG, task_id, data.get("status")
            )
            text = self._format(data)
            if data.get("status") == "done":
                text += await self._health_note()
                if mode == "write":
                    text = await self._deliver_generated(
                        umo, data, started_at, text,
                        task=task, via="followup", is_group=is_group, self_id=self_id,
                    )
            ok = await self.context.send_message(umo, MessageChain().message(text))
            logger.info("%s followup send %s ok=%s", LOG_TAG, task_id, ok)
        except Exception as exc:
            logger.warning("%s followup failed: %s", LOG_TAG, exc)

    # --------------------------------------------------------------- entrypoints
    @filter.llm_tool(name="dsh_agent")
    async def dsh_agent(
        self, event: AstrMessageEvent, task: str, mode: str = "write"
    ) -> str:
        """调用 DSH 远程子代理（DeepSeek Harness）在 AstrBot 服务器上执行任务：读写文件、改配置/插件/主题、查日志、查数据库、启停容器、生成图片/视频/文档/PPT/代码等。仅管理员可用。

        Args:
            task(string): 完整任务描述：目标、相关路径/服务名、验收标准。一次只派一件明确的事。
            mode(string): read=只读排查（不能改）；write=允许修改与执行命令（默认 write）。

        拿到工具结果后，回复管理员要非常简短（1–3 行、≤200 字）：只给结果/产物路径或附件，
        再附 1–2 条必要注意事项；不要复述子代理的完整报告，不要贴长日志或大段代码（除非管理员明确要求）。
        """
        if not self._is_admin(event):
            return "拒绝：DSH 子代理仅管理员可用。"
        task = (task or "").strip()
        if not task:
            return "请提供任务描述。"
        return await self._run(event, task, mode, via="tool")

    @filter.permission_type(filter.PermissionType.ADMIN)
    # This deployment has wake_prefix=[] (no automatic "/" stripping), so
    # register both "agent" and "/agent" as complete command names.
    @filter.command("agent", alias={"dshagent", "/agent"})
    async def agent_cmd(self, event: AstrMessageEvent, task: GreedyStr):
        """让 DSH 子代理执行任务：/agent <任务>；/agent 只读 <任务> 为只读模式（仅管理员）"""
        task_str = (str(task) or "").strip()
        if not task_str:
            yield event.plain_result(
                "用法：/agent <任务描述>\n"
                "例如：/agent 检查 AstrBot 的插件列表和最近报错并汇报\n"
                "只读：/agent 只读 <任务描述>"
            )
            return
        mode = "write"
        for prefix in ("只读", "read ", "read:", "read："):
            if task_str.startswith(prefix):
                mode = "read"
                task_str = task_str[len(prefix):].strip()
                break
        if not task_str:
            yield event.plain_result("请提供任务描述。")
            return
        result = await self._run(event, task_str, mode, via="command")
        yield event.plain_result(result)
