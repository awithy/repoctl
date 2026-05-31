# Plan: Extract repo-agnostic repoctl boilerplate

## Purpose

Create a standalone, repo-agnostic `repoctl` project in `/home/adrian/projects/repoctl` that can be used as a boilerplate starting point for indexing and querying any directory.

The existing implementation in `/home/adrian/projects/infosec-program/tools/repoctl/` is the reference implementation, but this plan intentionally treats it as **read-only**. Do not modify any file under `/home/adrian/projects/infosec-program` while executing this plan.

## Guiding principles

- Preserve the strongest parts of the current implementation: deterministic indexing, Markdown parsing, chunking, SQLite catalog, FTS search, graph navigation, diagnostics, and review-gated knowledge overlay.
- Remove or externalize security-program-specific concepts: policies, controls, risks, exceptions, remediation, policy snapshots, policy registers, and Hyperport-specific paths.
- Make the base useful for arbitrary repos with minimal assumptions.
- Keep project-local generated outputs disposable and durable overlays/config tracked.
- Favor simple config-driven extension before introducing a plugin system.

## Target repository shape

```text
/home/adrian/projects/repoctl/
  README.md
  pyproject.toml
  .gitignore
  agent-plans/
    plan.md
  src/
    repoctl/
      __init__.py
      cli.py
      config.py
      scanner.py
      markdown.py
      chunker.py
      linker.py
      catalog.py
      query.py
      knowledge.py
      extractors.py
      doctor.py
      models.py
      storage.py
      util.py
  templates/
    index/
      README.md
      config/
        rules.yaml
        aliases.json
        overrides.jsonl
        ignore-globs.txt
      knowledge/
        curated.jsonl
        ai-suggestions.jsonl
        rejected.jsonl
      schema/
        files.schema.json
        documents.schema.json
        headings.schema.json
        links.schema.json
        chunks.schema.json
        relationships.schema.json
        record-items.schema.json
        knowledge.schema.json
  tests/
    __init__.py
    helpers.py
    test_cli_e2e.py
    test_markdown_unit.py
    test_extractors_unit.py
    test_knowledge_unit.py
```

---

## Task 1: Scaffold the standalone Python project - DONE

### Goal

Create an installable Python package in this repository with a clean `repoctl` import path and CLI entrypoint.

### Requirements

- Use `src/repoctl` package layout.
- Package name should be `repoctl`.
- Console script should expose `repoctl`.
- Keep dependencies minimal.
- Do not depend on `tools.repoctl` or any path inside the infosec repo.

### Steps

1. Create `pyproject.toml` with:
   - `setuptools` build backend
   - project metadata
   - Python `>=3.10`
   - dependencies: `PyYAML`, `typer`
   - optional dev dependencies: `pytest`
   - script: `repoctl = "repoctl.cli:app"`
2. Create package directory `src/repoctl/`.
3. Create empty or minimal `__init__.py` with `__version__`.
4. Create initial `README.md` explaining the generic purpose.
5. Create `.gitignore` for Python caches, virtualenvs, build output, and generated index output.
6. Create `tests/` package scaffolding.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/pyproject.toml`
- `/home/adrian/projects/infosec-program/tools/repoctl/__init__.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/cli.py`

### Constraints

- Do not modify `/home/adrian/projects/infosec-program`.
- Do not preserve the `tools.repoctl` import path in the new project.
- Avoid adding heavyweight dependencies.

### Acceptance criteria

- `python -m repoctl.cli --help` works from an editable install or with `PYTHONPATH=src`.
- `pip install -e .` succeeds.
- `repoctl --help` resolves to the new package entrypoint.
- No imports reference `tools.repoctl`.

---

## Task 2: Copy and rewrite generic core modules - DONE

### Goal

Bring over the reusable engine from the infosec implementation and rewrite imports/package names for standalone use.

### Requirements

- Copy only source code into this repo.
- Change all imports from `tools.repoctl.*` to `repoctl.*`.
- Exclude `__pycache__` and generated outputs.
- Preserve deterministic behavior where possible.

### Steps

1. Copy these read-only reference modules into `src/repoctl/`:
   - `models.py`
   - `util.py`
   - `storage.py`
   - `config.py`
   - `scanner.py`
   - `markdown.py`
   - `chunker.py`
   - `linker.py`
   - `catalog.py`
   - `query.py`
   - `knowledge.py`
   - `doctor.py`
   - `extractors.py`
   - `cli.py`
2. Rewrite imports to `repoctl.*`.
3. Run a grep for `tools.repoctl` and remove all matches.
4. Run basic import checks.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/tools/repoctl/*.py`

