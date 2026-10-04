# NAT Directory Guide

This guide is copied to `.agents/NAT/AGENTS.md` by the NAT structure initializer. It explains where NAT-managed records belong in a package or project.

Apply the central NAT settings as documented in `nanos-agent-tools/Config.md`. If not already loaded in this session, read that file and run `python3 nanos-agent-tools/scripts/nat-config.py --sources`. Reuse settings across skills, packages, and projects; refresh only when `nanos-agent-tools/Config.json` changes. These settings control record output, Git, `gh`, client testing, lint, and tests.

## Directory Layout

The `.agents/NAT/` directory is the root for all NAT-managed documentation and workflow records.

Every initialized NAT directory contains:

- `AGENTS.md`: this guide, copied from the installed NAT version. The initializer preserves an existing file so local instructions are not overwritten.
- `NAT-VERSION`: the version of `nanos-agent-tools` used to initialize or explicitly accept the directory structure.
- `issues/`: imported GitHub issues and their index when enabled.
- `reviews/`: enabled review reports and indexes.

Package NAT directories may also contain:

- `Specification.md`, `rules.md`, `limitations.md`, and `workarounds.md` when enabled.
- `tasks/`, `plans/`, and `wiki/` when enabled.
- `reviews/bugs/`, `reviews/code/`, `reviews/perf/`, `reviews/security/`, `reviews/architecture/`, and `reviews/tasks/`.

Project NAT directories may also contain:

- `Idea.md`, `Project.md`, `Specification.md`, and `rules.md`.
- `packages/` for package specifications and the project package index.
- `dependencies/` for the project dependency index and `development-order.md` for development phases.
- `reviews/architecture/` for project-wide architecture reviews.

Use the package's own `.agents/NAT/` for package-specific work. Use the project root's `.agents/NAT/` for multi-package project records. Keep source code and human-facing package documentation in their normal package locations.

## Feedback References

When effective `nanos_feedback.search_feedback` is enabled, use the configured feedback framework to find existing tickets before citing engine limitations or workarounds. Cite verified portal URLs, or a relative link to an existing local/pending report when no portal ticket covers it. Local links depend on the workspace layout. Respect file/write switches and the initializer/version check when replacing those links after successful uploads; see `nanos-agent-tools/Config.md` for the search and reference synchronization workflow.

## Deliver the Requested Result

Write repository artifacts for their future readers, using the original requirement and final state. Treat corrections as constraints on the result, not text to repeat: remove what the user asked to remove from the requested location; do not relocate it or add notes that it was removed. Do not add chat references, draft history, apologies, or AI self-reference to comments, docstrings, names, test descriptions, documentation, commit messages, or PR text. Add comments only for durable rationale, invariants, constraints, or behavior that future maintainers need. Keep the final handoff concise and focused on the result, validation, and material caveats.

## Initialize Before Writing

From the Nanos server workspace root, run the initializer before creating or changing NAT-managed files:

```sh
python3 nanos-agent-tools/scripts/ensure-docs-structure.py \
  Packages/<package-name>/.agents/NAT --kind package

python3 nanos-agent-tools/scripts/ensure-docs-structure.py \
  Projects/<project-name>/.agents/NAT --kind project
```

When `files.enabled` is false, the initializer leaves the target unchanged. Otherwise it creates a missing target directory, creates enabled structure folders and package templates, and copies this guide to `AGENTS.md` when that file is absent. It preserves existing documentation and local `AGENTS.md`.

If `NAT-VERSION` differs from the installed `nanos-agent-tools/VERSION`, the initializer makes no changes and reports that the directory needs migration. Use `/nat-migration` to inspect the versioned migration guides, migrate the package or project, and then rerun the initializer. `--force` / `-f` only accepts the current version marker; it does not migrate files and is allowed only when the installed NAT version contains `-dev`.
