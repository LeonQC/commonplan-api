"""Offline contract tests. Never invoke live Terraform or AWS."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import release
import stagingctl
from staging import cdc_init


class CdcTests(unittest.TestCase):
    def test_registration_waits_for_a_running_task(self):
        ready = {"connector": {"state": "RUNNING"}, "tasks": [{"state": "RUNNING"}]}
        config = {"database.password": "${env:CDC_DATABASE_PASSWORD}"}
        with patch.object(cdc_init, "request", side_effect=[
            {}, {}, {**ready, "tasks": []}, ready
        ]) as request, patch.object(cdc_init.time, "sleep"):
            cdc_init.register("http://connect:8083", config)
        self.assertEqual(request.call_count, 4)
        url, payload = request.call_args_list[1].args
        self.assertEqual(url, "http://connect:8083/connectors/commonplan-outbox/config")
        self.assertEqual(json.loads(payload), config)

    def test_failed_connector_task_is_not_healthy(self):
        status = {"connector": {"state": "RUNNING"}, "tasks": [{"state": "FAILED"}]}
        with patch.object(cdc_init, "request", side_effect=[{}, {}, status]):
            with self.assertRaisesRegex(SystemExit, "failed"):
                cdc_init.register("http://connect:8083", {})

    def test_registration_retries_rebalance_then_times_out(self):
        error = cdc_init.HTTPError("http://connect", 409, "rebalance", {}, None)
        with patch.object(cdc_init, "request", side_effect=[{}, error, {}, error]), \
             patch.object(cdc_init.time, "monotonic", side_effect=[0, 1, 2, 181]), \
             patch.object(cdc_init.time, "sleep"):
            with self.assertRaisesRegex(SystemExit, "Timed out"):
                cdc_init.register("http://connect:8083", {})

    def test_init_requires_both_services_and_uses_private_network(self):
        config = {
            "region": "test", "cluster": "cluster", "subnets": ["private"],
            "services": {"kafka": "broker", "debezium": "connect"},
            "tasks": {"cdc-init": "init:1"}, "groups": {"cdc-init": "sg-init"},
        }
        with patch.object(stagingctl, "aws") as aws:
            with self.assertRaises(SystemExit):
                stagingctl.setup({**config, "services": {}}, "cdc-init")
            aws.assert_not_called()
        result = {"tasks": [{"containers": [{"name": "cdc-init", "exitCode": 0}]}]}
        with patch.object(stagingctl, "check_services") as check, \
             patch.object(stagingctl, "aws", side_effect=[{"tasks": [{"taskArn": "init"}]}, None, result]) as aws:
            stagingctl.setup(config, "cdc-init")
            check.assert_called_once_with(config, ("kafka", "debezium"))
            args = aws.call_args_list[0].args
            network = json.loads(args[args.index("--network-configuration") + 1])["awsvpcConfiguration"]
            self.assertEqual(network, {"subnets": ["private"], "securityGroups": ["sg-init"], "assignPublicIp": "DISABLED"})

    def test_unhealthy_connect_blocks_registration(self):
        config = {"region": "test", "cluster": "cluster", "services": {"debezium": "connect"},
                  "tasks": {"debezium": "connect:1"}}
        service = {"serviceName": "connect", "taskDefinition": "connect:1", "runningCount": 1,
                   "desiredCount": 1, "deployments": [{"rolloutState": "COMPLETED"}]}
        with patch.object(stagingctl, "aws", side_effect=[
            {"services": [service]}, {"taskArns": ["connect"]}, {"tasks": [{"healthStatus": "UNHEALTHY"}]}
        ]):
            with self.assertRaisesRegex(SystemExit, "not healthy"):
                stagingctl.check_services(config, ("debezium",))


class ReleaseTests(unittest.TestCase):
    def test_service_build_targets(self):
        root = release.HERE.parents[1]
        for service in release.SERVICES:
            with self.subTest(service=service):
                tag = f"commonplan-{service}:build"
                local = release.build_command(service, tag)
                publish = release.build_command(service, tag, push=True)
                self.assertIn("--load", local)
                self.assertNotIn("--push", local)
                self.assertEqual(publish, ["--push" if x == "--load" else x for x in local])
                self.assertEqual(local[local.index("-t") + 1], tag)
                if service == "auth":
                    self.assertEqual(local[-1], str(root / "auth_service"))
                    self.assertNotIn("--target", local)
                elif service == "gateway":
                    self.assertEqual(local[-3:], ["-f", str(release.HERE / "Dockerfile.gateway"), str(root / "deploy")])
                    self.assertNotIn("--target", local)
                else:
                    self.assertEqual(local[-3:], ["--target", service, str(root / "backend")])
        with self.assertRaises(ValueError):
            release.build_command("unknown", "example:test")

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.current = self.root / "a.tfvars"
        self.candidate = self.root / "b.tfvars"
        self.images = {
            name: f"123456789012.dkr.ecr.us-east-1.amazonaws.com/commonplan-key22/{name}@sha256:" + "a" * 64
            for name in release.SERVICES
        }
        release.write_manifest(self.current, self.images)
        self.next = {key: value[:-64] + "b" * 64 for key, value in self.images.items()}
        release.write_manifest(self.candidate, self.next)

    def test_one_service_and_rollback(self):
        for service in release.SERVICES:
            with self.subTest(service=service):
                output = self.root / service
                release.release(argparse.Namespace(service=service, current=self.current,
                                                   candidate=self.candidate, output=output))
                self.assertEqual(release.manifest(output), {**self.images, service: self.next[service]})
                release.release(argparse.Namespace(service=service, current=output,
                                                   candidate=self.current, output=output.with_suffix(".old")))
                self.assertEqual(release.manifest(output.with_suffix(".old")), self.images)

    def test_refuses_foreign_repo_and_overwrite(self):
        self.candidate.write_text(self.candidate.read_text().replace("commonplan-key22", "foreign"))
        with self.assertRaises(ValueError):
            release.release(argparse.Namespace(service="api", current=self.current,
                                               candidate=self.candidate, output=self.root / "out"))
        with self.assertRaises(FileExistsError):
            release.write_manifest(self.current, self.next)
        self.assertEqual(release.manifest(self.current), self.images)

    def test_no_cloud_on_preview(self):
        for args in (["plan", str(self.current), str(self.root / "plan")], ["web-publish", "web.zip"]):
            with patch("sys.argv", ["release.py", *args]), patch("subprocess.run") as run:
                release.main()
                run.assert_not_called()

    def test_web_archive(self):
        origin = "https://api.staging.example.com"
        (self.root / "pnpm-lock.yaml").touch()

        def build(cmd, **kwargs):
            self.assertEqual(kwargs["env"]["VITE_AUTH_BASE_URL"], origin)
            self.assertEqual(kwargs["env"]["VITE_API_BASE_URL"], origin)
            dist = Path(cmd[-1])
            dist.mkdir()
            (dist / "index.html").touch()

        output = self.root / "web.zip"
        with patch("subprocess.run", side_effect=build):
            release.package(argparse.Namespace(checkout=self.root, origin=origin, output=output))
        with ZipFile(output) as archive:
            self.assertEqual(archive.namelist(), ["index.html"])
            self.assertEqual(archive.comment, origin.encode())
        with patch("release.stagingctl.checked_stack", return_value={"region": "us-east-1"}), \
             patch("release.stagingctl.tf_output", side_effect=[{"app_id": "test", "branch": "staging"},
                                                                 {"api": "https://api.other.example.com"}]), \
             patch("release.stagingctl.aws") as aws:
            with self.assertRaises(ValueError):
                release.web_publish(output)
            aws.assert_not_called()


if __name__ == "__main__":
    unittest.main()
