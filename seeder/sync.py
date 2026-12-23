"""Sync a ModelLocker library manifest to Pirate Face via pf + qBittorrent."""
from __future__ import annotations

import errno
import fnmatch
import json
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Config
from .qbt import QbtClient, QbtError

log = logging.getLogger("modellocker-pirateface")

COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
STAGING_DIRNAME = ".modellocker-staging"


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text.replace("/", "__")).strip("._") or "model"


@dataclass(frozen=True)
class Candidate:
    key: str
    repo_id: str
    revision: str
    rev_dir: Path
    license: str
    gated: bool
    include_patterns: list[str]
    files: list[str]


def _read_rev_manifest(rev_dir: Path) -> dict[str, Any]:
    path = rev_dir / "modellocker-manifest.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _matches_any(repo_id: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(repo_id, p) for p in patterns)


def discover_candidates(cfg: Config) -> list[Candidate]:
    """Read ModelLocker's library.json and return eligible present Hugging Face revisions."""
    if not cfg.manifest_path.is_file():
        log.warning("ModelLocker manifest not found yet at %s", cfg.manifest_path)
        return []
    try:
        manifest = json.loads(cfg.manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.error("Could not read %s: %s", cfg.manifest_path, exc)
        return []

    candidates: list[Candidate] = []
    for model in manifest.get("models") or []:
        if model.get("source") != "hf":
            continue
        repo_id = (model.get("repo_id") or "").strip()
        if not REPO_RE.fullmatch(repo_id):
            continue
        if cfg.include_repos and not _matches_any(repo_id, cfg.include_repos):
            continue
        if cfg.exclude_repos and _matches_any(repo_id, cfg.exclude_repos):
            continue

        model_license = (model.get("license") or "").strip()
        for rev in model.get("revisions") or []:
            if rev.get("status") != "present":
                continue
            if rev.get("quarantined"):
                continue
            revision = (rev.get("revision") or "").strip()
            if not COMMIT_RE.fullmatch(revision):
                log.debug("Skipping %s@%s: not a 40-char commit SHA", repo_id, revision)
                continue
            loc = (rev.get("location") or "").strip()
            loc_root = cfg.location_root(loc)
            if loc_root is None:
                log.warning(
                    "Skipping %s@%s: extra location %r is not mapped in MODELLOCKER_LOCATIONS",
                    repo_id,
                    revision[:12],
                    loc,
                )
                continue
            rel_path = (rev.get("path") or "").strip()
            if not rel_path:
                continue
            rev_dir = loc_root / rel_path
            if not rev_dir.is_dir():
                log.warning("Skipping %s@%s: folder %s does not exist", repo_id, revision[:12], rev_dir)
                continue

            rev_meta = _read_rev_manifest(rev_dir)
            gated = bool(rev_meta.get("gated", False))
            if gated:
                log.info("Skipping gated repo %s@%s", repo_id, revision[:12])
                continue

            lic = (rev.get("license") or model_license or rev_meta.get("license") or "").strip()
            if lic and cfg.blocked_licenses and any(b in lic.lower() for b in cfg.blocked_licenses):
                log.info("Skipping %s@%s: license %r is blocked", repo_id, revision[:12], lic)
                continue

            files = [f["relpath"] for f in (rev.get("files") or []) if f.get("relpath")]
            if not files:
                continue

            patterns = list(rev_meta.get("include_patterns") or [])
            key = f"{slug(repo_id)}__{revision[:12]}"
            candidates.append(
                Candidate(
                    key=key,
                    repo_id=repo_id,
                    revision=revision,
                    rev_dir=rev_dir,
                    license=lic,
                    gated=gated,
                    include_patterns=patterns,
                    files=files,
                )
            )
    return candidates


def stage_revision(cand: Candidate, cfg: Config) -> Path:
    """Create a clean zero-copy staging directory containing only the model's files (no modellocker-manifest.json)."""
    staging = cfg.staging_root / cand.key
    if cfg.dry_run:
        return staging

    staging.mkdir(parents=True, exist_ok=True)
    expected = set(cand.files)

    # Remove stale files if a previous partial staging left extras behind.
    for existing in list(staging.rglob("*")):
        if existing.is_file() or existing.is_symlink():
            rel = existing.relative_to(staging).as_posix()
            if rel not in expected:
                existing.unlink(missing_ok=True)

    for rel in cand.files:
        src = cand.rev_dir / rel
        if not src.is_file():
            raise FileNotFoundError(f"Missing archived file: {src}")
        dest = staging / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() or dest.is_symlink():
            try:
                if dest.stat().st_ino == src.stat().st_ino and dest.stat().st_dev == src.stat().st_dev:
                    continue
            except OSError:
                pass
            dest.unlink(missing_ok=True)
        try:
            os.link(src, dest)
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                if cfg.allow_symlink_staging:
                    dest.symlink_to(src)
                else:
                    raise RuntimeError(
                        f"Cannot hardlink {src} -> {dest} (different filesystems). "
                        "Place PIRATEFACE_SEEDS on the same volume/filesystem as ModelLocker's library "
                        "for zero-copy hardlinks, or set ALLOW_SYMLINK_STAGING=1 if both containers "
                        "also mount the library at the exact same path."
                    ) from exc
            else:
                raise
    return staging


def default_lookup_listed(repo_id: str) -> bool | None:
    """Return True if repo_id is listed on Pirate Face, False if not listed, None if unreachable/unknown."""
    try:
        from pirateface.client import api as pf_api  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        answer = pf_api.lookup_soft(repo_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("Pirate Face lookup failed for %s: %s", repo_id, exc)
        return None
    if answer is None:
        return None
    return not bool(getattr(answer, "not_listed", False))


def default_run_pf(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, env=env, text=True, capture_output=True, check=False)


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"revisions": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("revisions"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"revisions": {}}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def write_health(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        log.debug("Could not write health file %s: %s", path, exc)


def _prune_empty_dirs(root: Path) -> None:
    if not root.is_dir():
        return
    for dirpath, _dirs, _files in os.walk(root, topdown=False):
        p = Path(dirpath)
        if p == root:
            continue
        try:
            p.rmdir()
        except OSError:
            pass


def _remove_broken_symlinks_pointing_to(seeds_dir: Path, staging_dir: Path) -> int:
    """Remove symlinks under PIRATEFACE_SEEDS that pointed into a deleted staging directory."""
    removed = 0
    if not seeds_dir.is_dir():
        return 0
    prefix = str(staging_dir)
    for item in list(seeds_dir.rglob("*")):
        if STAGING_DIRNAME in item.parts:
            continue
        if item.is_symlink():
            try:
                target = os.readlink(item)
            except OSError:
                continue
            if target == prefix or target.startswith(prefix + os.sep):
                item.unlink(missing_ok=True)
                removed += 1
    _prune_empty_dirs(seeds_dir)
    return removed


def _pf_env(cfg: Config) -> dict[str, str]:
    env = dict(os.environ)
    env["PIRATEFACE_SEEDS"] = str(cfg.seeds_dir)
    env["QBT_URL"] = cfg.qbt_url
    if cfg.qbt_user:
        env["QBT_USER"] = cfg.qbt_user
    if cfg.qbt_pass:
        env["QBT_PASS"] = cfg.qbt_pass
    return env


def _build_pf_cmd(cfg: Config, cand: Candidate, staging: Path) -> list[str]:
    cmd = [
        cfg.pf_bin,
        "seed",
        cand.repo_id,
        str(staging),
        "--revision",
        cand.revision,
        "--hashing-threads",
        str(cfg.hashing_threads),
        "--yes",
    ]
    if not cfg.per_file:
        cmd.append("--no-per-file")
    return cmd


def _should_retry(entry: dict[str, Any], retry_interval: int, now_ts: float) -> bool:
    if entry.get("status") == "seeded":
        return False
    last_attempt = float(entry.get("last_attempt_ts") or 0.0)
    return (now_ts - last_attempt) >= retry_interval


def _torrents_under_path(torrents: list[dict[str, Any]], seeds_dir: Path) -> dict[str, dict[str, Any]]:
    prefix = str(seeds_dir).rstrip("/") + "/"
    out: dict[str, dict[str, Any]] = {}
    for t in torrents:
        h = (t.get("hash") or "").strip()
        save_path = (t.get("save_path") or t.get("content_path") or "").strip()
        if h and (save_path == str(seeds_dir) or save_path.startswith(prefix)):
            out[h] = t
    return out


@dataclass
class SyncSummary:
    seeded: int = 0
    skipped: int = 0
    failed: int = 0
    cleaned: int = 0


def sync_once(
    cfg: Config,
    qbt: QbtClient,
    *,
    run_pf: Callable[[list[str], dict[str, str]], subprocess.CompletedProcess[str]] = default_run_pf,
    lookup_listed: Callable[[str], bool | None] = default_lookup_listed,
    now_ts: float | None = None,
) -> SyncSummary:
    """Run one full reconciliation pass: seed new revisions and clean up pruned ones."""
    ts = time.time() if now_ts is None else now_ts
    summary = SyncSummary()
    state = load_state(cfg.state_path)
    revs_state: dict[str, dict[str, Any]] = state.setdefault("revisions", {})

    qbt_ver = qbt.version()
    log.debug("Connected to qBittorrent %s at %s", qbt_ver, cfg.qbt_url)

    candidates = discover_candidates(cfg)
    active_keys = {c.key for c in candidates}

    # 1. Clean up revisions that were pruned or deleted in ModelLocker.
    for key in list(revs_state.keys()):
        if key in active_keys:
            continue
        entry = revs_state[key]
        other_hashes = {
            h
            for other_key, other_entry in revs_state.items()
            if other_key != key and other_key in active_keys
            for h in (other_entry.get("torrent_hashes") or [])
        }
        hashes = [h for h in (entry.get("torrent_hashes") or []) if h not in other_hashes]
        staging_dir = Path(entry["staging_dir"]) if entry.get("staging_dir") else None
        rev_dir = Path(entry["rev_dir"]) if entry.get("rev_dir") else None
        log.info("Cleaning up removed revision %s (%d tracked torrent(s))", key, len(hashes))
        if not cfg.dry_run:
            if hashes:
                try:
                    qbt.remove_torrents(hashes, delete_files=False)
                except QbtError as exc:
                    log.warning("Could not remove torrent(s) %s from qBittorrent: %s", hashes, exc)
            if staging_dir is not None and staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            for target_dir in (staging_dir, rev_dir):
                if target_dir is not None:
                    _remove_broken_symlinks_pointing_to(cfg.seeds_dir, target_dir)
            del revs_state[key]
            save_state(cfg.state_path, state)
        summary.cleaned += 1

    # 2. Seed new (or due-for-retry) revisions.
    for cand in candidates:
        existing = revs_state.get(cand.key)
        if existing and not _should_retry(existing, cfg.retry_interval, ts):
            summary.skipped += 1
            continue

        listed = lookup_listed(cand.repo_id)
        if listed is False:
            if not cfg.submit_new:
                log.info(
                    "Skipping %s@%s: not yet listed on Pirate Face (set PF_SUBMIT_NEW=1 to submit new models)",
                    cand.repo_id,
                    cand.revision[:12],
                )
                revs_state[cand.key] = {
                    "repo_id": cand.repo_id,
                    "revision": cand.revision,
                    "status": "not_listed",
                    "staging_dir": str(cfg.staging_root / cand.key),
                    "torrent_hashes": [],
                    "last_attempt_ts": ts,
                    "updated_at": utc_now(),
                }
                if not cfg.dry_run:
                    save_state(cfg.state_path, state)
                summary.skipped += 1
                continue
            if cand.include_patterns:
                log.info(
                    "Skipping submit of %s@%s: partial download (include_patterns=%s)",
                    cand.repo_id,
                    cand.revision[:12],
                    cand.include_patterns,
                )
                revs_state[cand.key] = {
                    "repo_id": cand.repo_id,
                    "revision": cand.revision,
                    "status": "skipped_partial",
                    "staging_dir": str(cfg.staging_root / cand.key),
                    "torrent_hashes": [],
                    "last_attempt_ts": ts,
                    "updated_at": utc_now(),
                }
                if not cfg.dry_run:
                    save_state(cfg.state_path, state)
                summary.skipped += 1
                continue

        if cfg.dry_run:
            log.info("[dry-run] Would seed %s@%s (%d files)", cand.repo_id, cand.revision[:12], len(cand.files))
            summary.seeded += 1
            continue

        staging: Path | None = None
        try:
            # Already-listed models: pf's link_existing() only symlinks files named in the .torrent
            # (ignoring modellocker-manifest.json), so we can pass cand.rev_dir directly — no hardlinks
            # needed and no cross-mount EXDEV issues.
            # New unlisted submissions: pf's stage() walks the whole folder and rejects external symlinks,
            # so we build a clean hardlink staging directory without modellocker-manifest.json.
            if listed is False:
                staging = stage_revision(cand, cfg)
                seed_src = staging
            else:
                seed_src = cand.rev_dir

            before = set(_torrents_under_path(qbt.list_torrents(), cfg.seeds_dir))
            cmd = _build_pf_cmd(cfg, cand, seed_src)
            log.info("Running: %s", " ".join(cmd))
            proc = run_pf(cmd, _pf_env(cfg))
            output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            after = set(_torrents_under_path(qbt.list_torrents(), cfg.seeds_dir))
            added_hashes = sorted(after - before)

            already_present = "already" in output.lower() and proc.returncode != 0
            if proc.returncode == 0 or already_present:
                prev_hashes = list((existing or {}).get("torrent_hashes") or [])
                all_hashes = sorted(set(prev_hashes) | set(added_hashes))
                revs_state[cand.key] = {
                    "repo_id": cand.repo_id,
                    "revision": cand.revision,
                    "status": "seeded",
                    "rev_dir": str(cand.rev_dir),
                    "staging_dir": str(staging) if staging else "",
                    "torrent_hashes": all_hashes,
                    "last_attempt_ts": ts,
                    "updated_at": utc_now(),
                }
                save_state(cfg.state_path, state)
                log.info(
                    "Seeded %s@%s (%d new torrent(s) tracked)",
                    cand.repo_id,
                    cand.revision[:12],
                    len(added_hashes),
                )
                summary.seeded += 1
            else:
                detail = output.strip().splitlines()[-1] if output.strip() else f"exit code {proc.returncode}"
                log.warning("pf seed failed for %s@%s: %s", cand.repo_id, cand.revision[:12], detail)
                if not added_hashes and staging is not None and staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
                revs_state[cand.key] = {
                    "repo_id": cand.repo_id,
                    "revision": cand.revision,
                    "status": "error",
                    "error": detail[:500],
                    "rev_dir": str(cand.rev_dir),
                    "staging_dir": str(staging) if staging else "",
                    "torrent_hashes": added_hashes,
                    "last_attempt_ts": ts,
                    "updated_at": utc_now(),
                }
                save_state(cfg.state_path, state)
                summary.failed += 1
        except Exception as exc:  # noqa: BLE001
            log.error("Error processing %s@%s: %s", cand.repo_id, cand.revision[:12], exc)
            revs_state[cand.key] = {
                "repo_id": cand.repo_id,
                "revision": cand.revision,
                "status": "error",
                "error": str(exc)[:500],
                "rev_dir": str(cand.rev_dir),
                "staging_dir": str(staging) if staging else "",
                "torrent_hashes": list((existing or {}).get("torrent_hashes") or []),
                "last_attempt_ts": ts,
                "updated_at": utc_now(),
            }
            save_state(cfg.state_path, state)
            summary.failed += 1

    write_health(
        cfg.health_path,
        {
            "ok": True,
            "updated_at": utc_now(),
            "updated_ts": ts,
            "qbt_version": qbt_ver,
            "seeded_revisions": sum(1 for v in revs_state.values() if v.get("status") == "seeded"),
            "last_summary": {
                "seeded": summary.seeded,
                "skipped": summary.skipped,
                "failed": summary.failed,
                "cleaned": summary.cleaned,
            },
        },
    )
    return summary
