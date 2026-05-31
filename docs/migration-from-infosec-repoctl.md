# Migration notes from the original infosec repoctl

This standalone `repoctl` project was extracted from the original implementation in `/home/adrian/projects/infosec-program/tools/repoctl/`, which served as the source and reference implementation for the initial boilerplate. The original repository is not imported at runtime and is not required to use this package.

The goal of the extraction was to keep the deterministic repository indexing engine while removing assumptions that only make sense for one security-program repository. The generic baseline should work for arbitrary documentation and source repositories without requiring policy, control, risk, or remediation vocabulary.

## Retained generic capabilities

The standalone base keeps the parts that are broadly useful across repositories:

- deterministic filesystem scanning and file metadata capture;
- Markdown parsing for documents, headings, links, and chunks;
- configurable classification rules from `index/config/rules.yaml`;
- opt-in structured extraction from Markdown tables and sections;
- generic record items with configurable item kinds;
- relationship records for links, mentions, parent documents, and curated knowledge;
- SQLite catalog generation with full-text search;
- query commands such as `find`, `search`, `show`, `related`, `backlinks`, and `list`;
- diagnostics for stale generated output, broken links, orphan documents, duplicate titles, unresolved item mentions, alias collisions, parse errors, and due items;
- review-gated knowledge overlay files for accepted, suggested, and rejected assertions;
- conservative generic enrichment suggestions that remain untrusted until accepted.

## Removed domain-specific capabilities

The following capabilities were intentionally left out of the generic base because they encode security-program semantics or repository-specific layout assumptions:

- policy register mismatch reports;
- policy snapshot filename parsing and snapshot-to-register mapping;
- dedicated policy approval record extraction;
- control, risk, remediation, exception, and policy-specific item kind assumptions;
- control catalog naming aliases that existed only for the security domain;
- security-specific relationship names such as policy/control/risk support or mitigation relations;
- policy-specific SQLite views and generated summary sections;
- doctor checks and reports tied to policy snapshots, policy freshness, or security-program approval workflows;
- default config paths for security-program folders.

These removals keep the boilerplate predictable for new repositories. A generic repo should not receive warnings about missing policy snapshots, infer control or risk relationships from arbitrary IDs, or need to understand security-program status semantics before it can index Markdown files.

## Why the base is generic

The standalone package treats repository content as generic documents, items, and relationships. Domain meaning belongs in repository-owned configuration or future extensions, not in the base engine. This keeps:

- installation simple;
- templates safe for arbitrary projects;
- generated outputs reproducible;
- source documents canonical;
- domain-specific behavior explicit and opt-in.

## Future extension path

Security-program behavior can return later as an optional profile or plugin without blocking the generic baseline. A future package could be named, for example, `repoctl-profile-infosec` and provide:

- profile-specific config templates for policy, control, risk, remediation, and evidence repositories;
- profile-provided extractors for policy registers, approval metadata, snapshots, or control catalogs;
- profile-provided relationship derivation rules and relation names;
- profile-provided SQLite views or reports;
- profile-provided doctor checks for policy freshness, register/snapshot consistency, approval state, and other security-program workflows;
- migration helpers for repositories that previously used the original implementation.

Such a profile should remain optional. The base `repoctl` package should continue to index and query arbitrary repositories without importing or depending on the original infosec repository.
