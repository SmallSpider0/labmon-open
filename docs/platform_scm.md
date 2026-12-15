# SCM 平台适配器协议说明

本文说明可选 SCM 适配器使用的接口形状；地址、账号、资源池、路径与响应内容均为虚构示例，不含生产请求记录或第三方前端源码。不同部署版本须先对照平台文档核验；普通 SSH worker 不依赖此适配器。实现位于 `labmon/platform.py`、`labmon/fleetops.py` 与 `labmon/renew.py`。

## 通用

- 前端用 axios，`baseURL` 是 `/api`。登录后每个请求在 `Authorization` 头里直接放令牌（不加 `Bearer`）。
- 返回统一是 `{"code": "0"|"-1"|"-2", "msg": …, "data": …}`。`"0"` 成功；`"-2"` 令牌失效，前端会跳回登录页。
- 令牌是 JWT，有效期 48 小时，没有刷新接口。账号由部署方配置，作业按项目或人员命名。

## 登录

1. `GET /api/user/captchaImage` → `data.verifyCode` 是验证码明文，网页把它画成图片（会话靠 Cookie）。
2. `POST /api/user/login`，请求体：
   - `loginName`：用户名
   - `passWord`：用页面内置的 RSA 公钥加密（JSEncrypt，PKCS#1 v1.5，base64），公钥在 `js/app.*.js` 的模块 `21f2`
   - `verifyCode`：验证码
   - `time`：本机时间 `YYYY-MM-DD HH:MM:SS`
3. 返回 `data.token`，另有 `userId`、`userName`、`nickName`、`childrenList`（菜单）等。

服务器会校验验证码，而且有时效：请求间隔过久再登录会返回 `{"code": "-1", "msg": "验证码已失效"}`。
主看板在临期、掉线自动续登及平台操作按需登录时复用上述两步单次完成登录（复用既有 `platform.password` 与 `platform.save_session`），按失败类型区分确定性认证错误立即熔断与瞬态网络/5xx/维护页/偶发验证码失效长间隔（`1h → 2h → 4h`，最多自动重试 3 次）退避自愈，并防异地高频互踢。

## 找到要续租的作业

`POST /api/workManage/list`，请求体 `{"adminFlag": 1, "pageReq": {"pageNum": 1, "pageSize": 50}, "poolName": "", "taskName": ""}`（看板按名查询时同时传入 `taskName` 与 `poolName`，并在结果侧严格精确二次过滤 `taskName == name` 与 `poolName == pool`；若服务端带 `poolName` 过滤未命中目标池行或完整结果无精确命中，经 `platform.job_inventory(..., pool_fallback=True)` 受控回退一次仅按 `taskName` 查询并在客户端精确过滤，回退查询最多补读 `max(2, max_pages)` 页，避免中文/括号等池名在服务端过滤失效）。
`data.workManageVOList` 每行：`id`、`taskName`、`poolName`、`createTime`、`runningCount`、`waitingCount`、`totalCount`、`unusedTime`（剩余时长，如 `6d 13m 38s`；停止后为“无限期”）。列表行本身不含失败计数、作业状态码或错误原因。

`JobPage` 保留顶层与 `page` 内分页元数据及原始 `truncated` 安全语义（缺少 `total` 的满页或元数据冲突均视为未完整）；多页查询统一走 `platform.job_inventory` 受控聚合（按名核对最多 2 页、配额核算最多 3 页，补页前留拟人间隔，检测服务端重复页码或重复 ID 集合即停止并标 `history_complete=False`）。单台主机有可靠 `known_id` 时优先查 `getWorkTaskInfo/<id>` 按多角色状态精准判定（任一角色 `0/1/6` 判活跃、非空且全部角色 `2/3/4/5` 判已停终态、空/404/缺或未知状态码判未知），确认原作业终态后再查受控列表排除人工新开的同槽位活跃作业，不再因历史作业 >50 条或短名子串模糊匹配卡死。配额门禁汇总已见全部活跃作业（运行 + 创建/排队）并结合本地确认在线记录防遗漏，对未知卡数按需实查 `getWorkTaskInfo/<id>`（任一角色缺卡即视未知并阻断），全部已见活跃作业核实完整且核算后不超上限时放行。

`GET /api/workManage/getWorkTaskInfo/<id>` → `data.workTaskRoleVOList[]` 每个角色有 `ipAddress`（192.0.2.29）、`portMap`（`{"22": "15155"}`）、
`containerId`、`status`、`remark`（运行正常时如“容器正在运行”，失败时附带平台异常说明原文）。其中 `status` 为数字枚举（字符串或整数均可能）：
`"0"` 创建中、`"1"` 运行中、`"2"` 成功/已结束、`"3"` 失败、`"4"` 暂停、`"5"` 停止、`"6"` 等待/排队。
看板在已知 ID 核实、停机轮询（`stop_job` 优先按原 ID 轮询至全部角色终态）及 `submit_job` 识别失败/非运行终态时按需调用该接口。

共用账号下还有别人的作业，停止前要核对四项都对上：`taskName` 为 ALICE、`runningCount` ≥ 1、`poolName` 为 pool-private、`portMap` 含 22→15155。

## 停止、克隆、提交

