import pytest

from launchplane.own_words import every_sentence, own_words

LEFT = "A credential field or unclassified column is still populated in auditlog.http.request, auditlog.log on the testing copy."


@pytest.mark.parametrize(
    "said",
    [
        LEFT,
        "The installed modules could not be loaded: sale_extra, web_extra.",
        "The testing copy still contains data covered by its anonymization rules.",
        "Could not complete the secret scan on the testing copy.",
    ],
)
def test_a_checks_own_sentence_is_told_without_anything_around_it(said: str) -> None:
    log = (
        f"It ended with code 1.\nPat Example, 12 Main Street\n{said} It left the login lp-example-7 on lp-example-db.\nprofiling: x"
    )
    assert own_words(log) == said


@pytest.mark.parametrize(
    "said",
    [
        "Testing setting shop.private_address changed. Check its test value or key file and refresh testing.",
        LEFT.replace("auditlog.log", "Pat Example, 12 Main Street"),
        "KeyError: Pat Example, 12 Main Street",
        "",
    ],
)
def test_a_settings_name_or_the_sites_own_words_are_not_told(said: str) -> None:
    assert own_words(said) == ""


def test_the_sentences_come_from_the_checks_themselves() -> None:
    assert every_sentence().pattern.count("|") > 15