### Constraints

- This task is a mechanical starting point only; later tasks remove domain-specific logic.
- Do not copy pycache files.
- Do not copy infosec generated index files into this repo.

### Acceptance criteria

- `python -m compileall src/repoctl` succeeds.
- `grep -R "tools.repoctl" src tests` returns no matches.
- `python -c "import repoctl; import repoctl.cli"` succeeds with `PYTHONPATH=src`.

---

## Task 3: Add `repoctl init` and generic templates - DONE

### Goal

Make the standalone tool usable in any directory by creating a minimal `index/` scaffold on demand.

### Requirements

- Add a top-level `repoctl init` command.
- `repoctl init` should create tracked config/schema/knowledge scaffold files.
- It must not create generated runtime outputs except directories if needed.
- It should be safe by default and avoid overwriting existing files unless explicitly requested.

### Steps

1. Create `templates/index/` in this repo.
2. Add generic config files:
   - `templates/index/config/rules.yaml`
   - `templates/index/config/aliases.json`
   - `templates/index/config/overrides.jsonl`
   - `templates/index/config/ignore-globs.txt`
3. Add generic knowledge files:
   - `curated.jsonl`
   - `ai-suggestions.jsonl`
   - `rejected.jsonl`
4. Add generic schema files under `templates/index/schema/`.
5. Implement `repoctl init` in `cli.py`.
6. Support options:
   - `--force` to overwrite existing scaffold files
   - `--dry-run` to show what would be created
7. Ensure `repoctl index build` gives a clear error when `index/config/rules.yaml` is missing and suggests running `repoctl init`.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/index/README.md`
- `/home/adrian/projects/infosec-program/index/config/rules.yaml`
- `/home/adrian/projects/infosec-program/index/schema/*.schema.json`
- `/home/adrian/projects/infosec-program/index/knowledge/*.jsonl`
- `/home/adrian/projects/infosec-program/tools/repoctl/config.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/storage.py`

### Constraints

- Default templates must be repo-agnostic.
- Do not include Hyperport, infosec, policy, risk, control, evidence, or program-specific paths in default templates.
- Existing files should not be overwritten unless `--force` is passed.

### Acceptance criteria

- In an empty temp directory, `repoctl init` creates a valid `index/` scaffold.
- Running `repoctl init` twice without `--force` is safe and reports existing files.
- `repoctl index build` works after `repoctl init` in a small generic Markdown repo.
- `repoctl init --dry-run` does not write files.

---

## Task 4: Replace infosec-specific default configuration with generic defaults - DONE

### Goal

Ensure the base boilerplate makes no assumptions about repository domain, folder layout, or security-program semantics.

### Requirements

- Default classification should treat Markdown files as generic documents.
- Common binary/data files should default to metadata-only.
- Common noise directories should be excluded.
- `special_extractors` should be empty by default.

### Steps

1. Define generic `rules.yaml` roughly as:

   ```yaml
   version: 1

   exclude:
     - .git/**
     - .venv/**
     - venv/**
     - node_modules/**
     - __pycache__/**
     - index/generated/**
     - index/reports/**

   metadata_only:
     - "**/*.pdf"
     - "**/*.docx"
     - "**/*.png"
     - "**/*.jpg"
     - "**/*.jpeg"
     - "**/*.gif"
     - "**/*.webp"
     - "**/*.csv"
     - "**/*.json"
     - "**/*.sqlite"

   classification_rules:
     - path_glob: "**/*.md"
       doc_type: markdown_document
       domain: repo
       canonical: true
       status: active
       source_kind: markdown

   canonicality_rules: []
   status_rules: []
   special_extractors: []
   ```
2. Adjust config validation to accept arbitrary `doc_type` and `domain` strings.
3. Ensure `source_kind`, `status`, and `index_mode` remain stable enums unless later made configurable.
4. Confirm default templates are sufficient for an arbitrary docs folder.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/index/config/rules.yaml`
- `/home/adrian/projects/infosec-program/tools/repoctl/config.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/classifier.py`

