import contextlib
import io
import json
import unittest
from unittest.mock import Mock, patch

from factory import cli, preview
from factory.state import STAGES


class WorkflowDefinitionTests(unittest.TestCase):
    def test_command_matches_runtime_stage_order_prerequisites_and_gates(self):
        output = io.StringIO()
        error = io.StringIO()
        factory_factory = Mock(side_effect=AssertionError("factory construction is forbidden"))
        with (
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(error),
            patch.object(cli, "Repository") as repository,
            patch.object(cli, "Store") as store,
            patch.object(cli, "create_agents") as agents,
            patch.object(cli, "load_recipe") as load_recipe,
            patch.object(cli.sources, "read_issue") as read_issue,
            patch.object(cli.sources, "_github_origin") as github_origin,
            patch.object(cli.sources, "git_run") as git_run,
            patch.object(preview, "deployment") as deployment,
        ):
            status = cli.main(["workflow"], factory_factory=factory_factory)

        self.assertEqual(status, 0)
        self.assertEqual(error.getvalue(), "")
        definition = json.loads(output.getvalue())
        self.assertEqual(definition["schema_version"], 1)
        stages = definition["stages"]
        self.assertEqual([item["name"] for item in stages], list(STAGES))
        common_gates = [
            "all_predecessors_pass",
            "worker_artifact",
            "independent_review_pass",
            "deterministic_checks_pass",
            "model_data_consent",
        ]
        requirements_index = STAGES.index("requirements")
        stage_gates = {
            "implement": ["independently_reviewed_issue_adopt", "spec_recipe_digest_if_configured"],
            "preview": ["operator_recipe", "spec_recipe_digest_if_configured"],
            "verify": [
                "operator_recipe_matches_approved_preview",
                "preview_authorization_valid",
                "all_configured_checks_pass",
                "spec_recipe_digest_if_configured",
            ],
        }
        for index, (stage, name) in enumerate(zip(stages, STAGES)):
            self.assertEqual(stage["position"], index + 1)
            self.assertEqual(stage["prerequisites"], list(STAGES[:index]))
            expected_gates = list(common_gates)
            if index >= requirements_index:
                expected_gates.append("issue_bound")
            expected_gates.extend(stage_gates.get(name, []))
            self.assertEqual(stage["required_gates"], expected_gates)
        self.assertNotIn("commands", definition)
        self.assertNotIn("argv", definition)
        self.assertIn("--allow-model-data", definition["execution_policy"]["model_data_consent"])
        self.assertIn("independently reviewed adopt", definition["execution_policy"]["issue_adoption"])
        self.assertIn("serve", definition["execution_policy"]["holdout_scenario"])
        factory_factory.assert_not_called()
        repository.assert_not_called()
        store.assert_not_called()
        agents.assert_not_called()
        load_recipe.assert_not_called()
        read_issue.assert_not_called()
        github_origin.assert_not_called()
        git_run.assert_not_called()
        deployment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
