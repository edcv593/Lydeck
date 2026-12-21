#!/usr/bin/env python3
"""Idempotent v1.4.0 (R109-R111) release metadata & documentation updater."""
from pathlib import Path
import re
import sys

ROOT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent

CHANGELOG_ENTRY = """## [v1.4.0] - 2026-12-16

### Added
- **R102–R103 告警富化与每通道静音规则**：告警推送自动附带容器别名与备注；`/update-center` 新增主题化 `<dialog>` 快捷备注编辑；通知通道支持独立的 `mute_rules` 精细静音规则。
- **R104 跨机 HTTPS Agent v1.4 与远程只读检视**：`multi_host.py` 轻量 Agent 升级至 `v1.4`，新增远程只读 `/logs` 与敏感环境变量脱敏 `/inspect` 端点；`/nodes` 新增 4 模式部署引导（快速命令 / `systemd` / Caddy / Nginx）与 `<dialog id="nc-inspect-modal">` 只读检视弹窗。
- **R105 镜像更新中心标签锁与限流退避**：新增 `tag_locks`（支持 `major` / `minor` / `patch` / `regex` 锁定策略）、按仓库维度的 429 限流冷却退避（`_registry_cooldowns`）及更新前后镜像体积差异（size delta）展示。
- **R106 精选商店扩展与安装预检增强**：内置 `curated_store_starter` 扩展至 15 款 `amd64/arm64` 双架构精选应用；`store_compose.run_preflight()` 补齐重复端口、敏感宿主机挂载、`privileged` 特权及架构别名标准化校验。
- **R107 系统配置迁移向导 UI**：`/system` 新增可视化迁移向导，支持 `path_map` 路径映射、冲突项明细预览与失败快照一键回滚。
- **R108 移动端响应式与无障碍增强**：补齐 `:focus-visible` 焦点环、`44px` 触控目标、`prefers-reduced-motion` 动效降级及 `<=760px` 移动端适配。
- **全站深色模式视觉精修与回归测试**：补齐仪表盘快捷入口、资源趋势卡片、容器实例列表、镜像库、空间清理、应用保护、数据卷/网络、Compose/商店及弹窗在 `[data-theme="dark"]` 下的对比度与配色覆盖，并新增 `test_dark_mode_css.py` 自动化回归校验。

### Notes
- **R100（72 小时连续稳定性观察）与 R101（AMD64 独立宿主机 / 极空间 / 飞牛真机）** 仍保持 **待实测** 状态，未宣称已通过真机兼容验证。
"""

VERIFICATION_MD = """# Docker Manger 版本核对与验收矩阵（R88–R111 · v1.4.0）

更新日期：2026-12-16  
正式版本：`v1.4.0`（基于 `v1.3.0` 完成 R102–R111 迭代与全站深色模式精修）

## 1. 仓库、镜像与运行环境核对

| 检查项 | 当前状态 | 说明与边界 |
|---|---|---|
| GitHub `main` | 已合入 R102–R111 全部功能、深色模式精修与回归单测 | 打标 `v1.4.0` 发布 |
| 上一稳定基线 | `v1.3.0`（`ghcr.io/edcv593/docker-manger:v1.3.0` / `docker-manger-osaka-rc1:v1.2.1`） | 升级异常时可立即切回基线镜像且不触碰其他容器 |
| GHCR 双架构构建 | `.github/workflows/image.yml` 已配置 `linux/amd64,linux/arm64` | 推送 `v1.4.0` 标签触发双架构构建；**CI 构建通过不等于 AMD64 真机恢复演练完成** |
| 大阪运行环境 | Ubuntu ARM64 单 Worker Gunicorn（`127.0.0.1:18090->8090`） | 部署目录 `/opt/docker-manger-osaka-test`；仅替换 `center` 容器，不修改 Zabbix、Actual Budget、Komari、Uptime Kuma 等现有业务容器 |

## 2. R100–R111 验收状态分类（严格区分“单测/本机实测”与“待实测”）

> 原则：所有未完成真机实测的平台与长稳观察项均单独列为 **待实测**，不宣称兼容。

| 轮次 | 主题 | 状态 | 已完成证据 | 已知限制 / 待实测项 |
|---|---|---|---|---|
| **R100** | 72 小时连续稳定性观察 | **待实测** | 已提供 `scripts/soak_check.sh` 采样脚本 | 尚未在大阪 ARM64 完成连续 72 小时观察记录 |
| **R101** | AMD64 独立宿主机 / 极空间 / 飞牛真机验证 | **待实测** | GHCR CI 构建覆盖 `linux/amd64,linux/arm64` | 尚未在真实 AMD64 宿主机、极空间（ZSpace）、飞牛（fnOS）完成真机实测 |
| **R102–R103** | 告警别名备注富化与每通道 `mute_rules` | **已验证（单测+本机真机）** | 提交 `86effe6`，大阪单测与面板实测通过 | — |
| **R104** | 跨机 HTTPS Agent v1.4 反代/`systemd` 部署与远程只读检视 | **已验证（单测+本机真机）** | 提交 `2791b3d`、`test_r104_agent_inspect.py` | 跨公网双机真实 TLS 反代节点演练待补充 |
| **R105** | 更新中心 `tag_locks`、仓库限流退避与镜像体积差异 | **已验证（单测+本机真机）** | 提交 `feaa533`，全量单测通过 | — |
| **R106** | 15 款双架构精选商店与安装预检增强 | **已验证（单测+本机真机）** | 提交 `7aa6402`、`test_r106_curated_preflight.py` | — |
| **R107** | `/system` 配置迁移向导 UI（路径映射/冲突预览/快照回滚） | **已验证（单测+本机真机）** | 提交 `f11e3dc`、隔离迁移单测通过 | — |
| **R108** | 移动端响应式、`44px` 触控目标与无障碍增强 + 全站深色模式精修 | **已验证（单测+本机真机）** | 提交 `b06edb6`、`test_r108_a11y_responsive.py`、`test_dark_mode_css.py` | — |
| **R109–R111** | `v1.4.0` 版本号同步、文档矩阵定稿、打标与大阪容器零干扰验证 | **已验证（发布流）** | `test_r109_v140_release.py`、大阪 `center` 升级与既有容器核对 | R100、R101 延续为 **待实测** |

## 3. 明确未实测平台（不宣称兼容）

以下平台及场景尚未完成独立真机实测，在取得实机证据前均明确列为 **待实测**：
1. **AMD64 独立真实宿主机（R101）**：安装、升级、镜像回滚完整链路。
2. **极空间（ZSpace）真机（R101）**：权限模型、数据目录挂载与容器控制。
3. **飞牛（fnOS）真机（R101）**：系统兼容性与面板部署。
4. **72 小时连续稳定性观察（R100）**：需通过 `scripts/soak_check.sh` 连续记录 72 小时无异常重启与内存漂移后方可结项。
5. **跨机 HTTPS 反代远程 Agent 节点**：跨公网/内网真实双机 TLS 反代场景下的远程更新与故障恢复。
"""

