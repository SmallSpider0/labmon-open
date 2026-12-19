"""仅在成员本机和池主供给端执行的公共资源投放。看板只传递提交和发布许可。"""
from __future__ import annotations

import json
import logging
import secrets
import sys
from urllib.parse import quote, urlencode

from . import client, colab_drive as CD, colab_drive_sync as DS
from .colab_pool import contributions as queue
from .colab_pool.model import canonical_pool_id, ColabPoolError


def _check(ok, kind="binding_conflict"):
    if not ok:
        raise DS.DriveSyncError(queue.ERRORS[kind], kind=kind)


def _child(drive, parent, name, fid=None, *, owned=False):
    rows = drive.list_children_raw(parent, names=[name])
    if fid is None:
        _check(not rows, "conflict")
        return
    _check(len(rows) == 1 and rows[0]["id"] == fid)
    item = drive.get_file_meta(fid)
    _check(item.get("id") == fid and item.get("name") == name and item.get("parents") == [parent]
           and not item.get("trashed") and DS.public_source(item))
    if owned:
        _owner_only(drive, item)
    return item


def _owner_only(drive, item):
    """共享云端硬盘没有个人所有者，无法保证归属时拒绝发布。"""
    _check(item.get("ownedByMe") is True, "permission_conflict")
    drive.check_reader(drive.list_permissions(item["id"]), None, all_nonowners=True)


def _destination(drive, info, category, name, *, publish=False):
    binding = DS.public_binding(info["public_binding"])
    shared = drive.get_file_meta(binding["shared_id"])
    _check(shared.get("id") == binding["shared_id"] and shared.get("name") == "shared"
           and shared.get("mimeType") == DS.FOLDER_MIME and not shared.get("trashed"))
    root = None
    if publish:
        _check(len(shared.get("parents", [])) == 1)
        root = shared["parents"][0]
        parent = drive.get_file_meta(root)
        _check(parent.get("id") == root and parent.get("mimeType") == DS.FOLDER_MIME and not parent.get("trashed"))
        users = drive.strict_folder(root, "users", create=False)
        drive.strict_folder(users, info["owner"], bound=info["owner_folder_id"], create=False)
        _owner_only(drive, parent)
        _owner_only(drive, shared)
    DS.bind_public(drive, root, binding)
    dest = binding["shared_category_ids"][category]
    if publish:
        _child(drive, shared["id"], category, dest, owned=True)
    _child(drive, dest, name)
    return root, dest


def _incoming(drive, info, category, *, root=None):
    home = info["folder_id"]
    if root:
        users = drive.strict_folder(root, "users", create=False)
        drive.strict_folder(users, info["user"], bound=home, create=False)
        for folder, role in ((home, "writer"), (info["public_binding"]["shared_id"], "reader")):
            _check(any(p.get("type") == "user" and p.get("role") == role
                       and DS.permission_identity(p.get("id")) == info["identity"]
                       for p in drive.list_permissions(folder)), "permission_conflict")
    else:
        _check(CD.drive_identity(drive.get_about_quota()) == info["identity"], "permission_conflict")
        _check(drive.get_folder_capabilities(home).get("name") == info["user"])
    inbox = drive.strict_folder(home, "incoming", create=not root)
    return drive.strict_folder(inbox, category, create=not root)


def _upload(drive, path, parent, name, *, owned, on_created=None):
    _check(not path.is_symlink() and (path.is_file() or path.is_dir()))
    if path.is_file():
        fid = drive.upload_file(path, parent, name, create_only=True, on_created=on_created)["id"]
    else:
        fid = drive.strict_folder(parent, name, fresh=True, on_created=on_created)
        for child in path.iterdir():
            _check(DS.strict_relative(child.name) == child.name)
            _upload(drive, child, fid, child.name, owned=owned)
    _child(drive, parent, name, fid, owned=owned)
    return fid


def _copy(drive, source, parent, name, *, on_created=None):
    """只复制经父目录查询得到的直接子项。文件使用云端复制，目录由池主逐层新建。"""
    if source["mimeType"] == DS.FOLDER_MIME:
        fid = drive.strict_folder(parent, name, fresh=True, on_created=on_created)
        items = drive.list_children(source["id"], use_cache=False)
        for child, row in items.items():
            item = _child(drive, source["id"], child, row["id"])
            _copy(drive, item, fid, child)
        _check(items == drive.list_children(source["id"], use_cache=False), "manifest")
    else:
        url = DS.DRIVE_API_BASE + "/files/" + quote(source["id"], safe="") + "/copy?ignoreDefaultVisibility=true&fields=id"
        result = drive._request_json("POST", url, payload=dict(name=name, parents=[parent]), idempotent=False)
        if on_created and result.get("id"):
            on_created(result["id"])
        fid = DS._check_uploaded_meta(drive, result, name, int(source["size"]), source.get("md5Checksum") or "")
    _check(fid != source["id"])
    _child(drive, parent, name, fid, owned=True)
    return fid


def _move(drive, fid, parent, dest, name, *, owned):
    params = dict(fields="id")
    if parent != dest:
        params.update(addParents=dest, removeParents=parent)
    url = DS.DRIVE_API_BASE + "/files/" + quote(fid, safe="") + "?" + urlencode(params)
    result = drive._request_json("PATCH", url, payload=dict(name=name), idempotent=False)
    _check(result.get("id") == fid)
    _child(drive, dest, name, fid, owned=owned)


