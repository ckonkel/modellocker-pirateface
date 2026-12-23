"""Unit tests for modellocker-pirateface sync, staging, filtering, and prune cleanup."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from seeder.config import Config, parse_locations
from seeder.sync import discover_candidates, load_state, stage_revision, sync_once

SHA1 = "a" * 40
SHA2 = "b" * 40


class FakeQbt:
    def __init__(self) -> None:
        self.torrents: dict[str, dict[str, Any]] = {}
        self.removed: list[tuple[list[str], bool]] = []

    def version(self) -> str:
        return "v5.0.0"

    def list_torrents(self) -> list[dict[str, Any]]:
        return list(self.torrents.values())

    def remove_torrents(self, hashes: list[str], *, delete_files: bool = False) -> None:
        self.removed.append((list(hashes), delete_files))
        for h in hashes:
            self.torrents.pop(h, None)


def _make_library(tmp_path: Path, models: list[dict[str, Any]]) -> Config:
    lib = tmp_path / "library"
    seeds = tmp_path / "pirateface-seeds"
    state = tmp_path / "state"
    (lib / "manifests").mkdir(parents=True)
    seeds.mkdir(parents=True)
    state.mkdir(parents=True)
    (lib / "manifests" / "library.json").write_text(json.dumps({"models": models}, indent=2), encoding="utf-8")
    return Config(
        library_dir=lib,
        seeds_dir=seeds,
        state_dir=state,
        qbt_url="http://qbittorrent:8080",
    )


def _write_revision(
    root: Path,
    rel_dir: str,
    files: dict[str, bytes],
    *,
    gated: bool = False,
    include_patterns: list[str] | None = None,
    license_text: str = "apache-2.0",
) -> list[dict[str, Any]]:
    rev_dir = root / rel_dir
    rev_dir.mkdir(parents=True, exist_ok=True)
    file_entries = []
    for rel, content in files.items():
        p = rev_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        os.chmod(p, 0o444)
        file_entries.append({"relpath": rel, "size": len(content), "sha256": "0" * 64})
    manifest = {
        "gated": gated,
        "include_patterns": include_patterns or [],
        "license": license_text,
        "files": file_entries,
    }
    (rev_dir / "modellocker-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return file_entries


def test_parse_locations() -> None:
    assert parse_locations("fast=/fast, cold=/cold/models , invalid") == {
        "fast": Path("/fast"),
        "cold": Path("/cold/models"),
    }


def test_discover_filters_sources_quarantine_gated_and_licenses(tmp_path: Path) -> None:
    lib = tmp_path / "library"
    good_files = _write_revision(lib, "models/llm/org__good/" + SHA1, {"model.gguf": b"weights", "README.md": b"hi"})
    gated_files = _write_revision(lib, "models/llm/org__gated/" + SHA1, {"model.gguf": b"secret"}, gated=True)
    quar_files = _write_revision(lib, "quarantine/llm/org__pickle/" + SHA1, {"model.bin": b"pkl"})
    civitai_files = _write_revision(lib, "models/image/civ/" + SHA1, {"ckpt.safetensors": b"img"})

    models = [
        {
            "source": "hf",
            "repo_id": "org/good",
            "license": "apache-2.0",
            "revisions": [
                {"revision": SHA1, "path": "models/llm/org__good/" + SHA1, "status": "present", "quarantined": 0, "files": good_files},
                {"revision": SHA2, "path": "models/llm/org__good/" + SHA2, "status": "deleted", "quarantined": 0, "files": good_files},
            ],
        },
        {
            "source": "hf",
            "repo_id": "org/gated",
            "license": "llama3",
            "revisions": [
                {"revision": SHA1, "path": "models/llm/org__gated/" + SHA1, "status": "present", "quarantined": 0, "files": gated_files},
            ],
        },
        {
            "source": "hf",
            "repo_id": "org/pickle",
            "license": "mit",
            "revisions": [
                {"revision": SHA1, "path": "quarantine/llm/org__pickle/" + SHA1, "status": "present", "quarantined": 1, "files": quar_files},
            ],
        },
        {
            "source": "civitai",
            "repo_id": "12345",
            "revisions": [
                {"revision": SHA1, "path": "models/image/civ/" + SHA1, "status": "present", "quarantined": 0, "files": civitai_files},
            ],
        },
    ]
    cfg = _make_library(tmp_path, models)
    cands = discover_candidates(cfg)
    assert [c.repo_id for c in cands] == ["org/good"]
    assert cands[0].revision == SHA1


def test_stage_revision_creates_zero_copy_hardlinks_without_manifest(tmp_path: Path) -> None:
    lib = tmp_path / "library"
    rel_dir = "models/llm/org__good/" + SHA1
    files = _write_revision(
        lib,
        rel_dir,
        {"weights/model-00001.safetensors": b"tensor-bytes", "config.json": b"{}"},
    )
    cfg = _make_library(
        tmp_path,
        [
            {
                "source": "hf",
                "repo_id": "org/good",
                "license": "mit",
                "revisions": [{"revision": SHA1, "path": rel_dir, "status": "present", "quarantined": 0, "files": files}],
            }
        ],
    )
    cand = discover_candidates(cfg)[0]
    staging = stage_revision(cand, cfg)

    staged_weight = staging / "weights" / "model-00001.safetensors"
    orig_weight = lib / rel_dir / "weights" / "model-00001.safetensors"
    assert staged_weight.is_file()
    assert not staged_weight.is_symlink()
    assert staged_weight.stat().st_ino == orig_weight.stat().st_ino
    assert not (staging / "modellocker-manifest.json").exists()


def test_sync_seeds_tracks_and_cleans_up_after_prune(tmp_path: Path) -> None:
    lib = tmp_path / "library"
    rel_dir = "models/llm/org__good/" + SHA1
    files = _write_revision(lib, rel_dir, {"model.gguf": b"gguf-bytes"})
    cfg = _make_library(
        tmp_path,
        [
            {
                "source": "hf",
                "repo_id": "org/good",
                "license": "mit",
                "revisions": [{"revision": SHA1, "path": rel_dir, "status": "present", "quarantined": 0, "files": files}],
            }
        ],
    )
    qbt = FakeQbt()
    # Unrelated torrent already in the user's existing qBittorrent must never be touched.
    qbt.torrents["unrelated123"] = {"hash": "unrelated123", "save_path": "/downloads/linux-isos"}

    pf_calls: list[list[str]] = []

    def fake_pf(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        pf_calls.append(cmd)
        staging = Path(cmd[3])
        # Simulate pf creating a symlink inside PIRATEFACE_SEEDS and adding a torrent to qBittorrent.
        seed_files = Path(env["PIRATEFACE_SEEDS"]) / "org--good" / "files"
        seed_files.mkdir(parents=True, exist_ok=True)
        (seed_files / "model.gguf").symlink_to(staging / "model.gguf")
        qbt.torrents["pfhash111"] = {"hash": "pfhash111", "save_path": str(seed_files)}
        return subprocess.CompletedProcess(cmd, 0, stdout="==> org/good is on Pirate Face.\n", stderr="")

    # First pass: seeds the model.
    s1 = sync_once(cfg, qbt, run_pf=fake_pf, lookup_listed=lambda _r: True, now_ts=1000.0)
    assert (s1.seeded, s1.skipped, s1.failed, s1.cleaned) == (1, 0, 0, 0)
    assert len(pf_calls) == 1
    assert "--revision" in pf_calls[0] and SHA1 in pf_calls[0]
    state = load_state(cfg.state_path)
    rev_key = next(iter(state["revisions"]))
    assert state["revisions"][rev_key]["torrent_hashes"] == ["pfhash111"]

    # Second pass: idempotent, does not re-run pf.
    s2 = sync_once(cfg, qbt, run_pf=fake_pf, lookup_listed=lambda _r: True, now_ts=1060.0)
    assert (s2.seeded, s2.skipped, s2.failed, s2.cleaned) == (0, 1, 0, 0)
    assert len(pf_calls) == 1

    # ModelLocker prunes/deletes the revision from library.json.
    (lib / "manifests" / "library.json").write_text(json.dumps({"models": []}), encoding="utf-8")
    s3 = sync_once(cfg, qbt, run_pf=fake_pf, lookup_listed=lambda _r: True, now_ts=1120.0)
    assert (s3.seeded, s3.skipped, s3.failed, s3.cleaned) == (0, 0, 0, 1)
    assert qbt.removed == [(["pfhash111"], False)]
    assert "pfhash111" not in qbt.torrents
    assert "unrelated123" in qbt.torrents
    assert not (cfg.staging_root / rev_key).exists()
    assert not (cfg.seeds_dir / "org--good" / "files" / "model.gguf").exists()
    assert load_state(cfg.state_path)["revisions"] == {}


def test_unlisted_model_skipped_when_submit_new_disabled(tmp_path: Path) -> None:
    lib = tmp_path / "library"
    rel_dir = "models/llm/org__new/" + SHA1
    files = _write_revision(lib, rel_dir, {"model.safetensors": b"bytes"})
    cfg = _make_library(
        tmp_path,
        [
            {
                "source": "hf",
                "repo_id": "org/new",
                "license": "mit",
                "revisions": [{"revision": SHA1, "path": rel_dir, "status": "present", "quarantined": 0, "files": files}],
            }
        ],
    )
    qbt = FakeQbt()
    called = False

    def fail_if_called(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    summary = sync_once(cfg, qbt, run_pf=fail_if_called, lookup_listed=lambda _r: False, now_ts=1000.0)
    assert not called
    assert (summary.seeded, summary.skipped, summary.failed) == (0, 1, 0)


def test_dry_run_makes_no_changes(tmp_path: Path) -> None:
    lib = tmp_path / "library"
    rel_dir = "models/llm/org__good/" + SHA1
    files = _write_revision(lib, rel_dir, {"model.gguf": b"bytes"})
    cfg = _make_library(
        tmp_path,
        [
            {
                "source": "hf",
                "repo_id": "org/good",
                "license": "mit",
                "revisions": [{"revision": SHA1, "path": rel_dir, "status": "present", "quarantined": 0, "files": files}],
            }
        ],
    )
    dry_cfg = Config(**{**cfg.__dict__, "dry_run": True})
    qbt = FakeQbt()
    called = False

    def fail_if_called(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    summary = sync_once(dry_cfg, qbt, run_pf=fail_if_called, lookup_listed=lambda _r: True, now_ts=1000.0)
    assert not called
    assert summary.seeded == 1
    assert not dry_cfg.staging_root.exists()
    assert not dry_cfg.state_path.exists()


def test_partial_download_not_submitted_as_new_repo(tmp_path: Path) -> None:
    lib = tmp_path / "library"
    rel_dir = "models/llm/org__partial/" + SHA1
    files = _write_revision(
        lib,
        rel_dir,
        {"model-Q4_K_M.gguf": b"quant"},
        include_patterns=["*Q4_K_M*"],
    )
    cfg = _make_library(
        tmp_path,
        [
            {
                "source": "hf",
                "repo_id": "org/partial",
                "license": "mit",
                "revisions": [{"revision": SHA1, "path": rel_dir, "status": "present", "quarantined": 0, "files": files}],
            }
        ],
    )
    submit_cfg = Config(**{**cfg.__dict__, "submit_new": True})
    qbt = FakeQbt()
    called = False

    def fail_if_called(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    summary = sync_once(submit_cfg, qbt, run_pf=fail_if_called, lookup_listed=lambda _r: False, now_ts=1000.0)
    assert not called
    assert (summary.seeded, summary.skipped) == (0, 1)


def test_prune_preserves_shared_per_file_torrent_hashes(tmp_path: Path) -> None:
    lib = tmp_path / "library"
    rel_a = "models/llm/org__a/" + SHA1
    rel_b = "models/llm/org__b/" + SHA2
    files_a = _write_revision(lib, rel_a, {"model.safetensors": b"a", "vocab.json": b"shared"})
    files_b = _write_revision(lib, rel_b, {"model.safetensors": b"b", "vocab.json": b"shared"})
    models = [
        {
            "source": "hf",
            "repo_id": "org/a",
            "license": "apache-2.0",
            "revisions": [{"revision": SHA1, "path": rel_a, "status": "present", "quarantined": 0, "files": files_a}],
        },
        {
            "source": "hf",
            "repo_id": "org/b",
            "license": "apache-2.0",
            "revisions": [{"revision": SHA2, "path": rel_b, "status": "present", "quarantined": 0, "files": files_b}],
        },
    ]
    cfg = _make_library(tmp_path, models)
    qbt = FakeQbt()

    def fake_pf(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        repo = cmd[2]
        seeds = Path(env["PIRATEFACE_SEEDS"])
        if repo == "org/a":
            qbt.torrents["hash_a"] = {"hash": "hash_a", "save_path": str(seeds / "org--a" / "files")}
            qbt.torrents["hash_shared_vocab"] = {"hash": "hash_shared_vocab", "save_path": str(seeds / "per-file" / "v")}
        else:
            qbt.torrents["hash_b"] = {"hash": "hash_b", "save_path": str(seeds / "org--b" / "files")}
            qbt.torrents["hash_shared_vocab"] = {"hash": "hash_shared_vocab", "save_path": str(seeds / "per-file" / "v")}
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    sync_once(cfg, qbt, run_pf=fake_pf, lookup_listed=lambda _r: True, now_ts=1000.0)
    # Manually simulate both revisions recording the shared per-file hash in state.json.
    state = load_state(cfg.state_path)
    for v in state["revisions"].values():
        if "hash_shared_vocab" not in v["torrent_hashes"]:
            v["torrent_hashes"].append("hash_shared_vocab")
    cfg.state_path.write_text(json.dumps(state), encoding="utf-8")

    # Remove org/a while org/b remains present.
    (lib / "manifests" / "library.json").write_text(json.dumps({"models": [models[1]]}), encoding="utf-8")
    sync_once(cfg, qbt, run_pf=fake_pf, lookup_listed=lambda _r: True, now_ts=1060.0)

    assert qbt.removed == [(["hash_a"], False)]
    assert "hash_a" not in qbt.torrents
    assert "hash_b" in qbt.torrents
    assert "hash_shared_vocab" in qbt.torrents


