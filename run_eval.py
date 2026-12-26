"""CLI: run the real 300-conversation eval and write JSON + markdown reports.

Default (real eval set, scored against the provided gold labels):
    python -m eval.run_eval
    python -m eval.run_eval --out-json eval/results.json --out-md docs/eval_report.md
    python -m eval.run_eval --include-results
    python -m eval.run_eval --corpus path/to/other_real_set.jsonl

The old synthetic 300-case corpus is kept ONLY for internal regression tests. It is
not an accuracy claim and is never written to README or docs/eval_report.md:
    python -m eval.run_eval --synthetic
    python -m eval.run_eval --synthetic --dump-corpus eval/corpus_300.json

Exit code is 0 only when every conversation passes every check.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from eval.corpus import build_corpus, load_corpus, save_corpus
from eval.harness import render_markdown as render_synthetic_markdown
from eval.harness import run_eval as run_synthetic_eval
from eval.real_eval import (
    REAL_CORPUS_PATH,
    REAL_CORPUS_SOURCE,
    load_real_cases,
    render_markdown as render_real_markdown,
    run_real_eval,
)

ROOT = Path(__file__).resolve().parent.parent
SYNTHETIC_SOURCE = (
    "internal regression tests only — synthetic reconstructed corpus "
    "(NOT an accuracy claim)"
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _run_synthetic(args: argparse.Namespace) -> int:
    if args.corpus is not None:
        cases = load_corpus(args.corpus)
        source = f"internal regression tests only — custom synthetic corpus file {args.corpus.name}"
    else:
        cases = build_corpus()
        source = SYNTHETIC_SOURCE
    report = run_synthetic_eval(cases, include_results=args.include_results, corpus_source=source)

    out_json = args.out_json or (ROOT / "eval" / "regression_results.json")
    out_md = args.out_md or (ROOT / "docs" / "regression_report.md")
    _write(out_json, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    _write(out_md, render_synthetic_markdown(report))

    summary = report["summary"]
    print(
        f"INTERNAL REGRESSION TESTS ONLY (synthetic corpus, not an accuracy claim): "
        f"{summary['passed']}/{summary['total']} passed ({summary['accuracy'] * 100:.1f}%) — "
        f"offline FakeTMS + {report['extractor']['name']} extractor "
        f"({report['extractor']['calls']} extractor calls)"
    )
    print(f"Wrote {out_json}")
    print(f"Wrote {out_md}")
    return 0 if summary["failed"] == 0 else 1


def _run_real(args: argparse.Namespace) -> int:
    if args.corpus is not None:
        records = load_real_cases(args.corpus)
        source = f"custom real-eval corpus file {args.corpus.name} (gold labels as provided)"
    else:
        records = None
        source = REAL_CORPUS_SOURCE
    report = run_real_eval(
        records=records,
        corpus_path=args.corpus,
        include_results=args.include_results,
        corpus_source=source,
    )

    out_json = args.out_json or (ROOT / "eval" / "results.json")
    out_md = args.out_md or (ROOT / "docs" / "eval_report.md")
    _write(out_json, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    _write(out_md, render_real_markdown(report))

    summary = report["summary"]
    print(
        f"Real eval: {summary['passed']}/{summary['total']} passed "
        f"({summary['accuracy'] * 100:.1f}%) — offline FakeTMS + "
        f"{report['extractor']['name']} extractor ({report['extractor']['calls']} extractor calls)"
    )
    print("By reason code:")
    for reason, row in report["by_reason_code"].items():
        print(f"  {reason:<28} {row['passed']:>3}/{row['total']:<3} {row['accuracy'] * 100:5.1f}%")
    print("By gold action:")
    for action, row in report["by_action"].items():
        print(f"  {action:<28} {row['passed']:>3}/{row['total']:<3} {row['accuracy'] * 100:5.1f}%")
    print("By language:")
    for language, row in report["by_language"].items():
        print(f"  {language:<28} {row['passed']:>3}/{row['total']:<3} {row['accuracy'] * 100:5.1f}%")
    print(f"Wrote {out_json}")
    print(f"Wrote {out_md}")
    print("Note: live Gemini and live TMS were NOT tested by this run.")
    return 0 if summary["failed"] == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Dellivery NDR Rescue eval: real 300-conversation set by default"
    )
    parser.add_argument(
        "--synthetic",
        action="store_true",
        help="run the old synthetic 300-case corpus (internal regression tests only; not an accuracy claim)",
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        default=None,
        help=(
            "real-eval JSONL file (default: eval/real_conversations.jsonl); "
            "with --synthetic, a synthetic corpus JSON file"
        ),
    )
    parser.add_argument(
        "--dump-corpus",
        type=Path,
        default=None,
        help="write the synthetic internal-regression corpus as JSON to this path and exit",
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=None,
        help=(
            "where to write the JSON report (default: eval/results.json for the real eval; "
            "eval/regression_results.json for --synthetic)"
        ),
    )
    parser.add_argument(
        "--out-md",
        type=Path,
        default=None,
        help=(
            "where to write the markdown report (default: docs/eval_report.md for the real eval; "
            "docs/regression_report.md for --synthetic)"
        ),
    )
    parser.add_argument(
        "--include-results",
        action="store_true",
        help="include per-conversation results in the JSON report",
    )
    args = parser.parse_args(argv)

    if args.dump_corpus is not None:
        cases = build_corpus()
        save_corpus(cases, args.dump_corpus)
        print(f"Wrote synthetic internal-regression corpus ({len(cases)} cases) -> {args.dump_corpus}")
        return 0

    if args.synthetic:
        return _run_synthetic(args)
    return _run_real(args)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["REAL_CORPUS_PATH", "REAL_CORPUS_SOURCE", "SYNTHETIC_SOURCE", "main"]
