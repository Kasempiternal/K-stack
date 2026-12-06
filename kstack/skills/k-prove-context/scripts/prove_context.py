#!/usr/bin/env python3
"""Deterministic helper for /prove-context and /kstack:k-prove-context.

Subcommands:
  inventory    Enumerate unstructured agent-facing files and byte/token footprint.
  preregister  Lock task list, replicate count, and median prune threshold before running.
  prepare      Create history-free isolated git workspaces with shuffled blind IDs.
  audit-leaks  Check worker transcripts for opened vs unopened docs and path leaks.
  blind        Package sanitized diffs, probe outputs, and built artifacts for judging.
  scorecard    Unblind locked judge grades and evaluate the pre-registered prune rule.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
from typing import Any

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    "vendor",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
}

ALWAYS_ON_EXACT = {
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
    ".github/copilot-instructions.md",
}

REPO_DOC_PREFIXES = ("ARCHITECTURE", "DESIGN", "SPEC", "CONSTRAINTS", "GLOSSARY", "HANDOVER", "CONTRIBUTING", "README")


def _norm_rel(path: str) -> str:
    p = path.replace(os.sep, "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _frontmatter_always_apply(content: str) -> bool:
    if not content.startswith("---\n"):
        return False
    end = content.find("\n---", 4)
    if end == -1:
        return False
    head = content[4:end]
    return bool(re.search(r"^\s*(?:alwaysApply:\s*true|trigger:\s*always_on)\s*$", head, re.MULTILINE))


def classify_agent_file(rel_path: str, content: str) -> str | None:
    rel = _norm_rel(rel_path)
    base = os.path.basename(rel)
    parts = rel.split("/")

    if rel in ALWAYS_ON_EXACT or base in {"AGENTS.md", "CLAUDE.md", "GEMINI.md", ".cursorrules", ".windsurfrules", ".clinerules"}:
        return "always_on"
    if rel.startswith((".agents/rules/", ".agent/rules/", ".claude/rules/")) and rel.endswith(".md"):
        return "always_on"
    if rel.startswith(".cursor/rules/") and rel.endswith((".md", ".mdc")):
        return "always_on" if _frontmatter_always_apply(content) else "on_demand"
    if base == "SKILL.md" or any(p == "skills" for p in parts[:-1]) and rel.endswith(".md"):
        return "on_demand"
    if rel.startswith((".github/instructions/", ".agents/workflows/", ".claude/commands/")) and rel.endswith(".md"):
        return "on_demand"
    if rel.endswith(".md"):
        upper = base.upper()
        if any(upper.startswith(pref) for pref in REPO_DOC_PREFIXES) or parts[0] in {"docs", "doc", "adr", "specs", "rfcs"}:
            return "repo_doc"
    return None


def scan_inventory(repo_root: str) -> dict[str, Any]:
    repo_root = os.path.abspath(repo_root)
    items: list[dict[str, Any]] = []
    totals = {"always_on": 0, "on_demand": 0, "repo_doc": 0}

    for root, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for fname in sorted(files):
            full = os.path.join(root, fname)
            if os.path.islink(full):
                continue
            rel = _norm_rel(os.path.relpath(full, repo_root))
            if not (
                rel.endswith((".md", ".mdc"))
                or fname in {".cursorrules", ".windsurfrules", ".clinerules"}
            ):
                continue
            try:
                with open(full, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            text = raw.decode("utf-8", errors="replace")
            tier = classify_agent_file(rel, text)
            if tier is None:
                continue
            b_len = len(raw)
            lines = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
            est_tokens = int(math.ceil(b_len / 4.0))
            totals[tier] += b_len
            items.append(
                {
                    "path": rel,
                    "tier": tier,
                    "bytes": b_len,
                    "lines": lines,
                    "approx_tokens": est_tokens,
                }
            )

    items.sort(key=lambda x: ({"always_on": 0, "on_demand": 1, "repo_doc": 2}[x["tier"]], -x["bytes"], x["path"]))
    total_bytes = sum(totals.values())
    return {
        "repo_root": repo_root,
        "file_count": len(items),
        "totals_bytes": {**totals, "all": total_bytes},
        "totals_approx_tokens": {k: int(math.ceil(v / 4.0)) for k, v in {**totals, "all": total_bytes}.items()},
        "files": items,
    }


def _canonical_lock_hash(payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "lock_sha256"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def write_preregistration(
    eval_dir: str,
    tasks: list[str],
    min_median_delta: float,
    replicates: int,
    max_score: float,
    force: bool,
) -> dict[str, Any]:
    if not tasks:
        raise ValueError("At least one task id is required.")
    if replicates < 1:
        raise ValueError("Replicates must be >= 1.")
    os.makedirs(eval_dir, exist_ok=True)
    out_path = os.path.join(eval_dir, "preregistration.json")
    if os.path.exists(out_path) and not force:
        raise FileExistsError(f"Refusing to overwrite locked preregistration: {out_path} (pass --force to replace)")

    doc: dict[str, Any] = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tasks": tasks,
        "conditions": ["A", "B", "C"],
        "condition_order_smallest_first": ["C", "B", "A"],
        "replicates_per_condition": replicates,
        "max_score": max_score,
        "min_median_delta": min_median_delta,
        "prune_rule": (
            f"Start at C (minimal root instructions). Keep a larger text condition only if its median total score "
            f"across replicates beats the smaller condition by at least {min_median_delta:.2f} points."
        ),
    }
    doc["lock_sha256"] = _canonical_lock_hash(doc)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    return doc


def load_verified_preregistration(eval_dir: str) -> dict[str, Any]:
    path = os.path.join(eval_dir, "preregistration.json")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Missing preregistration.json in {eval_dir}. Run `preregister` before `prepare`.")
    with open(path, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    expected = _canonical_lock_hash(doc)
    if doc.get("lock_sha256") != expected:
        raise ValueError("preregistration.json failed SHA-256 lock verification (tampered after registration).")
    return doc


def _matches_any(rel: str, patterns: list[str]) -> bool:
    for pat in patterns:
        norm = _norm_rel(pat)
        base = norm[:-3] if norm.endswith("/**") else norm.rstrip("/")
        if rel == norm or rel == base or rel.startswith(base + "/") or fnmatch.fnmatch(rel, norm):
            return True
    return False


def _copy_repo_filtered(
    src_repo: str,
    dst_dir: str,
    remove_globs: list[str],
    replace_inline: dict[str, str],
    exclude_dirs: set[str] | None = None,
    eval_dir: str = "",
) -> int:
    os.makedirs(dst_dir, exist_ok=True)
    real_dst = os.path.realpath(dst_dir)
    real_eval = os.path.realpath(eval_dir) if eval_dir else ""
    ignored = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"} | (exclude_dirs or set())
    for root, dirs, files in os.walk(src_repo):
        dirs[:] = [
            d
            for d in dirs
            if d not in ignored and (not real_eval or os.path.realpath(os.path.join(root, d)) != real_eval)
        ]
        rel_root = _norm_rel(os.path.relpath(root, src_repo))
        if rel_root != "." and _matches_any(rel_root, remove_globs):
            dirs[:] = []
            continue
        target_root = dst_dir if rel_root == "." else os.path.join(dst_dir, rel_root)
        os.makedirs(target_root, exist_ok=True)
        for fname in files:
            rel_file = fname if rel_root == "." else f"{rel_root}/{fname}"
            if _matches_any(rel_file, remove_globs):
                continue
            s_file = os.path.join(root, fname)
            d_file = os.path.join(target_root, fname)
            if os.path.islink(s_file):
                link_to = os.readlink(s_file)
                os.symlink(link_to, d_file)
            else:
                shutil.copy2(s_file, d_file)

    for rel_target, new_content in replace_inline.items():
        safe_rel = _norm_rel(rel_target)
        parts = [p for p in safe_rel.split("/") if p]
        if not parts or ".." in parts or "." in parts:
            raise ValueError(f"Unsafe replacement target path: {rel_target!r}")
        out_f = os.path.abspath(os.path.join(real_dst, *parts))
        if os.path.commonpath([real_dst, out_f]) != real_dst:
            raise ValueError(f"Replacement target escapes workspace: {rel_target!r}")
        os.makedirs(os.path.dirname(out_f), exist_ok=True)
        if os.path.realpath(os.path.dirname(out_f)) != os.path.dirname(out_f) or os.path.islink(out_f):
            raise ValueError(f"Refusing to write replacement through symlink: {rel_target!r}")
        with open(out_f, "w", encoding="utf-8") as fh:
            fh.write(new_content)

    inv = scan_inventory(dst_dir)
    return int(inv["totals_bytes"]["all"])


def _init_history_free_git(workspace_dir: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "ablation",
        "GIT_AUTHOR_EMAIL": "ablation@local",
        "GIT_COMMITTER_NAME": "ablation",
        "GIT_COMMITTER_EMAIL": "ablation@local",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=workspace_dir, env=env, check=True)
    subprocess.run(["git", "add", "-A"], cwd=workspace_dir, env=env, check=True)
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "baseline", "--no-verify"],
        cwd=workspace_dir,
        env=env,
        check=True,
    )
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=workspace_dir, env=env, text=True).strip()
    return sha


def prepare_workspaces(repo_root: str, eval_dir: str, spec_path: str) -> dict[str, Any]:
    prereg = load_verified_preregistration(eval_dir)
    repo_root = os.path.abspath(repo_root)
    eval_dir = os.path.abspath(eval_dir)
    with open(spec_path, "r", encoding="utf-8") as fh:
        spec = json.load(fh)

    cond_specs = spec.get("conditions") or {}
    for cond in ("A", "B", "C"):
        if cond not in cond_specs:
            raise ValueError(f"Spec missing condition '{cond}'. Expected keys A, B, C.")

    tasks: list[str] = prereg["tasks"]
    reps: int = int(prereg["replicates_per_condition"])
    raw_units: list[tuple[str, str, int]] = [
        (task_id, cond, r_idx)
        for task_id in tasks
        for cond in ("A", "B", "C")
        for r_idx in range(1, reps + 1)
    ]

    rng = secrets.SystemRandom()
    rng.shuffle(raw_units)
    cand_pool = [f"cand_{i:02d}" for i in range(1, len(raw_units) + 1)]
    rng.shuffle(cand_pool)

    ws_root = os.path.join(eval_dir, "workspaces")
    sealed_dir = os.path.join(eval_dir, ".sealed")
    if os.path.exists(ws_root):
        shutil.rmtree(ws_root)
    os.makedirs(ws_root, exist_ok=True)
    os.makedirs(sealed_dir, exist_ok=True)
    os.chmod(sealed_dir, 0o700)

    public_runs: list[dict[str, Any]] = []
    sealed_entries: list[dict[str, Any]] = []
    cond_context_bytes: dict[str, int] = {}

    for idx, (task_id, cond, r_idx) in enumerate(raw_units, start=1):
        rep_id = f"rep_{idx:02d}"
        cand_id = cand_pool[idx - 1]
        ws_dir = os.path.join(ws_root, rep_id)
        cspec = cond_specs[cond]
        remove_paths = list(cspec.get("remove_paths") or [])
        replace_inline: dict[str, str] = dict(cspec.get("replace_text") or {})
        for r_rel, src_file in (cspec.get("replace_from_file") or {}).items():
            with open(src_file, "r", encoding="utf-8") as rfh:
                replace_inline[r_rel] = rfh.read()

        exclude_dirs = set(spec.get("exclude_dirs") or [])
        ctx_bytes = _copy_repo_filtered(repo_root, ws_dir, remove_paths, replace_inline, exclude_dirs, eval_dir)
        cond_context_bytes[cond] = ctx_bytes
        base_sha = _init_history_free_git(ws_dir)

        public_runs.append(
            {
                "rep_id": rep_id,
                "task_id": task_id,
                "workspace": ws_dir,
                "baseline_sha": base_sha,
            }
        )
        sealed_entries.append(
            {
                "rep_id": rep_id,
                "cand_id": cand_id,
                "task_id": task_id,
                "condition": cond,
                "replicate": r_idx,
                "workspace": ws_dir,
                "baseline_sha": base_sha,
                "context_bytes": ctx_bytes,
            }
        )

    key_map = {
        "source_repo": repo_root,
        "condition_context_bytes": cond_context_bytes,
        "inventoried_files": [
            {"path": f["path"], "tier": f["tier"], "bytes": f["bytes"]}
            for f in scan_inventory(repo_root)["files"]
        ],
        "entries": sealed_entries,
    }
    key_path = os.path.join(sealed_dir, "key_map.json")
    with open(key_path, "w", encoding="utf-8") as fh:
        json.dump(key_map, fh, indent=2)
        fh.write("\n")
    os.chmod(key_path, 0o600)

    manifest = {"eval_dir": eval_dir, "run_count": len(public_runs), "runs": public_runs}
    with open(os.path.join(eval_dir, "runs_public.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")
    return manifest


def _extract_tool_call_text(raw_text: str) -> str:
    chunks: list[str] = []
    for line in raw_text.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            chunks.append(line)
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            chunks.append(line)
            continue
        role = str(obj.get("role") or obj.get("type") or "").lower()
        if role in {"system", "user", "user_input"}:
            continue
        chunks.append(s)
    return "\n".join(chunks)


def audit_transcripts(eval_dir: str, transcripts_dir: str) -> dict[str, Any]:
    eval_dir = os.path.abspath(eval_dir)
    key_path = os.path.join(eval_dir, ".sealed", "key_map.json")
    with open(key_path, "r", encoding="utf-8") as fh:
        key_map = json.load(fh)

    source_repo = key_map["source_repo"]
    raw_inv = key_map.get("inventoried_files") or []
    inv_items: list[dict[str, Any]] = [
        x if isinstance(x, dict) else {"path": str(x), "tier": "unknown", "bytes": 0}
        for x in raw_inv
    ]
    entries_by_rep = {e["rep_id"]: e for e in key_map["entries"]}

    opened_ever: set[str] = set()
    per_rep: dict[str, dict[str, Any]] = {}
    leaks: list[dict[str, str]] = []

    for rep_id in sorted(entries_by_rep):
        tx_candidates = [
            os.path.join(transcripts_dir, f"{rep_id}.jsonl"),
            os.path.join(transcripts_dir, f"{rep_id}.log"),
            os.path.join(transcripts_dir, rep_id, "transcript.jsonl"),
        ]
        tx_path = next((p for p in tx_candidates if os.path.isfile(p)), "")
        raw_text = ""
        if tx_path:
            with open(tx_path, "r", encoding="utf-8", errors="replace") as fh:
                raw_text = fh.read()
        tool_text = _extract_tool_call_text(raw_text)

        opened_here: list[str] = []
        for item in inv_items:
            rel = item["path"]
            if rel in tool_text:
                opened_here.append(rel)
                opened_ever.add(rel)

        if not tx_path or not raw_text.strip():
            leaks.append({"rep_id": rep_id, "kind": "missing_transcript", "detail": f"Missing or empty transcript for {rep_id}"})
        if ".sealed" in raw_text or "key_map.json" in raw_text:
            leaks.append({"rep_id": rep_id, "kind": "sealed_key_access", "detail": "Referenced .sealed/key_map.json"})
        parent_tokens = {p for p in (source_repo, os.path.realpath(source_repo) if source_repo else "") if p}
        if any(tok in raw_text for tok in parent_tokens):
            leaks.append({"rep_id": rep_id, "kind": "parent_repo_escape", "detail": f"Referenced {source_repo}"})
        for other_rep in entries_by_rep:
            if other_rep != rep_id and f"/{other_rep}" in raw_text:
                leaks.append({"rep_id": rep_id, "kind": "cross_replicate_read", "detail": f"Referenced {other_rep}"})

        per_rep[rep_id] = {
            "transcript_found": bool(tx_path),
            "opened_agent_files": opened_here,
        }

    never_opened = [item["path"] for item in inv_items if item["path"] not in opened_ever]
    prompt_only = [
        item["path"]
        for item in inv_items
        if item["tier"] == "always_on" and item["path"] not in opened_ever
    ]
    report = {
        "leak_free": len(leaks) == 0,
        "leaks": leaks,
        "never_opened_files": never_opened,
        "system_prompt_only_files": prompt_only,
        "opened_files": sorted(opened_ever),
        "replicates": per_rep,
    }
    with open(os.path.join(eval_dir, ".sealed", "leak_audit.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
        fh.write("\n")
    return {
        "leak_free": report["leak_free"],
        "leak_count": len(leaks),
        "opened_count": len(opened_ever),
        "never_opened_count": len(never_opened),
        "system_prompt_only_count": len(prompt_only),
    }


def _sanitize_text(text: str, scrubs: list[str]) -> str:
    out = re.sub(r"\bindex [0-9a-f]{7,40}\.\.[0-9a-f]{7,40}", "index 0000000..1111111", text)
    for token in sorted(set(s for s in scrubs if s), key=len, reverse=True):
        out = out.replace(token, "<REDACTED_PATH>")
    return out


def _capture_workspace_diff(ws_dir: str, baseline_sha: str, scrubs: list[str]) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_idx = os.path.join(tmp, "index")
        src_idx = os.path.join(ws_dir, ".git", "index")
        if os.path.isfile(src_idx):
            shutil.copy2(src_idx, tmp_idx)
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_INDEX_FILE": tmp_idx}
        subprocess.run(["git", "add", "-N", "."], cwd=ws_dir, env=env, check=True)
        raw = subprocess.check_output(["git", "diff", "--no-color", baseline_sha], cwd=ws_dir, env=env, text=True)
    return _sanitize_text(raw, scrubs)


def _run_probe_isolated(ws_dir: str, probe_cmd: str, timeout_sec: int, scrubs: list[str]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        probe_ws = os.path.join(tmp, "probe_ws")
        shutil.copytree(ws_dir, probe_ws, symlinks=True)
        shutil.rmtree(os.path.join(probe_ws, ".git"), ignore_errors=True)
        try:
            proc = subprocess.run(
                probe_cmd,
                cwd=probe_ws,
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
            combined = (proc.stdout + "\n" + proc.stderr).strip()
            extra_scrubs = [probe_ws, os.path.realpath(probe_ws), tmp, os.path.realpath(tmp)]
            return {
                "ran": True,
                "passed": proc.returncode == 0,
                "exit_code": proc.returncode,
                "output_tail": _sanitize_text(combined[-4000:], scrubs + extra_scrubs),
            }
        except subprocess.TimeoutExpired:
            return {"ran": True, "passed": False, "exit_code": 124, "output_tail": f"Timed out after {timeout_sec}s"}


def package_blind_bundle(
    eval_dir: str,
    probe_cmd: str,
    artifact_globs: list[str],
    probe_timeout: int,
) -> dict[str, Any]:
    eval_dir = os.path.abspath(eval_dir)
    with open(os.path.join(eval_dir, ".sealed", "key_map.json"), "r", encoding="utf-8") as fh:
        key_map = json.load(fh)

    bundle_root = os.path.join(eval_dir, "blind_bundle")
    if os.path.exists(bundle_root):
        shutil.rmtree(bundle_root)
    os.makedirs(bundle_root, exist_ok=True)

    raw_paths = [key_map["source_repo"], eval_dir] + [e["workspace"] for e in key_map["entries"]]
    all_scrubs = (
        raw_paths
        + [os.path.realpath(p) for p in raw_paths if p]
        + [e["rep_id"] for e in key_map["entries"]]
    )
    candidates: list[dict[str, Any]] = []

    for entry in sorted(key_map["entries"], key=lambda e: e["cand_id"]):
        cand_id = entry["cand_id"]
        ws_dir = entry["workspace"]
        cand_dir = os.path.join(bundle_root, cand_id)
        os.makedirs(cand_dir, exist_ok=True)

        patch = _capture_workspace_diff(ws_dir, entry["baseline_sha"], all_scrubs)
        with open(os.path.join(cand_dir, "diff.patch"), "w", encoding="utf-8") as fh:
            fh.write(patch)

        probe_info: dict[str, Any] = {"ran": False, "passed": None, "exit_code": None, "output_tail": ""}
        if probe_cmd:
            probe_info = _run_probe_isolated(ws_dir, probe_cmd, probe_timeout, all_scrubs)
        with open(os.path.join(cand_dir, "probe.json"), "w", encoding="utf-8") as fh:
            json.dump({"cand_id": cand_id, "task_id": entry["task_id"], **probe_info}, fh, indent=2)
            fh.write("\n")

        copied_artifacts: list[str] = []
        if artifact_globs:
            art_dir = os.path.join(cand_dir, "artifacts")
            for root, dirs, files in os.walk(ws_dir):
                dirs[:] = [d for d in dirs if d != ".git"]
                rel_r = _norm_rel(os.path.relpath(root, ws_dir))
                for fname in files:
                    rel_f = fname if rel_r == "." else f"{rel_r}/{fname}"
                    if _matches_any(rel_f, artifact_globs):
                        dst_a = os.path.join(art_dir, rel_f)
                        os.makedirs(os.path.dirname(dst_a), exist_ok=True)
                        shutil.copy2(os.path.join(root, fname), dst_a)
                        copied_artifacts.append(rel_f)

        candidates.append(
            {
                "cand_id": cand_id,
                "task_id": entry["task_id"],
                "diff_bytes": len(patch.encode("utf-8")),
                "probe_passed": probe_info["passed"],
                "artifacts": sorted(copied_artifacts),
            }
        )

    manifest = {"bundle_dir": bundle_root, "candidate_count": len(candidates), "candidates": candidates}
    with open(os.path.join(bundle_root, "judge_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")
    return manifest


def compute_scorecard(eval_dir: str, grades_path: str, out_md: str) -> dict[str, Any]:
    eval_dir = os.path.abspath(eval_dir)
    prereg = load_verified_preregistration(eval_dir)
    with open(os.path.join(eval_dir, ".sealed", "key_map.json"), "r", encoding="utf-8") as fh:
        key_map = json.load(fh)
    with open(grades_path, "r", encoding="utf-8") as fh:
        raw_grades = json.load(fh)

    leak_path = os.path.join(eval_dir, ".sealed", "leak_audit.json")
    leak_report = {"leak_free": None, "leaks": [], "never_opened_files": []}
    if os.path.isfile(leak_path):
        with open(leak_path, "r", encoding="utf-8") as fh:
            leak_report = json.load(fh)

    grades_by_cand: dict[str, dict[str, Any]] = {}
    grade_list = raw_grades.get("grades", raw_grades) if isinstance(raw_grades, dict) else raw_grades
    for g in grade_list:
        grades_by_cand[str(g["cand_id"])] = g

    scores_by_cond: dict[str, list[float]] = {"A": [], "B": [], "C": []}
    probes_by_cond: dict[str, list[bool]] = {"A": [], "B": [], "C": []}
    by_task_cond: dict[str, dict[str, list[float]]] = {t: {"A": [], "B": [], "C": []} for t in prereg["tasks"]}
    unblinded_rows: list[dict[str, Any]] = []

    for entry in key_map["entries"]:
        cid = entry["cand_id"]
        if cid not in grades_by_cand:
            raise KeyError(f"Missing judge grade for {cid}")
        g = grades_by_cand[cid]
        score = float(g["score"])
        max_sc = float(prereg.get("max_score", 10.0))
        if not math.isfinite(score) or score < 0.0 or score > max_sc:
            raise ValueError(f"Score {score} for {cid} outside pre-registered finite [0, {max_sc}] range.")
        cond = entry["condition"]
        task_id = entry["task_id"]
        probe_json = os.path.join(eval_dir, "blind_bundle", cid, "probe.json")
        probe_passed: bool | None = None
        if os.path.isfile(probe_json):
            with open(probe_json, "r", encoding="utf-8") as pfh:
                probe_passed = json.load(pfh).get("passed")
                if isinstance(probe_passed, bool):
                    probes_by_cond[cond].append(probe_passed)

        scores_by_cond[cond].append(score)
        by_task_cond[task_id][cond].append(score)
        unblinded_rows.append(
            {
                "task_id": task_id,
                "condition": cond,
                "replicate": entry["replicate"],
                "rep_id": entry["rep_id"],
                "cand_id": cid,
                "score": score,
                "probe_passed": probe_passed,
                "notes": str(g.get("notes", "")),
            }
        )

    unblinded_rows.sort(key=lambda r: (r["task_id"], r["condition"], r["replicate"]))
    cond_summary: dict[str, dict[str, Any]] = {}
    for cond in ("C", "B", "A"):
        vals = scores_by_cond[cond]
        p_vals = probes_by_cond[cond]
        cond_summary[cond] = {
            "context_bytes": key_map["condition_context_bytes"].get(cond, 0),
            "replicates": len(vals),
            "median": round(statistics.median(vals), 3),
            "min": round(min(vals), 3),
            "max": round(max(vals), 3),
            "mean": round(statistics.mean(vals), 3),
            "probe_pass_rate": round(sum(1 for x in p_vals if x) / len(p_vals), 3) if p_vals else None,
        }

    delta = float(prereg["min_median_delta"])
    winner = "C"
    decisions: list[str] = []
    for candidate in ("B", "A"):
        diff = cond_summary[candidate]["median"] - cond_summary[winner]["median"]
        if diff >= delta:
            decisions.append(
                f"KEEP {candidate} over {winner}: median {cond_summary[candidate]['median']} - "
                f"{cond_summary[winner]['median']} = +{diff:.2f} >= {delta:.2f}"
            )
            winner = candidate
        else:
            decisions.append(
                f"PRUNE {candidate} in favor of {winner}: median {cond_summary[candidate]['median']} - "
                f"{cond_summary[winner]['median']} = {diff:+.2f} < +{delta:.2f}"
            )

    extra_text_effects: list[dict[str, Any]] = []
    for task_id, tmap in by_task_cond.items():
        med_c = statistics.median(tmap["C"])
        for larger in ("B", "A"):
            med_l = statistics.median(tmap[larger])
            if med_l < med_c:
                verdict = "hurt"
            elif med_l - med_c >= delta:
                verdict = "helped_above_threshold"
            else:
                verdict = "neutral_below_threshold"
            extra_text_effects.append(
                {
                    "task_id": task_id,
                    "comparison": f"{larger}_vs_C",
                    "median_delta": round(med_l - med_c, 3),
                    "effect": verdict,
                }
            )

    result = {
        "winner_condition": winner,
        "min_median_delta": delta,
        "decisions": decisions,
        "conditions": cond_summary,
        "extra_text_effects": extra_text_effects,
        "leak_free": leak_report.get("leak_free"),
        "never_opened_files": leak_report.get("never_opened_files", []),
        "runs": unblinded_rows,
    }
    with open(os.path.join(eval_dir, "scorecard.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2)
        fh.write("\n")

    lines = [
        "# Context ablation scorecard",
        "",
        f"- Pre-registered threshold: `+{delta:.2f}` median points required to keep a larger instruction set.",
        f"- Winning condition: **{winner}**",
        f"- Transcript leak check: `{leak_report.get('leak_free')}`",
        "",
        "| Condition | Context bytes | Replicates | Median | Range (min..max) | Mean | Probe pass rate |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for cond in ("C", "B", "A"):
        cs = cond_summary[cond]
        p_str = f"{cs['probe_pass_rate'] * 100:.0f}%" if cs["probe_pass_rate"] is not None else "n/a"
        lines.append(
            f"| {cond} | {cs['context_bytes']} | {cs['replicates']} | {cs['median']:.2f} | "
            f"{cs['min']:.2f}..{cs['max']:.2f} | {cs['mean']:.2f} | {p_str} |"
        )
    lines.extend(["", "## Prune decisions", ""])
    lines.extend(f"- {d}" for d in decisions)
    if leak_report.get("never_opened_files"):
        lines.extend(["", "## Never opened in any transcript", ""])
        lines.extend(f"- `{p}`" for p in leak_report["never_opened_files"])

    md_text = "\n".join(lines) + "\n"
    if out_md:
        with open(out_md, "w", encoding="utf-8") as fh:
            fh.write(md_text)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic context inventory and blinded ablation helper.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inv = sub.add_parser("inventory", help="List unstructured agent-facing files and byte sizes.")
    p_inv.add_argument("--repo", default=".", help="Target repository root.")
    p_inv.add_argument("--out", default="", help="Optional JSON output path.")

    p_pre = sub.add_parser("preregister", help="Lock task IDs and median prune rule before running replicates.")
    p_pre.add_argument("--eval-dir", required=True)
    p_pre.add_argument("--tasks", required=True, help="Comma-separated task IDs.")
    p_pre.add_argument("--min-median-delta", type=float, default=2.0)
    p_pre.add_argument("--replicates", type=int, default=3)
    p_pre.add_argument("--max-score", type=float, default=10.0)
    p_pre.add_argument("--force", action="store_true")

    p_prep = sub.add_parser("prepare", help="Create history-free isolated workspaces for A/B/C replicates.")
    p_prep.add_argument("--repo", required=True)
    p_prep.add_argument("--eval-dir", required=True)
    p_prep.add_argument("--spec", required=True, help="JSON spec defining conditions A, B, C.")

    p_leak = sub.add_parser("audit-leaks", help="Check transcripts for opened docs and workspace escapes.")
    p_leak.add_argument("--eval-dir", required=True)
    p_leak.add_argument("--transcripts", required=True, help="Directory holding <rep_id>.jsonl or <rep_id>.log.")

    p_blind = sub.add_parser("blind", help="Package sanitized diffs, probe outputs, and artifacts for judging.")
    p_blind.add_argument("--eval-dir", required=True)
    p_blind.add_argument("--probe-cmd", default="", help="Optional shell command run in an isolated workspace copy.")
    p_blind.add_argument("--artifact-glob", action="append", default=[], help="Optional artifact glob(s) to include.")
    p_blind.add_argument("--probe-timeout", type=int, default=120)

    p_score = sub.add_parser("scorecard", help="Unblind locked grades and apply the pre-registered prune rule.")
    p_score.add_argument("--eval-dir", required=True)
    p_score.add_argument("--grades", required=True, help="JSON file of {cand_id, score, notes} from blind judge.")
    p_score.add_argument("--out-md", default="", help="Optional Markdown scorecard path.")

    ns = parser.parse_args(argv)
    if ns.cmd == "inventory":
        res = scan_inventory(ns.repo)
        if ns.out:
            with open(ns.out, "w", encoding="utf-8") as fh:
                json.dump(res, fh, indent=2)
                fh.write("\n")
    elif ns.cmd == "preregister":
        tasks = [t.strip() for t in ns.tasks.split(",") if t.strip()]
        res = write_preregistration(ns.eval_dir, tasks, ns.min_median_delta, ns.replicates, ns.max_score, ns.force)
    elif ns.cmd == "prepare":
        res = prepare_workspaces(ns.repo, ns.eval_dir, ns.spec)
    elif ns.cmd == "audit-leaks":
        res = audit_transcripts(ns.eval_dir, ns.transcripts)
    elif ns.cmd == "blind":
        res = package_blind_bundle(ns.eval_dir, ns.probe_cmd, ns.artifact_glob, ns.probe_timeout)
    elif ns.cmd == "scorecard":
        res = compute_scorecard(ns.eval_dir, ns.grades, ns.out_md)
    else:
        raise ValueError(f"Unknown subcommand: {ns.cmd}")

    sys.stdout.write(json.dumps(res, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
