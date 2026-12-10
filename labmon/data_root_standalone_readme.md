# 独立主机本地工作目录（labmon 管理）

本目录是主机清单中配置的独立主机隔离工作根目录 `data_root`（本地盘持久保存，无集群共享盘）。
请勿直接把日常开发仓库登记给 `labmon worker add`，所有实验运行代码副本、队列清单、日志与产物统一放在本目录下：

```
labmon/              worker 代码、状态、日志与队列登记（worker_home）
envs/<名称>/         本机共用 Python 环境（已有只读共用，新版本直接按最终路径建独立子目录）
datasets/<名称>/     共享数据集（已有只读共用，查重无副本可建独立子目录；本机 Mac 可建软链接指向已有数据，不重复拷贝）
weights/<名称>/      共用预训练权重与缓存（TORCH_HOME / HF_HOME；已有只读共用，新权重建独立子目录）
projects/<项目>/     项目独立运行根（worker add 的合法边界）
├── code/            隔离运行代码副本（与日常开发仓物理隔离）
├── queues/          清单与 .env（QUEUE_STATE / QUEUE_LOGS 落在此处）
└── runs/            运行产物、日志与 checkpoint（按批次分子目录便于人工回收）
.tmp/                labmon 管理的本地临时目录（LABMON_LOCAL：缓存与单格临时）
archive/<日期>/      归档记录
```

- 公共资源目录（`envs/`、`datasets/`、`weights/`）遵循**已有只读、新增可安全建独立子目录**：
  - 已有子目录只读共用，禁止原地修改、覆盖或删除；如遇 OS 层被锁只读再联系管理员；
  - **`datasets/`、`weights/`（可搬移静态资源）**：查重确认尚无副本时，先写入同级临时目录（如 `<名称>.tmp`），校验完整后再以目标已存在即拒绝、绝不嵌套的方式同盘原子改名——Linux 用 `mv -Tn <名称>.tmp <名称> && test ! -e <名称>.tmp`（遇冲突即失败并保留 `.tmp` 待排查/清理，绝不覆盖已有目录；macOS 无 `-T` 时先确认目标不存在再改名，绝不嵌套移入已有目录）；
  - **`envs/`（含绝对安装前缀的 Python/conda 环境）**：**禁止**先建在 `.tmp` 后直接改名（shebang 与绝对前缀会失效）；查重后先原子占位 `mkdir envs/<名称>`（已存在立刻报错退出，绝不覆盖已有目录），直接在该**最终路径**创建并安装（如 `python3 -m venv envs/<名称>`），完成后验证关键入口可用（如 `<env>/bin/python -m pip --version` 与核心包导入）；中途失败须 `rm -rf envs/<名称>` 清理（使用 `conda-pack` 等打包迁移时，解压至最终路径后执行 `conda-unpack` 并验证）。
- 新项目：`labmon project init <主机> <项目>` 建立 `projects/<项目>/{code,queues,runs}`（多人共用的公共固定独立主机对普通用户自动建在 `users/<账号>/projects/<项目>/` 下，管理员不受限）并列出现有共用的环境、数据集与权重。
- labmon 绝不自动删除 `projects/` 下的运行产物与日志；请定期经 `labmon disk` 查看余量并人工清理旧目录。