ROADMAP_SECTION = """
## v1.4.0（R102–R111，已完成；R100–R101 保持待实测）
- [ ] R100 待实测：大阪 ARM64 72 小时连续稳定性观察（`scripts/soak_check.sh`）。
- [ ] R101 待实测：AMD64 独立宿主机、极空间（ZSpace）、飞牛（fnOS）真机实测。
- [x] R102–R103 2026-12-15 告警别名/备注富化、`/update-center` 快捷备注 `<dialog>` 弹窗及每通道 `mute_rules` 完成。
- [x] R104 2026-12-15 跨机 HTTPS Agent v1.4（只读 `/logs`、脱敏 `/inspect`、4 模式部署引导与检视弹窗）完成。
- [x] R105 2026-12-15 镜像更新中心 `tag_locks`（`major`/`minor`/`patch`/`regex`）、每仓库限流退避与镜像体积差异完成。
- [x] R106 2026-12-15 精选商店扩充至 15 款双架构应用，`store_compose.run_preflight()` 预检增强完成。
- [x] R107 2026-12-15 `/system` 可视化配置迁移向导（路径映射、冲突预览、快照回滚）完成。
- [x] R108 2026-12-15 移动端响应式、`44px` 触控目标、`:focus-visible`、`prefers-reduced-motion` 及全站深色模式视觉精修完成。
- [x] R109–R111 2026-12-16 `v1.4.0` 版本号同步、发布文档与验收矩阵定稿、`v1.4.0` 打标发布与大阪验证。
"""


def update_app_version():
    p = ROOT / "backend/app.py"
    text = p.read_text(encoding="utf-8")
    new_text, n = re.subn(
        r'(APP_VERSION\s*=\s*os\.getenv\(\s*"APP_VERSION"\s*,\s*")([^"]+)("\s*\))',
        r'\g<1>v1.4.0\g<3>',
        text,
        count=1,
    )
    if n == 0:
        raise RuntimeError("Could not locate APP_VERSION in app.py")
    p.write_text(new_text, encoding="utf-8")
    print("Updated app.py -> APP_VERSION=v1.4.0")


def update_changelog():
    p = ROOT / "CHANGELOG.md"
    text = p.read_text(encoding="utf-8")
    if "## [v1.4.0]" in text:
        print("CHANGELOG.md already contains v1.4.0")
        return
    m = re.search(r"^## \[", text, flags=re.M)
    if m:
        new_text = text[:m.start()] + CHANGELOG_ENTRY.rstrip() + "\n\n" + text[m.start():]
    else:
        new_text = text.rstrip() + "\n\n" + CHANGELOG_ENTRY.rstrip() + "\n"
    p.write_text(new_text, encoding="utf-8")
    print("Updated CHANGELOG.md -> prepended v1.4.0")


def update_verification_status():
    p = ROOT / "docs/archive/VERIFICATION_STATUS.md"
    p.write_text(VERIFICATION_MD.lstrip(), encoding="utf-8")
    print("Updated VERIFICATION_STATUS.md -> v1.4.0 matrix (R100/R101 strictly 待实测)")


def update_roadmap():
    p = ROOT / "docs/archive/ROADMAP.md"
    text = p.read_text(encoding="utf-8")
    if "## v1.4.0" in text:
        print("ROADMAP.md already contains v1.4.0")
        return
    p.write_text(text.rstrip() + "\n" + ROADMAP_SECTION.rstrip() + "\n", encoding="utf-8")
    print("Updated ROADMAP.md -> appended v1.4.0")


if __name__ == "__main__":
    update_app_version()
    update_changelog()
    update_verification_status()
    update_roadmap()
