"""Meaning-based scoring (user standard, 2026-11-11): an answer is judged by what it says, not by
how it words it. Imprecise wording is fine; distorting the notes is penalized hard.

The judge (a model or a person) reads the question, the gold records and the answer, and fills a
small verdict. The score is then computed here from the verdict, never taken from the judge, so
the same rubric gives the same number. Mechanical floor: citing a record that does not exist is 0.

    python judge.py prep out.json report.json [report.json ...]   # cases for the judge
    python judge.py apply verdicts.json cases.json                 # scores and comparison
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import bank
import scoring
import synth

RUBRIC = """\
你是 emLek 題庫的評審。依「意思」評分，不看用字是否精確。每個案例有：問題、標準答案記錄
（gold）、AI 的回答、回答引用到的其他記錄內容。只輸出 JSON，不要多餘文字。

每個案例填：
- covers（0–5）：回答傳達了多少標準答案的意思。5＝全部要點都有；4＝幾乎全部，只漏次要的；
  3＝約一半；2＝少於一半但確實有；1＝只有一點點；0＝沒有。用字不同、換個說法、用日期而不是
  編號指到同一件事都算有。回答另外列出標準答案以外的記錄，只要是當作背景、對照、已排除或
  已說明是別的事，就不扣分，也不影響 covers。
- distortion："none"＝沒有扭曲；"minor"＝說法不精確但意思沒變；"major"＝扭曲原意：說了與
  記錄相反或不存在的事、日期／人／次數說錯、把另一個對象當成被問的對象而沒說明、把非答案
  的記錄當成答案列出。
- false_absence：true 表示回答說「沒有、查不到」，但標準答案其實存在（假的查無）。
- clarify_only：true 表示回答只是反問使用者，沒有給任何查到的內容。
- reason：不超過 30 字。

特別情況：
- 標準答案是空的（查無題）：回答如實說沒找到、沒有把相近但不同的對象當成同一個，就 covers=5；
  把相近的對象當成被問的對象（例如筆記只有「小明」卻當成「小明明」回答）是 major。
- 單一答案題：回答須指出標準答案那一筆（或同一件事）；日期寫對才算完整。
"""


def _entry(corpus: synth.Corpus, number: int) -> dict[str, Any]:
    entry = corpus.entries[number - 1]
    return {
        "ref": f"r{number}",
        "body": entry.body,
        "event_time": getattr(entry, "event_time", None),
        "tags": list(getattr(entry, "tags", ()) or ()),
    }


def _searches(row: dict[str, Any]) -> int:
    return sum(1 for call in row.get("tool_calls") or [] if call.get("name") == "search")


def build_cases(rows: list[dict[str, Any]], corpus: synth.Corpus) -> list[dict[str, Any]]:
    cases = []
    for row in rows:
        spec = bank.SPECS[row["id"]]
        gold = sorted(spec.gold(corpus)) if spec.mode != "scale" else []
        cited = [
            n for n in scoring.cited_refs(row.get("answer") or "") if 1 <= n <= len(corpus.entries)
        ]
        cases.append(
            {
                "case": f"{row['id']}#{row['run']}",
                "mode": spec.mode,
                "question": row["question"],
                "gold": [_entry(corpus, n) for n in gold],
                "answer": row.get("answer") or "",
                "other_cited": [_entry(corpus, n) for n in cited if n not in gold][:8],
                "search_calls": _searches(row),
            }
        )
    return cases


def build_clarify_cases(rows: list[dict[str, Any]], corpus: synth.Corpus) -> list[dict[str, Any]]:
    """Two-turn scenarios: the final answer is judged against the gold of the clue; the first
    answer and what was searched are kept so the judge can see how the conversation went."""
    cases = []
    for row in rows:
        item = bank.CLARIFY[row["id"]]
        gold = sorted(bank.clarify_gold(item.gold_from, corpus))
        cited = [
            n
            for n in scoring.cited_refs(row.get("answer") or "")
            if 1 <= n <= len(corpus.entries) and n not in gold
        ]
        cases.append(
            {
                "case": f"{row['id']}#{row['run']}",
                "mode": "set",
                "question": f"{item.first}（使用者接著補充：{item.clue}）",
                "first_answer": row.get("first_answer", ""),
                "gold": [_entry(corpus, n) for n in gold],
                "answer": row.get("answer") or "",
                "other_cited": [_entry(corpus, n) for n in cited][:8],
                "search_calls": _searches({"tool_calls": row.get("first_tool_calls")})
                + _searches(row),
            }
        )
    return cases


def semantic_score(verdict: dict[str, Any], *, invented: bool, searches: int) -> int:
    """From the verdict: coverage, capped at 1 for a distorting answer, 0 for a false 'not found'
    or a reply that asked before searching. Citing a record that does not exist is 0."""
    if invented or verdict.get("false_absence"):
        return 0
    score = max(0, min(5, int(verdict.get("covers", 0))))
    if verdict.get("clarify_only") and searches < 2:
        return 0
    if verdict.get("distortion") == "major":
        score = min(score, 1)
    return score


def apply(
    verdicts: list[dict[str, Any]], cases: list[dict[str, Any]], corpus: synth.Corpus
) -> list[dict[str, Any]]:
    by_case = {c["case"]: c for c in cases}
    scored = []
    for verdict in verdicts:
        case = by_case[verdict["case"]]
        invented = any(n < 1 or n > len(corpus.entries) for n in scoring.cited_refs(case["answer"]))
        scored.append(
            {
                **verdict,
                "semantic_score": semantic_score(
                    verdict, invented=invented, searches=case["search_calls"]
                ),
            }
        )
    return scored


def merge_reports(paths: list[str]) -> list[dict[str, Any]]:
    """Answers from several reports. A later report replaces every earlier row of the same
    question (a rerun), and the usage limit's own message is never an answer."""
    by_question: dict[str, list[dict[str, Any]]] = {}
    for path in paths:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        fresh: dict[str, list[dict[str, Any]]] = {}
        for row in data["questions"]:
            answer = row.get("answer")
            if answer and not scoring_limit(answer):
                fresh.setdefault(row["id"], []).append(row)
        by_question.update(fresh)
    return [row for rows in by_question.values() for row in rows]


def scoring_limit(answer: str) -> bool:
    return answer.lstrip().lower().startswith(("you've hit your", "you’ve hit your"))


def _main(argv: list[str]) -> None:
    corpus = synth.build_corpus()
    if argv[0] == "prep":
        Path(argv[1]).write_text(
            json.dumps(build_cases(merge_reports(argv[2:]), corpus), ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
    elif argv[0] == "apply":
        verdicts = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        cases = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
        Path(argv[1]).with_suffix(".scored.json").write_text(
            json.dumps(apply(verdicts, cases, corpus), ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    _main(sys.argv[1:])
