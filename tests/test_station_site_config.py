"""station.site_config: the private seam, and no private default in public code."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from station import site_config  # noqa: E402


def write(document) -> str:
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    with handle:
        json.dump(document, handle)
    return handle.name


DOCUMENT = {
    "owner": "example-owner",
    "repos": ["example-owner/one", "example-owner/two"],
    "services": {"map": "http://map.example.invalid/api"},
    "ssm": {"deny_list": "/example/leak-scan/deny-list"},
    "stations": [{"name": "station-one", "role": "watchers"}],
    "paths": {"fleet": "/var/lib/example/fleet"},
    "areas": {"checkout": {"repo": "example-owner/service", "service": "example-api"}},
}


class SchemaTest(unittest.TestCase):
    def test_every_section_has_a_known_kind(self):
        self.assertEqual(set(site_config.SCHEMA.values()), set(site_config.KINDS))

    def test_the_schema_names_the_deployment_values_the_code_reads(self):
        self.assertEqual(
            set(site_config.SCHEMA),
            {
                "owner", "repos", "sweep_repos", "services", "ssm",
                "stations", "paths", "areas",
            },
        )


class NoDocumentTest(unittest.TestCase):
    def setUp(self):
        self.config = site_config.load_site_config(env={})

    def test_no_document_and_no_override_is_empty(self):
        self.assertEqual(self.config.as_dict(), {})

    def test_a_default_is_returned_when_the_caller_names_one(self):
        self.assertEqual(self.config.get("paths.token_dir", "/tmp/tokens"), "/tmp/tokens")

    def test_a_required_value_raises_instead_of_reading_a_private_default(self):
        with self.assertRaises(site_config.SiteConfigError) as caught:
            self.config.require("owner")
        self.assertIn("has no owner", str(caught.exception))

    def test_membership_answers_without_raising(self):
        self.assertNotIn("owner", self.config)


class DocumentTest(unittest.TestCase):
    def setUp(self):
        self.path = write(DOCUMENT)
        self.addCleanup(os.unlink, self.path)

    def test_the_document_reads_through_the_environment(self):
        config = site_config.load_site_config(env={"LOOM_SITE_CONFIG": self.path})
        self.assertEqual(config.require("owner"), "example-owner")
        self.assertEqual(config.require("repos.1"), "example-owner/two")
        self.assertEqual(config.require("services.map"), "http://map.example.invalid/api")
        self.assertEqual(config.require("paths.fleet"), "/var/lib/example/fleet")

    def test_an_explicit_path_wins_over_the_environment(self):
        config = site_config.load_site_config(
            path=self.path, env={"LOOM_SITE_CONFIG": "/nonexistent/config.json"}
        )
        self.assertEqual(config.require("owner"), "example-owner")

    def test_a_section_is_a_mapping_and_a_dotted_leaf_is_a_plain_value(self):
        config = site_config.load_site_config(path=self.path, env={})
        self.assertEqual(config.section("ssm"), {"deny_list": "/example/leak-scan/deny-list"})
        self.assertEqual(config.require("ssm.deny_list"), "/example/leak-scan/deny-list")

    def test_an_absent_section_is_empty_not_an_error(self):
        config = site_config.load_site_config(path=self.path, env={})
        self.assertEqual(config.section("sweep_repos"), {})

    def test_the_copy_is_independent_of_the_loaded_document(self):
        config = site_config.load_site_config(path=self.path, env={})
        copy = config.as_dict()
        copy["owner"] = "changed"
        self.assertEqual(config.require("owner"), "example-owner")


class AreasTest(unittest.TestCase):
    def setUp(self):
        self.path = write(DOCUMENT)
        self.addCleanup(os.unlink, self.path)

    def test_area_facts_are_found_by_their_dotted_path(self):
        config = site_config.load_site_config(path=self.path, env={})
        self.assertEqual(config.require("areas.checkout.repo"), "example-owner/service")
        self.assertEqual(config.require("areas.checkout.service"), "example-api")

    def test_an_unknown_area_or_fact_raises(self):
        config = site_config.load_site_config(path=self.path, env={})
        with self.assertRaises(site_config.SiteConfigError):
            config.require("areas.backlog")
        with self.assertRaises(site_config.SiteConfigError):
            config.require("areas.checkout.missing")


class ConventionalPathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fleet = Path(self.tmp.name) / "fleet"
        self.fleet.mkdir()
        (self.fleet / "site.json").write_text(
            json.dumps({"owner": "example-owner"}), encoding="utf-8"
        )

    def test_the_delivered_state_volume_file_is_read_without_a_variable(self):
        config = site_config.load_site_config(env={"XDG_STATE_HOME": self.tmp.name})
        self.assertEqual(config.require("owner"), "example-owner")

    def test_the_loom_state_home_is_accepted_too(self):
        config = site_config.load_site_config(env={"LOOM_STATE_HOME": self.tmp.name})
        self.assertEqual(config.require("owner"), "example-owner")

    def test_the_named_document_wins_over_the_conventional_path(self):
        path = write({"owner": "other-owner"})
        self.addCleanup(os.unlink, path)
        config = site_config.load_site_config(
            env={"XDG_STATE_HOME": self.tmp.name, "LOOM_SITE_CONFIG": path}
        )
        self.assertEqual(config.require("owner"), "other-owner")

    def test_a_named_missing_document_still_fails_with_a_conventional_file_present(self):
        with self.assertRaises(site_config.SiteConfigError):
            site_config.load_site_config(
                env={
                    "XDG_STATE_HOME": self.tmp.name,
                    "LOOM_SITE_CONFIG": str(Path(self.tmp.name) / "missing.json"),
                }
            )

    def test_no_state_home_names_no_conventional_path(self):
        self.assertEqual(site_config.default_site_config_path({}), "")


class FailClosedTest(unittest.TestCase):
    def test_a_named_document_that_cannot_be_read_fails(self):
        with self.assertRaises(site_config.SiteConfigError) as caught:
            site_config.load_site_config(env={"LOOM_SITE_CONFIG": "/nonexistent/x.json"})
        self.assertIn("/nonexistent/x.json", str(caught.exception))

    def test_invalid_json_fails(self):
        path = tempfile.mktemp(suffix=".json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.addCleanup(os.unlink, path)
        with self.assertRaises(site_config.SiteConfigError) as caught:
            site_config.load_site_config(path=path, env={})
        self.assertIn("not valid JSON", str(caught.exception))

    def test_a_document_that_is_not_an_object_fails(self):
        path = write(["example-owner/one"])
        self.addCleanup(os.unlink, path)
        with self.assertRaises(site_config.SiteConfigError) as caught:
            site_config.load_site_config(path=path, env={})
        self.assertIn("must be a JSON object", str(caught.exception))

    def test_an_unknown_top_level_section_fails(self):
        path = write({"owner": "example-owner", "repo": ["example-owner/one"]})
        self.addCleanup(os.unlink, path)
        with self.assertRaises(site_config.SiteConfigError) as caught:
            site_config.load_site_config(path=path, env={})
        self.assertIn("unknown site config section", str(caught.exception))
        self.assertIn("repo", str(caught.exception))

    def test_a_section_of_the_wrong_type_fails(self):
        for name, value in (
            ("owner", ["example-owner"]),
            ("repos", "example-owner/one"),
            ("services", {"map": 1}),
            ("stations", ["station-one"]),
            ("areas", {"checkout": "not a map"}),
        ):
            with self.subTest(name):
                path = write({name: value})
                self.addCleanup(os.unlink, path)
                with self.assertRaises(site_config.SiteConfigError) as caught:
                    site_config.load_site_config(path=path, env={})
                self.assertIn(name, str(caught.exception))


class EnvironmentOverrideTest(unittest.TestCase):
    def test_a_string_section_takes_the_raw_environment_value(self):
        config = site_config.load_site_config(env={"LOOM_SITE_OWNER": "example-owner"})
        self.assertEqual(config.require("owner"), "example-owner")

    def test_a_structured_section_takes_json(self):
        env = {
            "LOOM_SITE_REPOS": '["example-owner/one"]',
            "LOOM_SITE_AREAS": '{"checkout": {"repo": "example-owner/service"}}',
        }
        config = site_config.load_site_config(env=env)
        self.assertEqual(config.require("repos.0"), "example-owner/one")
        self.assertEqual(config.require("areas.checkout.repo"), "example-owner/service")

    def test_an_override_wins_over_the_document(self):
        path = write(DOCUMENT)
        self.addCleanup(os.unlink, path)
        config = site_config.load_site_config(
            path=path, env={"LOOM_SITE_OWNER": "other-owner"}
        )
        self.assertEqual(config.require("owner"), "other-owner")
        self.assertEqual(config.require("repos.0"), "example-owner/one")

    def test_a_structured_override_that_is_not_json_fails(self):
        with self.assertRaises(site_config.SiteConfigError) as caught:
            site_config.load_site_config(env={"LOOM_SITE_REPOS": "example-owner/one"})
        self.assertIn("LOOM_SITE_REPOS", str(caught.exception))

    def test_an_override_is_validated_too(self):
        with self.assertRaises(site_config.SiteConfigError) as caught:
            site_config.load_site_config(env={"LOOM_SITE_REPOS": '"a string"'})
        self.assertIn("repos must be list of strings", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
