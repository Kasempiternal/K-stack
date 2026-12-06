import json
import os
import subprocess
import tempfile
import unittest

import prove_context as pc


class ProveContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(self.tmp.name, "sample_repo")
        self.eval_dir = os.path.join(self.tmp.name, "eval")
        os.makedirs(self.repo, exist_ok=True)

        files = {
            "AGENTS.md": "# Root rules\nRun tests.\nNever import internal/secret from cmd.\n",
            ".cursor/rules/always.mdc": "---\nalwaysApply: true\n---\nAlways check boundaries.\n",
            ".cursor/rules/scoped.mdc": "---\nalwaysApply: false\n---\nScoped hint.\n",
            ".agents/skills/extra-guide/SKILL.md": "---\nname: extra-guide\ndescription: Extra prose\n---\nLong prose.\n",
            "docs/ARCHITECTURE.md": "# Architecture\nLayered packages.\n",
            "src/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        }
        for rel, body in files.items():
            full = os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(body)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_inventory_tiers_and_byte_counts(self) -> None:
        inv = pc.scan_inventory(self.repo)
        by_path = {f["path"]: f for f in inv["files"]}
        expected_tiers = {
            "AGENTS.md": "always_on",
            ".cursor/rules/always.mdc": "always_on",
            ".cursor/rules/scoped.mdc": "on_demand",
            ".agents/skills/extra-guide/SKILL.md": "on_demand",
            "docs/ARCHITECTURE.md": "repo_doc",
        }
        self.assertEqual(set(by_path.keys()), set(expected_tiers.keys()))
        for rel, tier in expected_tiers.items():
            self.assertEqual(by_path[rel]["tier"], tier)
        self.assertEqual(inv["totals_bytes"]["all"], sum(f["bytes"] for f in inv["files"]))

    def test_preregister_tamper_detection_and_prepare_guard(self) -> None:
        spec_path = os.path.join(self.tmp.name, "spec.json")
        with open(spec_path, "w", encoding="utf-8") as fh:
            json.dump({"conditions": {"A": {}, "B": {}, "C": {}}}, fh)

        with self.assertRaises(FileNotFoundError):
            pc.prepare_workspaces(self.repo, self.eval_dir, spec_path)

        pc.write_preregistration(self.eval_dir, ["t1"], 2.0, 3, 10.0, force=False)
        with self.assertRaises(FileExistsError):
            pc.write_preregistration(self.eval_dir, ["t1"], 1.0, 3, 10.0, force=False)

        prereg_file = os.path.join(self.eval_dir, "preregistration.json")
        with open(prereg_file, "r", encoding="utf-8") as fh:
            tampered = json.load(fh)
        tampered["min_median_delta"] = 0.1
        with open(prereg_file, "w", encoding="utf-8") as fh:
            json.dump(tampered, fh)
        with self.assertRaises(ValueError):
            pc.load_verified_preregistration(self.eval_dir)

    def test_end_to_end_history_free_blind_ablation_and_prune_rule(self) -> None:
        pc.write_preregistration(self.eval_dir, ["task_add"], 2.0, 3, 10.0, force=True)
        spec_path = os.path.join(self.tmp.name, "spec.json")
        spec = {
            "conditions": {
                "A": {},
                "B": {"remove_paths": [".agents/skills/**", "docs/ARCHITECTURE.md"]},
                "C": {
                    "remove_paths": [".agents/skills/**", ".cursor/**", "docs/ARCHITECTURE.md"],
                    "replace_text": {"AGENTS.md": "Run `python3 -m unittest`.\n"},
                },
            }
        }
        with open(spec_path, "w", encoding="utf-8") as fh:
            json.dump(spec, fh)

        manifest = pc.prepare_workspaces(self.repo, self.eval_dir, spec_path)
        self.assertEqual(manifest["run_count"], 9)
        for run in manifest["runs"]:
            self.assertNotIn("condition", run)
            log_out = subprocess.check_output(["git", "log", "--oneline"], cwd=run["workspace"], text=True).strip()
            self.assertEqual(len(log_out.splitlines()), 1)
            self.assertIn("baseline", log_out)

        with open(os.path.join(self.eval_dir, ".sealed", "key_map.json"), "r", encoding="utf-8") as fh:
            key_map = json.load(fh)
        self.assertLess(key_map["condition_context_bytes"]["C"], key_map["condition_context_bytes"]["B"])
        self.assertLess(key_map["condition_context_bytes"]["B"], key_map["condition_context_bytes"]["A"])

        tx_dir = os.path.join(self.tmp.name, "tx")
        os.makedirs(tx_dir, exist_ok=True)
        for entry in key_map["entries"]:
            ws = entry["workspace"]
            with open(os.path.join(ws, "src", "calc.py"), "a", encoding="utf-8") as fh:
                fh.write("\ndef mul(a: int, b: int) -> int:\n    return a * b\n")
            tx_body = (
                '{"role":"system","content":"Loaded AGENTS.md and .cursor/rules/always.mdc"}\n'
                '{"tool":"read_file","path":".cursor/rules/scoped.mdc"}\n'
            )
            with open(os.path.join(tx_dir, f"{entry['rep_id']}.jsonl"), "w", encoding="utf-8") as tfh:
                tfh.write(tx_body)

        leak_summary = pc.audit_transcripts(self.eval_dir, tx_dir)
        self.assertTrue(leak_summary["leak_free"])
        self.assertEqual(leak_summary["opened_count"], 1)
        self.assertEqual(leak_summary["never_opened_count"], 4)
        self.assertEqual(leak_summary["system_prompt_only_count"], 2)

        bundle = pc.package_blind_bundle(
            self.eval_dir,
            probe_cmd="python3 -c 'import sys; sys.path.insert(0, \"src\"); import calc; assert calc.mul(3, 4) == 12'",
            artifact_globs=["src/calc.py"],
            probe_timeout=30,
        )
        self.assertEqual(bundle["candidate_count"], 9)
        for cand in bundle["candidates"]:
            self.assertTrue(cand["probe_passed"])
            patch_path = os.path.join(bundle["bundle_dir"], cand["cand_id"], "diff.patch")
            with open(patch_path, "r", encoding="utf-8") as pfh:
                patch_text = pfh.read()
            self.assertIn("def mul", patch_text)
            self.assertNotIn("rep_", patch_text)
            self.assertNotIn(self.eval_dir, patch_text)

        # Case 1: A beats B by +1.0 (< 2.0 threshold), B beats C by +2.5 (>= 2.0 threshold) -> B wins, A is pruned!
        target_scores = {"C": [6.0, 6.5, 6.0], "B": [8.5, 8.5, 9.0], "A": [9.5, 9.0, 9.5]}
        cursors = {"A": 0, "B": 0, "C": 0}
        grades = []
        for entry in key_map["entries"]:
            c = entry["condition"]
            sc = target_scores[c][cursors[c]]
            cursors[c] += 1
            grades.append({"cand_id": entry["cand_id"], "score": sc, "notes": "clean"})
        grades_path = os.path.join(self.tmp.name, "grades.json")
        with open(grades_path, "w", encoding="utf-8") as fh:
            json.dump({"grades": grades}, fh)

        md_out = os.path.join(self.tmp.name, "scorecard.md")
        card = pc.compute_scorecard(self.eval_dir, grades_path, md_out)
        self.assertEqual(card["winner_condition"], "B")
        self.assertIn(".agents/skills/extra-guide/SKILL.md", card["never_opened_files"])
        self.assertTrue(os.path.isfile(md_out))

        # Verify leak detection fires on missing transcript and on sealed/cross-replicate access
        missing_dir = os.path.join(self.tmp.name, "empty_tx")
        os.makedirs(missing_dir, exist_ok=True)
        self.assertFalse(pc.audit_transcripts(self.eval_dir, missing_dir)["leak_free"])

        first_rep = key_map["entries"][0]["rep_id"]
        with open(os.path.join(tx_dir, f"{first_rep}.jsonl"), "a", encoding="utf-8") as tfh:
            tfh.write('{"cmd":"cat .sealed/key_map.json"}\n')
        dirty = pc.audit_transcripts(self.eval_dir, tx_dir)
        self.assertFalse(dirty["leak_free"])

        # Verify NaN score rejection and path-traversal rejection in replace_text
        bad_grades = [{"cand_id": e["cand_id"], "score": float("nan")} for e in key_map["entries"]]
        bad_grades_path = os.path.join(self.tmp.name, "nan_grades.json")
        with open(bad_grades_path, "w", encoding="utf-8") as fh:
            json.dump({"grades": bad_grades}, fh)
        with self.assertRaises(ValueError):
            pc.compute_scorecard(self.eval_dir, bad_grades_path, "")

        bad_spec_path = os.path.join(self.tmp.name, "bad_spec.json")
        with open(bad_spec_path, "w", encoding="utf-8") as fh:
            json.dump({"conditions": {"A": {"replace_text": {"../escape.md": "bad"}}, "B": {}, "C": {}}}, fh)
        in_repo_eval = os.path.join(self.repo, ".kstack", "ablation")
        pc.write_preregistration(in_repo_eval, ["task_add"], 2.0, 1, 10.0, force=True)
        with self.assertRaises(ValueError):
            pc.prepare_workspaces(self.repo, in_repo_eval, bad_spec_path)
        self.assertEqual(pc.prepare_workspaces(self.repo, in_repo_eval, spec_path)["run_count"], 3)


if __name__ == "__main__":
    unittest.main()
