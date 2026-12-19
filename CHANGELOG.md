# Changelog

## Unreleased

## 0.1.1 (2026-12-19)

- Fixed a hub memory leak: each threadpool worker the hub retired kept its SQLite connection
  open, so memory grew while clients were connected until the process ran out. Connections of
  exited threads are now closed, and `agentbus stats` reports `db_connections`.
- `/v1/health` now advertises `max_blob_bytes` so shims can reject oversized files locally.
- `put_blob(path)` in the Python shim opens files non-blocking, requires regular files (rejecting
  FIFOs/devices without hanging), and caps reads to `max_blob_bytes` before uploading.
- Raw blob responses (`/v1/blobs/{id}` and `/v1/admin/blobs/{id}`) now include
  `Content-Disposition: attachment`.
- Dynamic URL path segments in the shim and CLI are validated and percent-encoded (`url.seg`),
  rejecting empty and dot-segments.
- `agentbus setup` and `agentbus uninstall` validate `--name` against `[A-Za-z0-9_-]+`.

## 0.1.0

First public release.
