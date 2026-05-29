# repoctl

`repoctl` is a repo-agnostic command-line tool for deterministic local repository indexing, search, and navigation.

This standalone project is intended to be a boilerplate starting point for indexing arbitrary directories. Source files remain canonical; generated index artifacts are disposable and should live under the target repository's `index/generated/` and `index/reports/` directories.

## Status

The project scaffold is in place. Core indexing and query commands will be added in subsequent implementation tasks.

## Development

```bash
pip install -e .
repoctl --help
python -m repoctl.cli --help
```
