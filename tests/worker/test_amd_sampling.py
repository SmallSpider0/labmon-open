"""只使用合成的 AMD SMI 输出，核对协议与每轮调用次数。"""
import json
from pathlib import Path
import subprocess
import tempfile

from labmon.worker import amd, osutil
from tests.sizes import SmallTest


def payloads(indices=(1, 3)):
    return {
        "static": {"gpu_data": [{"gpu": i, "uuid": "rocm-test-%d" % i, "asic": {"market_name": "AMD GPU %d" % i},
                                 "vram": {"size": {"value": 24, "unit": "GiB"}}} for i in indices]},
        "metric": {"gpu_data": [{"gpu": i, "mem_usage": {"total_vram": 24576, "used_vram": {"value": i * 1024, "unit": "MB"}},
                                 "usage": {"gfx_activity": "N/A" if i == 1 else "35 %"}} for i in reversed(indices)]},
        "process": {"gpu_data": [{"gpu": i, "process_list": []} for i in indices]},
    }


def proc(pid, mem):
    return {"process_info": {"pid": pid, "memory_usage": {"vram_mem": mem}, "mem_usage": 999999}}


class Commands:
    def __init__(self, indices=(1, 3)):
        self.data = payloads(indices)
        self.calls = []

    def __call__(self, cmd, timeout, **kw):
        self.calls.append(cmd[1])
        assert 0 < timeout <= 2 and cmd[-1] == "--json"
        val = self.data[cmd[1]]
        if isinstance(val, Exception):
            raise val
        if isinstance(val, str):
            return subprocess.CompletedProcess(cmd, 0, val, "")
        if val is None or ("--usage" in cmd and self.data.get("old")):
            return subprocess.CompletedProcess(cmd, 1, "", "unrecognized arguments" if val else "access denied")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(val), "")


