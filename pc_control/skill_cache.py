"""Experience distillation cache: persist VLM-verified (state anchor -> normalized action).

Backed by the Python standard-library `sqlite3`. The 64-bit unsigned perceptual hash is
stored as a 16-char hexadecimal string to avoid SQLite's signed 64-bit INTEGER overflow.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

from pc_control.vision import TextElement, hamming_distance

# Actions that must never be cached (pure waiting / terminal states).
_NON_CACHEABLE_ACTIONS: frozenset[str] = frozenset({"done", "wait"})
_MAX_ANCHORS = 8
_FAILURE_EVICTION_THRESHOLD = 3
# Near-identical frames (Hamming distance within this bound) collapse onto one row.
_NEAR_DUPLICATE_HAMMING = 2


@dataclass(frozen=True)
class SkillRecord:
    """A distilled (state anchor -> normalized action) memory entry."""

    skill_id: int
    task_signature: str
    window_role: str
    phash: int
    anchor_texts: tuple[str, ...]
    action_json: dict[str, Any]
    hit_count: int = 0
    fail_count: int = 0


def _normalize_task(task: str) -> str:
    return str(task).strip().lower()


def _normalize_text(text: str) -> str:
    return str(text).strip().lower()


def _extract_anchor_texts(elements: list[TextElement], limit: int = _MAX_ANCHORS) -> tuple[str, ...]:
    """Return up to `limit` high-confidence UI/OCR anchor strings (normalized, de-duplicated)."""
    ordered = sorted(elements, key=lambda el: (-float(el.confidence), el.index))
    anchors: list[str] = []
    seen: set[str] = set()
    for el in ordered:
        text = _normalize_text(el.text)
        if not text or text in seen:
            continue
        seen.add(text)
        anchors.append(text)
        if len(anchors) >= limit:
            break
    return tuple(anchors)


def _normalize_decision_coords(action_json: dict[str, Any], monitor: Any, element: TextElement) -> None:
    """Attach normalized (nx, ny) in 0..1000 for a click_element target."""
    width = max(1, int(getattr(monitor, "width", 1)))
    height = max(1, int(getattr(monitor, "height", 1)))
    cx, cy = element.center
    action_json["nx"] = int(max(0, min(1000, round(cx / max(1, width - 1) * 1000))))
    action_json["ny"] = int(max(0, min(1000, round(cy / max(1, height - 1) * 1000))))


class SkillCache:
    """Thread-safe sqlite3-backed skill cache with pHash + anchor-text retrieval."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if self.db_path.parent and str(self.db_path.parent) not in {"", "."}:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS skills (
                skill_id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_signature TEXT NOT NULL,
                window_role TEXT NOT NULL,
                phash TEXT NOT NULL,
                anchor_texts TEXT NOT NULL,
                action_json TEXT NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 0,
                fail_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_skills_task_role "
            "ON skills (task_signature, window_role)"
        )
        self._conn.commit()

    def __enter__(self) -> SkillCache:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    @staticmethod
    def _row_to_record(row: tuple[Any, ...]) -> SkillRecord:
        skill_id, task_sig, role, phash_hex, anchors_json, action_json, hits, fails = row
        return SkillRecord(
            skill_id=int(skill_id),
            task_signature=str(task_sig),
            window_role=str(role),
            phash=int(phash_hex, 16),
            anchor_texts=tuple(json.loads(anchors_json)),
            action_json=json.loads(action_json),
            hit_count=int(hits),
            fail_count=int(fails),
        )

    def lookup(
        self,
        task: str,
        phash: int,
        elements: list[TextElement],
        window_role: str = "DEFAULT",
        max_hamming: int = 6,
        min_anchor_overlap: float = 0.5,
    ) -> SkillRecord | None:
        """Return the best non-evicted skill matching the current pHash + anchor texts."""
        task_sig = _normalize_task(task)
        current_texts = {_normalize_text(el.text) for el in elements if str(el.text).strip()}

        with self._lock:
            rows = self._conn.execute(
                """
                SELECT skill_id, task_signature, window_role, phash, anchor_texts,
                       action_json, hit_count, fail_count
                FROM skills
                WHERE task_signature = ? AND window_role = ? AND fail_count < ?
                """,
                (task_sig, window_role, _FAILURE_EVICTION_THRESHOLD),
            ).fetchall()

        best: SkillRecord | None = None
        best_key: tuple[int, int] | None = None
        for row in rows:
            record = self._row_to_record(row)
            distance = hamming_distance(phash, record.phash)
            if distance > max_hamming:
                continue
            if record.anchor_texts:
                overlap = len(current_texts & set(record.anchor_texts)) / len(record.anchor_texts)
                if overlap < min_anchor_overlap:
                    continue
            key = (distance, -record.hit_count)
            if best_key is None or key < best_key:
                best_key = key
                best = record
        return best

    def record(
        self,
        task: str,
        phash: int,
        elements: list[TextElement],
        decision: dict[str, Any],
        monitor: Any,
        window_role: str = "DEFAULT",
    ) -> int:
        """Persist a distilled skill after a VLM-verified successful action. Returns the row id."""
        action = str(decision.get("action", "")).strip().lower()
        if action in _NON_CACHEABLE_ACTIONS:
            return -1

        action_json = dict(decision)
        action_json["action"] = action
        if action == "click_element":
            try:
                element_id = int(decision.get("element_id", -1))
            except (TypeError, ValueError):
                element_id = -1
            element = next((el for el in elements if el.index == element_id), None)
            if element is not None:
                action_json["anchor_text"] = str(element.text).strip()
                _normalize_decision_coords(action_json, monitor, element)

        anchors = _extract_anchor_texts(elements)
        phash_hex = f"{int(phash) & 0xFFFFFFFFFFFFFFFF:016x}"
        task_sig = _normalize_task(task)

        with self._lock:
            # Collapse a near-identical frame with the same action onto the existing row
            # instead of stacking a redundant INSERT (keeps `lookup` scans small).
            existing = self._conn.execute(
                """
                SELECT skill_id, phash, action_json
                FROM skills
                WHERE task_signature = ? AND window_role = ? AND fail_count < ?
                """,
                (task_sig, window_role, _FAILURE_EVICTION_THRESHOLD),
            ).fetchall()
            for skill_id, stored_phash, stored_action_json in existing:
                try:
                    if hamming_distance(phash, int(stored_phash, 16)) > _NEAR_DUPLICATE_HAMMING:
                        continue
                except (TypeError, ValueError):
                    continue
                if str(json.loads(stored_action_json).get("action", "")).strip().lower() != action:
                    continue
                self._conn.execute(
                    """
                    UPDATE skills
                    SET phash = ?, anchor_texts = ?, action_json = ?, fail_count = 0
                    WHERE skill_id = ?
                    """,
                    (
                        phash_hex,
                        json.dumps(list(anchors), ensure_ascii=False),
                        json.dumps(action_json, ensure_ascii=False),
                        int(skill_id),
                    ),
                )
                self._conn.commit()
                return int(skill_id)

            cursor = self._conn.execute(
                """
                INSERT INTO skills
                    (task_signature, window_role, phash, anchor_texts, action_json,
                     hit_count, fail_count)
                VALUES (?, ?, ?, ?, ?, 0, 0)
                """,
                (
                    task_sig,
                    window_role,
                    phash_hex,
                    json.dumps(list(anchors), ensure_ascii=False),
                    json.dumps(action_json, ensure_ascii=False),
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid or -1)

    def mark_hit(self, skill_id: int) -> None:
        """Increment the hit counter for a skill that reproduced a valid screen change."""
        with self._lock:
            self._conn.execute(
                "UPDATE skills SET hit_count = hit_count + 1 WHERE skill_id = ?",
                (int(skill_id),),
            )
            self._conn.commit()

    def mark_failure(self, skill_id: int) -> None:
        """Increment the failure counter; hit_count<3 records stop being returned by lookup."""
        with self._lock:
            self._conn.execute(
                "UPDATE skills SET fail_count = fail_count + 1 WHERE skill_id = ?",
                (int(skill_id),),
            )
            self._conn.commit()
