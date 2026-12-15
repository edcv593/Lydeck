# Changelog

All notable changes to **Docker Manger** are documented in this file.

## [v1.2.1] - 2026-12-15

### Fixed
- **R88 版本与验收矩阵对齐**：新增 `VERIFICATION_STATUS.md`，核对 `main`、`v1.2.0` 标签、GHCR 双架构构建与大阪运行边界，按「已验证 / 部分实现 / 待实测」逐项分类并单列未实测平台。
- **R89 时区稳定性与 SQLite 句柄释放**：修复 `test_round68_74.py` 跨时区运行时的 UTC 时间戳假设；在 `app.config["TESTING"]` 模式下阻止后台调度线程启动，并补齐测试 SQLite 连接的显式关闭。
- **R90 远程更新能力探测与反馈修正**：轻量 Agent 升级至 `v1.2`，暴露 `capabilities` 并在 `/update` 返回显式 `501`；界面禁用不支持远程更新节点的更新按钮并附带提示，后端接口明确区分 `accepted` / `running` / `succeeded` / `failed` / `unsupported` 五类状态，同时保持对旧版响应的兼容。

### Changed
- **方向 G 界面统一（合入当前 `main`）**：`/docker/networks`、`/docker/ports` 与 `/notifications` 统一采用高密度统计条与卡片表格样式。

## [v1.2.0] - 2026-12-15

### Added
- **访问策略与反代配置生成（方向 A）**：应用安装弹窗与项目详情页支持选择绑定模式（仅本机 `127.0.0.1` 或局域网/公网 `0.0.0.0`），内置 Caddy、Nginx 反代与 SSH 隧道片段一键复制。
- **应用商店与容器实例联动**：已安装应用在应用商店自动置顶排序，点击可直接跳转至筛选后的容器实例视图，并修正侧边栏上下文高亮与返回路径。
- **多主机节点深度操控台 & Agent v1.1（方向 C）**：`/nodes` 新增「节点容器与镜像操控台」，支持本机及远程节点容器列表查看、启停/重启与镜像拉取；轻量远程 Agent 升级至 v1.1，新增 Linux `/proc` 实时 CPU/内存采样与容器控制端点。
- **第 4 个应用商店源：个人精选源（方向 D）**：新增 `curated_store.py`，支持在商店内配置任意公开 GitHub 仓库（默认 `edcv593/docker-manger-store`）与分支并一键同步，附带 5 应用 ARM64/AMD64 初始模板仓库 `curated_store_starter/`。
- **本地镜像直接管理**：侧边栏与页面统一更名为「本地镜像」，新增未使用镜像安全删除（`POST /docker/images/delete`）、无标签悬空镜像筛选与一键清理（`POST /docker/images/prune-dangling`）以及 AI 镜像体检。
- **应用商店批量预检与 Compose 适配扩展**：新增后台 8 并发模板预检与「仅重检不兼容」模式，扩展支持常用安全 Compose 字段与默认环境变量展开，大幅提升 1Panel / CasaOS / 飞牛模板通过率。

### Changed
- **仪表盘首屏重构**：深色主机概览横幅置顶于 6 项核心指标卡上方；快捷入口移至指标卡与资源趋势之间，改为 6 列紧凑带图标横条并补齐「多主机节点」入口。
- **高密度运维表格与 AI 审计入口（方向 B）**：重构 `/automation`、`/docker/volumes` 与 `/docker/cleanup` 表格密度，补齐搜索筛选、一键复制卷名与 AI 巡检联动。

### Fixed
- 修复容器日志导出在 UTF-8 非法字节替换扩展和精确 512 KiB 边界下的截断判断与字节预算问题，并优化为 `O(1)` 截断。

## [v1.0.0] - 2026-12-13

- 首个正式发布版本（R1–R87）：单容器 Flask/Gunicorn Docker 运维面板，涵盖仪表盘、应用商店、Compose 编排、镜像更新中心、数据卷/网络/端口管理、备份与保护、自动化运维、多主机聚合、AI 运维助手与安全加固。
