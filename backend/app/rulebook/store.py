"""过滤规则旁路存储（data/user_data/rulebook/filter_rules.json）与每日池/评估历史存储。"""
from __future__ import annotations

import json
import threading
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from app.rulebook.defaults import default_settings_copy
from app.services.fs_utils import atomic_write_text

DAILY_SCHEMA = "filter_pool_v1"

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(root: Path) -> threading.RLock:
    key = str(root.resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_json(path: Path, default):
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return deepcopy(default)
    return deepcopy(default)


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2))


class RulebookStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.root = self.data_dir / "user_data" / "rulebook"
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = _lock_for(self.root)

    # ── paths ──
    @property
    def filter_rules_path(self) -> Path:
        return self.root / "filter_rules.json"

    @property
    def settings_path(self) -> Path:
        return self.root / "settings.json"

    @property
    def evaluations_path(self) -> Path:
        return self.root / "evaluations.json"

    @property
    def legacy_rules_path(self) -> Path:
        return self.root / "rules.json"

    @property
    def legacy_candidates_path(self) -> Path:
        return self.root / "candidates.json"

    def daily_path(self, day: str) -> Path:
        return self.root / "daily" / f"{day}.json"

    @property
    def audit_path(self) -> Path:
        return self.root / "audit.jsonl"

    # ── settings ──
    def load_settings(self) -> dict:
        base = default_settings_copy()
        saved = _read_json(self.settings_path, {})
        if isinstance(saved, dict):
            # 兼容旧 settings.json：只覆盖仍存在的键
            for k, v in saved.items():
                if k in base and v is not None:
                    base[k] = v
        return base

    def save_settings(self, updates: dict) -> dict:
        with self.lock:
            cur = self.load_settings()
            for k, v in updates.items():
                if k in cur and v is not None:
                    cur[k] = v
            _write_json(self.settings_path, cur)
            return cur

    # ── filter rules ──
    def load_state(self) -> dict:
        state = _read_json(self.filter_rules_path, {"rules": [], "initialized": False})
        if not isinstance(state, dict):
            state = {"rules": [], "initialized": False}
        if not isinstance(state.get("rules"), list):
            state["rules"] = []
        return state

    def save_state(self, state: dict) -> None:
        with self.lock:
            _write_json(self.filter_rules_path, state)

    def ensure_initialized(self) -> dict:
        """空库初始化：不预置任何过滤规则。"""
        with self.lock:
            state = self.load_state()
            if state.get("initialized"):
                return state
            state = {"rules": [], "initialized": True, "initialized_at": now_iso()}
            _write_json(self.filter_rules_path, state)
            return state

    def list_rules(self, include_all: bool = True) -> list[dict]:
        state = self.ensure_initialized()
        rules = state.get("rules", [])
        return rules if include_all else [r for r in rules if r.get("status") == "active"]

    def get_rule(self, rule_id: str) -> dict | None:
        return next((r for r in self.list_rules() if r.get("rule_id") == rule_id), None)

    # ── evaluation history ──
    def load_evaluations(self) -> list[dict]:
        data = _read_json(self.evaluations_path, {"evaluations": []})
        return data.get("evaluations", []) if isinstance(data, dict) else []

    def append_evaluation(self, evaluation: dict) -> None:
        with self.lock:
            items = self.load_evaluations()
            items.append(evaluation)
            _write_json(self.evaluations_path, {"evaluations": items})

    def evaluations_for(self, rule_id: str) -> list[dict]:
        return [e for e in self.load_evaluations() if e.get("rule_id") == rule_id]

    # ── daily snapshots ──
    def save_daily(self, day: str, payload: dict) -> None:
        with self.lock:
            _write_json(self.daily_path(day), payload)

    def archive_legacy_daily_files(self) -> int:
        """旧版每日清单（无 filter_pool_v1 schema）移入 daily/legacy/，不删除，避免被当成新版池子读取。"""
        d = self.root / "daily"
        if not d.is_dir():
            return 0
        moved = 0
        with self.lock:
            for p in sorted(d.glob("*.json")):
                try:
                    head = p.read_text(encoding="utf-8", errors="ignore")[:2048]
                except OSError:
                    continue
                if DAILY_SCHEMA in head:
                    continue
                legacy_dir = d / "legacy"
                legacy_dir.mkdir(parents=True, exist_ok=True)
                target = legacy_dir / p.name
                if not target.exists():
                    p.replace(target)
                else:
                    p.unlink()
                moved += 1
        return moved

    def load_daily(self, day: str) -> dict | None:
        p = self.daily_path(day)
        if not p.is_file():
            return None
        payload = _read_json(p, None)
        if not isinstance(payload, dict) or payload.get("schema") != DAILY_SCHEMA:
            return None
        return payload

    def list_daily_days(self) -> list[str]:
        d = self.root / "daily"
        if not d.is_dir():
            return []
        return sorted(p.stem for p in d.glob("*.json"))

    # ── audit ──
    def append_audit(self, entry: dict) -> None:
        with self.lock:
            self.root.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def load_audit(self, limit: int = 200) -> list[dict]:
        if not self.audit_path.is_file():
            return []
        lines = self.audit_path.read_text(encoding="utf-8").splitlines()
        out = []
        for line in lines[-max(1, limit):]:
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
        return out