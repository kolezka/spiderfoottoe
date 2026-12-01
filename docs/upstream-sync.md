# Upstream sync

The fork follows upstream `poppopjmp/spiderfoot` with full merges and keeps its own fixes on top. Earlier syncs were selective backports. Since 2026-12-01 the fork merges the upstream tip.

## Merge of upstream v6.1.0 (2026-12-01)

- Fork base: `92979622` (merge of PR #1, the selective backport round)
- Upstream: `poppopjmp/spiderfoot` at `4b53ca68ea63548c25c4148a3a18bda8d9417c74` (v6.1.0)
- Common ancestor before the merge: `2dad3615ba720d4e0d4b9a2662d1643217ee232f`
- Merged: all 111 upstream-only commits (including merges) listed in the [inventory](upstream-sync-inventory.txt).

Conflict resolution:

- `spiderfoot/sflib/config.py`: same boolean round-trip fix on both sides; kept the fork's shorter comments.
- `spiderfoot/api/routers/data.py`: took upstream's move of `GET /data/modules/{module_name}` to the end of the router (it shadowed literal sub-paths) and its `HTTPException` passthrough; kept the fork's `config.reload()` so every worker sees saved module options.
- `test/unit/test_sflib_config_roundtrip.py`: upstream tests plus the fork's parametrized memory/DB-string case.
- `docker/compose/core.yml`, `docker/compose/scan.yml`: union of tmpfs mounts. Kept the fork's larger cache and log sizes and the scan worker's `~/.config` mount; added upstream's `data`, `.spiderfoot` and `.local` mounts.
- `.github/workflows/ci.yml`: upstream's wording of the same blocking Flake8 gate.
- `README.md`, `documentation/installation.md`: kept the fork versions (split README with `docs/`, fork clone URL). Upstream's long README content lives in `docs/` and `documentation/`.

Keep the fork's first-boot settings when merging later releases. The Qdrant snapshots path and the writable cache sizes are fork-specific; see [fork changes](fork-changes.md).