1. `POST /api/workManage/stop?id=<id>`（无请求体）→ `code "0"`。之后该行 `runningCount` 变 0，`unusedTime` 变“无限期”。`Client.stop()` 单独使用 `STOP_TIMEOUT`（90 秒，其余接口保持默认 30 秒）；`stop_job` 若遇网络超时/断开（`TransientError`）保留 `stop_sent` 并直接转入平台轮询确认停机，仅遇 `Refused`/`AuthError` 立即中止并按原语义撤回。
2. `POST /api/workManage/clone?id=<id>`（无请求体）→ `data` 是原作业的配置，不会新建作业：

   ```json
   {"taskName": "ALICE", "poolId": "…", "machineAmount": 1, "envMap": {}, "minFail": null, "minSuccess": null,
    "cloneStorageVolumeVOList": [{"mountPath": "/root/data1", "perm": "rw", "storagePath": "/sitonholy/nfs/192.0.2.20/nfs/users/example-team"}],
    "cloneTaskRoleVOList": [{"taskRoleName": "taskRole1", "allocatedQuantity": 1, "specificationId": "…",
                             "imageName": "192.0.2.20:8888/example-team/ubuntu:pytorch2.4",
                             "runCmd": "/etc/init.d/ssh restart && sleep infinity",
                             "cloneTaskHostPortDTOList": [{"containerPort": "22", "environmentPortName": "OTHER", "hostPort": "15155"}]}]}
   ```

   向导中间还会调 `getResourcePool/1`、`getResourceSpecification/<poolId>`、`dataManage/volumeByUserList/<userId>`、
   `imageManage/queryArtifactsAndTags` 填下拉框，提交用不到。
3. `POST /api/submitWork/addWorkTask`，请求体由克隆结果改名得到 → `code "0"`（`Client.submit()` 保留 `data` 返回值，经 `submitted_job_id` 过滤受影响行数与状态词等伪标量值后仅提取可验证新作业 ID 供 `submit_job` 优先绑定；若按返回 ID 未命中角色与列表，同轮自动回退至按精确作业名、池名、新 ID 与端口/时间窗口唯一确认，且提交前基线与提交后轮询同口径走 `pool_fallback`）：
   - `taskName`、`poolId`、`machineAmount`、`envMap` 原样（单容器多卡时 `machineAmount` 恒为 `1`）
   - `storageVolumeAddDTOList` = `cloneStorageVolumeVOList`
   - `taskRoleAddDTOList` = `cloneTaskRoleVOList`，每个角色加 `poolId`，`cloneTaskHostPortDTOList` 改名为 `taskHostPortAddDTOList`；`allocatedQuantity`（`int >= 1`）是唯一控制单容器 GPU 卡数的字段（同一节点规格下 `specificationId` 在 1/2/4 卡时保持不变，无其他隐藏联动字段，CPU/内存按规格单卡份额成倍放大；`fleetboot.compose` 按需覆写该字段并固定 `machineAmount = 1`，各角色 `allocatedQuantity` 汇总亦作为服务器离线/未探到时 `private_max` / `public_max` 卡数配额的回退依据，并与 `quantityAvailable` 联动控制「+ 开新的」可用性，#890、#903）
   - 去掉 `minFail`、`minSuccess`
4. 之后 `workManage/list` 里出现新的 ALICE 行，`runningCount` 为 1，`unusedTime` 约 7 天。

停止、克隆与重建耗时由平台决定；以探针读到的新容器启动时间核对租期。

## 换人、开新格用到的接口（照前端代码推的，待真实核对时校正）

下面几项是从平台前端代码（`js/app.*.js` 与各页面 chunk）读出来的，还没在真实请求里逐字段核对过。
看板与平台核对时把规格、存储卷整份存进 `pools.json`，资源池与镜像仓库接口的第一条原样存在 `sample`，对上后再改这里。
字段认不出时看板只提示“没核对上”，不据此拦下提交；认得出而查不到的才拦。

- `GET /api/submitWork/getResourcePool/1` → 资源池列表（`poolId`、`poolName`、所在节点）。
- `GET /api/submitWork/getResourceSpecification/<poolId>` → 规格列表：`specificationId`、`specificationName`、
  `specificationAmount`（总数）、`quantityAvailable`（空几张）、`isSchedule`（能否排队，`0`/`1`/`true` 为可核实合法值，`false` 为不可调度）、`queueNum`（当前排队人数）。看板不用排队；目标池自动抢卡（#1098）启用 `check_spec(..., strict=True, require_zero_queue=True)`，严格要求 `quantityAvailable >= need_gpus`、`isSchedule` 可核实且未禁用、`queueNum == 0`（缺失或非零均视为不可提交），并通过 `fetch_pool_specs(..., pool_rows=rows, allow_pool_refetch=False)` 复用本轮 `getResourcePool/1` 结果避免重复请求。跨池重建提交体时，顶层 `poolId` 与 `taskRoleAddDTOList[].poolId` 均重写为目标池 `poolId` 并清理源节点绑定字段；发 `addWorkTask` 前持久化 `submit_sent=True` 并在返回后立即记录新作业 ID，响应丢失时仅只读核对绝不自动重提。
- `POST /api/dataManage/volumeByUserList/<userId>`（`userId` 来自登录返回）→ 存储卷列表，`fullPath` 对应克隆配置里的 `storagePath`。
- `POST /api/imageManage/queryArtifactsAndTags`：不带 `repositoriesId` 时列镜像仓库，带了列这个仓库的标签。
- `POST /api/workManage/packagingContainer?id=<containerId>&url=<ipAddress>:<port>&repository=<项目/名字:标签>`：
  把运行中的容器打包推到仓库。看板不调用这个接口。

提交表单的限制（前端校验）：作业名 `^[0-9a-zA-Z-_\~]*$`；`hostPort` 在 10000–20000；
另有“后台生成端口”（autoPort）选项，行为没核对过，看板不用，端口由看板自己挑（见 `docs/fleet.md`）。
