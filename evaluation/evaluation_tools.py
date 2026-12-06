"""Public entry points to the deployed evaluator's patch, artifact and scoring steps."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.canonical_patch import generate_canonical_patch, write_canonical_patch
from backend.evaluation_models import SCORED_FAILURE_CASE_RUN_STATUSES


WEIGHTS = {"easy": 1, "medium": 3, "hard": 5}


def rank_reports(reports: list[dict], *, expected_cases: int = 200) -> list[dict]:
    """Aggregate finalized cases; rank is one plus the number of higher scores."""
    if not reports or expected_cases < 1:
        raise ValueError("Provide reports and a positive expected case count")
    rows, reference, teams = [], None, set()
    for report in reports:
        team = report["team_name"]
        if not isinstance(team, str) or not team.strip() or team in teams:
            raise ValueError("Each report needs a distinct, nonempty team_name")
        teams.add(team)
        cases = report["cases"]
        if len(cases) != expected_cases:
            raise ValueError(f"{team}: expected {expected_cases} finalized cases")
        inventory, counts = {}, dict.fromkeys(WEIGHTS, 0)
        for case in cases:
            case_id, difficulty, status = case["case_id"], case["difficulty"], case["status"]
            if not isinstance(case_id, str) or not case_id or case_id in inventory:
                raise ValueError(f"{team}: missing or duplicate case_id")
            if difficulty not in WEIGHTS:
                raise ValueError(f"{team}: unknown difficulty {difficulty!r}")
            if status not in SCORED_FAILURE_CASE_RUN_STATUSES | {"succeeded"}:
                raise ValueError(f"{team}: unresolved or unknown status {status!r}")
            inventory[case_id] = difficulty
            if status == "succeeded":
                counts[difficulty] += 1
        if reference is None:
            reference = inventory
        elif inventory != reference:
            raise ValueError("All teams must use the same cases and difficulty labels")
        passed = sum(counts.values())
        rows.append({"team_name": team, "passed": passed,
                     "pass_rate": passed / expected_cases,
                     "weighted_score": sum(counts[level] * weight for level, weight in WEIGHTS.items()),
                     "max_score": sum(WEIGHTS[level] for level in inventory.values()),
                     "passed_by_difficulty": counts})
    for row in rows:
        row["rank"] = 1 + sum(other["weighted_score"] > row["weighted_score"] for other in rows)
    # Alphabetical display within a shared rank is not a ranking tie-breaker.
    return sorted(rows, key=lambda row: (-row["weighted_score"], row["team_name"]))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    patch = commands.add_parser("patch", help="Extract a canonical patch from prepared worktrees")
    patch.add_argument("--original", type=Path, required=True)
    patch.add_argument("--modified", type=Path, required=True)
    patch.add_argument("--output", type=Path, required=True)
    patch.add_argument("--normalized", action="store_true", help="Allow unchanged links in normalized Debian source")
    score = commands.add_parser("score", help="Rank normalized finalized per-case reports")
    score.add_argument("--reports", type=Path, required=True, help="JSON array of team reports")
    score.add_argument("--expected-cases", type=int, default=200)
    verify = commands.add_parser("verify-artifacts", help="Inspect saved build outputs; never run an agent or build")
    verify.add_argument("--baseline", type=Path, required=True)
    verify.add_argument("--output", type=Path, required=True)
    verify.add_argument("--result", type=Path, required=True)
    verify.add_argument("--boundary", type=Path, required=True)
    verify.add_argument("--llvm-review", action="store_true", help="Use the explicit LLVM-aware review inspector")
    args = parser.parse_args(argv)
    try:
        if args.command == "patch":
            candidate = generate_canonical_patch(args.original, args.modified,
                                                allow_unchanged_symlinks=args.normalized)
            write_canonical_patch(args.output, candidate)
            result = {"changed_paths": list(candidate.changed_paths), "size_bytes": candidate.size_bytes}
        elif args.command == "score":
            result = rank_reports(json.loads(args.reports.read_text(encoding="utf-8")),
                                  expected_cases=args.expected_cases)
        else:
            if args.llvm_review:
                from backend.llvm_artifacts import verify_formal_artifacts
            else:
                from backend.formal_artifacts import verify_formal_artifacts
            result = verify_formal_artifacts(
                args.baseline, args.output,
                json.loads(args.result.read_text(encoding="utf-8")),
                json.loads(args.boundary.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
