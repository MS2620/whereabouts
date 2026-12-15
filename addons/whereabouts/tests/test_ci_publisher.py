"""Tests for tools/ci/build_and_publish_region.py publishing and catalog logic."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "tools" / "ci"))

import build_and_publish_region as b  # noqa: E402


STAMP = "20260102T030405Z"


def test_publish_to_github_release_single_part_uses_versioned_name(tmp_path, monkeypatch):
    zst = tmp_path / "europe--portugal.tar.zst"
    zst.write_bytes(b"tile-archive")
    commands = []

    monkeypatch.setattr(b, "build_stamp", lambda: STAMP)
    monkeypatch.setattr(b, "gh_release_ensure", lambda *a, **k: None)
    monkeypatch.setattr(b, "run", lambda cmd, **k: commands.append(list(cmd)))

    entries = b.publish_to_github_release(
        "owner/whereabouts", {"id": "europe/portugal", "name": "Portugal"}, zst
    )

    expected_name = f"europe--portugal-{STAMP}.tar.zst.part00"
    part = tmp_path / expected_name
    assert part.exists()
    assert not zst.exists()
    assert len(entries) == 1
    assert entries[0]["url"].endswith(f"/tiles-europe--portugal/{expected_name}")
    assert entries[0]["bytes"] == part.stat().st_size

    upload = next(cmd for cmd in commands if cmd[:3] == ["gh", "release", "upload"])
    assert str(part) in upload


def test_publish_to_github_release_multi_part_uses_versioned_names(tmp_path, monkeypatch):
    zst = tmp_path / "europe--portugal.tar.zst"
    zst.write_bytes(b"0123456789")
    commands = []
    monkeypatch.setattr(b, "build_stamp", lambda: STAMP)
    monkeypatch.setattr(b, "gh_release_ensure", lambda *a, **k: None)
    monkeypatch.setattr(b, "run", lambda cmd, **k: commands.append(list(cmd)))
    original_split = b.split_archive

    def small_split(path):
        return original_split(path, chunk_limit=4)

    monkeypatch.setattr(b, "split_archive", small_split)
    monkeypatch.setattr(b, "CHUNK_LIMIT", 4)

    entries = b.publish_to_github_release(
        "owner/whereabouts", {"id": "europe/portugal", "name": "Portugal"}, zst
    )

    names = [f"europe--portugal-{STAMP}.tar.zst.part{i:02d}" for i in range(3)]
    assert [p.name for p in sorted(tmp_path.glob("*.part*"))] == names
    assert [e["url"].rsplit("/", 1)[-1] for e in entries] == names
    assert all(e["url"].endswith(f"/tiles-europe--portugal/{name}")
               for e, name in zip(entries, names))
    assert not zst.exists()

    upload = next(cmd for cmd in commands if cmd[:3] == ["gh", "release", "upload"])
    for name in names:
        assert str(tmp_path / name) in upload


def _write_fragment(meta_dir: Path, region_id: str, stamp: str) -> None:
    payload = {
        "id": region_id,
        "name": "Portugal",
        "parts": [
            {
                "url": (
                    "https://github.com/owner/whereabouts/releases/download/"
                    f"tiles-europe--portugal/europe--portugal-{stamp}.tar.zst.part00"
                ),
                "bytes": 10,
                "sha256": "a" * 64,
            }
        ],
    }
    (meta_dir / "europe--portugal.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


def test_merge_catalog_keeps_current_and_previous_parts_and_prunes_older(
    tmp_path, monkeypatch
):
    meta_dir = tmp_path / "meta"
    meta_dir.mkdir()
    _write_fragment(meta_dir, "europe/portugal", "NEW")

    catalog = {
        "schema_version": 1,
        "regions": {
            "europe/portugal": {
                "id": "europe/portugal",
                "parts": [
                    {
                        "url": (
                            "https://github.com/owner/whereabouts/releases/download/"
                            "tiles-europe--portugal/europe--portugal-PREV.tar.zst.part00"
                        )
                    }
                ],
            }
        },
    }
    monkeypatch.setattr(b, "load_catalog", lambda repo, dest: catalog)
    monkeypatch.setattr(b, "gh_release_ensure", lambda *a, **k: None)

    events = []

    def fake_run(cmd, **kwargs):
        events.append(("run", list(cmd)))
        return subprocess.CompletedProcess(cmd, 0)

    def fake_subprocess_run(cmd, **kwargs):
        events.append(("api", list(cmd)))
        assets = [
            {"id": 1, "name": "europe--portugal-NEW.tar.zst.part00"},
            {"id": 2, "name": "europe--portugal-PREV.tar.zst.part00"},
            {"id": 3, "name": "europe--portugal-OLD.tar.zst.part00", "updated_at": "2020-01-01T00:00:00Z"},
            {"id": 4, "name": "europe--portugal-OLDER.tar.zst.part00"},
            {"id": 5, "name": "europe--portugal-CONCURRENT.tar.zst.part00", "updated_at": b.utc_now_iso()},
        ]
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"assets": assets})
        )

    monkeypatch.setattr(b, "run", fake_run)
    monkeypatch.setattr(b.subprocess, "run", fake_subprocess_run)

    b.merge_catalog(meta_dir, "owner/whereabouts")

    uploads = [i for i, (kind, cmd) in enumerate(events)
               if kind == "run" and cmd[:3] == ["gh", "release", "upload"]]
    deletes = [(i, cmd) for i, (kind, cmd) in enumerate(events)
               if kind == "run" and "-X" in cmd and "DELETE" in cmd]
    assert uploads, "catalog upload was not invoked"
    assert deletes, "stale assets were not deleted"
    assert all(i > uploads[0] for i, _ in deletes)
    assert "catalog" in events[uploads[0]][1]

    deleted_ids = {cmd[-1].rsplit("/", 1)[-1] for _, cmd in deletes}
    assert deleted_ids == {"3", "4"}
    assert len(deletes) == 2


def test_merge_catalog_prune_failure_is_non_fatal(tmp_path, monkeypatch):
    meta_dir = tmp_path / "meta"
    meta_dir.mkdir()
    _write_fragment(meta_dir, "europe/portugal", "NEW")

    monkeypatch.setattr(b, "load_catalog", lambda repo, dest: {
        "schema_version": 1,
        "regions": {
            "europe/portugal": {
                "id": "europe/portugal",
                "parts": [{
                    "url": "https://example.invalid/europe--portugal-PREV.tar.zst.part00"
                }],
            }
        },
    })
    monkeypatch.setattr(b, "gh_release_ensure", lambda *a, **k: None)
    commands = []
    monkeypatch.setattr(b, "run", lambda cmd, **k: commands.append(list(cmd)))

    def failing_subprocess_run(cmd, **kwargs):
        raise RuntimeError("gh api exploded")

    monkeypatch.setattr(b.subprocess, "run", failing_subprocess_run)

    # Must not raise despite prune failure.
    b.merge_catalog(meta_dir, "owner/whereabouts")

    assert any(cmd[:3] == ["gh", "release", "upload"] for cmd in commands)


def test_build_stamp_format():
    stamp = b.build_stamp()
    assert len(stamp) == 16
    assert stamp.endswith("Z")
    assert stamp[8] == "T"
