"""Configuration loaded from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, val)


def _env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def parse_locations(raw: str) -> dict[str, Path]:
    """Parse MODELLOCKER_LOCATIONS format: 'fast=/fast,cold=/cold'."""
    out: dict[str, Path] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry or "=" not in entry:
            continue
        name, path = entry.split("=", 1)
        name, path = name.strip(), path.strip()
        if name and path:
            out[name] = Path(path)
    return out


@dataclass(frozen=True)
class Config:
    library_dir: Path
    seeds_dir: Path
    state_dir: Path
    extra_locations: dict[str, Path] = field(default_factory=dict)

    qbt_url: str = "http://qbittorrent-pirateface:8080"
    qbt_user: str = ""
    qbt_pass: str = ""

    poll_interval: int = 30
    retry_interval: int = 3600

    submit_new: bool = False
    per_file: bool = True
    hashing_threads: int = 1
    allow_symlink_staging: bool = False
    dry_run: bool = False
    pf_bin: str = "pf"

    include_repos: list[str] = field(default_factory=list)
    exclude_repos: list[str] = field(default_factory=list)
    blocked_licenses: list[str] = field(default_factory=list)

    @property
    def manifest_path(self) -> Path:
        return self.library_dir / "manifests" / "library.json"

    @property
    def staging_root(self) -> Path:
        return self.seeds_dir / ".modellocker-staging"

    @property
    def state_path(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def health_path(self) -> Path:
        return self.state_dir / "health.json"

    def location_root(self, location: str) -> Path | None:
        if not location or location == "main":
            return self.library_dir
        return self.extra_locations.get(location)

    @classmethod
    def from_env(cls) -> Config:
        library_dir = Path(os.environ.get("MODELLOCKER_LIBRARY_DIR", "/library"))
        seeds_dir = Path(os.environ.get("PIRATEFACE_SEEDS", "/pirateface-seeds"))
        state_dir = Path(os.environ.get("SEEDER_STATE_DIR", "/state"))
        return cls(
            library_dir=library_dir,
            seeds_dir=seeds_dir,
            state_dir=state_dir,
            extra_locations=parse_locations(os.environ.get("MODELLOCKER_LOCATIONS", "")),
            qbt_url=os.environ.get("QBT_URL", "http://qbittorrent-pirateface:8080").rstrip("/"),
            qbt_user=os.environ.get("QBT_USER", ""),
            qbt_pass=os.environ.get("QBT_PASS", ""),
            poll_interval=_env_int("POLL_INTERVAL", 30, minimum=5),
            retry_interval=_env_int("RETRY_INTERVAL", 3600, minimum=60),
            submit_new=_env_bool("PF_SUBMIT_NEW", False),
            per_file=_env_bool("PF_PER_FILE", True),
            hashing_threads=_env_int("PF_HASHING_THREADS", 1, minimum=1),
            allow_symlink_staging=_env_bool("ALLOW_SYMLINK_STAGING", False),
            dry_run=_env_bool("DRY_RUN", False),
            pf_bin=os.environ.get("PF_BIN", "pf"),
            include_repos=_env_list("INCLUDE_REPOS"),
            exclude_repos=_env_list("EXCLUDE_REPOS"),
            blocked_licenses=[x.lower() for x in _env_list("BLOCKED_LICENSES")],
        )
