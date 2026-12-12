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

import yaml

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


def _ratio_from_nx_ny(nx: Any, ny: Any) -> list[float] | None:
    """Convert a VLM normalized (nx, ny) in 0..1000 into a [0.0, 1.0] ratio pair."""
    try:
        rx = max(0.0, min(1.0, float(nx) / 1000.0))
        ry = max(0.0, min(1.0, float(ny) / 1000.0))
    except (TypeError, ValueError):
        return None
    return [rx, ry]


def _apply_click_modifiers(step: dict[str, Any], action_json: dict[str, Any]) -> dict[str, Any]:
    """Carry `button` / `clicks` from a cached click action onto a playbook step.

    Without this, exporting a right-click or double-click skill degrades it into a plain
    left single click.
    """
    button = action_json.get("button")
    if button is not None and str(button).strip() and str(button).strip().lower() != "left":
        step["button"] = str(button).strip()
    try:
        clicks = int(action_json.get("clicks", 1))
    except (TypeError, ValueError):
        clicks = 1
    if clicks > 1:
        step["clicks"] = clicks
    return step


def _skill_action_to_playbook_step(record: SkillRecord) -> dict[str, Any] | None:
    """Convert a cached skill's action into a PlaybookRunner step, or None when unsupported."""
    action_json = record.action_json
    action = str(action_json.get("action", "")).strip().lower()

    if action == "click_element":
        anchor = str(action_json.get("anchor_text", "")).strip()
        ratio = _ratio_from_nx_ny(action_json.get("nx"), action_json.get("ny"))
        if anchor:
            step: dict[str, Any] = {"action": "click_text", "query": anchor}
            if ratio is not None:
                step["fallback_ratio"] = ratio
                step["use_fallback_ratio"] = True
            return _apply_click_modifiers(step, action_json)
        if ratio is not None:
            return _apply_click_modifiers({"action": "click_ratio", "ratio": ratio}, action_json)
        return None

    if action == "click":
        ratio = _ratio_from_nx_ny(action_json.get("nx"), action_json.get("ny"))
        if ratio is None:
            return None
        return _apply_click_modifiers({"action": "click_ratio", "ratio": ratio}, action_json)

    if action == "drag":
        start = _ratio_from_nx_ny(action_json.get("start_nx"), action_json.get("start_ny"))
        end = _ratio_from_nx_ny(action_json.get("end_nx"), action_json.get("end_ny"))
        if start is not None and end is not None:
            return {"action": "drag_ratio", "start_ratio": start, "end_ratio": end}
        return None

    if action == "type_text":
        step = {"action": "type_text", "text": str(action_json.get("text", ""))}
        if bool(action_json.get("press_enter", False)):
            step["press_enter"] = True
        return step

    if action == "hotkey":
        keys = [str(k) for k in action_json.get("keys", [])]
        if keys:
            return {"action": "hotkey", "keys": keys}
        return None

    if action == "scroll":
        step = {"action": "scroll", "amount": int(action_json.get("amount", -300))}
        ratio = _ratio_from_nx_ny(action_json.get("nx"), action_json.get("ny"))
        if ratio is not None:
            step["ratio"] = ratio
        return step

    return None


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

    def list_skills(
        self,
        task: str | None = None,
        window_role: str | None = None,
        include_evicted: bool = False,
    ) -> list[SkillRecord]:
        """Return cached skills, optionally filtered by task/window role and eviction state."""
        clauses: list[str] = []
        params: list[Any] = []
        if task is not None:
            clauses.append("task_signature = ?")
            params.append(_normalize_task(task))
        if window_role is not None:
            clauses.append("window_role = ?")
            params.append(str(window_role))
        if not include_evicted:
            clauses.append("fail_count < ?")
            params.append(_FAILURE_EVICTION_THRESHOLD)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._lock:
            rows = self._conn.execute(
                """
                SELECT skill_id, task_signature, window_role, phash, anchor_texts,
                       action_json, hit_count, fail_count
                FROM skills
                """
                + where
                + " ORDER BY skill_id",
                tuple(params),
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def stats(self) -> dict[str, Any]:
        """Return aggregate cache metrics (active vs evicted rows, hits, failures, per task)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_signature, fail_count, hit_count FROM skills"
            ).fetchall()

        total = len(rows)
        evicted = sum(1 for _, fails, _ in rows if int(fails) >= _FAILURE_EVICTION_THRESHOLD)
        per_task: dict[str, int] = {}
        for signature, _, _ in rows:
            key = str(signature)
            per_task[key] = per_task.get(key, 0) + 1
        return {
            "total": total,
            "active": total - evicted,
            "evicted": evicted,
            "total_hits": sum(int(hits) for _, _, hits in rows),
            "total_failures": sum(int(fails) for _, fails, _ in rows),
            "tasks": per_task,
        }

    def prune(
        self,
        min_fail_count: int = _FAILURE_EVICTION_THRESHOLD,
        dry_run: bool = False,
    ) -> list[int]:
        """Delete (or preview when `dry_run`) skills whose fail_count >= `min_fail_count`."""
        threshold = max(1, int(min_fail_count))
        with self._lock:
            rows = self._conn.execute(
                "SELECT skill_id FROM skills WHERE fail_count >= ? ORDER BY skill_id",
                (threshold,),
            ).fetchall()
            ids = [int(row[0]) for row in rows]
            if ids and not dry_run:
                placeholders = ", ".join("?" for _ in ids)
                self._conn.execute(
                    f"DELETE FROM skills WHERE skill_id IN ({placeholders})",
                    tuple(ids),
                )
                self._conn.commit()
        return ids

    def export_to_playbook(
        self,
        task: str,
        output_path: str | Path,
        window_role: str | None = None,
        min_hits: int = 1,
        window_title: str | None = None,
    ) -> tuple[Path, list[dict[str, Any]]]:
        """Export non-evicted skills for `task` as a standard playbook YAML file.

        Returns `(output_path, steps)`. Raises `ValueError` when no supported step qualifies.
        """
        records = self.list_skills(task=task, window_role=window_role, include_evicted=False)
        steps: list[dict[str, Any]] = []
        for record in records:
            if int(record.hit_count) < int(min_hits):
                continue
            step = _skill_action_to_playbook_step(record)
            if step is not None:
                steps.append(step)

        if not steps:
            raise ValueError(
                f"No exportable skills for task {task!r} "
                f"(window_role={window_role!r}, min_hits={min_hits})."
            )

        out = Path(output_path)
        if out.parent and str(out.parent) not in {"", "."}:
            out.parent.mkdir(parents=True, exist_ok=True)

        doc: dict[str, Any] = {"name": out.stem}
        if window_title:
            doc["window"] = str(window_title)
        doc["default_timeout"] = 3.0
        doc["step_delay"] = 0.4
        doc["vlm_fallback"] = False
        doc["steps"] = steps
        out.write_text(
            yaml.safe_dump(doc, allow_unicode=True, sort_keys=False),
            encoding="utf-8-sig",
        )
        return out, steps
