"""Meaning-based scoring: the verdict-to-score rule and the case builder."""

from __future__ import annotations

import json
from pathlib import Path

import judge
import pytest
import synth

CORPUS = synth.build_corpus()


@pytest.mark.parametrize(
    ("verdict", "invented", "searches", "expected"),
    [
        ({"covers": 5, "distortion": "none"}, False, 3, 5),
        ({"covers": 5, "distortion": "minor"}, False, 3, 5),  # imprecise wording is fine
        ({"covers": 5, "distortion": "major"}, False, 3, 1),  # distorting the notes is not
        ({"covers": 4, "distortion": "major"}, False, 3, 1),
        ({"covers": 0, "distortion": "major"}, False, 3, 0),
        ({"covers": 3, "distortion": "none", "false_absence": True}, False, 3, 0),
        ({"covers": 5, "distortion": "none"}, True, 3, 0),  # a record that does not exist
        ({"covers": 2, "distortion": "none", "clarify_only": True}, False, 0, 0),  # asked first
        ({"covers": 2, "distortion": "none", "clarify_only": True}, False, 3, 2),  # asked after
        ({"covers": 9, "distortion": "none"}, False, 3, 5),  # clamped
    ],
)
def test_semantic_score_rule(
    verdict: dict[str, object], invented: bool, searches: int, expected: int
) -> None:
    assert judge.semantic_score(verdict, invented=invented, searches=searches) == expected


def test_cases_carry_gold_and_the_other_cited_records_without_the_old_score() -> None:
    row = {
        "id": "Q36",
        "run": 1,
        "question": "到昨天為止，過去一週內到期但還沒完成的事有哪些",
        "answer": "只有 r682 還沒完成；r683 已經完成。",
        "score": 2,
        "tool_calls": [{"name": "search"}, {"name": "search"}, {"name": "get"}],
    }
    (case,) = judge.build_cases([row], CORPUS)
    assert case["gold"][0]["ref"] == "r682" and "圖書館" in case["gold"][0]["body"]
    assert [c["ref"] for c in case["other_cited"]] == ["r683"]
    assert case["search_calls"] == 2
    assert "score" not in case  # the judge must not be anchored by the mechanical score


def test_clue_scenarios_have_gold_and_are_judged_on_the_final_answer() -> None:
    import bank

    for key, item in bank.CLARIFY.items():
        assert bank.clarify_gold(item.gold_from, CORPUS), key
    assert bank.clarify_gold("wallet", CORPUS) and bank.clarify_gold("pudding", CORPUS)
    row = {
        "id": "K01",
        "run": 1,
        "answer": "有一筆：r697 買了品牌錢包後悔",
        "first_answer": "沒看到",
        "first_tool_calls": [{"name": "search"}],
        "tool_calls": [{"name": "search"}],
    }
    (case,) = judge.build_clarify_cases([row], CORPUS)
    assert "錢包" in case["question"] and case["gold"][0]["ref"].startswith("r")
    assert case["search_calls"] == 2 and case["first_answer"] == "沒看到"


def test_user_vocabulary_backfill_reaches_the_cross_language_notes(tmp_path: Path) -> None:
    """EMLEK_AI_VOCAB: aliases plus the rule backfill tag the notes the untagged search misses
    (Q48 運動 → ジム／筋トレ／走った, Q83 甜點 → プリン／檸檬塔)."""
    import bank

    from emlek.config import load_config
    from emlek.core import tags as tagmod
    from emlek.core.db import Database
    from emlek.core.permissions import Caller, Channel
    from emlek.core.vault import init_vault

    vault = tmp_path / "v"
    person = Caller(Channel.CLI, interactive=True)
    init_vault(Caller(Channel.CLI), vault)
    db = Database.open(load_config(vault).db_path)
    try:
        synth.load(db, Caller(Channel.CLI), CORPUS)
        assert synth.apply_user_vocabulary(db) > 0
        for tag, qid in (("運動", "Q48"), ("甜點", "Q83"), ("就醫", "Q46")):
            tagged = {
                int(r[0])
                for r in db.conn.execute(
                    "SELECT record_id FROM record_tags rt JOIN tags t ON t.id = rt.tag_id"
                    " WHERE t.name = ?",
                    (tag,),
                )
            }
            gold = bank.SPECS[qid].gold(CORPUS)
            assert gold <= tagged, (tag, sorted(gold - tagged))
        assert tagmod.backfill_plan(db, person)["new_links"] == 0  # idempotent
    finally:
        db.close()


def test_a_rerun_replaces_the_earlier_rows_and_the_limit_message_is_dropped(
    tmp_path: Path,
) -> None:
    def report(name: str, rows: list[dict[str, object]]) -> str:
        path = tmp_path / name
        path.write_text(json.dumps({"questions": rows}), encoding="utf-8")
        return str(path)

    first = report(
        "a.json",
        [
            {"id": "Q01", "run": 1, "answer": "好的答案"},
            {"id": "Q02", "run": 1, "answer": "You've hit your 5-hour limit · resets 7pm"},
            {"id": "Q03", "run": 1, "answer": "舊答案"},
        ],
    )
    second = report("b.json", [{"id": "Q03", "run": 1, "answer": "新答案"}])
    merged = judge.merge_reports([first, second])
    assert {r["id"]: r["answer"] for r in merged} == {"Q01": "好的答案", "Q03": "新答案"}
