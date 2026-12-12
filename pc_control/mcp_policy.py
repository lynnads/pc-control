"""MCP security policy engine and JSONL audit logging for pc-control.

Provides window allow/deny isolation, dangerous-hotkey interception, a sliding
window rate limiter, sensitive-text redaction, and thread-safe JSONL audit
records. Zero external dependencies: Python standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import threading
import time
from typing import Any, Sequence


class PolicyViolationError(RuntimeError):
    """Raised when an MCP tool call violates the active security policy."""


# High-risk hotkey combinations (order-insensitive, compared as lowercase sets).
_DANGEROUS_HOTKEYS: tuple[frozenset[str], ...] = (
    frozenset({"win", "r"}),
    frozenset({"alt", "f4"}),
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"win", "l"}),
    frozenset({"win", "x"}),
    frozenset({"win", "e"}),
    frozenset({"ctrl", "shift", "escape"}),
)

_HOTKEY_ALIASES: dict[str, str] = {
    "windows": "win",
    "lwin": "win",
    "rwin": "win",
    "super": "win",
    "meta": "win",
    "control": "ctrl",
    "escape": "esc",
    "return": "enter",
}


def _normalize_key(key: str) -> str:
    """Normalize a single key token: lower-case, trimmed, de-aliased."""
    token = str(key).strip().lower()
    return _HOTKEY_ALIASES.get(token, token)


@dataclass
class MCPPolicyConfig:
    """Runtime security configuration for the MCP server."""

    allow_windows: tuple[str, ...] = ()
    deny_windows: tuple[str, ...] = (
        "PowerShell",
        "Windows Terminal",
        "Command Prompt",
        "命令提示符",
        "Registry Editor",
        "注册表编辑器",
        "Task Manager",
        "任务管理器",
    )
    allow_dangerous_hotkeys: bool = False
    dry_run: bool = False
    max_actions_per_10s: int = 20
    audit_log_path: str | None = None


@dataclass
class _RateWindow:
    """Sliding 10-second window of write-operation timestamps."""

    timestamps: list[float] = field(default_factory=list)


class MCPPolicyEngine:
    """Thread-safe security policy gate for MCP tool calls."""

    _RATE_WINDOW_SECONDS = 10.0

    def __init__(self, config: MCPPolicyConfig | None = None) -> None:
        self.config = config or MCPPolicyConfig()
        self._lock = threading.Lock()
        self._rate = _RateWindow()

    # ------------------------------------------------------------------ #
    # Window isolation
    # ------------------------------------------------------------------ #
    def check_window(self, window_title: str | None) -> None:
        """Reject denylisted windows (and non-allowlisted windows when a whitelist is set)."""
        title = (window_title or "").strip()
        lowered = title.lower()

        for denied in self.config.deny_windows:
            needle = str(denied).strip().lower()
            if needle and needle in lowered:
                raise PolicyViolationError(
                    f"Window {title!r} is denylisted by policy (matched {denied!r})."
                )

        if not self.config.allow_windows:
            # Full-screen / unrestricted mode: only the denylist above applies.
            return
        if not title:
            raise PolicyViolationError(
                "A window title is required while a window allowlist is configured."
            )
        for allowed in self.config.allow_windows:
            needle = str(allowed).strip().lower()
            if needle and needle in lowered:
                return
        raise PolicyViolationError(f"Window {title!r} is not in the policy allowlist.")

    # ------------------------------------------------------------------ #
    # Dangerous hotkey interception
    # ------------------------------------------------------------------ #
    def check_hotkey(self, keys: Sequence[str]) -> None:
        """Block high-risk key combinations unless explicitly allowed."""
        if self.config.allow_dangerous_hotkeys:
            return
        normalized = frozenset(_normalize_key(k) for k in keys if str(k).strip())
        for dangerous in _DANGEROUS_HOTKEYS:
            if dangerous <= normalized:
                raise PolicyViolationError(
                    f"Hotkey {sorted(normalized)} contains a dangerous combination "
                    f"{sorted(dangerous)}; set allow_dangerous_hotkeys=True to permit."
                )

    # ------------------------------------------------------------------ #
    # Rate limiting
    # ------------------------------------------------------------------ #
    def check_rate_limit(self, now: float | None = None) -> None:
        """Enforce the 10-second sliding-window write-operation limit."""
        limit = int(self.config.max_actions_per_10s)
        if limit <= 0:
            return
        current = time.monotonic() if now is None else float(now)
        cutoff = current - self._RATE_WINDOW_SECONDS
        with self._lock:
            self._rate.timestamps = [t for t in self._rate.timestamps if t > cutoff]
            if len(self._rate.timestamps) >= limit:
                raise PolicyViolationError(
                    f"Rate limit exceeded: {len(self._rate.timestamps)} write actions "
                    f"within {self._RATE_WINDOW_SECONDS:.0f}s (max {limit})."
                )
            self._rate.timestamps.append(current)

    # ------------------------------------------------------------------ #
    # Redaction & audit
    # ------------------------------------------------------------------ #
    def redact_args(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Return a copy of `args` with sensitive text fields redacted."""
        safe = dict(args)
        if tool_name == "type_text" and "text" in safe:
            text = safe.get("text")
            if text is not None:
                safe["text"] = f"<redacted:{len(str(text))}>"
        return safe

    def record_audit(
        self,
        tool_name: str,
        args: dict[str, Any],
        allowed: bool,
        reason: str,
        duration_ms: float,
        window_title: str | None = None,
    ) -> None:
        """Append one JSONL audit record; failures are swallowed by design."""
        path = self.config.audit_log_path
        if not path:
            return
        record = {
            "timestamp": time.time(),
            "tool": str(tool_name),
            "window_title": window_title,
            "allowed": bool(allowed),
            "reason": str(reason),
            "duration_ms": round(float(duration_ms), 3),
            "args": self.redact_args(tool_name, args),
        }
        try:
            log_path = Path(path)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record, ensure_ascii=False) + "\n"
            with self._lock:
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
        except Exception:  # noqa: BLE001 - audit must never break automation
            pass
