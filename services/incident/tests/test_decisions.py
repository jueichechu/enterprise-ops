import os
import unittest
from unittest.mock import patch

import httpx
from langgraph.checkpoint.memory import InMemorySaver

from enterpriseops_incident.incident_runtime import decision_trace, incident_graph


class DecisionRecovery(unittest.TestCase):
    def test_resume_at_failed_turn_without_repeating_successful_read(self):
        def view(request):
            return httpx.Response(200, json={"fingerprint": "current", "delivery": None, "decision": None,
                                             "proposal": {"expires_at": "2099-01-01T00:00:00Z"}})

        turns = []

        def choose(client, path, fingerprint, step):
            turns.append(step)
            if len(turns) == 2:
                raise httpx.ReadTimeout("response lost")
            return {"step": step, "decision_limit": 4, "call_id": str(step), "usage": {"totalTokenCount": 10},
                    "selected_tool": "read_release" if step == 1 else "escalate", "verified": True}

        saver = InMemorySaver()
        config = {"configurable": {"thread_id": "test"}}
        with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(view)) as client, \
                patch.dict(os.environ, ENTERPRISEOPS_INCIDENT_TOOL_CHOICE="1", ENTERPRISEOPS_PRUNE_STATE="1"), \
                patch("enterpriseops_incident.incident_runtime.observe_tool", choose):
            graph = incident_graph(client, "/proposal", "current", saver)
            with self.assertRaises(httpx.ReadTimeout):
                graph.invoke({"status": "started", "events": []}, config)
            saved = graph.get_state(config).values
            self.assertEqual(len(saved["decisions"]), 1)
            self.assertNotIn("tool_observation", saved)
            self.assertNotIn("usage", saved["decisions"][0])
            self.assertEqual(saved["decisions"][0]["call_id"], "1")
            recovered = incident_graph(client, "/proposal", "current", saver).invoke(None, config)
            self.assertEqual(turns, [1, 2, 2])
            self.assertEqual(recovered["status"], "escalated")
            self.assertEqual(recovered["events"][-1]["reason"], "model_requested_escalation")

    def test_receipt_reconstruction_is_read_only_and_rechecks_assignment(self):
        receipt = {"step": 1, "call_id": "one", "selected_tool": "read_release", "decision_limit": 4,
                   "provider": "synthetic", "usage": {"totalTokenCount": 44}}
        compact = {"call_id": "one", "decision_limit": 4, "selected_tool": "read_release",
                   "verified": True, "reference": "deployment/v1"}
        state = {"decisions": [compact]}
        full = {**receipt, **compact}
        old = {"decisions": [full], "tool_observation": full}

        def view(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/proposal/tool-choice/pin")
            self.assertEqual(request.url.params["step"], "1")
            return httpx.Response(200, json=receipt)

        with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(view)) as client:
            self.assertEqual(decision_trace(client, "/proposal", "pin", state), old)
            self.assertEqual(decision_trace(client, "/proposal", "pin", old), old)
            self.assertNotIn("tool_observation", state)
            self.assertNotIn("usage", compact)
            receipt["call_id"] = "replaced"
            with self.assertRaisesRegex(ValueError, "assignment changed"):
                decision_trace(client, "/proposal", "pin", state)
