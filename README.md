# modellocker-pirateface

Seed the open-weight Hugging Face models in your [ModelLocker](https://github.com/spoisseroux/modellocker) archive on [Pirate Face](https://pirateface.co) via [pirateface_cli](https://github.com/pirateface/pirateface_cli) (`pf`) and qBittorrent — with **zero duplicate disk space** and **no changes to ModelLocker**.

## How it works

1. Mounts ModelLocker's library folder **read-only** (`/library:ro`) and watches `/library/manifests/library.json`.
2. Filters to present, non-quarantined, non-gated Hugging Face revisions.
3. Creates a clean **hardlink** staging folder inside `SEEDS_DIR` containing only the model's files (excluding `modellocker-manifest.json`), using 0 extra bytes on disk.
4. Calls `pf seed <repo_id> <staging> --revision <sha> --yes`, which verifies the files against Pirate Face / Hugging Face hashes and adds them to qBittorrent (paused + 100% recheck before seeding, so files are never overwritten).
5. When ModelLocker deletes or prunes a revision, this seeder removes the managed torrent from qBittorrent and deletes its hardlinks so disk space is actually reclaimed.

---

## Do you need a VPN?

Pirate Face indexes **permissively licensed open-weight AI models** (MIT, Apache 2.0, etc.), so a VPN is **optional** — you are not sharing copyrighted media.

Still, many self-hosters prefer routing BitTorrent through a VPN (like **Gluetun**) to keep their home IP private from swarms or avoid ISP BitTorrent throttling.

> **Tip for seeding behind a VPN:** For peers behind NAT to download *from* you, choose a VPN provider that supports **port forwarding** (such as ProtonVPN, AirVPN, or Private Internet Access) and enable `VPN_PORT_FORWARDING=on` in `.env`. Without an open port, you can only upload to peers who have open ports themselves.

---

## Choose your setup (no duplicate containers)

One `compose.yaml` supports every combination via `COMPOSE_PROFILES` in `.env`:

| Your existing setup | Set in `.env` | Containers started |
|---|---|---|
| **Already running qBittorrent** (with or without your own VPN) | `COMPOSE_PROFILES=` *(empty)* | `seeder-pirateface` only |
| **Need qBittorrent, no VPN** | `COMPOSE_PROFILES=qbit` | `seeder-pirateface` + `qbittorrent-pirateface` |
| **Need qBittorrent + Gluetun VPN** | `COMPOSE_PROFILES=vpn` | `seeder-pirateface` + `gluetun-pirateface` + `qbittorrent-vpn-pirateface` |
| **Already running Gluetun**, want a separate qBittorrent behind it | Use `compose.existing-vpn.yaml` (see below) | `seeder-pirateface` + `qbittorrent-pirateface` (attached to your VPN) |

---

## Quick start

```sh
cp .env.example .env
# Edit .env with your paths, profile, and qBittorrent credentials
```

### Option A: Use your already-running qBittorrent (and existing VPN)

1. Add two bind mounts to your existing qBittorrent container using the **exact same container paths** as `seeder` (`/library:ro` and `SEEDS_CONTAINER_PATH`, default `/pirateface-seeds`):
   ```yaml
   # In your existing qBittorrent compose file:
   volumes:
     - /path/to/modellocker/library:/library:ro
     - /path/to/pirateface-seeds:/pirateface-seeds
   ```
   ModelLocker's library is mounted **read-only (`:ro`)** in both containers so neither `seeder` nor qBittorrent can ever modify your archived models. `pf` creates lightweight symlinks inside `/pirateface-seeds` pointing to `/library:ro` (0 extra disk space, works across any disks/filesystems).
2. In `.env`, leave `COMPOSE_PROFILES=` empty and set `QBT_URL` (e.g. `http://host.docker.internal:8080` or your qBittorrent container/LAN URL), `QBT_USER`, and `QBT_PASS`.
3. Start only the seeder:
   ```sh
   docker compose up -d --build
   ```

### Option B: Bundled qBittorrent (no VPN)

1. In `.env`, set `COMPOSE_PROFILES=qbit` and keep `QBT_URL=http://qbittorrent-pirateface:8080`.
2. Start the stack:
   ```sh
   docker compose up -d --build
   ```
3. On first start, grab the temporary qBittorrent WebUI password from logs:
   ```sh
   docker compose logs qbittorrent-pirateface | grep -i password
   ```
   Open `http://127.0.0.1:8080`, set a permanent password in **Options > Web UI**, put it in `QBT_PASS` in `.env`, and restart:
   ```sh
   docker compose up -d seeder-pirateface
   ```

### Option C: Bundled qBittorrent + Gluetun VPN

1. In `.env`, set `COMPOSE_PROFILES=vpn`, keep `QBT_URL=http://qbittorrent-pirateface:8080` (Gluetun registers the `qbittorrent-pirateface` network alias automatically), and fill in the Gluetun VPN variables (`VPN_SERVICE_PROVIDER`, WireGuard/OpenVPN credentials, etc. — see the [Gluetun wiki](https://github.com/qdm12/gluetun-wiki)).
2. Start the stack:
   ```sh
   docker compose up -d --build
   ```
3. Set your qBittorrent WebUI password at `http://127.0.0.1:8080` (temporary password is in `docker compose logs qbittorrent-vpn-pirateface`), add `QBT_PASS` to `.env`, and run `docker compose up -d seeder-pirateface`.

### Option D: Bundled qBittorrent behind an already-running VPN container

If you already run a Gluetun container in another Compose stack (say, named `gluetun`):

1. Make sure port `8080` is published on your existing `gluetun` container.
2. In `.env`, set `EXISTING_VPN_CONTAINER=gluetun` and point `QBT_URL` at it (for example `http://host.docker.internal:8080`).
3. Start with the override file:
   ```sh
   docker compose -f compose.yaml -f compose.existing-vpn.yaml --profile qbit up -d --build
   ```

---

## Dry run & manual one-shot sync

Preview what would be seeded or cleaned up without creating links or touching qBittorrent:

```sh
docker compose run --rm seeder-pirateface --once --dry-run
```

Run one real sync pass in the foreground with debug logs:

```sh
docker compose run --rm seeder-pirateface --once --log-level DEBUG
```

---

## Deploying with Komodo

A ready-to-use [Komodo](https://komo.do) Resource Sync stack template is included at
[`deploy/komodo/stack.toml`](deploy/komodo/stack.toml).

- Use **absolute host paths** for `MODELLOCKER_MODELS_DIR`, `SEEDS_DIR`, `STATE_DIR`, and `QBT_CONFIG_DIR` (Komodo runs Git-backed stacks from its own clone directory).
- Set `SEEDER_IMAGE=ghcr.io/ckonkel/modellocker-pirateface:latest` so Komodo pulls the prebuilt multi-arch image without building on the host.
- Set `COMPOSE_PROFILES` (`""`, `qbit`, or `vpn`) in the Stack Environment, and store `QBT_PASS` and `PIRATEFACE_KEY` as Komodo Secrets (`[[QBT_PASS]]`, `[[PIRATEFACE_KEY]]`).

---

## Configuration reference

| Variable | Default | Purpose |
|---|---|---|
| `COMPOSE_PROFILES` | *(empty)* | Empty = seeder only, `qbit` = add qBittorrent, `vpn` = add Gluetun + qBittorrent |
| `MODELLOCKER_MODELS_DIR` | `../modellocker/library` | Host path to ModelLocker's library (mounted `:ro`) |
| `SEEDS_DIR` | `./pirateface-seeds` | Host path for hardlinks & `.torrent` files (keep on same filesystem as library) |
| `SEEDS_CONTAINER_PATH` | `/pirateface-seeds` | Container path shared between `seeder` and qBittorrent |
| `MODELLOCKER_LOCATIONS` | *(empty)* | Extra ModelLocker locations (`fast=/fast,cold=/cold`); mount each `:ro` in `compose.yaml` |
| `QBT_URL`, `QBT_USER`, `QBT_PASS` | `http://qbittorrent:8080` | qBittorrent WebUI connection |
| `PIRATEFACE_KEY` | *(required)* | Your Pirate Face account key from `https://pirateface.co/settings` |
| `PF_SUBMIT_NEW` | `0` | `0` = only seed models already listed on Pirate Face; `1` = also build & submit unlisted complete revisions |
| `PF_PER_FILE` | `1` | Also join per-file swarms for shared files >= 1 MiB |
| `PF_HASHING_THREADS` | `1` | Parallel hashing threads when building torrents |
| `POLL_INTERVAL` | `30` | Seconds between checking `library.json` for changes |
| `RETRY_INTERVAL` | `3600` | Seconds before retrying a failed or not-yet-listed revision |
| `INCLUDE_REPOS` / `EXCLUDE_REPOS` | *(empty)* | Comma-separated repo globs (e.g. `Qwen/*,bartowski/*`) |
| `BLOCKED_LICENSES` | *(empty)* | Comma-separated license substrings to skip |
| `ALLOW_SYMLINK_STAGING` | `0` | Fallback to symlinks if `SEEDS_DIR` is on another filesystem (requires mounting `/library:ro` in qBittorrent too) |
| `DRY_RUN` | `0` | `1` = log planned actions without changing disk or qBittorrent |

---

## Important notes

- **Same filesystem for zero-copy hardlinks:** If `SEEDS_DIR` is on a different mount/disk than `MODELLOCKER_MODELS_DIR`, `os.link()` fails with `EXDEV`. Put `SEEDS_DIR` on the same disk/pool (for example, right beside ModelLocker's `library/` folder).
- **Partial downloads (single GGUF quants):** If you archived one quant from a multi-quant repo (using ModelLocker's file patterns), `pf` automatically matches the corresponding quant torrent when Pirate Face lists it. When `PF_SUBMIT_NEW=1`, partial revisions are skipped for *new* submissions so incomplete repos are never submitted.
- **Pruning:** Only torrents added under `SEEDS_DIR` and tracked in `state/state.json` are ever removed during cleanup. Other torrents in an existing qBittorrent instance are never touched.

## Development

```sh
pip install -e ".[test]"
pytest -q
ruff check .
```