class AmdSamplingTest(SmallTest):
    def test_static_list_and_bdf(self):
        data = payloads()
        rows = data["static"]["gpu_data"]
        del rows[0]["uuid"]
        cli = Commands()
        cli.data.update(data, list=[{"gpu": 3, "uuid": "rocm-test-3"}, {"gpu": 1, "bdf": "0000:01:00.0"}])
        cards = amd.Sampler("amd-smi", cli).cards()
        self.assertEqual(cli.calls, ["static", "list", "metric"])
        self.assertEqual([g["i"] for g in cards], [1, 3])
        self.assertEqual(cards[0], dict(i=1, name="AMD GPU 1", backend="rocm", uuid="rocm-0000:01:00.0",
                                        total=24576, used=1024, free=23552, util=None))
        self.assertEqual((cards[1]["used"], cards[1]["util"]), (3072, 35))
        for invalid in ([], [{"gpu": 1}], [dict(g, uuid="same") for g in rows], [rows[1], rows[1]]):
            with self.assertRaises(amd.SampleError):
                amd.static_cards(invalid)

    def test_units_and_unknown(self):
        for raw in ("N/A", "NOT_SUPPORTED", "", True, None, "NaN", -1, 1e309, "1e1000", {"value": 12, "unit": "W"}):
            self.assertIsNone(amd.number(raw, unit="MiB"))
        self.assertEqual(amd.number("2 MiB", unit="B"), 2)
        self.assertEqual(amd.number({"value": 2097152, "unit": "B"}, unit="MiB"), 2)
        self.assertIsNone(amd.number(101, unit="%"))
        data = payloads([1])
        cards = amd.static_cards(data["static"])
        mem = {"vram_used": 256, "vram_free": 24000}
        row = {"gpu_id": "1", "memory_usage": mem, "engine_usage": {"gfx": {"value": 25, "unit": "%"}}}
        self.assertEqual(amd.metric_cards([row], cards)[0]["free"], 24000)
        for bad in (dict(vram_total=0), dict(vram_used=-1), dict(vram_used=25000), dict(vram_used="N/A"),
                    dict(vram_free=26000), dict(vram_total="NOT_SUPPORTED")):
            with self.assertRaises(amd.SampleError):
                amd.metric_cards([dict(row, memory_usage=dict(mem, **bad))], cards)

    def test_processes(self):
        data = payloads()
        cards = amd.static_cards(data["static"])
        rows = data["process"]["gpu_data"]
        self.assertEqual(amd.process_rows(rows, cards), [])
        rows[0]["process_list"] = [proc(77, 1048576)] * 2
        rows[1]["process_list"] = [proc(77, "N/A"), proc(88, {"value": 2, "unit": "MB"})]
        self.assertEqual(amd.process_rows(rows, cards), [(77, 1, "rocm-test-1"), (77, None, "rocm-test-3"), (88, 2, "rocm-test-3")])
        for invalid in ("NOT_SUPPORTED", None, {}, [proc(-1, 0)], [proc(77, 1), proc(77, 2)]):
            with self.assertRaises(amd.SampleError):
                amd.process_rows([dict(rows[0], process_list=invalid), rows[1]], cards)
        rows[0]["process_list"] = ["No running processes detected"]
        rows[1]["process_list"] = []
        self.assertEqual(amd.process_rows(rows, cards), [])
        rows[0]["process_list"] = "No running processes detected"
        rows[1]["process_list"] = [{"process_info": "No running processes detected"}]
        self.assertEqual(amd.process_rows(rows, cards), [])

    def test_cache_failure_and_recovery(self):
        cli = Commands()
        sampler = amd.Sampler("amd-smi", cli)
        cli.data["old"] = True
        sampler.cards()
        sampler.processes()
        sampler.cards()
        self.assertEqual(cli.calls, ["static", "metric", "metric", "process", "metric"])
        for invalid in (None, "{", " " * 4194305, subprocess.TimeoutExpired("amd-smi", 2), OSError(),
                        [{"gpu": 1}], [{"gpu": 1}, {"gpu": 1}], [{"gpu": 1, "uuid": "different"}, {"gpu": 3}]):
            cli.data["metric"] = invalid
            with self.assertRaises(amd.SampleError):
                sampler.cards()
            self.assertFalse(sampler.static)
            cli.data = payloads()
            self.assertEqual(len(sampler.cards()), 2)
            self.assertEqual(cli.calls[-2:], ["static", "metric"])
        cli.data["process"] = None
        with self.assertRaisesRegex(amd.SampleError, "process_unavailable"):
            sampler.processes()
        self.assertFalse(sampler.static)

    def test_budget_and_d_state(self):
        cli = Commands()
        clock = iter([0, 1, 7])
        with self.assertRaisesRegex(amd.SampleError, "timeout"):
            amd.Sampler("amd-smi", cli, clock=clock.__next__).cards()
        self.assertEqual(cli.calls, ["static"])
        for path in (None, "rocm-smi"):
            with self.assertRaisesRegex(amd.SampleError, "cli_missing"):
                amd.Sampler(path, cli).cards()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td, "77")
            root.mkdir()
            (root / "stat").write_text("77 (python3) D 1")
            (root / "cmdline").write_bytes(b"python3\0/bin/amd-smi\0metric")
            self.assertTrue(osutil.smi_in_d_state(td))
            with self.assertRaises(OSError):
                osutil.run_bounded(["amd-smi"], 1, smi=True, proc_dir=td)

    def test_recheck_shares_deadline(self):
        cli = Commands()
        clock = iter([0, 0, 1, 2, 5, 6])
        sampler = amd.Sampler("amd-smi", cli, clock=clock.__next__)
        sampler.cards()
        sampler.processes()
        sampler.cards(recheck=True)
        with self.assertRaisesRegex(amd.SampleError, "timeout"):
            sampler.processes()
        self.assertEqual(cli.calls, ["static", "metric", "process", "metric"])
        self.assertFalse(sampler.static)

    def test_large_card_set_constant_calls(self):
        cli = Commands(range(16))
        for row in cli.data["process"]["gpu_data"]:
            row["process_list"] = [proc(pid, 1048576) for pid in range(1, 33)]
        sampler = amd.Sampler("amd-smi", cli)
        for _ in range(3):
            self.assertEqual(len(sampler.cards()), 16)
            self.assertEqual(len(sampler.processes()), 512)
        self.assertEqual(cli.calls, ["static"] + ["metric", "process"] * 3)