### Constraints

- Do not include infosec-specific path rules.
- Do not require users to edit source Markdown.
- Keep first-match-wins semantics for classification rules.

### Acceptance criteria

- A repo with only `README.md` can be initialized, indexed, searched, and shown.
- `repoctl list --entity document` returns generic documents with `doc_type=markdown_document` and `domain=repo`.
- No default config contains `program/`, `policies/`, `risks/`, `controls/`, `evidence/`, or Hyperport-specific wording.

---

## Task 5: Generalize models and enums - DONE

### Goal

Remove hardcoded security-program item kinds and relation assumptions from model validation while preserving useful structure.

### Requirements

- `RecordItem.item_kind` should support generic configured values.
- Deterministic relationship records should continue to validate structure.
- Knowledge records should remain generic.
- Semantic item IDs should be optional generic behavior, not security-program-specific.

### Steps

1. Review `src/repoctl/models.py` and `src/repoctl/util.py` after copy.
2. Replace hardcoded `ITEM_KINDS` with either:
   - a permissive non-empty token validator, or
   - a generic default enum plus config extension.
3. Remove examples/comments that mention `R-011` or `GOV-03`.
4. Keep generic ID normalization for item keys.
5. Keep relation source types generic: `extracted`, `rule`, `curated`, `ai_suggested`.
6. Review schemas under `templates/index/schema/` and remove hardcoded item-kind enums.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/tools/repoctl/models.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/util.py`
- `/home/adrian/projects/infosec-program/index/schema/record-items.schema.json`
- `/home/adrian/projects/infosec-program/index/schema/relationships.schema.json`

### Constraints

- Keep IDs deterministic.
- Avoid accepting empty or unsafe item kind values.
- Do not break generic table/section extraction.

### Acceptance criteria

- A configured extractor can create item kinds such as `decision`, `task`, `note`, or `meeting` without code changes.
- Schemas validate generic item kinds without infosec-specific enums.
- No model docstrings or errors mention security-program example IDs.

---

## Task 6: Strip policy/control/risk-specific extractor logic - DONE

### Goal

Keep generic structured extraction and remove security-program-specific extraction/reporting.

### Requirements

- Keep generic extractors:
  - `markdown_table_records`
  - `section_records`
- Remove or disable domain-specific extractors:
  - `policy_register`
  - `policy_approval_records`
  - `control_catalog` alias if it only exists for security naming
- Remove policy snapshot mismatch diagnostics from base.

### Steps

1. In `extractors.py`, identify generic code paths:
   - table parsing
   - section key/value parsing
   - item key/title/status/owner/priority/date derivation
   - parent document relationships
   - explicit item references
2. Remove policy-specific constants and classes:
   - policy register paths
   - policy snapshot filename parser
   - policy mismatch classes/reporting
3. Remove `_derive_policy_artifacts` and related relationships from generic extraction output.
4. Simplify extraction stats to generic item and relationship counts.
5. Ensure unsupported extractor names produce clear errors.
6. Update tests to cover generic table and section records.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/tools/repoctl/extractors.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/items.py`
- `/home/adrian/projects/infosec-program/tests/test_extractors_unit.py`
- `/home/adrian/projects/infosec-program/tests/fixtures/golden/*.json`

### Constraints

- Do not retain policy snapshot relationship names in generic output.
- Do not retain policy mismatch report generation.
- Preserve deterministic sorting and stable IDs.

### Acceptance criteria

- `special_extractors` with `markdown_table_records` can extract generic items from a Markdown table.
- `special_extractors` with `section_records` can extract generic items from structured sections.
- `grep -R "policy_register\|policy_approval\|control_catalog\|risk" src/repoctl/extractors.py` returns no base-domain logic.
- Index build no longer writes `policy-register-mismatches.md`.

---

## Task 7: Generalize catalog views and generated reports - DONE

### Goal

Remove security-specific SQLite views and generated summaries while keeping generic catalog/search functionality.

### Requirements

