import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from scripts.experiment import check_effects


def load(directory):
    meta = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
    rows = [
        check_effects(json.loads(line)) for line in (directory / "attempts.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    attempts = {(row["case_id"], row["attempt"]): row for row in rows}
    grade_file = directory / "grades.json"
    if grade_file.exists():
        for item in json.loads(grade_file.read_text(encoding="utf-8")):
            key = (item["case_id"], item["attempt"])
            grade, rationale = item["grade"], item["rationale"]
            if key not in attempts or type(grade) is not int or grade not in {0, 1, 2} or not rationale.strip():
                raise ValueError(f"Invalid grade for {key}")
            if attempts[key]["semantic_grade"] is not None:
                raise ValueError(f"Duplicate grade for {key}")
            attempts[key].update(semantic_grade=grade, semantic_rationale=rationale)
    return meta, attempts



def profile_summary(rows):
    failures = Counter(
        key for row in rows
        for checks in [row["effect_checks"], *(step["checks"] for step in row["steps"])]
        for key, result in checks.items() if result is False
    )
    graded = [row["semantic_grade"] for row in rows if row["semantic_grade"] is not None]
    return {
        "automatic_pass": sum(row["automatic_pass"] for row in rows),
        "graded": len(graded), "semantic_points": sum(graded), "semantic_max": 2 * len(graded),
        "failed_checks": dict(failures),
    }


def compare(baseline, candidate):
    base_meta, base = load(baseline)
    next_meta, alternative = load(candidate)
    settings = ("model", "hashes", "attempts", "limit", "random_seed")
    if (base_meta["config"], next_meta["config"]) != ("baseline", "candidate"):
        raise ValueError("Provide baseline and candidate evaluation directories in that order.")
    if base.keys() != alternative.keys() or any(base_meta[key] != next_meta[key] for key in settings):
        raise ValueError("Evaluation runs use different cases, attempts, implementation or model.")
    result = defaultdict(list)
    for (case_id, attempt), row in sorted(base.items()):
        other = alternative[(case_id, attempt)]
        result[case_id].append({
            "attempt": attempt, "baseline_pass": row["automatic_pass"], "candidate_pass": other["automatic_pass"],
            "baseline_semantic": row["semantic_grade"], "candidate_semantic": other["semantic_grade"],
            "baseline_rationale": row["semantic_rationale"], "candidate_rationale": other["semantic_rationale"],
        })
    scored = [
        alternative[key]["semantic_grade"] - base[key]["semantic_grade"]
        for key in base if base[key]["semantic_grade"] is not None and alternative[key]["semantic_grade"] is not None
    ]
    return {
        "paired_attempts": len(base), "scored_pairs": len(scored),
        "semantic_delta": sum(scored) if scored else None,
        "baseline": profile_summary(base.values()), "candidate": profile_summary(alternative.values()),
        "automatic_delta": sum(alternative[key]["automatic_pass"] - base[key]["automatic_pass"] for key in base),
        "changed_outcomes": sum(alternative[key]["automatic_pass"] != base[key]["automatic_pass"] for key in base),
        "cases": result,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.baseline, args.candidate), ensure_ascii=False, indent=2))
