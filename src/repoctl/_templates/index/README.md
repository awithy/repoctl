# repoctl index

This directory holds tracked `repoctl` configuration, schemas, and review-gated knowledge overlay files for this repository.

## Tracked scaffold

Commit these files when you want collaborators to use the same indexing behavior:

- `index/README.md`
- `index/config/`
- `index/schema/`
- `index/knowledge/`

## Generated output

The following directories are rebuildable runtime output and should normally stay out of Git:

- `index/generated/`
- `index/reports/`

Run `repoctl index build` to regenerate runtime output.