- Keep tables for files, documents, headings, links, chunks, relationships, record items, aliases, knowledge.
- Keep FTS tables.
- Keep generic views:
  - broken links
  - orphan docs
  - item backlinks
  - merged relationships
  - stale docs if generic
  - due items if field-driven
- Remove `latest_policy_snapshots` and policy-specific summary sections.

### Steps

1. Edit `catalog.py` schema/view creation.
2. Remove `latest_policy_snapshots` view and all references.
3. Update `render_relationship_summary` to show generic relationship counts, top outbound nodes, top inbound nodes, and item backlink stats only.
4. Update stats payload construction in `cli.py` to remove policy mismatch fields.
5. Update `query.py` functions that attach `policy_links` or latest snapshot metadata.
6. Update doctor report list to remove policy mismatch report.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/tools/repoctl/catalog.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/query.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/doctor.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/cli.py`

### Constraints

- SQLite catalog should stay rebuildable from JSONL outputs.
- Existing generic query commands should not require removed views.
- Do not introduce database server dependencies.

### Acceptance criteria

- `repoctl index build` creates `index/generated/catalog.sqlite`.
- `repoctl index stats --json` returns table/view/FTS counts without policy-specific keys.
- `repoctl search`, `find`, `show`, `related`, and `backlinks` work on a generic repo.
- `grep -R "latest_policy_snapshots\|policy_links" src/repoctl` returns no matches unless deliberately documented as an optional future profile.

---

## Task 8: Generalize `doctor`, `stale`, and `due` - DONE

### Goal

Keep operational diagnostics useful for any repo while removing security-program-specific health checks.

### Requirements

- Keep generic diagnostics:
  - stale index
  - broken links
  - unresolved item IDs
  - orphan docs
  - old draft/working docs only if configurable
  - duplicate titles
  - alias collisions
  - parse errors
- Make `due` field-driven across extracted items.
- Remove hardcoded policy/remediation/exception semantics.

### Steps

1. Review `doctor.py` for hardcoded item kinds and doc types.
2. Replace hardcoded due-eligible item kinds with generic logic:
   - if item has `review_date`, use it
   - else if item has `target_date`, use it
   - skip closed statuses from configurable/default closed status set
3. Default closed statuses should be generic, for example:
   - `done`
   - `closed`
   - `complete`
   - `completed`
   - `resolved`
   - `cancelled`
4. Remove policy mismatch counts/reports.
5. Make old draft/working doc checks based on status `draft` or configurable doc status rather than path `working/` only.
6. Ensure strict mode behavior is documented and predictable.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/tools/repoctl/doctor.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/stale.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/cli.py`

### Constraints

- `due` should return success when matching items exist and non-zero when no items exist only if that behavior is intentionally retained and documented.
- Avoid domain-specific statuses like policy-specific approval semantics in generic logic.

### Acceptance criteria

- `repoctl due` shows generic items with `target_date` or `review_date`.
- Closed generic items are excluded by default.
- `repoctl index doctor` output contains no policy mismatch line.
- `repoctl stale` works in a generic initialized repo.

---

## Task 9: Generalize linker and semantic ID handling - DONE

### Goal

Preserve useful item mention linking without assuming security-specific ID prefixes.

### Requirements

- Keep Markdown links, path mentions, and filename mentions generic.
- Support item mention linking for extracted item keys.
- Avoid hardcoded mappings like control/risk prefixes.

### Steps

