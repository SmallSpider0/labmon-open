# Colab 池主的本机守护

## CU 额度与保护

已有 Gemini（Google AI）各档位订阅的账号每月已附赠 Colab CU，直接接入即可、无需另购 Colab 订阅。

池级「低余额保护线（CU）」与「单成员 7 天限额（CU）」均为软上限：到线只暂停新开卡和新派单，绝不中断已在跑的实验。拼卡用量按并发数平摊估算。日常提交任务不要主动填写 `max_cu=`；仅在需要为单次实验设异常天花板时通过 CLI 显式传入，达到 80% 时发送一次中英双语预警，达到 100% 才尝试保存断点并停单。详见[预算口径](api.md#colab-池成员权重与排队预估)。

## 公共资源

池主运行 `labmon colab drive-setup --pool colab:bay --json`，或等守护复检绑定 `shared/{datasets,weights,envs}`。成员确认邮箱后可写本人目录，对公共区只有读权限。

首次运行 `labmon colab drive-login` 前，交互终端会先展示三点安心说明（自建桌面应用未走商业审核会弹「未验证应用」、凭据仅 `0600` 留本机绝不上传且可随时撤销、核对应用名后点「高级 → 转至 \<应用名\>（不安全）→ 继续」），按回车才打开浏览器。看板 `#/colab` 提供同源 2 步 SVG 示意图，并仅在账号级记录脱敏完成时间戳 `drive_auth_at`（不含任何凭据），授权一次或点「我已在本机完成」后全站通用，加入新池不再重复提示。

| 池级策略 | 成员投放后 |
|---|---|
| 自动追加 `auto_append`（默认） | 供给端在线且体检通过后，逐项发布待处理提交 |
| 审核发布 `submit` | 等池主在看板批准（或本机确认）后，由在线供给端自动发布 |
| 仅池主 `owner_only` | 拒绝新投放，暂停已有成员提交的批准与发布 |

池主用普通令牌执行 `labmon colab drive policy colab:bay submit`。管理员代改时先运行 `labmon login --admin`，再执行 `labmon colab drive policy colab:bay submit --admin`。管理员代改策略不会取得批准或发布权。

```bash
labmon colab drive push colab:bay --public datasets/orbit-v2 ./orbit-v2
labmon colab drive submissions colab:bay --json
labmon colab drive publish colab:bay datasets/orbit-v2 --from mira
labmon colab drive ls colab:bay --public --category datasets --json
```

`--public` 原样上传单文件或整个目录。请只选可共享的内容。池主上传直接发布，成员上传到本人 `users/<账号>/incoming/<分类>/<名称>`。成员可用 `withdraw colab:bay datasets/orbit-v2` 撤回，池主可用 `reject colab:bay datasets/orbit-v2 --from mira` 拒绝，均接在 `labmon colab drive` 后。撤回、拒绝、离池或换邮箱会取消未发布的提交，个人文件仍保留。

发布时，池主在池根暂存新副本，校验归属、目录、权限和文件内容，再移入正式分类。审核发布模式下，池主在看板点「批准」后条目转为 `approved`，供给端在线且体检就绪时自动领取发布；供给端离线时也可在本机运行 `labmon colab drive publish` 手动发布 `pending`、`approved` 或 `failed` 项。无法确认个人所有权的共享云端硬盘不支持此操作。同名请换新版本名。复制、校验失败或终检明确拒绝时，供给端尝试回收本次暂存副本。池主可查看原因并重试批准或 `publish`。若最后一步回包丢失，先用 `ls --public` 核对，勿重复上传或改写旧版本。只在正式列表出现后才能引用。

```text
demo|ls "$LABMON_PUBLIC/datasets/orbit-v2" # pull=none public=datasets/orbit-v2
```

VM 仅在准备时下载声明的文件或目录，压缩包保持原样。`/tmp/labmon/public/<池绑定标识>/` 供同池租约复用。`public-state/<池绑定标识>/cache.lock` 串行保护暂存、原子发布和引用登记。租约与引用记录共用硬链接，清理租约时释放。空间不足时先淘汰最久未用且无人引用的副本，预留 128 MiB。只读权限用于防误改，同一系统用户仍能改权限。断点和产物回传均不扫描公共缓存，回收只影响 VM 副本。

## 自动交付与抢救

同一租约和目录的上传回执保存在本机。等待看板确认期间只重发回执。日志中 `guard_inspect` 是上传前检查，`guard_progress` 是进度上报，`guard_verify` 是旧端上传后复核，`guard_accept` 是最终确认。手动补传巡检跳过正在停卡、已有自动同步计划和明确关闭同步的会话。

探测超时、会话锁等待超时和可重试的 Drive 错误由守护退避重试。任务退出后默认等 180 秒。首次上传断点或最终产物时，从该阶段开始等 360 秒，同一阶段重试不续期。等待期间保留租约目录，禁止释卡和复用。

等待超时或遇到不可重试的错误就进入抢救。授权失效、目标目录绑定异常会立即提醒池主。等待时间计入常规 25 分钟和硬截止 30 分钟，均从任务退出后首次等待交付算起。到期仍未确认时，成功和失败任务都保留原目录，暂停复用，实例可能继续计费。详见[结果抢救](api.md#colab-池供给健康独立看门狗与结果抢救)。

## 空闲自动升级

从看板安装的 `labmon colab host run` 会跟进主看板版本。更新会切换本机共用的 labmon 命令和随包分发的 skill。仓库源码、`run --once` 和 Google 的 `google-colab-cli` 都不自动升级。

守护在空闲轮询后的完整心跳里确认版本。本轮接过命令、尚未对账、存在未确认回执或正在执行抢卡、启动、收编、停卡、保活、统计、目录授权、Drive 同步和离线止损时，等下一次空闲心跳。后台下载安装期间照常接单、发送心跳、保活和巡检。安装完成后，守护等到下一次空闲心跳确认目标版本仍一致才重启，等待期间不重复安装。远端实例继续运行。新进程按池加锁，先读回状态并对账，再接新单。

守护日志会显示启动版本和切换结果。下载、安装或切换前校验失败时，原守护继续运行。Windows 计划任务在旧守护退出后启动新版，启动失败由任务计划程序按分钟重试。同一版本首次失败后等 1 小时，连续失败间隔翻倍，最长 24 小时。版本无法比较时保持原版。详见[客户端分发](api.md#客户端分发)。

## 离池撤权

成员离池后，守护分别核对个人目录和 `shared/` 上的授权，并检查各自父目录。父目录有直接授权时，池主需先核对并处理该授权。同名目录被替换或存在重名项时，守护会停止撤权，避免操作其他目录。

若没有同名活跃项，守护按原目录 ID 查询。查询返回 404 时确认撤权完成。原目录在回收站时，守护仍会核对名称和父目录，撤销并复查托管权限，防止还原后恢复访问。已因目录删除而失败的记录，可在守护更新后重试。

## 已有服务如何迁移

旧守护没有自动升级逻辑，旧版服务文件还可能指向特定版本的 Python。首次迁移请选没有在途操作的时段，先运行 `labmon update`，再按原配置重新运行一次 `labmon colab host install --pool <池标识>`，保留原有的地址、证书、Colab 路径和其他自定义参数。用 `labmon colab host status --pool <池标识>` 检查状态和日志。以后 macOS 的 launchd 和 Linux 的 systemd 用户服务都跟随固定入口，无需逐版重装。

原生 Windows 迁移前先停用自己手工建立的旧任务，再按原参数运行 `labmon colab host install --pool <池标识>`。若遇拒绝访问，请以管理员身份打开 PowerShell 后重试。登录计划任务会无窗口启动守护。空闲升级时，启动器等旧守护退出并释放锁，再从固定入口定位新版。用 `status --json` 核对新 PID，详见[部署说明](deploy.md#colab-池供给侧本机常驻守护labmon-colab-host)。
