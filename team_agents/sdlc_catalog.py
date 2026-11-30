"""Versioned, provider-neutral SDLC patterns the Project Manager compares.

Sources are knowledge, never authority to act. `support` says what this lab can
actually run: "executable" (the host can build every step), "partial" (only the
part named in `limits` runs), or "knowledge_only" (the PM may weigh or defer it,
never select it). `steps` lists the registered step types a pattern may use."""

VERSION = "2026-11.2"

SOURCES = {
    "asdlc_spec": "https://asdlc.io/patterns/the-spec/",
    "asdlc_pbi": "https://asdlc.io/patterns/the-pbi/",
    "asdlc_gates": "https://asdlc.io/patterns/context-gates/",
    "anthropic_artifact_gates": "https://assets.claude.com/5f640b0ae71b855ddd9989d43952da707f62866f.pdf",
    "building_effective_agents": "https://www.anthropic.com/research/building-effective-agents",
    "scrum_guide": "https://scrumguides.org/scrum-guide.html",
    "sre_canarying": "https://sre.google/workbook/canarying-releases/",
    "design_sprint": "https://designsprintkit.withgoogle.com/methodology/overview",
    "tdd_by_example": ("https://www.pearson.com/en-us/subject-catalog/p/"
                       "test-driven-development-by-example/P200000009421/9780321146533"),
}

PATTERNS = {
    "spec_anchored_change": {
        "support": "partial",
        "limits": "The brief must supply the baseline spec and scoped change. The managed "
                  "runtime does not fetch repositories or enforce spec/patch publication.",
        "steps": ("advise",),
        "summary": "Separate the lasting behavior contract from this run's delta; "
                   "verify new behavior and preserved invariants.",
        "fit": "A bounded change to an existing feature with an observable baseline contract.",
        "poor_fit": "Greenfield exploration or an existing project with no trusted baseline context.",
        "tradeoffs": "Makes continuity reviewable at the cost of maintaining one small living spec.",
        "evidence": "The supplied baseline spec, a scoped delta, and separate evidence for new "
                    "behavior and preserved behavior.",
        "sources": ("asdlc_spec", "asdlc_pbi", "asdlc_gates"),
    },
    "direct_delivery": {
        "support": "executable",
        "steps": ("advise",),
        "summary": "The standard gated jobs only, with optional specialist advice.",
        "fit": "Clear, low-risk work whose acceptance criteria are already observable.",
        "poor_fit": "Unclear intent, a defect nobody has reproduced, or changes to stored data.",
        "tradeoffs": "Fewest handoffs and cost; finds problems only at review.",
        "evidence": "Approved plan and design, then a review verdict on the exact proposal.",
        "sources": ("building_effective_agents", "anthropic_artifact_gates"),
    },
    "test_first_fix": {
        "support": "executable",
        "limits": "Needs a host-owned checker for this run; it checks declarative data, not code.",
        "steps": ("check", "advise"),
        "summary": "Show the defect with a failing check, revise until it passes, retest.",
        "fit": "A specific, reproducible defect with a known correct behavior.",
        "poor_fit": "Exploratory work, or no deterministic check exists for the behavior.",
        "tradeoffs": "Strong evidence and a bounded loop; costs a checker and extra attempts.",
        "evidence": "The check fails on the baseline, then passes on the final exact proposal.",
        "sources": ("tdd_by_example", "building_effective_agents"),
    },
    "discovery_prototype": {
        "support": "executable",
        "limits": "The prototype is a file preview made before plan; a person judges it at a gate that "
                  "feeds plan. It is never run or published.",
        "steps": ("advise", "prototype", "gate"),
        "summary": "Retire the biggest uncertainty with a throwaway prototype a person judges first.",
        "fit": "Ambiguous requests where users, value, or the first slice are unknown.",
        "poor_fit": "Well-specified fixes; urgent work where a wrong guess is cheap to undo.",
        "tradeoffs": "Spends a step and a human decision up front to avoid building the wrong thing.",
        "evidence": "A person accepts the prototype at a gate before the release plan is written.",
        "sources": ("design_sprint", "anthropic_artifact_gates"),
    },
    "thin_slices": {
        "support": "partial",
        "limits": "One slice per run; the next slice is a new run that cites this one's evidence.",
        "steps": ("advise", "gate"),
        "summary": "Deliver the smallest useful increment, inspect it, then adapt the next one.",
        "fit": "Large or evolving goals that can be split into independently useful increments.",
        "poor_fit": "Changes that are only useful all at once, such as a cut-over.",
        "tradeoffs": "Faster feedback and smaller risk per run; more runs and coordination.",
        "evidence": "Advice that scopes this slice reaches the plan job before it is approved.",
        "sources": ("scrum_guide",),
    },
    "independent_review": {
        "support": "executable",
        "limits": "Reviews run one after another in this runtime, not concurrently; each sees only "
                  "the proposal and approved criteria, never another review.",
        "steps": ("review",),
        "summary": "Several independent reviewers judge the same exact proposal.",
        "fit": "Higher-consequence changes where one reviewer's blind spot is costly.",
        "poor_fit": "Trivial changes; reviewers with the same expertise add little.",
        "tradeoffs": "More confidence and more cost; every reviewer must PASS to publish.",
        "evidence": "A PASS from each assigned reviewer on the final exact proposal.",
        "sources": ("building_effective_agents", "anthropic_artifact_gates"),
    },
    "rehearsed_migration": {
        "support": "partial",
        "limits": "Produces a rehearsal plan only. With a host checker it rehearses on synthetic data; "
                  "it never touches real data and never rolls anything out.",
        "steps": ("advise", "check", "gate"),
        "summary": "Rehearse a data change and its rollback where it cannot hurt, then gate it.",
        "fit": "Changes to stored data or schemas where a mistake is hard to undo.",
        "poor_fit": "Pure code changes with no stored state.",
        "tradeoffs": "Slower, with a mandatory human decision; catches data loss before it happens.",
        "evidence": "Rehearsal or rollback evidence that a person accepts at a gate.",
        "sources": ("sre_canarying", "anthropic_artifact_gates"),
    },
    "canary_rollout": {
        "support": "knowledge_only",
        "limits": "This lab never deploys, so no rollout step exists.",
        "steps": (),
        "summary": "Release to a small share of traffic, compare against a control, roll back on regression.",
        "fit": "Production services with real traffic and automated rollback.",
        "poor_fit": "Anything this lab produces: it has no production environment.",
        "tradeoffs": "Limits the blast radius of a bad release; needs traffic, metrics, and rollback.",
        "evidence": "Canary versus control metrics and a rollback decision.",
        "sources": ("sre_canarying",),
    },
    "incident_to_intent": {
        "support": "partial",
        "limits": "Works from the incident text in the brief; no access to production systems or logs.",
        "steps": ("advise", "gate"),
        "summary": "Turn an incident description into the intent and acceptance criteria of a fix.",
        "fit": "Briefs that describe an outage or failure rather than a desired behavior.",
        "poor_fit": "Feature requests with no failure to learn from.",
        "tradeoffs": "Keeps fixes tied to what failed; limited by what the brief reports.",
        "evidence": "Advice that restates the incident as criteria reaches the plan job.",
        "sources": ("scrum_guide", "anthropic_artifact_gates"),
    },
}


def selectable(name):
    return PATTERNS[name]["support"] != "knowledge_only"