1. Review `linker.py` for hardcoded control/risk ID prefix mappings.
2. Change item mention resolution to prefer actual extracted item keys from `record_items` rather than prefix inference.
3. Keep generic semantic ID scanner if useful, but do not map prefixes to fixed item kinds.
4. Ensure unresolved item ID reporting remains generic.
5. Update tests for arbitrary item keys like `TASK-001` or `DEC-002`.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/tools/repoctl/linker.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/markdown.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/util.py`

### Constraints

- Do not require all item keys to match `ABC-123` style.
- Avoid false-positive item relationships from ordinary words.
- Preserve deterministic relationship IDs.

### Acceptance criteria

- A Markdown doc mentioning an extracted item key creates a `mentions_item` relationship.
- No relationship derivation depends on `GOV`, `IAM`, `R`, or other security-specific prefixes.
- Unresolved item mention reports remain useful for configured item-like patterns.

---

## Task 10: Generalize AI/knowledge enrichment - DONE

### Goal

Keep review-gated enrichment as an optional generic feature while removing security-policy vocabulary.

### Requirements

- Knowledge overlay files remain durable and tracked.
- AI suggestions remain untrusted until accepted.
- Default relation names should be generic.
- Built-in heuristic enrichment should avoid domain-specific policy/control/risk conclusions.

### Steps

1. Keep `knowledge.py` workflow:
   - list
   - review
   - add
   - accept
   - reject
2. Update docs/schema examples to use generic document and item examples.
3. In `enrich.py`, remove or rename policy-specific relation heuristics.
4. Default suggestion relations should be generic, for example:
   - `has_summary`
   - `related_to`
   - `same_topic`
   - `has_alias`
   - `has_note`
5. Ensure `--include-knowledge` query merging still only includes accepted curated assertions.
6. Consider leaving `enrich suggest` conservative by default.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/tools/repoctl/knowledge.py`
- `/home/adrian/projects/infosec-program/tools/repoctl/enrich.py`
- `/home/adrian/projects/infosec-program/docs/operator/repoctl-ai-knowledge-review.md`
- `/home/adrian/projects/infosec-program/index/schema/knowledge.schema.json`

### Constraints

- Do not include `supports_policy`, `mitigates_risk`, `supports_control`, or similar security-specific relations in generic defaults.
- Do not auto-accept AI-generated suggestions.
- Do not allow AI overlay to override source content.

### Acceptance criteria

- `repoctl knowledge add --from README.md --relation related_to --to docs/example.md` works after indexing.
- `repoctl knowledge review/accept/reject` works in generic tests.
- `repoctl enrich suggest --doc README.md --dry-run` produces only generic relation types.
- Accepted knowledge appears only when query commands use `--include-knowledge`.

---

## Task 11: Rewrite tests around generic fixture repositories - DONE

### Goal

Establish confidence that the standalone tool works without infosec fixtures or semantics.

### Requirements

- Tests must not depend on `/home/adrian/projects/infosec-program` at runtime.
- Test fixtures should be created dynamically in temp directories.
- Tests should cover init, build, query, extractors, knowledge, and diagnostics.

### Steps

1. Create `tests/helpers.py` with temp repo creation utilities.
2. Add e2e test:
   - create temp repo
   - run `repoctl init`
   - write a few Markdown docs
   - run `repoctl index build`
   - run `find`, `show`, `search`, `related`, `backlinks`, `index stats`, `index doctor`
3. Add extractor tests:
   - generic table records
   - generic section records
4. Add knowledge tests:
   - add curated assertion
   - add AI suggestion fixture
   - accept/reject workflow
5. Add doctor/due tests:
   - broken link detection
   - generic due item with target/review date
   - closed item excluded
6. Add import/CLI smoke tests.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/tests/helpers.py`
- `/home/adrian/projects/infosec-program/tests/test_cli_e2e.py`
- `/home/adrian/projects/infosec-program/tests/test_markdown_unit.py`
- `/home/adrian/projects/infosec-program/tests/test_extractors_unit.py`
- `/home/adrian/projects/infosec-program/tests/test_knowledge_unit.py`

### Constraints

- No test should import from `tools.repoctl`.
- No test should read source documents from the infosec repo.
- Avoid brittle timestamp assumptions where possible.

### Acceptance criteria

- `pytest -q` passes in `/home/adrian/projects/repoctl`.
- Tests pass in a clean environment with only package dependencies installed.
- `grep -R "infosec-program\|Hyperport\|R-011\|GOV-03" tests src templates` returns no project-specific dependencies.

---

## Task 12: Write generic user documentation - DONE

### Goal

Document the standalone tool as a boilerplate index/search/navigation CLI for any directory.

### Requirements

- README should explain what `repoctl` does and does not do.
- Include quickstart from an arbitrary directory.
- Explain generated vs tracked files.
- Explain config, extractors, knowledge overlay, and diagnostics at a high level.

### Steps

1. Write `README.md` sections:
   - Purpose
   - Installation
   - Quickstart
   - Index layout
   - Commands
   - Configuration
   - Extractors
   - Knowledge overlay
   - Generated outputs and Git hygiene
   - Design principles
2. Add example command flow:

   ```bash
   pip install -e /path/to/repoctl
   cd /path/to/your/repo
   repoctl init
   repoctl index build
   repoctl find onboarding
   repoctl search "release checklist"
   repoctl show README.md
   repoctl related docs/example.md
   repoctl index doctor
   ```
3. Document that source files remain canonical and `index/generated` is disposable.
4. Document how to configure generic table extraction.

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/working/index-spec.md`
- `/home/adrian/projects/infosec-program/index/README.md`
- `/home/adrian/projects/infosec-program/docs/operator/repoctl-ai-knowledge-review.md`

