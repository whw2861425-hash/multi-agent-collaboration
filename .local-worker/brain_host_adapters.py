"""Declarative host-adapter registry for the decoupled main-brain MCP server.

Keeps ``brain_mcp_server.py`` host-neutral while letting each main-brain host
(DSH, Codex, Antigravity, or future hosts) opt into host-specific extensions
such as native wakeup hooks or negotiated MCP App sidebars.

No adapter imports another host's module; loading this registry performs zero
network I/O, never starts services, and never modifies host settings.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Callable

import brain_context


@dataclass(frozen=True)
class HostAdapter:
    """Optional host-specific extension hooks attached to one brain host."""

    host: str
    description: str
    supports_wakeup: bool = False
    supports_ui_app: bool = False
    configure_hook: Callable | None = None
    wakeup_check: Callable | None = None
    wakeup_probe_handler: Callable | None = None
    ui_support_check: Callable | None = None
    ui_factory: Callable | None = None

    def configure(self, context) -> None:
        if self.configure_hook is not None:
            self.configure_hook(context)

    def probe_available(self, context) -> bool:
        if not self.supports_wakeup or self.wakeup_check is None:
            return False
        if context is None or context.role != "brain":
            return False
        return bool(self.wakeup_check(context))

    def wakeup_probe(self, action: str, probe_id: str | None = None):
        if not self.supports_wakeup or self.wakeup_probe_handler is None:
            raise ValueError("当前宿主不支持原聊天唤醒诊断通道")
        return self.wakeup_probe_handler(action, probe_id)

    def create_ui_app(self, context, panel_url: str):
        if not self.supports_ui_app or self.ui_factory is None:
            return None
        if context is None or context.role != "brain":
            return None
        return self.ui_factory(context, panel_url)

    def supports_ui(self, session) -> bool:
        if not self.supports_ui_app or self.ui_support_check is None:
            return False
        return bool(self.ui_support_check(session))


# ------------------------------------------------------------------ DSH adapter

def _dsh_configure(context) -> None:
    if os.environ.get("MODEL_DESK_COMPLETION_HOST") != "dsh":
        return
    import dsh_notify

    config = dsh_notify.config()
    if (
        context.host != "dsh"
        or context.role != "brain"
        or config["SESSION"] != context.native_session.value
        or config["OWNER"] != context.owner
    ):
        raise brain_context.ContextError("DSH 通知通道与主脑启动身份不一致")
    os.environ["MODEL_DESK_DSH_WAKE_BINDING"] = context.binding_key


def _dsh_wakeup_available(context) -> bool:
    try:
        import dsh_notify

        config = dsh_notify.config()
        return (
            config["SESSION"] == context.native_session.value
            and config["OWNER"] == context.owner
        )
    except ValueError:
        return False


def _dsh_wakeup_probe(action: str, probe_id: str | None = None):
    import dsh_notify

    return dsh_notify.probe(action, probe_id)


# ----------------------------------------------------------- Antigravity adapter

def _antigravity_ui_factory(context, panel_url: str):
    import antigravity_mcp_app as app

    return app.WorkbenchApp(context, panel_url)


def _antigravity_supports_ui(session) -> bool:
    import antigravity_mcp_app as app

    return app.supports_antigravity_ui(session)


# ---------------------------------------------------------------- Codex adapter

def _codex_ui_factory(context, panel_url: str):
    import codex_brain_app as app

    return app.WorkbenchApp(context, panel_url)


def _codex_supports_ui(session) -> bool:
    import codex_brain_app as app

    return app.supports_codex_ui(session)


_GENERIC_ADAPTER = HostAdapter(
    host="generic",
    description="通用主脑宿主适配器（仅暴露宿主中立协作工具）",
)

_ADAPTERS: dict[str, HostAdapter] = {
    "dsh": HostAdapter(
        host="dsh",
        description="DSH 独立主脑插件适配器（支持原生完成唤醒通道与主脑协作工具）",
        supports_wakeup=True,
        supports_ui_app=False,
        configure_hook=_dsh_configure,
        wakeup_check=_dsh_wakeup_available,
        wakeup_probe_handler=_dsh_wakeup_probe,
    ),
    "antigravity": HostAdapter(
        host="antigravity",
        description="Antigravity 独立主脑插件适配器（支持协商侧栏工作台与主脑协作工具）",
        supports_wakeup=False,
        supports_ui_app=True,
        ui_support_check=_antigravity_supports_ui,
        ui_factory=_antigravity_ui_factory,
    ),
    "codex": HostAdapter(
        host="codex",
        description="Codex 独立主脑插件适配器（支持协商面板工作台与主脑协作工具）",
        supports_wakeup=False,
        supports_ui_app=True,
        ui_support_check=_codex_supports_ui,
        ui_factory=_codex_ui_factory,
    ),
}


def get_adapter(host: str | None) -> HostAdapter:
    """Return the registered adapter for ``host`` or the neutral fallback."""
    if isinstance(host, str) and host in _ADAPTERS:
        return _ADAPTERS[host]
    return _GENERIC_ADAPTER


def configure_context(context) -> HostAdapter:
    """Validate completion-channel binding fail-closed and run host hook."""
    if context is None:
        raise brain_context.ContextError("主脑启动上下文不能为空")
    adapter = get_adapter(context.host)
    completion_host = (os.environ.get("MODEL_DESK_COMPLETION_HOST") or "").strip()
    if completion_host:
        if completion_host != context.host or not adapter.supports_wakeup:
            if completion_host == "dsh":
                raise brain_context.ContextError("DSH 通知通道与主脑启动身份不一致")
            raise brain_context.ContextError("通知通道与主脑启动身份不一致")
    adapter.configure(context)
    return adapter


def list_adapters() -> tuple[HostAdapter, ...]:
    """Return all explicitly registered host adapters."""
    return tuple(_ADAPTERS.values())
