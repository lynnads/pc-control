"""Deterministic micro finite-state machine, sliding-window action memory, and occlusion retry.

- `ActionMemory`: a bounded (`maxlen=5`) structured action + pHash trajectory used to detect
  visual stalls and to synthesise a self-reflection hint for the VLM. It never stores raw
  physical screen pixels, only normalized coordinates or element ids/text.
- `MicroFSM`: a deterministic per-window state machine with a bounded `[JumpBack]` interrupt
  stack for modal-popup suspension and automatic restore.
- `OcclusionTracker`: post-click expectation checks (`expect_text` / `expect_template`) that
  emit a `clear_occlusion_hotkey` and `±15px` offset retries when the expected UI never appears.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace

from PIL import Image

from pc_control.vision import (
    TextElement,
    find_text_matches,
    hamming_distance,
    match_template,
)


# --------------------------------------------------------------------------- #
# 1. Sliding-window action memory + stall reflection
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class MemoryEntry:
    """One structured action record with pre/post pHash progression tracking."""

    step: int
    action: str
    target_desc: str  # only normalized (nx, ny) or element_id/text; never raw screen pixels
    pre_phash: int
    post_phash: int | None = None
    phash_delta: int | None = None
    progressed: bool | None = None


class ActionMemory:
    """Bounded deque of recent actions used to detect stalls and build reflection hints."""

    def __init__(
        self,
        maxlen: int = 5,
        phash_threshold: int = 4,
        stall_trigger: int = 2,
    ) -> None:
        self.maxlen = int(maxlen)
        self.phash_threshold = int(phash_threshold)
        self.stall_trigger = int(stall_trigger)
        self._entries: deque[MemoryEntry] = deque(maxlen=self.maxlen)
        self._step = 0

    @property
    def entries(self) -> list[MemoryEntry]:
        return list(self._entries)

    def clear(self) -> None:
        self._entries.clear()
        self._step = 0

    def append_pending(self, action: str, target_desc: str, pre_phash: int) -> MemoryEntry:
        """Record a submitted action awaiting post-frame validation."""
        self._step += 1
        entry = MemoryEntry(
            step=self._step,
            action=str(action),
            target_desc=str(target_desc),
            pre_phash=int(pre_phash),
        )
        self._entries.append(entry)
        return entry

    def settle_latest(self, post_phash: int) -> MemoryEntry | None:
        """Validate the latest unset entry against the freshly captured frame pHash."""
        for idx in range(len(self._entries) - 1, -1, -1):
            entry = self._entries[idx]
            if entry.post_phash is None:
                delta = hamming_distance(entry.pre_phash, int(post_phash))
                updated = replace(
                    entry,
                    post_phash=int(post_phash),
                    phash_delta=delta,
                    progressed=delta > self.phash_threshold,
                )
                self._entries[idx] = updated
                return updated
        return None

    def consecutive_stalls(self) -> int:
        """Count trailing settled entries from the end whose `progressed is False`."""
        count = 0
        for entry in reversed(self._entries):
            if entry.progressed is False:
                count += 1
            else:
                break
        return count

    def format_history(self) -> list[str]:
        """Format entries for the VLM prompt history (normalized, pixel-free)."""
        lines: list[str] = []
        for entry in self._entries:
            if entry.progressed is False:
                tag = f" [NO_CHANGE phash_delta={entry.phash_delta}]"
            elif entry.progressed is True:
                tag = f" [CHANGED phash_delta={entry.phash_delta}]"
            else:
                tag = " [PENDING]"
            lines.append(f"Step {entry.step}: {entry.action} {entry.target_desc}{tag}")
        return lines

    def build_reflection_hint(self, clear_hotkey: list[str] | None = None) -> str | None:
        """Return a self-reflection hint when consecutive stalls reach `stall_trigger`."""
        stalls = self.consecutive_stalls()
        if stalls < self.stall_trigger:
            return None
        last_stalled: MemoryEntry | None = None
        for entry in reversed(self._entries):
            if entry.progressed is False:
                last_stalled = entry
                break
        failed = (
            f"'{last_stalled.action}' targeting {last_stalled.target_desc}"
            if last_stalled is not None
            else "the recent action"
        )
        hotkey_hint = ""
        if clear_hotkey:
            hotkey_hint = (
                f" First press hotkey {list(clear_hotkey)} to dismiss any popup/overlay,"
            )
        return (
            f"WARNING: your last {stalls} consecutive actions produced NO visual change "
            f"on screen. The most recent failed action was {failed}. The UI may be occluded "
            f"by a popup/overlay, or the target may have shifted."
            f"{hotkey_hint} then choose an offset target or a different alternative element."
        )


# --------------------------------------------------------------------------- #
# 2. Deterministic micro FSM with `[JumpBack]` interrupt stack
# --------------------------------------------------------------------------- #
class MicroFSM:
    """Deterministic per-window micro finite-state machine with bounded `[JumpBack]` stack."""

    IDLE = "IDLE"
    NAVIGATING = "NAVIGATING"
    INTERACTING = "INTERACTING"
    SYNC_ACTION = "SYNC_ACTION"
    SUSPENDED_POPUP = "SUSPENDED_POPUP"
    PAUSED_PEER_OFFLINE = "PAUSED_PEER_OFFLINE"

    def __init__(self, initial_state: str = IDLE, max_stack_depth: int = 8) -> None:
        self._state = str(initial_state)
        self.max_stack_depth = int(max_stack_depth)
        self._stack: list[str] = []

    @property
    def state(self) -> str:
        return self._state

    @property
    def stack_depth(self) -> int:
        return len(self._stack)

    def transition(self, next_state: str) -> str:
        """Move directly to `next_state` without touching the interrupt stack."""
        self._state = str(next_state)
        return self._state

    def push_interrupt(self, interrupt_state: str = SUSPENDED_POPUP) -> str:
        """Push the current state onto the stack and enter `interrupt_state`."""
        if self._state != interrupt_state:
            self._stack.append(self._state)
            if len(self._stack) > self.max_stack_depth:
                self._stack.pop(0)
        self._state = str(interrupt_state)
        return self._state

    def jump_back(self) -> str:
        """Pop and restore the interrupted state (or fall back to `IDLE` if empty)."""
        self._state = self._stack.pop() if self._stack else self.IDLE
        return self._state

    def force_state(self, target_state: str, clear_stack: bool = True) -> str:
        """Preempt the current state for cross-window EventBus sync."""
        self._state = str(target_state)
        if clear_stack:
            self._stack.clear()
        return self._state


# --------------------------------------------------------------------------- #
# 3. Occlusion retry tracker (post-click expectation verification)
# --------------------------------------------------------------------------- #
class OcclusionTracker:
    """Track post-click expectations and generate clear-hotkey / offset-retry actions."""

    OFFSETS: tuple[tuple[int, int], ...] = ((15, 0), (-15, 0), (0, 15), (0, -15))

    def __init__(self, max_retries: int = 2) -> None:
        self.max_retries = int(max_retries)
        self._armed = False
        self._rule_id = ""
        self._base_point: tuple[int, int] = (0, 0)
        self._expect_text: str | None = None
        self._expect_template: str | None = None
        self._threshold = 0.85
        self._retries = 0
        self._hotkey_sent = False

    @property
    def armed(self) -> bool:
        return self._armed

    def arm(
        self,
        rule_id: str,
        base_point: tuple[int, int],
        expect_text: str | None = None,
        expect_template: str | None = None,
        threshold: float = 0.85,
    ) -> None:
        """Arm the tracker to verify `expect_text` / `expect_template` after a click."""
        self._armed = True
        self._rule_id = str(rule_id)
        self._base_point = (int(base_point[0]), int(base_point[1]))
        self._expect_text = expect_text
        self._expect_template = expect_template
        self._threshold = float(threshold)
        self._retries = 0
        self._hotkey_sent = False

    def check_and_plan_retry(
        self,
        image: Image.Image,
        elements: list[TextElement],
        clear_hotkey: list[str] | None = None,
    ) -> dict[str, object] | None:
        """Return a recovery action when the armed expectation is still unmet, else `None`."""
        if not self._armed:
            return None

        if self._expectation_satisfied(image, elements):
            self._clear()
            return None

        if self._retries >= self.max_retries:
            # Give up cleanly instead of looping forever.
            self._clear()
            return None

        if clear_hotkey and not self._hotkey_sent:
            self._hotkey_sent = True
            return {"kind": "hotkey", "keys": list(clear_hotkey)}

        dx, dy = self.OFFSETS[self._retries % len(self.OFFSETS)]
        bx, by = self._base_point
        width, height = image.size
        px = int(min(max(bx + dx, 0), max(0, width - 1)))
        py = int(min(max(by + dy, 0), max(0, height - 1)))
        self._retries += 1
        self._hotkey_sent = False
        return {"kind": "click_point", "point": (px, py), "clicks": 1, "button": "left"}

    def _expectation_satisfied(self, image: Image.Image, elements: list[TextElement]) -> bool:
        if self._expect_text:
            if find_text_matches(elements, self._expect_text):
                return True
        if self._expect_template:
            hits = match_template(
                image,
                self._expect_template,
                threshold=self._threshold,
                max_results=1,
            )
            if hits:
                return True
        return False

    def _clear(self) -> None:
        self._armed = False
        self._retries = 0
        self._hotkey_sent = False