### Constraints

- Do not describe Hyperport-specific operation in the generic README.
- Avoid promising plugin support until implemented.

### Acceptance criteria

- A new user can initialize and index a small docs repo using only README instructions.
- README clearly separates tracked config/knowledge from generated outputs.
- README contains no infosec-project-specific examples.

---

## Task 13: Add migration notes for the original infosec implementation - DONE

### Goal

Record how the standalone boilerplate relates to the original implementation without modifying the original repo.

### Requirements

- Document that the infosec repo was the source/reference implementation.
- Identify domain-specific features that were intentionally removed from the base.
- Suggest how such features could return later as profiles or plugins.

### Steps

1. Create `docs/migration-from-infosec-repoctl.md` or a README section.
2. List removed domain-specific capabilities:
   - policy register mismatch report
   - policy snapshot mapping
   - control/risk/remediation item kinds
   - security-specific AI relation names
3. List retained generic capabilities.
4. Add future direction for optional profiles:
   - `repoctl-profile-infosec`
   - profile-provided extractors
   - profile-provided config templates
   - profile-provided doctor checks

### Code/doc references

Read-only references:

- `/home/adrian/projects/infosec-program/tools/repoctl/`
- `/home/adrian/projects/infosec-program/index/config/rules.yaml`
- `/home/adrian/projects/infosec-program/docs/operator/repoctl-ai-knowledge-review.md`

### Constraints

- This is documentation only.
- Do not import or depend on the infosec repository.

### Acceptance criteria

- Migration notes explain why domain-specific code was removed.
- Future extension path is documented without blocking the generic baseline.

---

## Task 14: Final repo-agnostic audit - DONE

### Goal

Verify the new standalone repository is clean, generic, installable, and usable as boilerplate.

### Requirements

- No accidental dependencies on the infosec repo.
- No hidden project-specific terminology in code/templates/tests/docs except migration notes if intentionally present.
- Commands work in arbitrary temp directories.

### Steps

1. Run grep audit:

   ```bash
   grep -R "tools.repoctl\|infosec-program\|Hyperport\|R-011\|GOV-03\|program/policies\|policy_register\|control_catalog" \
     src templates tests README.md docs 2>/dev/null
   ```

2. Run packaging smoke tests:

   ```bash
   python -m compileall src tests
   pip install -e .
   repoctl --help
   ```

3. Run test suite:

   ```bash
   pytest -q
   ```

4. Run temp-repo manual test:

   ```bash
   tmp=$(mktemp -d)
   cd "$tmp"
   printf '# Hello\n\nSee [Other](other.md).\n' > README.md
   printf '# Other\n' > other.md
   repoctl init
   repoctl index build
   repoctl find hello
   repoctl search other
   repoctl show README.md
   repoctl related README.md
   repoctl index doctor
   ```

### Code/doc references

- New standalone repo files under `/home/adrian/projects/repoctl`.
- Read-only original implementation under `/home/adrian/projects/infosec-program/tools/repoctl/` only if troubleshooting is needed.

### Constraints

- Do not modify the infosec repo.
- Do not accept grep audit hits unless they are intentionally isolated in migration notes.

### Acceptance criteria

- All tests pass.
- Manual temp-repo test succeeds.
- Package installs in editable mode.
- `repoctl init` + `repoctl index build` works outside both repos.
- Generated outputs are confined to the target repo's `index/generated` and `index/reports` directories.
