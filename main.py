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
"""

from __future__ import annotations

import asyncio
import time

import httpx

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.star.filter.command import GreedyStr

PLUGIN_NAME = "astrbot_plugin_dsh_agent"
LOG_TAG = "[dsh_agent]"


@register(
    PLUGIN_NAME,
    "dsh",
    "DSH 远程子代理：管理员可让 DeepSeek Harness 子代理操作 AstrBot 服务器",
    "1.0.0",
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
        try:
            return max(200, int(self._cfg("max_output_chars", 3500)))
        except Exception:
            return 3500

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
        task_id = data.get("task_id", "")
        elapsed = data.get("elapsed", 0)
        if status == "done":
            body = output or "（子代理未返回文本）"
            return f"✅ 子代理完成（{elapsed}s，{task_id}）\n{self._truncate(body)}"
        detail = error or output or "未知错误"
        return f"⚠️ 子代理失败（{task_id}）\n{self._truncate(detail, 1200)}"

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

    async def _run(self, event: AstrMessageEvent, task: str, mode: str) -> str:
        mode = (
            "read"
            if str(mode).strip().lower() in ("read", "readonly", "read-only", "只读")
            else "write"
        )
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
            self._spawn_followup(event, task_id)
            return (
                f"⏳ 子代理已接单（{task_id}），任务仍在运行；完成后我会在这里汇报结果。"
            )
        text = self._format(data)
        if mode == "write" and data.get("status") == "done":
            text += await self._health_note()
        return text

    def _spawn_followup(self, event: AstrMessageEvent, task_id: str) -> None:
        umo = event.unified_msg_origin
        logger.info("%s spawn followup %s umo=%s", LOG_TAG, task_id, umo)
        task = asyncio.create_task(self._followup(umo, task_id))
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def _followup(self, umo: str, task_id: str) -> None:
        try:
            data = await self._poll_task(task_id)
            logger.info(
                "%s followup done %s status=%s", LOG_TAG, task_id, data.get("status")
            )
            text = self._format(data)
            if data.get("status") == "done":
                text += await self._health_note()
            ok = await self.context.send_message(umo, MessageChain().message(text))
            logger.info("%s followup send %s ok=%s", LOG_TAG, task_id, ok)
        except Exception as exc:
            logger.warning("%s followup failed: %s", LOG_TAG, exc)

    # --------------------------------------------------------------- entrypoints
    @filter.llm_tool(name="dsh_agent")
    async def dsh_agent(
        self, event: AstrMessageEvent, task: str, mode: str = "write"
    ) -> str:
        """调用 DSH 远程子代理（DeepSeek Harness）在 AstrBot 服务器上执行任务：读写文件、改配置/插件/主题、查日志、查改数据库、启停容器、排查故障等。仅管理员可用。

        Args:
            task(string): 完整任务描述：目标、相关路径/服务名、验收标准。一次只派一件明确的事。
            mode(string): read=只读排查（不能改）；write=允许修改与执行命令（默认 write）。
        """
        if not self._is_admin(event):
            return "拒绝：DSH 子代理仅管理员可用。"
        task = (task or "").strip()
        if not task:
            return "请提供任务描述。"
        return await self._run(event, task, mode)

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
        result = await self._run(event, task_str, mode)
        yield event.plain_result(result)
