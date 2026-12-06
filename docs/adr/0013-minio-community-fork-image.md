# ADR-0013 — Run MinIO from its community-maintained fork image

- **Status**: Accepted
- **Date**: 2026-12-06

## Context

ADR-0003 chose MinIO as the S3-compatible object storage of the lakehouse. Since then the MinIO project stopped publishing community binaries and images (October 2025), put its open source repository in maintenance mode, then archived it. The `minio/minio` and `minio/mc` repositories are gone from Docker Hub, so the stack cannot pin an official MinIO image any more.

The storage only has to speak the S3 API: Spark (Iceberg `S3FileIO`) and Trino (native S3 file system) are its only clients, with path-style URLs and static keys. The local stack runs on machines with little memory.

## Decision

- Run the `pgsty/silo` image (with `pgsty/mc` for the bucket setup), the community-maintained fork of MinIO, pinned to an exact release tag.
- It is a drop-in replacement: same S3 API, same `MINIO_*` settings, same console and `mc` client. The compose service keeps the name `minio`, and ADR-0003 is unchanged in substance.
- Clients depend only on the S3 API (endpoint, path-style access, keys), never on MinIO-specific APIs, so the storage can be swapped without touching Spark, Trino or the data.

## Alternatives considered

- **Last official MinIO image**: no longer downloadable from Docker Hub, and frozen without security fixes.
- **Chainguard MinIO image**: maintained, but the free tier only offers the `latest` tag, which the version policy forbids (images are pinned to an exact tag).
- **Garage**: actively maintained and very light (Rust), but no web console, keys managed through its own CLI, and a new product to document in place of MinIO.
- **SeaweedFS or RustFS**: S3-compatible, but heavier (SeaweedFS) or young (RustFS), and either would mean replacing MinIO rather than keeping it.

## Consequences

- No change for the clients, the buckets or the architecture: only the image source.
- The fork is maintained by a small team: its releases must be watched, and a switch to Garage or SeaweedFS stays possible because only the S3 API is used.
- The stack pins `pgsty/silo` and `pgsty/mc` to the same release; both are updated together.
