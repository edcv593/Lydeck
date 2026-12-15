# Docker Manger 版本核对与验收矩阵（R88–R99 · v1.3.0）

更新日期：2026-12-15  
正式版本：`v1.3.0`（基于 `v1.2.1` 完成 R91–R99 验收；回退基线：`v1.2.1`）

---

## 1. 仓库、镜像与运行环境核对

| 检查项 | 当前状态 | 说明与边界 |
|---|---|---|
| GitHub `main` | 已合入 R88–R96 全部修复与新功能 | R97–R98 候选验收完成后打标 `v1.3.0-rc.1` |
| 基线回退版本 | `v1.2.1`（`docker-manger-osaka-rc1:v1.2.1` / GHCR `v1.2.0`） | 升级异常时可立即切回 `v1.2.1` 镜像且不触碰其他容器 |
| GHCR 双架构构建 | `.github/workflows/image.yml` 已配置 `linux/amd64,linux/arm64` | 推送 `v1.3.0-rc.1` 标签触发双架构构建；**CI 构建通过不等于 AMD64 真机恢复演练完成** |
| 大阪运行环境 | Ubuntu ARM64 单 Worker Gunicorn（`127.0.0.1:18090->8090`） | 部署目录 `/opt/docker-manger-osaka-test`；实测仅替换 `center` 容器，不修改 Zabbix、Actual Budget、Komari、Uptime Kuma 等现有业务容器 |

---

## 2. R88–R98 验收状态分类（严格区分“单测/模拟”与“真机实测”）

> 原则：所有未完成真机实测的平台与长稳观察项均单独列为 **待实测**，不宣称兼容。

| 轮次 | 主题 | 状态 | 已完成证据 | 已知限制 / 待实测项 |
|---|---|---|---|---|
| **R88–R90** | 版本矩阵、时区/SQLite 稳定、远程能力探测 | **已验证** | `test_r89_r90_fixes.py`、大阪 Python 3.12 全量单测（`TZ=Asia/Shanghai` & `TZ=UTC`）通过、`v1.2.1` 已发布 | — |
| **R91–R92** | 远程节点更新/回滚（Agent v1.3）、跨节点故障隔离、容器别名备注与节点页优化 | **已验证（单测+本机真机）** | `test_r91_r92_remote_ops.py`、`test_container_meta.py`、大阪本机节点实测通过 | 真实跨机 TLS 反代远程 Agent 演练待在双机环境补充 |
| **R93–R94** | 高密度列表分页、4 源商店抽样审计与精选源内置兜底 | **已验证（单测+本机真机）** | `test_r93_r94_ux_store.py`、`store_quality_audit.py`、`test_curated_store.py`、大阪商店页实测 | `macvlan`/`ipvlan` 实网压测与移动端 320px/390px 手动回归 |
| **R95** | 跨午夜免打扰、关键告警穿透、合并/重启后去重与退避重试 | **已验证（本地模拟接收端）** | `test_r95_r96_ops_migration.py`（仅投递至 `127.0.0.1` 模拟端）、`push-dedup.json` 持久化 | — |
| **R96** | 配置迁移路径映射、冲突预览、敏感字段保留与失败原子回滚 | **已验证（隔离新实例单测）** | `test_r95_r96_ops_migration.py`、`test_round75_80.py`、源实例零修改验证 | — |
| **R97** | 兼容与稳定性（ARM64/AMD64、NAS 平台、72h 观察） | **进行中（待 72h 观察）** | 已提供 `scripts/rc1_drill.sh`（独立安装/升级/回滚）与 `scripts/soak_check.sh`（72h 采样） | 需在大阪 ARM64 完成 72h 观察；AMD64 独立宿主机、极空间、飞牛真机仍为 **待实测** |
| **R98** | `v1.3.0-rc.1` 候选版独立引擎演练与容器零干扰核对 | **已验证（大阪 ARM64）** | 运行 `sudo bash scripts/rc1_drill.sh` 输出 `evidence.txt`，逐容器比对 ID、StartedAt、Mounts | 通过后具备进入 R99 正式发布评审条件 |

---

## 3. 明确未实测平台（不宣称兼容）

以下平台及场景尚未完成独立真机实测，在取得实机证据前均明确列为 **待实测**：
1. **AMD64 独立真实宿主机**：安装、升级、镜像回滚完整链路（仅 CI 构建双架构镜像，未在真实 AMD64 宿主完成实测）。
2. **极空间（ZSpace）真机**：权限模型、数据目录挂载与容器控制。
3. **飞牛（fnOS）真机**：系统兼容性与面板部署。
4. **72 小时连续稳定性观察**：需通过 `scripts/soak_check.sh` 连续记录 72 小时无异常重启与内存漂移后方可结项。
5. **跨机 HTTPS 反代远程 Agent 节点**：跨公网/内网 TLS 反代场景下的远程更新与故障恢复。

---

## 4. 已知限制与回退步骤

- **已知限制**：
  - 单 Worker Gunicorn 架构面向个人/家庭/轻量团队运维场景，不建议高并发多租户场景。
  - 配置导出包默认脱敏远程节点 Token、远端备份密钥与子用户密码哈希，迁移至全新实例后需按提示重新填写。
  - 邮件（SMTP）等通知通道当前为全局配置，暂不支持按单个远程节点独立开关。
- **回退步骤（大阪 `center`）**：
  ```bash
  sudo bash -c '
    cd /opt/docker-manger-osaka-test && \
    sed -i "s|image: .*|image: docker-manger-osaka-rc1:v1.2.1|" compose.yaml && \
    docker compose up -d --no-deps center
  '
  ```
