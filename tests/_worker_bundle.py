"""同一次并行运行内共享只读 worker 包。构建契约测试仍直接调用生产入口。"""
import hashlib
import os
from pathlib import Path
from unittest import mock

from labmon import workerctl as W


def _key():
    digest = hashlib.sha256(b"local-v1:deflate-9")
    files = [W.HERE / name for name in ("workerctl.py", "labmon_worker.py", "probe.py", "labmon_agent.py", "ka.sh")]
    for path in [*files, *(W.HERE / name for name in W.worker_tree_files())]:
        if path.is_file():
            digest.update(path.relative_to(W.HERE).as_posix().encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def worker_bundle(*, from_committed=False):
    """提交版一律冷构建。普通版在父进程专属临时目录中加锁发布。"""
    directory = os.environ.get("LABMON_TEST_BUNDLE_DIR")
    if from_committed or not directory or os.name != "posix":
        return W.worker_zipapp_bytes(from_committed=from_committed)
    import fcntl
    root = Path(directory)
    root.mkdir(exist_ok=True)
    target = root / _key()
    with (root / "build.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not target.exists():
            # 摘要变动必须冷构建，不能命中进程内旧的文件签名。
            with mock.patch.object(W, "_ZIPAPP_CACHE", {}):
                data = W.worker_zipapp_bytes()
            pending = target.with_suffix(".tmp")
            pending.write_bytes(data)
            pending.replace(target)
        return target.read_bytes()
