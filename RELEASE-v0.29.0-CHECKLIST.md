# Docker Manger v0.29.0-beta.1 发布与大阪实测清单

覆盖第二阶段全部改动（第 43–51 轮，累计包含第 27–51 轮，可直接解压覆写基于 `v0.26.0-beta.2` 或 `v0.28.0-beta.1` 的干净分支）。

## 1. 本地合入补丁与 Python 3.12 全量回归

```sh
git clone --branch v0.26.0-beta.2 https://github.com/edcv593/docker-manger.git docker-manger-v029
cd docker-manger-v029
git switch -c dev/v0.29.0-beta.1

unzip -o /path/to/docker-manger-v0.29.0-beta.1-patch.zip

python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install Flask==3.1.2 docker==7.1.0 PyYAML==6.0.2

# 全量回归（预期 157 项全部通过）
python -m unittest discover -v
node --check static/account.js && node --check static/panel.js && node --check static/dashboard.js && node --check static/containers.js && node --check static/storage.js && node --check static/console.js && node --check static/project.js
git diff --check
```

## 2. 推送预发布标签触发 GHCR 双架构构建

```sh
git add container_ops.py delivery.py monitor.py console_views.py storage.py templates/ static/ test_monitor_delivery.py test_round29.py test_round31.py test_round32.py test_round33.py test_round34.py test_round36.py test_round37.py test_round38.py test_round39_42.py test_round43_44.py test_round45_51.py OPERATIONS.md ROADMAP.md RELEASE-v0.27.0-CHECKLIST.md RELEASE-v0.28.0-CHECKLIST.md RELEASE-v0.29.0-CHECKLIST.md
git commit -m "v0.29.0-beta.1: Phase 2 Docker core management (R43-R51)"
git push -u origin dev/v0.29.0-beta.1
git tag v0.29.0-beta.1
git push origin v0.29.0-beta.1
```

## 3. 大阪独立测试 / 仅重建 `center` 实测验收项

仅操作 `center` 服务，升级前务必备份 `compose.yaml`、`.env` 及 `center-data` 卷，严禁修改或重启 Zabbix、Actual Budget 等其余 17 个业务容器（建议在临时测试容器上验证容器编辑重建与克隆）：

1. **R43–R44 容器视图与安全详情**：在 `/docker/containers` 测试列表/卡片切换、自定义列开关、批量计数，并点击任意容器确认异步加载 CPU/内存限制、重启策略、网络 IP 及脱敏环境变量。
2. **R45–R46 容器编辑重建、克隆与 Compose 导出**：新建一个临时测试容器（如 `whoami`），测试修改端口/环境变量并「预览差异」→「确认重建」，确认生成回滚容器且敏感环境变量未明文泄露；测试「克隆」与「导出 Compose」YAML 下载/复制。确认面板自身容器 `center` 的「编辑配置」按钮保持禁用。
3. **R47 交互式终端升级**：打开临时容器终端，测试快捷命令按钮（`ls -la` / `ps aux` / `df -h` / `env`）、断线重连及多会话标签切换。
4. **R48 日志中心**：通过侧栏进入 `/docker/logs`，测试跨容器筛选、关键词搜索、错误高亮高亮及 `.txt` 导出。
5. **R49–R51 镜像/网络/数据卷**：核对镜像页快捷入口、网络拓扑与 `/docker/volumes` 页面「创建数据卷」及「挂载点与详情」弹窗。

## 4. 一键回退

本版不改动既有 SQLite 表结构，容器编辑快照独立存放在 `/data/container-snapshots/`。异常时将 `compose.yaml` 中 `center` 镜像改回 `v0.28.0-beta.1` 并执行 `dc up -d --no-deps --pull never center` 即可立即回退。
