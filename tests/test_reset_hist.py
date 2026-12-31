"""历史水印的离线命令、传输与看板契约。"""
from __future__ import annotations

import inspect
import io
import json
import re
import sys
import time
from contextlib import redirect_stderr
from unittest import mock

from labmon import __main__ as cli
from labmon import agent, config, labmon_agent, link, overview, projects, serve, state, users, worker_history, workerctl
from labmon.colab_pool import schedule
from labmon.worker import pure
from tests import fixtures
from tests.sizes import LargeTest, MediumTest, SmallTest


class ResetArgsTest(SmallTest):
    def test_ssh_base_name_source(self):
        ns = {"re": re}
        exec(inspect.getsource(pure.base_name), ns)
        self.assertEqual(ns["base_name"]("step_s2_seed3"), "step")

    @mock.patch.object(cli.dist, "version", lambda: "dev")
    def test_explicit_dur_only(self):
        argv = ["worker", "reset-hist", "sample", "--project", "demo", "--all-tags"]
        with mock.patch.object(cli.client, "run", return_value=0) as run:
            for flags in ([], ["--dur"]):
                self.assertEqual(cli.main(argv + flags), 0)
                method, path, body = run.call_args.args
                self.assertEqual((method, path), ("POST", "/api/worker/reset-hist"))
                self.assertEqual(body.get("dur"), True if flags else None)
                self.assertEqual(serve._worker_args("reset-hist", body), [])
            for bad in (argv[:-1] + ["--dur"], ["worker", "status", "sample", "--dur"]):
                with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                    cli.main(bad)
        for val in (0, 1, "true", None):
            with self.assertRaises(users.Denied):
                serve._worker_args("reset-hist", dict(body, dur=val))
        with self.assertRaises(users.Denied):
            serve._worker_args("status", {"dur": True})


class ResetSSHTest(LargeTest):
    def setUp(self):
        self.root = fixtures.isolated(self, primary=True)
        self.home = self.root / "worker"
        self.path = self.home / "hist_reset.json"
        self.host = config.host_defaults(dict(id="sample", ssh="", worker_home=str(self.home), python=sys.executable))

    def test_cli_handler_ssh_and_board(self):
        projects.put_config("demo", 'id="demo"\n', {}, None)
        who = users.Ident("operator", "admin", frozenset(users.SCOPES), "session", "test", lang="zh-CN")
        handler = object.__new__(serve.Handler)
        body = {"host": "sample", "project": "demo", "tag": "batch", "name": "step_s2"}
        with mock.patch.object(workerctl, "host_conf", return_value=self.host), mock.patch.object(handler, "_cli_done") as done:
            for flags, phrase in (({}, "时长统计不受影响"), ({"dur": True}, "资源峰值与时长统计已重置"), ({}, "--dur")):
                serve.Handler._api_worker(handler, "worker/reset-hist", dict(body, **flags), who)
                result = done.call_args.args[2]
                self.assertEqual(result["rc"], 0, result)
                self.assertIn(phrase, result["out"])
                rules = json.loads(self.path.read_text())["rules"]
                self.assertEqual(rules, worker_history.load_board_hist_resets())
                self.assertEqual(rules[0]["name"], "step")
            self.assertEqual([r.get("dur") for r in rules], [True, None])
            who.lang = "en"
            serve.Handler._api_worker(handler, "worker/reset-hist", dict(body, dur=True), who)
            self.assertIn("duration statistics reset", done.call_args.args[2]["out"])
        result = link.link_for(self.host).op("reset_hist", dict(project="demo", all_tags=True, dur=True))
        self.assertTrue(result["ok"], result)
        self.assertTrue(any(r.get("all_tags") and r.get("dur") for r in json.loads(self.path.read_text())["rules"]))


class ResetTransportTest(MediumTest):
    def setUp(self):
        self.root = fixtures.isolated(self, primary=True)
        self.home = self.root / "worker"
        self.path = self.home / "hist_reset.json"

    def test_agent_and_link_preserve_previous_dur(self):
        host = config.host_defaults(dict(id="sample", transport="agent", worker_home=str(self.home)))
        remote = labmon_agent.LabmonAgent(["https://example.invalid"], "sample", "test", data_root=str(self.root), worker_home=str(self.home))
        spec = dict(project="demo", all_tags=True)
        with mock.patch.object(remote, "ensure_bundle", return_value=(True, "")), \
                mock.patch.object(agent, "dispatch", side_effect=lambda hid, op, payload, **kw: remote.execute_op(op, payload)):
            self.assertFalse(remote.execute_op("reset_hist", dict(spec, dur="false"))["ok"])
            self.assertFalse(self.path.exists())
            result = workerctl.reset_hist([host], **spec, dur=True)[0]
            self.assertEqual(result["rc"], 0, result)
            rule, = json.loads(self.path.read_text())["rules"]
            self.assertTrue(rule["dur"])
            rule["t"] -= 100
            state.save_json(self.path, {"rules": [rule]})
            result = link.link_for(host).op("reset_hist", spec)
            self.assertTrue(result["ok"], result)
        rules = json.loads(self.path.read_text())["rules"]
        self.assertEqual(rules[0], rule)
        self.assertNotIn("dur", rules[1])
        self.assertEqual(pure.normalize_hist_resets(rules), rules)

    def test_old_agent_refuses_dur_before_dispatch(self):
        host = config.host_defaults(dict(id="sample", transport="agent", worker_home=str(self.home)))
        with mock.patch.object(agent, "_active_agent_host", return_value=host), \
                mock.patch.object(agent, "_load_state", return_value={"last_sync": time.time(), "meta": {"agent_ver": "1"}}):
            result = agent.reset_hist(host, "demo", name="step", dur=True)
        self.assertEqual(result["rc"], 2)
        self.assertIn("--dur", result["out"])
        with mock.patch.object(agent, "dispatch", return_value={"ok": True, "rc": 0, "data": {"t": 100}}):
            self.assertNotEqual(agent.reset_hist(host, "demo", name="step", dur=True)["rc"], 0)
            self.assertEqual(agent.reset_hist(host, "demo", name="step")["rc"], 0)

    def test_shared_history_and_pool(self):
        now = time.time()
        row = fixtures.usage_row("step_s1", "demo", now - 3600, now - 600, tag="batch", ram_peak=8)
        overview._keep_usage(state.state_dir(), "source", [row], now, {})
        job = dict(project="demo", job_name="step_s2", hints={})
        for dur in (False, True):
            overview.save_board_hist_reset("demo", "batch", None, now, dur=dur)
            hist = worker_history.resource_history("", {"demo"}, now)
            request = dict(job)
            schedule.estimate_job(request, hist)
            self.assertEqual(request.get("est_min"), None if dur else 50)
        overview.save_board_hist_reset("extra", None, None, now, all_tags=True, dur=True)
        payload = overview._hist_payload(dict(id="sample", standalone=True), [{"id": "demo"}, {"id": "extra"}], now, allowed={"demo"})
        self.assertEqual(payload["resets"], hist[1])
        self.assertEqual(payload["rows"], hist[0])
        self.assertTrue(payload["resets"][0]["dur"])
