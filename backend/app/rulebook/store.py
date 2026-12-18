"""规则库 JSON 持久化（data/user_data/rulebook/），全部原子替换写。"""
from __future__ import annotations

import json
import threading
import uuid
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from app.rulebook.defaults import default_settings_copy, seed_rules
from app.services.fs_utils import atomic_write_text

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
    def rules_path(self) -> Path:
        return self.root / "rules.json"

    @property
    def settings_path(self) -> Path:
        return self.root / "settings.json"

    @property
    def candidates_path(self) -> Path:
        return self.root / "candidates.json"

    @property
    def versions_path(self) -> Path:
        return self.root / "weight_versions.json"

    @property
    def attempts_path(self) -> Path:
        return self.root / "attempts.json"

    @property
    def portfolio_path(self) -> Path:
        return self.root / "portfolio.json"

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
            base.update(saved)
        return base

    def save_settings(self, updates: dict) -> dict:
        with self.lock:
            cur = self.load_settings()
            for k, v in updates.items():
                if v is not None:
                    cur[k] = v
            _write_json(self.settings_path, cur)
            return cur

    # ── rules ──
    def load_rules_state(self) -> dict:
        state = _read_json(self.rules_path, {"rules": [], "initialized": False})
        if not isinstance(state, dict):
            state = {"rules": [], "initialized": False}
        state.setdefault("rules", [])
        return state

    def save_rules_state(self, state: dict) -> None:
        with self.lock:
            _write_json(self.rules_path, state)

    def ensure_initialized(self) -> dict:
        with self.lock:
            state = self.load_rules_state()
            if state.get("initialized"):
                return state
            rules = seed_rules()
            ts = now_iso()
            for r in rules:
                r.setdefault("created_at", ts)
                r.setdefault("updated_at", ts)
                r.setdefault("activated_at", ts)
            state = {"rules": rules, "initialized": True, "initialized_at": ts}
            _write_json(self.rules_path, state)
            versions = self.load_versions()
            if not versions:
                versions.append({
                    "id": "v_" + uuid.uuid4().hex[:10],
                    "created_at": ts,
                    "reason": "initial",
                    "window": None,
                    "rows": [],
                    "snapshot": {r["id"]: {"weight": r.get("weight", 1.0), "status": r.get("status", "active")} for r in rules},
                })
                _write_json(self.versions_path, versions)
            return state

    def list_rules(self, include_all: bool = True) -> list[dict]:
        state = self.ensure_initialized()
        rules = state.get("rules", [])
        return rules if include_all else [r for r in rules if r.get("status") == "active"]

    def get_rule(self, rule_id: str) -> dict | None:
        for r in self.list_rules():
            if r.get("id") == rule_id:
                return r
        return None

    # ── candidates ──
    def load_candidates(self) -> list[dict]:
        data = _read_json(self.candidates_path, {"candidates": []})
        return data.get("candidates", []) if isinstance(data, dict) else []

    def save_candidates(self, candidates: list[dict]) -> None:
        with self.lock:
            _write_json(self.candidates_path, {"candidates": candidates})

    # ── weight versions ──
    def load_versions(self) -> list[dict]:
        data = _read_json(self.versions_path, {"versions": []})
        return data.get("versions", []) if isinstance(data, dict) else []

    def append_version(self, version: dict) -> None:
        with self.lock:
            versions = self.load_versions()
            versions.append(version)
            _write_json(self.versions_path, {"versions": versions})

    # ── attempts ──
    def load_attempts(self) -> dict:
        data = _read_json(self.attempts_path, {"total": 0, "variants": {}})
        if not isinstance(data, dict):
            data = {"total": 0, "variants": {}}
        data.setdefault("total", 0)
        data.setdefault("variants", {})
        return data

    def record_attempt(self, variant_hash: str) -> dict:
        with self.lock:
            data = self.load_attempts()
            data["total"] = int(data.get("total", 0)) + 1
            data["variants"][variant_hash] = int(data["variants"].get(variant_hash, 0)) + 1
            _write_json(self.attempts_path, data)
            return data

    # ── daily snapshots ──
    def save_daily(self, day: str, payload: dict) -> None:
        with self.lock:
            _write_json(self.daily_path(day), payload)

    def load_daily(self, day: str) -> dict | None:
        p = self.daily_path(day)
        if not p.is_file():
            return None
        return _read_json(p, None)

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

    # ── portfolio ──
    def load_portfolio(self, settings: dict | None = None) -> dict:
        data = _read_json(self.portfolio_path, None)
        if not isinstance(data, dict):
            cfg = settings or self.load_settings()
            data = {
                "initial_cash": float(cfg.get("initial_cash", 1_000_000.0)),
                "cash": float(cfg.get("initial_cash", 1_000_000.0)),
                "positions": {},
                "pending_buys": [],
                "pending_sells": [],
                "trades": [],
                "nav": [],
                "last_trade_date": None,
            }
        return data

    def save_portfolio(self, data: dict) -> None:
        with self.lock:
            _write_json(self.portfolio_path, data)
