import json
from unittest import TestCase
from unittest.mock import Mock

from team_agents.decision_advice import draft_decision

BRIEF = ("Build one local Python web app with server-rendered pages, one SQLite database, "
         "server-side borrower and staff sessions, and a one-command startup.")
DETAILS = {
    "blocked_features": ["staff_review", "payments"],
    "issues": {"staff_review": ["The draft has no canonical browser routes."],
               "payments": ["The old proposal used header-based identity."]},
    "prior_note": "Keep role checks on the server.",
}
DIRECT = {
    "classification": "routine",
    "reason": "The brief already specifies the web architecture and identity boundary.",
    "owner_choice": "",
    "directives": [
        "Build the server-rendered Python app with one SQLite database and one startup command.",
        "Get identity from the server-side session and have the integration lead choose the routes.",
    ],
}


class DecisionAdviceTests(TestCase):
    def test_lending_style_memo_is_repaired_once_into_direct_instruction(self):
        memo = {**DIRECT, "directives": [
            "Subject: Alignment on architecture and ownership for Fictional Lending Web Demo",
            "Decision needed (owner): Do we enforce the server-rendered approach?",
            "Next step after your confirmation: circulate this note by [date].",
        ]}
        ask = Mock(side_effect=[json.dumps(memo), json.dumps(DIRECT)])
        result = draft_decision(BRIEF, DETAILS, ask=ask)
        self.assertEqual(result["draft"], "\n\n".join(DIRECT["directives"]))
        self.assertEqual(result["owner_choice"], "")
        self.assertEqual(ask.call_count, 2)
        prompt = ask.call_args.args[1]
        self.assertIn("The previous reply was rejected", prompt)
        self.assertIn("Keep role checks on the server.", prompt)
        self.assertIn("The draft has no canonical browser routes.", prompt)
        self.assertNotIn("Subject: Alignment", prompt)

    def test_genuine_choice_stays_out_of_the_copyable_reply(self):
        choice = "Should hosting be expanded beyond localhost?"
        ask = Mock(return_value=json.dumps({
            "classification": "authority", "reason": "Public hosting is not in the brief.",
            "owner_choice": choice,
            "directives": ["Continue on localhost and leave public hosting out of this run."],
        }))
        advice = draft_decision(BRIEF, DETAILS, ask=ask)
        self.assertEqual(advice["owner_choice"], choice)
        self.assertNotIn(choice, advice["draft"])
        ask.assert_called_once()

    def test_reject_reconfirmation_instead_of_exposing_the_bad_draft(self):
        for paragraph in ("Team,", "Do we approve the one-command startup",
                          "Proceed after your confirmation.", "Reply with changes by [date].",
                          "Decision needed (owner): choose the route names."):
            with self.subTest(paragraph=paragraph):
                ask = Mock(return_value=json.dumps({**DIRECT, "directives": [paragraph]}))
                with self.assertRaisesRegex(ValueError, "paste-ready"):
                    draft_decision(BRIEF, DETAILS, ask=ask)
                self.assertEqual(ask.call_count, 2)

    def test_routine_reply_cannot_reopen_a_choice(self):
        ask = Mock(return_value=json.dumps({**DIRECT, "owner_choice": "Confirm server-rendered pages."}))
        with self.assertRaisesRegex(ValueError, "paste-ready"):
            draft_decision(BRIEF, DETAILS, ask=ask)
