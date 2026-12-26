"""AMD 能力以真实快照为准，静态配置和用户视图共用同一判定。"""
import copy

from labmon import caps, collect, config, health, overview, users
from tests.fixtures import host_entry, isolated
from tests.sizes import SmallTest


class RocmCapsTest(SmallTest):
    def setUp(self):
        isolated(self)
        self.now = 1700000000
        self.profile = caps.CAP_PROFILES["rocm_linux"]
        self.cfg = config.host_defaults(dict(self.profile.cfg))

    def entry(self, st):
        return host_entry(self.cfg, dict(st, t=self.now, host=self.cfg["id"]), now=self.now)

    def test_runtime_and_first_failure(self):
        for info, expected in (({"gpus": []}, "cpu"), ({"gpus": [], "gpus_stale": True}, None),
                               ({"gpus": [{"backend": "mig"}]}, "cuda"), ({"gpus": [{"backend": "mps"}]}, "mps")):
            self.assertEqual(caps.host_runtime({"status": {"info": info}}).accel, expected)
        st = dict(info=dict(gpus=[], gpus_stale=True, gpu_backend="rocm", gpu_error="cli_missing"), gpu_procs_ok=False)
        e = self.entry(st)
        rt = caps.host_runtime(e)
        self.assertEqual(rt.accel, "rocm")
        self.assertIn("amd-smi", caps.supports(caps.caps_of_entry(e), "rocm_gpu", runtime=rt)[1])
        self.assertTrue(health._resource_hits({}, e, self.now)[0]["gpus_stale"])
        self.assertEqual(caps.caps_of_entry(e), caps.host_caps(self.cfg))

    def test_permissions_and_status(self):
        st = dict(self.profile.runtime_status, gpu_procs=[dict(owner="job", job="hidden", hpid=70707,
                                                              project="other", uuid="rocm-test", mb=None)])
        e = self.entry(st)
        rt = caps.host_runtime(e)
        self.assertTrue(caps.supports(caps.caps_of_entry(e), "rocm_gpu", runtime=rt)[0])
        self.assertIn("AMD", caps.supports(caps.host_caps(caps.CAP_PROFILES["scm_self"].cfg), "keepalive", runtime=rt)[1])
        original = copy.deepcopy(e)
        for admin in (True, False, False, True):
            view = users._clean_host(e, set(), admin=admin)
            self.assertEqual(caps.host_runtime(view), rt)
            self.assertEqual("hpid" in view["status"]["gpu_procs"][0], admin)
            self.assertEqual(e, original)

    def test_collect_and_history(self):
        st = copy.deepcopy(self.profile.runtime_status)
        for stale in (False, True):
            st["info"]["gpus_stale"] = stale
            e = self.entry(st)
            e["worker_up"] = True
            hd, rec = {"ok": True}, {}
            sample = {"gpu": [{"index": 1, "uuid": "rocm-test", "mem_used": 0, "util": None}]}
            collect._probe_resources(self.cfg, sample, hd, rec, {self.cfg["id"]: e}, {}, [], self.now, project=None)
            self.assertEqual(hd["gpus"][0]["backend"], "rocm")
            self.assertEqual(rec["mem"], [] if stale else [0])
            self.assertEqual(rec["util"], [] if stale else [None])
            rows = overview._series(e, st, self.now)
            self.assertEqual(len(rows[-1]["gpu"]), 0 if stale else 1)
            self.now += 60
