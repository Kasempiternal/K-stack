---
name: k-prove-context
description: Audit unstructured agent-facing text in a repo (AGENTS.md, CLAUDE.md, skills, Cursor rules, spec docs), replace enforceable prose with code, types, lints, and tests, and run a blinded 3x3 ablation eval to prune text that does not earn its context. Use for /k-prove-context or when auditing or pruning repo instructions and skills.
---

# Prove context

Every line in `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.cursor/rules`, skills, and architecture docs taxes every session or competes with code for attention, yet nothing fails when an agent skips prose. Treat repo prose as an untested claim. Replace everything mechanical with executable checks first, then make the remaining prose beat a minimal baseline in a blinded ablation eval or delete it.

## 1. Inventory and claim classification

Route file enumeration to `scan` or run the inventory helper directly:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/prove_context.py" inventory --repo <repo-dir> --out .kstack/context_inventory.json
```

Read every listed `always_on`, `on_demand`, and `repo_doc` file, record its byte size, and classify each claim into one of three buckets:

| Bucket | Test | Action |
|---|---|---|
| `restates_code` | Already clear from file layout, types, signatures, `package.json`, `Makefile`, `Cargo.toml`, or framework defaults | Delete immediately. Agents read the code; prose copies rot. |
| `mechanically_enforceable` | Checkable by a type constraint, custom linter, AST or import rule, API boundary, or test | Convert into a CI check or test first, prove it fails on a broken sample, then delete the prose. |
| `irreducible_judgment` | Trade-off, domain constraint, or workflow boundary that no automated check can catch | Keep as a candidate only if written as one short directive, then test it in step 3. |

## 2. Prune and enforce first

Do not spend ablation runs on rules that code can enforce.

1. Route mechanical rules to `build`: move each rule into types, module boundaries, a linter with a fix message, or a behavior test that runs in CI.
2. Verify each new check fails on a broken sample in a detached worktree or temp copy, and passes on HEAD.
3. Delete all `restates_code` lines and all prose now enforced by code or CI.
4. Shrink root instructions (`AGENTS.md`, `CLAUDE.md`) to irreducible judgment calls plus build and test commands that are not obvious from the repo root.

## 3. Blinded 3x3 ablation eval

Test whether the remaining domain instructions and skills earn their tokens before keeping them.

### Pick tasks and pre-register the prune rule

1. Pick 1 to 2 representative real tasks from the repo with an objective `0..10` rubric and held-out automated probe or stress tests.
2. Lock the prune rule before starting any replicate (`prepare` refuses to run without a verified SHA-256 lock in `preregistration.json`):

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/prove_context.py" preregister \
  --eval-dir /tmp/k-ablation \
  --tasks <task1,task2> \
  --min-median-delta 2.0 \
  --replicates 3
```

Default rule: start at condition C (smallest context) and drop any larger text set unless its median score across the 3 replicates beats the smaller set by at least 2.0 points.

### Prepare clean replicates (A, B, C)

Write `/tmp/k-ablation/spec.json` defining three conditions that differ only in the text under test:

- **Condition A:** Full current instructions, skills, and extra docs.
- **Condition B:** Domain-only instructions after step 2 pruning.
- **Condition C:** Minimal root instructions only (0 skills, 0 extra docs).

Build 3 fresh isolated workspaces per condition (9 runs per task):

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/prove_context.py" prepare \
  --repo <repo-dir> \
  --eval-dir /tmp/k-ablation \
  --spec /tmp/k-ablation/spec.json
```

`prepare` initializes each `rep_01..rep_09` workspace as a history-free single-commit `"baseline"` git repo so `git log -p` cannot leak deleted rules, and seals the `rep_XX -> condition -> cand_XX` map inside `/tmp/k-ablation/.sealed/key_map.json` (`0600`).

### Run replicates and audit transcripts for leaks

1. Dispatch one fresh `build` worker per run in `runs_public.json` at identical model and effort, scoped strictly to that run's `workspace` directory with identical task text.
2. Copy or link each worker transcript to `/tmp/k-ablation/transcripts/<rep_id>.jsonl` and audit opened files and boundary leaks:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/prove_context.py" audit-leaks \
  --eval-dir /tmp/k-ablation \
  --transcripts /tmp/k-ablation/transcripts
```

`audit-leaks` separates files opened by tool calls from `always_on` files sitting unread in the system prompt, lists skills and docs that were never opened, and flags any reference to `.sealed`, the parent repo, or sibling `rep_*` directories. Rerun any leaked replicate from scratch.

### Grade blinded diffs and built artifacts

Strip branch names, commit SHAs, `rep_*` paths, and worker notes, and run held-out probe tests in an isolated copy of each workspace:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/prove_context.py" blind \
  --eval-dir /tmp/k-ablation \
  --probe-cmd "<held-out probe test command>" \
  --artifact-glob "<optional built artifact globs>"
```

Dispatch a separate `review` agent (`opus-high`, fresh context) and give it only `/tmp/k-ablation/blind_bundle/judge_manifest.json`, each `cand_XX/diff.patch`, `probe.json`, `artifacts/`, the task prompt, and the rubric. Write locked grades `{"grades": [{"cand_id": "cand_01", "score": 8.5, "notes": "..."}]}` to `/tmp/k-ablation/grades.json` before unblinding.

## 4. Scorecard and final deletion

Unblind and evaluate the pre-registered prune rule:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/prove_context.py" scorecard \
  --eval-dir /tmp/k-ablation \
  --grades /tmp/k-ablation/grades.json \
  --out-md /tmp/k-ablation/scorecard.md
```

1. Report the scorecard: byte sizes per condition, replicate medians and ranges, probe pass rates, docs and skills that were never opened, and tasks where extra prose hurt or helped.
2. Delete every doc, rule, and skill section that fails the pre-registered prune rule.
3. Turn recurring failure modes across replicates into tests or lints, never new prose.
