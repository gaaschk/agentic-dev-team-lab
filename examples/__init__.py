"""Bundled example briefs, loaded only when selected."""

from importlib import import_module

EXAMPLES = {
    "loan-crew-pilot": "examples.loan_crew_pilot",
    "loan-submission": "examples.loan_submission",
    "reading-list": "examples.reading_list",
}


def load_brief(name):
    return import_module(EXAMPLES[name]).BRIEF


def load_integration_checks(name):
    return getattr(import_module(EXAMPLES[name]), "CHECKS", None)
