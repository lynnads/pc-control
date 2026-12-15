"""Client for tools/elevated_input_helper.py.

Examples:
    python tools/elevated_client.py status
    python tools/elevated_client.py '{"hwnd":1968948,"actions":[{"action":"hotkey","keys":["alt","w"]}]}'
    python tools/elevated_client.py '{"actions":[{"action":"click","x":1962,"y":254}]}'
    python tools/elevated_client.py '{"actions":[{"action":"quit"}]}'
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parent.parent


def _queue_dir() -> Path:
    override = os.environ.get("PC_CONTROL_ELEVATED_QUEUE")
    return Path(override).resolve() if override else (ROOT / "traces" / "_elevated_queue")


def helper_status() -> dict[str, object]:
    queue_dir = _queue_dir()
    ready_path = queue_dir / "helper_ready.json"
    if not ready_path.exists():
        return {"running": False, "reason": "helper_ready.json not found", "queue": str(queue_dir)}
    try:
        info = json.loads(ready_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"running": False, "reason": f"invalid ready file: {exc}"}
    pid = info.get("pid")
    alive = False
    if isinstance(pid, int) and os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        alive = bool(handle)
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
    return {"running": alive, **info}


def send_command(
    actions: list[dict[str, object]],
    hwnd: int | None = None,
    focus: bool = True,
    timeout: float = 30.0,
) -> dict[str, object]:
    status = helper_status()
    if not status.get("running"):
        raise RuntimeError(
            "Elevated helper is not running. Start it from an elevated terminal: "
            "python tools/elevated_input_helper.py"
        )
    queue_dir = _queue_dir()
    queue_dir.mkdir(parents=True, exist_ok=True)
    cmd_path = queue_dir / "cmd.json"
    result_path = queue_dir / "result.json"
    cmd_id = uuid.uuid4().hex
    payload = {"id": cmd_id, "hwnd": hwnd, "focus": focus, "actions": actions}
    tmp = cmd_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, cmd_path)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if result_path.exists():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except Exception:
                time.sleep(0.05)
                continue
            if isinstance(result, dict) and result.get("id") == cmd_id:
                return result
        time.sleep(0.05)
    raise TimeoutError("Timed out waiting for elevated helper result")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "--queue-dir":
        os.environ["PC_CONTROL_ELEVATED_QUEUE"] = args[1]
        args = args[2:]
    if not args or args[0] == "status":
        print(json.dumps(helper_status(), ensure_ascii=False, indent=2))
        return 0
    raw = args[0]
    if raw == "-":
        raw = sys.stdin.read()
    payload = json.loads(raw)
    result = send_command(
        payload.get("actions", []),
        hwnd=payload.get("hwnd"),
        focus=bool(payload.get("focus", True)),
        timeout=float(payload.get("timeout", 30.0)),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
