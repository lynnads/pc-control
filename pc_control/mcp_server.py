"""MCP (Model Context Protocol) protocol adapter for pc-control.

This module is the ONLY place that touches the official `mcp` SDK, and it does so
via a lazy import so that importing `pc_control.mcp_server` never fails when the
optional dependency is not installed. All business logic lives in
`pc_control.mcp_runtime.MCPRuntime` (SDK-free); this layer only registers the 15
standard MCP tools and runs the stdio transport.
"""

from __future__ import annotations

import sys
from typing import Any

from pc_control.controller import FailsafeGuard
from pc_control.mcp_policy import MCPPolicyConfig, MCPPolicyEngine

_INSTALL_HINT = 'The MCP SDK is not installed. Run: pip install -e ".[mcp]"'

# Canonical MCP tool names exposed by this server (kept in sync with build_mcp_server).
MCP_TOOL_NAMES: tuple[str, ...] = (
    "list_windows",
    "observe_screen",
    "locate_target",
    "list_skills",
    "click_text",
    "click_template",
    "click_normalized",
    "type_text",
    "press_hotkey",
    "scroll",
    "run_playbook",
    "multi_window_start",
    "multi_window_status",
    "multi_window_stop",
    "emergency_stop",
)


def _import_fastmcp() -> Any:
    """Lazily import `mcp.server.fastmcp.FastMCP`, with a clear install hint on failure."""
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:  # noqa: BLE001 - surface a friendly, actionable error
        raise RuntimeError(_INSTALL_HINT) from exc
    return FastMCP


def build_mcp_server(runtime: Any, name: str = "pc-control") -> Any:
    """Register all 15 pc-control tools on a FastMCP server bound to `runtime`."""
    fastmcp = _import_fastmcp()
    mcp = fastmcp(name)

    @mcp.tool()
    def list_windows(title_filter: str | None = None) -> list[dict[str, Any]]:
        """List visible desktop windows (optionally filtered by a title substring)."""
        return runtime.list_windows(title_filter)

    @mcp.tool()
    def observe_screen(
        window: str | None = None,
        monitor: int = 1,
        use_uia: bool = True,
        force_ocr: bool = False,
        include_image: bool = False,
        max_width: int = 1024,
    ) -> dict[str, Any]:
        """Capture the screen/window and return normalized (0..1000) UI/OCR elements."""
        return runtime.observe_screen(
            window=window,
            monitor=monitor,
            use_uia=use_uia,
            force_ocr=force_ocr,
            include_image=include_image,
            max_width=max_width,
        )

    @mcp.tool()
    def locate_target(
        query: str | None = None,
        template: str | None = None,
        window: str | None = None,
        exact: bool = False,
        threshold: float = 0.85,
    ) -> dict[str, Any]:
        """Locate (without clicking) a text or template target; returns normalized coords."""
        return runtime.locate_target(
            query=query, template=template, window=window, exact=exact, threshold=threshold
        )

    @mcp.tool()
    def list_skills(
        db_path: str, task: str | None = None, window_role: str | None = None
    ) -> dict[str, Any]:
        """Return distilled skills and cache statistics from a SkillCache database."""
        return runtime.list_skills(db_path, task=task, window_role=window_role)

    @mcp.tool()
    def click_text(
        query: str,
        exact: bool = False,
        clicks: int = 1,
        button: str = "left",
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Locate the given text and click it (policy + scheduler guarded)."""
        return runtime.click_text(
            query, exact=exact, clicks=clicks, button=button, window=window, dry_run=dry_run
        )

    @mcp.tool()
    def click_template(
        template: str,
        threshold: float = 0.85,
        clicks: int = 1,
        button: str = "left",
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Match an icon template via OpenCV and click its center."""
        return runtime.click_template(
            template, threshold=threshold, clicks=clicks, button=button,
            window=window, dry_run=dry_run,
        )

    @mcp.tool()
    def click_normalized(
        nx: float,
        ny: float,
        clicks: int = 1,
        button: str = "left",
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Click a normalized (0..1000) screen coordinate."""
        return runtime.click_normalized(
            nx, ny, clicks=clicks, button=button, window=window, dry_run=dry_run
        )

    @mcp.tool()
    def type_text(
        text: str,
        press_enter: bool = False,
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Type arbitrary text into the currently focused control."""
        return runtime.type_text(text, press_enter=press_enter, window=window, dry_run=dry_run)

    @mcp.tool()
    def press_hotkey(
        keys: list[str], window: str | None = None, dry_run: bool = False
    ) -> dict[str, Any]:
        """Press a key combination (dangerous combinations are policy-guarded)."""
        return runtime.press_hotkey(keys, window=window, dry_run=dry_run)

    @mcp.tool()
    def scroll(
        amount: int,
        nx: float | None = None,
        ny: float | None = None,
        window: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Scroll by `amount` at an optional normalized anchor coordinate."""
        return runtime.scroll(
            amount, nx=nx, ny=ny, window=window, dry_run=dry_run
        )

    @mcp.tool()
    def run_playbook(
        playbook_path: str,
        vars: dict[str, Any] | None = None,
        window: str | None = None,
        from_step: int = 1,
        dry_run: bool = False,
        vlm_fallback: bool = False,
    ) -> dict[str, Any]:
        """Execute a YAML/JSON playbook through the shared controller/OCR stack."""
        return runtime.run_playbook(
            playbook_path, vars=vars, window=window, from_step=from_step,
            dry_run=dry_run, vlm_fallback=vlm_fallback,
        )

    @mcp.tool()
    def multi_window_start(
        config_path: str,
        max_cycles: int | None = None,
        dry_run: bool = False,
        trace_dir: str | None = None,
    ) -> dict[str, Any]:
        """Start a multi-window orchestration job in the background; returns a job id."""
        return runtime.multi_window_start(
            config_path, max_cycles=max_cycles, dry_run=dry_run, trace_dir=trace_dir
        )

    @mcp.tool()
    def multi_window_status(job_id: str | None = None) -> dict[str, Any]:
        """Report liveness and metrics for one or all background jobs."""
        return runtime.multi_window_status(job_id)

    @mcp.tool()
    def multi_window_stop(job_id: str | None = None) -> dict[str, Any]:
        """Request one (or all) background jobs to stop and join their threads."""
        return runtime.multi_window_stop(job_id)

    @mcp.tool()
    def emergency_stop(action: str = "status") -> dict[str, Any]:
        """Trigger / reset / inspect the global emergency stop state."""
        return runtime.emergency_stop(action)

    return mcp


def run_stdio_server(policy_config: MCPPolicyConfig, stop_key: str = "f12") -> int:
    """Start the MCP server over stdio with a global FailsafeGuard emergency stop.

    All diagnostics go to stderr to keep stdout reserved for JSON-RPC frames.
    """
    from pc_control.mcp_runtime import MCPRuntime

    with FailsafeGuard(stop_key=stop_key) as guard:
        runtime = MCPRuntime(
            policy=MCPPolicyEngine(policy_config),
            stop_event=guard.stop_event,
        )
        try:
            mcp = build_mcp_server(runtime)
            print(
                f"pc-control MCP server ready (stdio, stop_key={stop_key.lower()!r}).",
                file=sys.stderr,
                flush=True,
            )
            mcp.run()
        finally:
            runtime.close()
    return 0
