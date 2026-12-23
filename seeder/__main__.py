"""CLI entry point for modellocker-pirateface."""
from __future__ import annotations

import argparse
import dataclasses
import logging
import signal
import sys
import time
from pathlib import Path

from .config import Config
from .qbt import QbtClient, QbtError
from .sync import sync_once, utc_now, write_health

log = logging.getLogger("modellocker-pirateface")


def _manifest_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="modellocker-pirateface",
        description="Watch a ModelLocker library manifest and seed eligible Hugging Face models on Pirate Face.",
    )
    parser.add_argument("--once", action="store_true", help="Run a single sync pass and exit")
    parser.add_argument("--dry-run", action="store_true", help="Preview actions without creating links or adding torrents")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    cfg = Config.from_env()
    if args.dry_run:
        cfg = dataclasses.replace(cfg, dry_run=True)

    qbt = QbtClient(cfg.qbt_url, cfg.qbt_user, cfg.qbt_pass)

    if args.once:
        try:
            summary = sync_once(cfg, qbt)
            log.info(
                "Sync complete: seeded=%d skipped=%d failed=%d cleaned=%d",
                summary.seeded,
                summary.skipped,
                summary.failed,
                summary.cleaned,
            )
            return 0 if summary.failed == 0 else 1
        except QbtError as exc:
            log.error("%s", exc)
            return 2

    stopping = False

    def _stop(_sig, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    log.info(
        "Watching %s (seeds=%s, qbt=%s, submit_new=%s, poll=%ds)",
        cfg.manifest_path,
        cfg.seeds_dir,
        cfg.qbt_url,
        cfg.submit_new,
        cfg.poll_interval,
    )

    last_mtime = -1.0
    last_full_sync = 0.0
    while not stopping:
        now = time.time()
        mtime = _manifest_mtime(cfg.manifest_path)
        due_for_retry = (now - last_full_sync) >= cfg.retry_interval
        if mtime != last_mtime or due_for_retry:
            try:
                summary = sync_once(cfg, qbt)
                last_mtime = mtime
                last_full_sync = now
                if summary.seeded or summary.cleaned or summary.failed:
                    log.info(
                        "Sync pass: seeded=%d skipped=%d failed=%d cleaned=%d",
                        summary.seeded,
                        summary.skipped,
                        summary.failed,
                        summary.cleaned,
                    )
            except QbtError as exc:
                log.warning("Waiting for qBittorrent (%s); retrying in %ds", exc, cfg.poll_interval)
                write_health(cfg.health_path, {"ok": False, "updated_at": utc_now(), "updated_ts": now, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                log.exception("Unexpected error during sync pass: %s", exc)
                write_health(cfg.health_path, {"ok": False, "updated_at": utc_now(), "updated_ts": now, "error": str(exc)})
        else:
            # Refresh health heartbeat while idle so Docker healthcheck stays green.
            try:
                qbt.version()
                write_health(cfg.health_path, {"ok": True, "updated_at": utc_now(), "updated_ts": now, "idle": True})
            except QbtError as exc:
                log.warning("qBittorrent heartbeat failed: %s", exc)
                write_health(cfg.health_path, {"ok": False, "updated_at": utc_now(), "updated_ts": now, "error": str(exc)})

        deadline = time.time() + cfg.poll_interval
        while not stopping and time.time() < deadline:
            time.sleep(min(1.0, max(0.1, deadline - time.time())))

    log.info("Shutting down cleanly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
