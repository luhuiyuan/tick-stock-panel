"""Writable publication list: which frozen snapshots the research MCP may see.

The static ``RESEARCH_SNAPSHOT_PUBLICATIONS`` env value stays authoritative for
deployments that pin one snapshot. This module adds an on-disk overlay so a newly
built capture can be handed to research with a button instead of an .env edit
plus a restart.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

FILE_NAME = "research_publications.json"
PANEL_SUBJECT = "panel-admin-research"


def _path(data_dir: Path | str) -> Path:
    return Path(data_dir) / FILE_NAME


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("研究快照发布清单无法解析，按空处理: %s", path)
        return []
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


def research_subjects(data_dir: Path | str) -> list[str]:
    """Every subject that may consume snapshots: the panel plus each research token."""
    subjects = {PANEL_SUBJECT}
    path = Path(data_dir) / "user_data" / "api_tokens.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {}
    for token in (payload.get("tokens") or []) if isinstance(payload, dict) else []:
        subject = token.get("research_subject")
        if isinstance(subject, str) and subject and not token.get("revoked"):
            subjects.add(subject)
    return sorted(subjects)


def entries(data_dir: Path | str, static_json: str | None) -> list[dict[str, Any]]:
    """Static env publications plus the writable overlay, in that order."""
    merged: list[dict[str, Any]] = []
    try:
        static = json.loads(static_json or "[]")
    except ValueError:
        static = []
    if isinstance(static, list):
        merged.extend(item for item in static if isinstance(item, dict))
    merged.extend(_read(_path(data_dir)))
    return merged


def publish(data_dir: Path | str, *, snapshot_ref: dict[str, Any],
            subjects: list[str] | None = None) -> dict[str, Any]:
    """Record one snapshot for the given subjects (default: every research subject)."""
    chosen = sorted({value for value in (subjects or research_subjects(data_dir)) if value})
    if not chosen:
        raise ValueError("没有可发布的研究主体")
    path = _path(data_dir)
    current = _read(path)
    identity = (snapshot_ref.get("job_id"), snapshot_ref.get("node_id"), snapshot_ref.get("snapshot_id"))
    kept = [
        item for item in current
        if (item.get("snapshot_ref") or {}).get("job_id") is not None
        and ((item.get("snapshot_ref") or {}).get("job_id"),
             (item.get("snapshot_ref") or {}).get("node_id"),
             (item.get("snapshot_ref") or {}).get("snapshot_id")) != identity
    ]
    record = {"subjects": chosen, "snapshot_ref": snapshot_ref}
    kept.append(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)
    return record


def current(data_dir: Path | str) -> list[dict[str, Any]]:
    return _read(_path(data_dir))


def snapshot_subjects(data_dir: Path | str, *, job_id: str, node_id: str,
                      snapshot_id: str, static_json: str | None = None) -> list[str]:
    """Subjects allowed to consume one exact snapshot, across static and overlay lists."""
    identity = (job_id, node_id, snapshot_id)
    subjects: set[str] = set()
    for item in entries(data_dir, static_json):
        ref = item.get("snapshot_ref") or {}
        if (ref.get("job_id"), ref.get("node_id"), ref.get("snapshot_id")) == identity:
            subjects.update(subject for subject in (item.get("subjects") or []) if isinstance(subject, str))
    return sorted(subjects)


def unpublish(data_dir: Path | str, *, job_id: str) -> int:
    """Drop overlay publications pointing at a removed task; returns how many went."""
    path = _path(data_dir)
    current = _read(path)
    kept = [
        item for item in current
        if (item.get("snapshot_ref") or {}).get("job_id") != job_id
    ]
    removed = len(current) - len(kept)
    if not removed:
        return 0
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)
    return removed
