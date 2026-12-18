# LyDeck（原 Docker Manger）
面向 Docker 主机的轻量化运维与编排控制台。使用 Docker Engine SDK 枚举实例，使用 Docker Compose 插件部署本地受信模板。入口依据访问面板的主机名与 LAN_HOST 是否相同选择，外网入口按实例配置。浏览器通过 /login 登录，主管理员用户名为 admin（首次使用 ADMIN_PASSWORD），亦可在「安全与权限」中创建 `operator` / `viewer` 子用户并启用 2FA。反代部署时可设置 `DM_TRUST_PROXY=1` 启用 `ProxyFix` 获取真实客户端 IP。

[安装、升级和恢复操作手册](OPERATIONS.md)

## 部署
在 compose.yaml 同目录创建 .env，设置 ADMIN_PASSWORD、LAN_HOST 和 BIND_IP（默认仅回环，可指定 NAS 局域网 IP），然后运行 docker compose up -d --build。通过受信 HTTPS 反向代理提供远程访问。Docker socket 具有宿主机管理权限。只将自己审查过的模板放入 catalog。持久数据位于 ./data。

## 镜像
推送 main 或 v 开头的标签会触发 Actions 构建 AMD64、ARM64 镜像并发布到 GHCR。仓库需启用 Actions 并允许写入 Packages。main 分支镜像标签为 main。使用预构建镜像时将 compose.yaml 的 build 改为 image: ghcr.io/edcv593/docker-manger:main，并保留 catalog 目录。

## 更新和通知
镜像更新页面默认每 6 小时检测一次，可调整检测间隔。同标签更新与跨版本候选分别展示。定时检测与自动部署独立，跨版本升级需手动选择。更新前复核目标服务并按项目配置备份。消息推送支持 Telegram、企业微信、飞书和 Webhook。通知示例不会实际发出。使用单个 Gunicorn worker。

应用商店支持在线同步 1Panel、CasaOS 和飞牛社区可移植模板。安装前检查服务依赖、端口和挂载，实际兼容性还取决于目标主机架构与镜像仓库。以下是本地目录导入方式。

## 飞牛来源
将受信的应用源码放到 fn-sources/<id>/，目录需包含 manifest 和 app/docker/docker-compose.yaml。当前支持可移植、单服务、单端口且无绑定卷的模板，供初次部署验证。原生 FPK、系统脚本和平台专用路径不在这一版的导入范围内。自有模板仍放 catalog/；持久化宿主机挂载需使用绝对路径。内置应用目录含 Whoami、IT Tools 和 Excalidraw。后两者默认绑定宿主机回环地址。在面板容器环境中设置 APP_BIND_IP，可指定它们监听的宿主机内网 IP。

本地 CasaOS 模板可放在 `fn-sources/<id>/docker-compose.yml`，需包含 `x-casaos`。与飞牛模板一样，目前支持单服务、单个 TCP 端口和无挂载卷的可移植模板。安装弹窗预览镜像、端口与数据挂载数量。

## 多服务项目更新
工作台为面板部署的多服务项目提供手动、自动和锁定策略。更新前保留各服务的实际运行镜像，手动更新可覆盖单个服务的镜像标签。自动检查只跟踪现有标签。更新后 Compose 等待各服务启动和健康检查，失败时尝试恢复原镜像。成功回滚后策略切回手动，避免下一轮定时检查再次应用更新。回滚处理镜像与 Compose 配置，卷和数据库内容应独立备份。

## 项目数据备份
在工作台的受管项目中展开「数据备份与恢复」。可手动备份，也可启用更新前备份。归档覆盖项目中可写的目录挂载和命名卷。可指定一个正在运行的 MySQL 或 MariaDB 容器和一个普通数据库，使用其已有的 root 认证配置执行逻辑备份，并跳过该数据库容器的原始挂载。项目其余运行服务会在备份或恢复时短暂停止。选中恢复点并确认覆盖后，系统先创建一份恢复前备份。快照存放在面板持久数据目录下的 backups/。

备份计划支持每隔指定小时运行、保留最近指定份数，以及通过面板已配置的 Webhook 或 Telegram 发送失败通知。项目备份可以下载为签名 TAR 包。重新上传后先进入恢复点列表，确认覆盖才恢复。导入要求原面板数据目录中的 backup-bundle.key 和同一项目身份。应连同面板持久数据保护该密钥。默认导入上限为 1 GiB，可通过 BACKUP_UPLOAD_LIMIT_BYTES 调整。


## v1.0.0 核心特性（R1–R87 完整版）
- **自动化运维与通知**（`/automation`、`/notifications`）：5 段 Cron 定时任务、异常容器自动恢复、统一备份与 WebDAV/S3 远程存储、Bark/自定义模板/静默窗口/去重/重试、SQLite 操作审计。
- **多主机与系统治理**（`/nodes`、`/system`）：本地与远程 HTTPS+Bearer 轻量 Agent 节点切换、跨节点容器与资源聚合、多用户 RBAC（admin/operator/viewer）与 TOTP 2FA、全局代理与镜像加速器、脱敏配置导出（SHA-256 校验）与快照迁移。
- **诊断与安全加固**（`/diagnostics`）：安全基线评分、AMD64/ARM64 与 NAS 兼容性核验、响应 Gzip 与静态强缓存、损坏配置隔离自愈。

### 内置更新后同步 Compose

从包含此功能的版本发起自更新时，升级助手在新容器通过健康检查后，根据 Docker Compose 标签定位项目目录、文件和服务。仅将该服务中与旧镜像完全匹配的固定版本改为同仓库更高版本，例如 `v2.6.0` → `v2.7.0`。无需常驻定时任务。只检查更新或下载镜像不会写入配置。

适用于项目目录内的单个普通 YAML 文件和直接写在服务下的 `image:`。请在宿主机保留可写的原项目目录。多文件覆盖、变量引用、浮动标签、摘要锁定、仅有 build、符号链接和手工修改过的版本均不自动改写。首次从旧版升级到包含此功能的版本时，仍需核对一次原文件。

同步使用无网络、无 Docker 套接字的临时容器，短暂读写该项目目录。保留注释和其他服务，原子替换配置。同步失败不会回滚已健康的面板。升级后可在项目目录执行 `docker compose config --images` 核对。此功能不修改其他业务项目。
