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

The implement worker can return a typed partial edit with `path`, `blob`,
`original`, and `replacement`. `original` must occur exactly once in the pinned
file, including whitespace and line endings, and edits to one file must not
overlap. Factory rejects anything else, reconstructs the full candidate from the
pinned file, and then applies the usual edit and branch checks. Full-file edits
remain supported. `apply_line_edits` also still accepts a line range with
`start_line`, `end_line`, `expected_sha256`, and `replacement`; the worker is
not offered that form because it has no tool to compute the hash.

## Source files given to workers

The workers receive up to eight files ranked by graph links and by terms of the
Issue text. Japanese text is split into ASCII identifiers, katakana runs, and
kanji runs. Files the Issue names and their graph neighbors come first. When
fewer than four of the chosen files are program source, the most relevant source
files are added and documents give way, as far as source files and room allow.
Relevance is how many of the chosen documents name a file, then the Issue terms
in its content, with tests last. Source files that matched the Issue and were
chosen by the ranking of 0.17.1 are kept when places remain after those.
Of the program source whose content that ranking would have supplied, the first
four in its order stay chosen; later ones can give way. When
the contents exceed the byte limit, the named files get room first, then that
source, then the source files in the added places, then the rest. A follow-up
review after a request for more files gives room to the requested files, then to
the files the first review read: those the Issue names and their graph
neighbors, then program source, then the others.
This is a heuristic: name the files in the Issue to choose them exactly. No
warning is given when no program source is chosen.

Evidence learning replays a recorded run with the current ranking, and with the
ranking of 0.17.1 when the recorded evidence IDs or the reconstructed files do not
match. Ordinary control
runs have no recorded IDs, so they are always read with the current ranking.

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
explicit `--approve` and a reviewer label. Records are local under the
`codekb/state/.git/knowledge` directory of the main worktree, separated by the `--system` value.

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


## Materialize approved knowledge and issue metadata

Factory keeps authoritative state and approval records locally. The app
repository receives only reviewed metadata. Approved knowledge changes and
invalidations update the system catalog under
`codekb/knowledge/system-<sha256>.json`. This catalog contains structured
facts, rules, machine predicates and invalidation metadata. It is informational
and cannot grant approval. To regenerate it from the local store:

```sh
PYTHONPATH="<plugin-root>" python3 -m factory.knowledge materialize --repo <app-repo> --system <system>
```

A real GitHub issue matching the target repository origin is projected into
`codekb/issues/issue-<number>.json` after each approved stage from requirements onward. The
projection records approved requirement IDs and evidence paths, criteria and
check IDs, implementation paths and risk, and verification outcomes with commit, snapshot_digest and recipe_digest when available. Raw issue
text, URLs, reviewer and model details, and logs stay out of Git metadata.
For a historical run or a partially approved run, use:

```sh
python3 <plugin-root>/launcher/factory assets materialize --repo <app-repo> --run <run-id> --through <stage>
```

Omit `--through` for the latest contiguous approved stage. The requested stage
must be approved. These commands use the local store without invoking a model.
Generated files are excluded from source graph input. Only the relevant asset
is staged, with unrelated and partial staging preserved. Resolve conflicts
without overwriting user changes. Factory never commits or pushes these assets
automatically.


## Read committed assets

`assets show` reads informational metadata from committed HEAD without opening
the private store. Select the graph by default, or an issue or system.

```sh
python3 <plugin-root>/launcher/factory assets show --repo <app-repo> --term <path-or-term>
python3 <plugin-root>/launcher/factory assets show --repo <app-repo> --issue-number 123
python3 <plugin-root>/launcher/factory assets show --repo <app-repo> --system <system>
```

Committed assets never authorize execution. A fresh clone can extend the
committed catalog through new approvals while preserving prior metadata.
Runtime authorization is not inherited from Git.


Issue materialization retains the earlier complete checkpoint until a newer
approved run reaches the same stage. A partial run cannot downgrade it. At one
revision, the run whose requirements were started later is the newer one. An
older run that is resumed keeps the newer checkpoint, and a checkpoint from an
unknown run is not replaced. Once
the newer revision reaches that stage with approval, it can replace the
previous snapshot. A graph-only commit followed by a fresh full workflow
must not count generated graph content as source changes. The path audit
continues to check every filename, including generated assets.
