"""The Agent Process trace: built from the run file alone, counts equal to the Reporting Agent's report."""
import json
import unittest

import config
import trace_export

RUN = "20261119-014420"


@unittest.skipUnless((config.RUNS_DIR / f"{RUN}.json").exists() and (trace_export.REPORTS / f"{RUN}.json").exists(),
                     "reference run not present")
class TraceExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trace = trace_export.export(RUN)
        cls.report = json.loads((trace_export.REPORTS / f"{RUN}.json").read_text())

    def test_trace_validates_and_matches_the_report(self):
        bad, pairs = trace_export.check(self.trace, self.report)
        self.assertEqual(bad, [])
        self.assertTrue(all(got == want for _, got, want in pairs))

    def test_every_event_has_the_fields_and_a_known_node(self):
        nodes = {n["id"] for n in self.trace["nodes"]}
        for e in self.trace["events"]:
            self.assertTrue(set(trace_export.REQUIRED) <= set(e))
            self.assertIn(e["node"], nodes)

    def test_history_rebuilt_from_the_seed_reproduces_the_answer_key(self):
        key = json.loads((config.RUNS_DIR / f"{RUN}_answer_key.json").read_text())["patterns"]
        rows = self.trace["detection"]["incidents"]
        for p, v in key.items():
            self.assertEqual([r["number"] for r in rows if r["pattern"] == p], v["incidents"])

    def test_cases_follow_one_problem_to_its_outcome(self):
        c = next(c for c in self.trace["cases"] if c["ci"] == "db-prod-01")
        self.assertEqual([r["table"] for r in c["chain"]], ["problem", "kb_knowledge", "change_request"])
        self.assertEqual(c["outcome"], "closed")
        self.assertEqual(next(c for c in self.trace["cases"] if c["id"] == "C7")["outcome"], "rejected at Gate 1")

    def test_gate_events_carry_who_decided(self):
        for e in self.trace["events"]:
            if e["node"].startswith("gate"):
                self.assertTrue(e["agent"].startswith("human: "))


if __name__ == "__main__":
    unittest.main()
