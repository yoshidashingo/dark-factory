# Pinned source and knowledge tools

These local commands read files from an exact Git commit. They do not read a
dirty worktree or call an external service. From the repository root, set the
package path and a full commit ID:

```sh
export PYTHONPATH=plugins/factory
REV=$(git rev-parse HEAD)
```

## Read exact source evidence

Retrieve an inclusive, 1-based line range. The result includes its commit, blob
ID, and SHA-256; missing, stale, oversized, secret-bearing, binary, or
non-regular sources return an omission reason without source text.

```sh
python3 -m factory.knowledge lines \
  --repo . --revision "$REV" --path plugins/factory/factory/workflow.py \
  --start 900 --end 930
```

Retrieve an unambiguous Python symbol with its pinned source lines:

```sh
python3 -m factory.knowledge symbol \
  --repo . --revision "$REV" --name _source_context \
  --path plugins/factory/factory/workflow.py
```

`symbols` exports versioned static Python definitions, references, and omission
counts. References that cannot be proven from syntax and the pinned module set
remain unresolved or ambiguous. Dynamic references are labeled separately.
The combined graph command emits the pinned file graph and a provenance-bearing
Python definition/reference subgraph that can be saved and reused as JSON.

```sh
python3 -m factory.knowledge symbols --repo . --revision "$REV"
python3 -m factory.knowledge graph \
  --repo . --revision "$REV" --cache-dir /absolute/private/factory-cache
```

The implement worker can return a typed line-range edit with `path`, `blob`,
`start_line`, `end_line`, `expected_sha256`, and `replacement`. The range is
inclusive and 1-based. Factory verifies the exact base blob and selected bytes,
rejects stale or overlapping ranges, reconstructs the full candidate from the
pinned file, and then applies the usual edit and branch checks. Full-file edits
remain supported.

## Review impact and selected instructions

Impact output follows reverse graph dependencies with a bounded depth. Test
paths are suggestions marked `executed: false`.

```sh
python3 -m factory.knowledge impact \
  --repo . --revision "$REV" --path plugins/factory/factory/sources.py --depth 4
```

Explicitly select pinned instruction files for affected paths. Their contents
are returned as untrusted data and cannot grant tools or override edit guards.

```sh
python3 -m factory.knowledge instructions \
  --repo . --revision "$REV" --select AGENTS.md \
  --select plugins/AGENTS.md --affected plugins/factory/factory/sources.py
```

## Record reviewed knowledge

Facts cite an exact pinned source range. Rules are stored separately and must
derive from an approved fact in the same system scope. Both commands require
explicit `--approve` and a reviewer label. Records are local under Git's
`.git/dark-factory/knowledge` directory, separated by the `--system` value.

```sh
python3 -m factory.knowledge facts add \
  --repo . --system example-service --revision "$REV" \
  --path README.md --start 1 --end 3 \
  --text 'The service uses the documented request path.' \
  --reviewer operator --approve
python3 -m factory.knowledge facts list \
  --repo . --system example-service --revision "$REV"
```

Use the returned fact ID to add a reviewed rule. Invalidation records the
reviewer, revision, and reason; stale and invalidated records remain available
as history but are excluded from current facts and rules.

```sh
python3 -m factory.knowledge rules add \
  --repo . --system example-service --fact-id fact:<returned-id> \
  --text 'Keep requests on the documented path.' \
  --reviewer operator --approve
python3 -m factory.knowledge invalidate \
  --repo . --system example-service --id fact:<returned-id> \
  --revision "$REV" --reviewer operator --reason 'The source meaning changed.'
```

## Optional parser cache

Graph imports and Python symbol extraction support a parser-versioned cache.
Caching is opt-in, keyed by Git blob identity and source digest, stored in a
caller-owned private directory, and discarded when its schema, identity,
bounds, checksum, or parsed facts are invalid. It can be enabled for the
standalone `symbols`, `graph`, and `impact` commands with an absolute cache path
whose directories are not symlinks. The graph command returns the same versioned
graph as a full rebuild while reusing valid cached per-blob extraction:

```sh
python3 -m factory.knowledge symbols \
  --repo . --revision "$REV" --cache-dir /absolute/private/factory-cache
python3 -m factory.knowledge graph \
  --repo . --revision "$REV" --cache-dir /absolute/private/factory-cache
python3 -m factory.knowledge impact \
  --repo . --revision "$REV" --path src/module.py \
  --cache-dir /absolute/private/factory-cache
```

The normal Factory workflow rebuilds graph evidence from the pinned analysis
without a writable cache. Graph export and query continue to read legacy graph
schemas 1, 2, and 3 as well as the current schema.
