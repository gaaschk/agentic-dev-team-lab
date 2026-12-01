import json
from threading import Barrier
import unittest

from workflows.feature_crews import run


class FeatureCrewTests(unittest.TestCase):
    def simulate(self, *, overlap=False, cycle=False, ignore=False, reject=False):
        design_barrier = Barrier(2)
        build_barrier = Barrier(2)
        events = []
        features = [
            {"id": f, "title": f, "acceptance": [f"{f} works"], "depends_on": deps}
            for f, deps in (("draft", ["submit"] if cycle else []), ("status", []),
                            ("submit", ["draft", "status"]))
        ]

        def decide(_, task, *, stage, **kwargs):
            payload = json.loads(task.rsplit("\n", 1)[-1])
            events.append(stage)
            if stage == "Product backlog":
                result = {"epics": [{"title": "Fictional loans", "features": features}]}
            elif stage == "Feature crew staffing":
                result = {"crews": [{"feature": f["id"], "lead": "architect", "critic": "qa",
                                     "builder": "implementer"} for f in features]}
            else:
                feature, phase = stage.split(": ", 1)
                if phase == "design":
                    if feature != "submit":
                        design_barrier.wait(timeout=3)
                    result = {"interface": "initial interface", "plan": f"Build {feature}"}
                elif phase == "cross-crew challenge":
                    self.assertEqual(set(payload["designs"]), {"draft", "status", "submit"})
                    result = {"findings": [{"target": "draft", "concern": "Return the draft ID"}]
                              if feature == "submit" else []}
                elif phase == "reply and revise":
                    if feature == "draft":
                        self.assertEqual(payload["inbox"][0]["from_feature"], "submit")
                    result = {"interface": "revised interface", "plan": f"Revise {feature}",
                              "answers": [{"finding_id": m["finding_id"], "answer": "Fixed"}
                                          for m in payload["inbox"]] if not ignore else [],
                              "blockers": []}
                else:
                    self.assertEqual(phase, "build preview")
                    self.assertEqual(payload["designs"]["draft"]["interface"], "revised interface")
                    if feature == "submit":
                        self.assertEqual(set(payload["dependency_files"]), {"draft", "status"})
                    else:
                        build_barrier.wait(timeout=3)
                    result = {"files": [{"path": "draft.py" if overlap else f"{feature}.py",
                                         "content": "pass"}]}
            return json.dumps(result)

        answers = iter([True, not reject])
        return run("Create a fictional loan application", decide=decide,
                   approve=lambda _: next(answers), emit=lambda _: None), events

    def test_parallel_collaboration_then_dependency_order(self):
        result, events = self.simulate()
        self.assertEqual(result["collaboration"]["waves"], [["draft", "status"], ["submit"]])
        self.assertEqual(result["verification"], "NOT_RUN")
        self.assertEqual(len(result["implementation_preview"]["files"]), 3)
        self.assertLess(events.index("status: build preview"), events.index("submit: build preview"))

    def test_refuses_dependency_cycle(self):
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.simulate(cycle=True)

    def test_refuses_unanswered_cross_crew_challenge(self):
        with self.assertRaisesRegex(ValueError, "every challenge"):
            self.simulate(ignore=True)

    def test_refuses_overlapping_file_ownership(self):
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            self.simulate(overlap=True)

    def test_rejected_design_never_runs_builders(self):
        result, events = self.simulate(reject=True)
        self.assertIsNone(result)
        self.assertFalse(any("build preview" in stage for stage in events))