def submit(drive, post, resource, source, info):
    category, name = DS.public_assets([resource])[0].split("/")
    _destination(drive, info, category, name)
    inbox = _incoming(drive, info, category)
    if drive.list_children_raw(inbox, names=[name]):
        raise DS.DriveSyncError("投放区已有同名原件，请先移走原件或使用新版本名", kind="conflict")
    temp = ".upload-" + secrets.token_hex(16)
    fid = _upload(drive, source, inbox, temp, owned=False)
    _check(inbox == _incoming(drive, info, category))
    _destination(drive, info, category, name)
    _child(drive, inbox, name)
    _move(drive, fid, inbox, inbox, name, owned=False)
    return post(dict(action="submit", resource=resource, binding=info["binding"], source_id=fid))


def _discard_stage(drive, root, temp, fid):
    """仅回收创建回包指向的池主副本，绝不按名称猜测 ID。"""
    try:
        item = drive.get_file_meta(fid)
        _check(item.get("id") == fid and item.get("ownedByMe") is True
               and item.get("parents") == [root] and item.get("name") == temp)
        if not item.get("trashed"):
            drive.delete_item(fid, root, temp)
    except Exception as exc:
        logging.getLogger(__name__).warning("发布暂存副本回收失败（%s）", type(exc).__name__)


def publish(drive, post, resource, user, *, source=None):
    """直接上传、手动确认和自动追加共用同一次领取、终检及回执。"""
    category, name = DS.public_assets([resource])[0].split("/")
    job = dict(resource=resource, user=user)
    info = post(dict(job, action="begin"))
    job["claim"] = info["claim"]
    staged = None
    can_discard = True

    def remember(fid):
        # 只传给顶层创建，目录递归或文件校验失败时也能回收。
        nonlocal staged
        staged = (root, temp, fid)

    try:
        _check(drive.strict_paths and info["is_owner"] == (source is not None))
        root, dest = _destination(drive, info, category, name, publish=True)
        temp = ".publish-" + secrets.token_hex(16)
        _child(drive, root, temp)
        if source is None:
            inbox = _incoming(drive, info, category, root=root)
            item = _child(drive, inbox, name, info["source_id"])
            fid = _copy(drive, item, root, temp, on_created=remember)
            _check(inbox == _incoming(drive, info, category, root=root))
            _check(item == _child(drive, inbox, name, info["source_id"]), "manifest")
        else:
            fid = _upload(drive, source, root, temp, owned=True, on_created=remember)
        _child(drive, root, temp, fid, owned=True)
        _check((root, dest) == _destination(drive, info, category, name, publish=True))
        job["target_id"] = fid
        # 终检请求发出后，只有明确拒绝才恢复清理。回执丢失或移动失败要留副本对账。
        can_discard = False
        try:
            decision = post(dict(job, action="commit"))
        except (client.Failed, ColabPoolError) as exc:
            can_discard = exc.code in (400, 401, 403, 404, 409, 422)
            raise
        can_discard = decision.get("state") in ("failed", "rejected", "withdrawn")
        _check(decision.get("state") == "finalizing")
        _move(drive, fid, root, dest, name, owned=True)
        return post(dict(job, action="done"))
    except Exception as exc:
        if can_discard and staged:
            _discard_stage(drive, *staged)
        try:
            post(dict(job, action="fail", reason=getattr(exc, "kind", "transfer")))
        except Exception:
            # 失去许可时保留最初的失败原因。
            pass
        raise


def command(a, provider, opener):
    try:
        path = "/api/colab/pools/" + canonical_pool_id(a.pool_id)

        def post(body):
            return client.call("POST", path + "/public", body, timeout=30)

        if a.action == "submissions":
            pool = client.call("GET", path, timeout=30)["pool"]
            result = {key: pool[key] for key in ("public_policy", "public_submissions")}
            message = "公共资源策略 " + result["public_policy"]
            for row in result["public_submissions"]:
                message += "\n{user}  {resource}  {state}".format(**row) + ("  " + row["error"] if row["error"] else "")
        elif a.action == "policy":
            client.call("POST", path + "/public-policy", dict(public_policy=a.policy), admin=a.admin)
            result = dict(public_policy=a.policy)
            message = "已设置公共资源策略 " + a.policy
        elif a.action in ("withdraw", "reject"):
            body = dict(action=a.action, resource=a.resource)
            if a.action == "reject":
                body["user"] = a.user
            result = post(body)
            message = ("已撤回 " if a.action == "withdraw" else "已拒绝 ") + a.resource
        else:
            resource, = DS.public_assets([a.public if a.action == "push" else a.resource])
            info = post(dict(action="prepare", resource=resource)) if a.action == "push" else None
            provider.checked_auth()
            if provider.scope_level != "full":
                raise CD.DriveAuthError(CD._UPGRADE)
            drive = CD.local_client(provider, opener, dict(personal_root=True))
            if info and not info["is_owner"]:
                result = submit(drive, post, resource, a.source, info)
                message = "已提交 " + resource + ("，等待供给端自动追加" if result["public_policy"] == "auto_append" else "，等待池主确认发布")
            else:
                result = publish(drive, post, resource, info["user"] if info else a.user, source=a.source if info else None)
                result.update(queue_hint="public=" + resource, path="$LABMON_PUBLIC/" + resource)
                message = f"已发布 {resource}\n{result['queue_hint']}\n{result['path']}"
            result["resource"] = resource
        print(json.dumps(result, ensure_ascii=False) if a.json else message)
        return 0
    except (OSError, CD.DriveAuthError, DS.DriveSyncError, client.Failed, client.Unreachable, ColabPoolError) as exc:
        print(provider.redact(str(exc)), file=sys.stderr)
        return 1
