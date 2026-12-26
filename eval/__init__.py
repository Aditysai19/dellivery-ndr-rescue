"""Offline evaluation harness for Dellivery NDR Rescue (Part 4 / M5).

Modules:
  * ``eval.corpus``  - deterministic, reconstructed 300-conversation corpus;
  * ``eval.harness`` - runs cases through the real FastAPI eval hooks with
                       FakeTMS + RulesExtractor and scores the results;
  * ``eval.run_eval`` - CLI that writes the JSON + markdown reports.
"""

from eval.corpus import EvalCase, build_corpus, load_corpus, save_corpus
from eval.harness import EVAL_NOW, render_markdown, run_eval

__all__ = [
    "EVAL_NOW",
    "EvalCase",
    "build_corpus",
    "load_corpus",
    "render_markdown",
    "run_eval",
    "save_corpus",
]
