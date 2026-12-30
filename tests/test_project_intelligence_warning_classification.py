"""Regression: warning classification must not treat negations/locks as defects.

`_classify_warning_text` drives the severity of `ai-team inspect` warnings and
the planner's input. Doc lines routinely say "review не блокирует мерж",
"режим не сломан" or "под той же блокировкой задачи"; matching
"блокир/сломан/потер" there produced false `critical_defect` warnings.
Hard Russian rules ("Никогда не...", "Не менять...") were downgraded to
`note` because the infinitive/imperative forms were not in the prohibition
patterns.
"""
from ai_team.project_intelligence import _classify_warning_text


def _kind(text: str) -> tuple[str, str, bool]:
    kind, severity, critical, _reasons = _classify_warning_text(text)
    return kind, severity, critical


NEGATED_OR_LOCK_CASES = [
    "обязательный CI зелёный, независимое review не блокирует",
    "восстанавливает их под той же блокировкой задачи",
    "старый текстовый режим не сломан",
    "the review does not block the merge",
    "the build is not broken",
    "при откате данные не потеряются",
    "нет потери данных при обычном запуске",
    "lock file блокировка не должна быть symlink",
]


def test_negated_or_locked_words_are_not_critical_defects():
    for text in NEGATED_OR_LOCK_CASES:
        kind, severity, critical = _kind(text)
        assert kind != "critical_defect", text
        assert critical is False, text


def test_real_blocker_still_critical_defect():
    # Guards against over-correcting the negation heuristic.
    for text in (
        "a blocker in the deploy path",
        "это блокер в пайплайне",
        "Один из блокеров остался открытым",
        "Блокеры списка: два",
        "two blockers in the deploy path",
        "risk of data loss on rollback",
        "the build is broken",
        "critical: the index is corrupted",
    ):
        kind, _severity, critical = _kind(text)
        assert kind == "critical_defect", text
        assert critical is True, text


def test_blocker_plural_stem_does_not_match_lock():
    # "блокер" as a stem must not match "блокировка/блокирует" (lock).
    kind, _severity, critical = _kind("под той же блокировкой задачи")
    assert kind != "critical_defect"
    assert critical is False


NEGATED_WITH_GAP_CASES = [
    "This is not a blocker.",
    "This is not a blocker, just noise.",
    "Этот файл не является блокером.",
    "Он не будет блокером в пайплайне.",
    "This is definitely not a blocker.",
    "Это совсем не критичный баг.",
    "This is not a critical issue.",
    "This is not a data loss.",
]


def test_negation_with_intermediate_words_is_not_critical_defect():
    # Negation may be separated from the noun by a copula/modal, a determiner
    # or an adverb ("not a blocker", "не является блокером", "совсем не критичный").
    for text in NEGATED_WITH_GAP_CASES:
        kind, _severity, critical = _kind(text)
        assert kind != "critical_defect", text
        assert critical is False, text


def test_negation_does_not_hide_a_later_real_blocker():
    text = "This is not a blocker, but the deploy has a real blocker in it."
    kind, _severity, critical = _kind(text)
    assert kind == "critical_defect", text
    assert critical is True, text


RUSSIAN_HARD_RULES = [
    "Никогда не делай force push, не переписывай историю.",
    "Не менять origin, Git-историю или рабочее дерево другого проекта.",
    "Не удаляй открытые PR без причины.",
]


def test_hard_russian_rules_are_constraints_not_notes():
    # Regression: before the fix all three fell through to `note`.
    for text in RUSSIAN_HARD_RULES:
        kind, _severity, critical = _kind(text)
        assert kind != "note", text
        assert critical is True, text


def test_russian_imperative_rule_is_architecture_constraint():
    # "Никогда не"/"Не менять" hit the prohibition branch explicitly.
    # "Не удаляй ..." can also match the loose incompatibility prefix `\bудал`;
    # both are critical constraint kinds, only `note` was the defect.
    for text in (
        "Никогда не делай force push, не переписывай историю.",
        "Не менять origin, Git-историю или рабочее дерево другого проекта.",
    ):
        kind, _severity, critical = _kind(text)
        assert kind == "architecture_constraint", text
        assert critical is True, text


def test_plain_observation_stays_note():
    kind, _severity, critical = _kind("Dispatcher запускает этапы по очереди.")
    assert kind == "note"
    assert critical is False


NEGATED_AFTER_CASES = [
    # Regression: the negation came AFTER the keyword ("потери данных нет"),
    # the before-only window still flagged the whole line as critical_defect.
    "Review не блокирует мерж, ничего не сломано, потери данных нет.",
    "потери данных нет при обычном запуске",
    "Данных потерь нет.",
    "Data loss does not occur.",
    "There is no data loss in normal operation.",
]


def test_negation_after_keyword_is_not_critical_defect():
    for text in NEGATED_AFTER_CASES:
        kind, _severity, critical = _kind(text)
        assert kind != "critical_defect", text
        assert critical is False, text


AFFIRMED_DEFECT_WITH_LATER_NEGATION = [
    "Потери данных возможны, но не критичны.",
    "Это не блокер, но потери данных возможны.",
    "The build is not broken, but data loss occurred.",
    "Data loss is not the only risk.",
]


def test_affirmed_defect_with_later_negation_stays_critical():
    # Guards against over-correcting: a later "not" must not hide an
    # affirmed defect earlier in the same line.
    for text in AFFIRMED_DEFECT_WITH_LATER_NEGATION:
        kind, _severity, critical = _kind(text)
        assert kind == "critical_defect", text
        assert critical is True, text


POST_NEGATED_FIX_STATE = [
    # Regression: "is not fixed/resolved/closed" describes the keyword's state
    # (an unfixed blocker is still a blocker), not its absence. The generic
    # `is not` in _POST_NEGATION must not swallow these (#278).
    "The blocker is not fixed yet.",
    "The blocker is not fixed.",
    "The critical issue is not fixed.",
    "Data loss is not fixed.",
]


def test_post_negation_of_fix_state_stays_critical():
    for text in POST_NEGATED_FIX_STATE:
        kind, _severity, critical = _kind(text)
        assert kind == "critical_defect", text
        assert critical is True, text
