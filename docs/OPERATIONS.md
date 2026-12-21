# LyDeck 安装、升级和恢复

本文的构建命令适用于源码部署。使用预构建镜像时请参阅 [快速安装](../README.md#快速安装)。旧版本验收记录仅供历史参考。

本文用仓库提供的 compose.yaml、Linux 主机和服务名 center 举例。已有实例应沿用原项目名、目录、端口及挂载。

## 首次安装

1. 在 Docker 主机确认 `docker info` 和 `docker compose version` 正常。准备含 catalog 的完整仓库。面板需要管理 Docker 套接字，只让可信管理员访问。
2. 在 compose.yaml 旁创建权限为 600 的 .env 文件。将下方密码替换为独立的随机密码。回环配置适合本机测试。
   
   ```dotenv
   ADMIN_PASSWORD=请替换为独立的随机密码
   LAN_HOST=127.0.0.1
   BIND_IP=127.0.0.1
   ```

3. 在此目录执行以下命令。使用 GHCR 时，将 compose.yaml 中的 `build: .` 换成 `image: ghcr.io/edcv593/lydeck:sha-提交短哈希`，用已发布标签替换示例，并把构建命令换成 `docker compose pull center`。

   ```sh
   docker compose config --quiet
   docker compose build center
   docker compose up -d --no-deps center
   docker compose ps center
   curl -fsS -u admin http://127.0.0.1:8090/docker/dashboard -o /dev/null
   ```

4. 在浏览器访问 [本机面板](http://127.0.0.1:8090/)，用户名为 admin。LAN_HOST 只填访问主机名或地址。面板根据访问主机名匹配本地入口，远程访问使用单独配置的外网入口。BIND_IP 控制面板监听地址。需要调整新应用绑定地址时，在 center 的 environment 中显式配置 APP_BIND_IP。使用受信任的 HTTPS 反向代理，避免直接公开管理端口。

## 面板升级前

等待更新、部署和备份任务全部完成，核对数据目录及剩余空间。在原项目目录操作，以下示例假设使用默认 ./data 挂载和 .env。改过目录、额外配置文件或命名卷的实例须按实际挂载备份。备份含密钥和凭据，请保存在仅管理员可读且不在构建上下文中的目录。

```sh
set -eu
umask 077
backup=$(mktemp -d "$HOME/dm-backup.XXXXXXXX")
echo "$backup"
cp compose.yaml .env "$backup/"
old=$(docker inspect -f '{{.Image}}' "$(docker compose ps -q center)")
docker image tag "$old" "docker-manger-local:$(basename "$backup")"
docker compose stop center
trap 'docker compose start center' EXIT
sudo tar -czf "$backup/data.tar.gz" data
sudo tar -tzf "$backup/data.tar.gz" >/dev/null
docker compose start center
trap - EXIT
```

另行保护自定义 catalog 和 fn-sources。面板数据备份包括设置与已有恢复点，但不包含项目实际挂载的所有业务数据。确认项目备份可用后再更改应用版本。

## 更换面板版本

编辑 compose.yaml 中 center 的 image，固定到已验证的新标签。使用源码构建时先切换到完整的新源码并以 build 替代 pull。核对环境变量、项目名和卷挂载保持一致。

```sh
docker compose config --quiet
docker compose pull center
docker compose up -d --no-deps center
docker compose ps center
docker compose logs --tail 50 center
```

使用原入口登录，检查导航、数据卷、更新历史和备份列表。仅用独立测试项目验证写入。不要在验收结束前删除旧镜像或备份。

## 面板回退

1. 停止 center，保留当前 compose.yaml、.env 和升级后的数据副本。确认原备份包可读取。
2. 恢复原 compose.yaml 和 .env。将 center 指向上面保存的本地镜像标签 docker-manger-local:dm-backup.XXXXXXXX，后缀使用实际备份目录名，移除该服务的 build 字段。
3. 如升级修改了数据格式，将当前 data 改名保留，在原项目目录解开备份包，保持原有权限。此操作会回到备份时刻，先核对期间新增的任务和配置。
4. 运行 `docker compose config --quiet` 和 `docker compose up -d --no-deps --no-build --pull never center`。核对旧版本、登录、应用入口及恢复点。避免执行 down -v 或清理业务卷。

## 应用失败与恢复

- 商店检查失败时，先查看不支持字段、缺失依赖、挂载路径及必填变量。模板修复后使用「重新检查」。提交后超时先检查工作台是否已有同名项目，避免重复创建。
- 镜像更新失败时查看任务记录。确认当前运行镜像及自动恢复结果后，再决定是否手动回滚。镜像回滚不恢复数据库内容。
- 数据恢复前暂停其他访问共享卷的写入，确认项目身份、挂载关系、数据库与目标时间。先保留当前数据副本，导入签名备份包需保留原 backup-bundle.key。导入完成后仍需选定恢复点并确认覆盖。
- 恢复后核对服务健康、日志、实际业务数据和备份计划。通知预览只显示示例，通道送达需另行测试。

## 登录和账户恢复

浏览器进入 /login，用户名为 admin。首次密码来自部署环境的 ADMIN_PASSWORD。浏览器普通会话最长 12 小时，勾选「记住登录」可保持 30 天。共享设备请使用「管理员账户」中的「退出登录」。请求过于频繁时，请等一分钟再试。反向代理后的用户可能共用同一访问来源。

在「管理员账户」输入当前密码及两次新密码，保存后所有设备需要重新登录。修改后使用持久化的密码哈希，部署时的初始密码随即失效，脚本使用的 Basic 认证也要更新。反向代理只通过 HTTPS 提供访问时，可给 center 显式设置 DM_SECURE_COOKIE=1。仅 HTTP 的远程地址不能使用此选项。

账户数据库位于 /data/account.sqlite，包含密码哈希、签名密钥和会话记录。备份需限制访问。恢复旧备份可能恢复当时的会话，恢复后请修改密码。

### 升级后先保存恢复码

新启用 2FA 时，验证成功后会显示 8 个一次性恢复码。已有 2FA 的用户请登录「安全与权限 → 两步验证」，输入动态验证码，在「生成或更换一次性恢复码」中输入当前密码并生成。只展示一次，请离线保存，与验证器分开保管。重新生成后全部旧码失效。

| 情况 | 登录页操作 | 恢复结果 |
| --- | --- | --- |
| 忘记密码 | 点「忘记密码？」并输入用户名、一条恢复码、动态验证码和两次新密码 | 保留 2FA，已用恢复码作废 |
| 手机丢失 | 点「无法使用验证器？」并输入用户名、一条恢复码及当前密码 | 解除原 2FA，整组旧码失效。登录后立即重新绑定 |
| 未启用 2FA、没有恢复码或两项凭据均丢失 | 联系其他系统管理员，或由宿主机管理员执行下方命令 | 无法仅凭用户名或单个验证码恢复 |

请使用 HTTPS 或可信的本机连接。网页自助恢复和终端重置成功后，面板所有用户的浏览器会话都会失效。请重新登录。连续尝试过多时请等待 10 分钟。已停用账户无法通过自助恢复重新启用。

### 宿主机恢复内置 admin

先备份面板持久数据。在面板 Compose 项目目录使用交互式终端执行需要的命令。密码仅在终端内输入，不作为命令参数。服务名如有修改，请替换 `center`。

```sh
# 仅重设密码，保留验证器绑定
sudo docker compose exec center python -m recovery reset-password

# 仅当验证器不可用时执行，输入 RESET admin 确认
sudo docker compose exec center python -m recovery reset-2fa
```

非 Compose 部署可用 `sudo docker exec -it lydeck python -m recovery reset-password`，其中 `lydeck` 替换成容器名。若密码与验证器均丢失，先重设密码，再单独解除 2FA。不要删除账户数据库。子账户由系统管理员管理。

恢复成功会写入操作审计。要接收外部安全通知，请在「消息推送」的 ntfy、企业微信等已启用渠道勾选「账户安全」并保存。投递受通知策略及渠道可用性影响。

## 仪表盘采样

默认单进程 Gunicorn 在后台每 5 秒读取本地 Linux 主机 CPU、内存和 /data 所在文件系统。负载显示 1、5、15 分钟均值。容器状态每 30 秒刷新，事件列表在页面刷新时读取。仪表盘不额外挂载宿主机目录。

实时曲线保留最近 5 分钟进程内采样。原始点每分钟批量写入 /data/metrics.sqlite，保留最近 7 天。1 小时、24 小时、7 天视图分别按 1 分钟、10 分钟、1 小时展示均值与峰值，最后未落盘的分钟单列。切换或重启时尚未落盘的采样可能丢失。历史从首次部署采样器开始，无法追溯安装前的数据。

CPU 或内存使用率连续 12 次达到 90%，数据分区达到 90%，以及 Docker 返回的容器失效、重启中或健康检查失败会显示在页面内。可在消息推送按通道订阅告警与恢复，默认关闭，每 30 秒检查一次。

## v0.23.0-beta.1 验收与回退

本次测试版包含第 16 至 23 轮。多服务入口按运行状态、网络和托管端口选择。更新中心仅对带目标记录且状态明确的失败任务提供重新预览。商店预检按字段说明限制，保留特权模式限制。旧 Compose 草稿缺少基准时，先核对并重新保存。编辑器保留原文，分享截图时请隐藏敏感信息。

恢复前核对项目、挂载、数据库及清单校验值，卷归档需可完整读取。预检凭证 15 分钟内一次有效，确认时重查目标并创建安全备份。数据库内容仍需在隔离环境试导入。手机端可清空日志过滤并回到最新，关闭终端后焦点回到原入口。

本地回归覆盖 113 项测试。Chrome 使用模拟数据检查 320、390、1024、1440 像素下的仪表盘、导航、商店、工作台、容器、镜像、网络、卷、端口、应用保护、更新、通知、Compose 和日志。项目详情的容器操作带原 ID 与状态，容器被替换后须刷新。外部通知、真实业务库恢复和手机软键盘仍需独立验证。

升级前记录当前镜像和容器清单，停止面板后备份 Compose、环境文件及面板数据卷，限制备份目录权限。仅重建 center，确认登录、仪表盘采样、项目详情和其他容器启动时间。异常时先换回原 Compose 镜像并仅重建 center。新增表可保留。若必须恢复数据卷，先停面板并另存现状，在新卷验证备份后再切换，避免覆盖升级后的新数据。

## v0.26.0-beta.1 网络、端口与通知

网络页的拓扑可搜索、平移、缩放，单击节点查看关联地址。单机可创建 bridge、macvlan、ipvlan 网络。物理网卡及路由需由管理员确认，重建容器后临时连接可能被 Compose 重置。内置、编排和非本地网络只读。删除前检查停止容器引用，不强制断开最后一个网络。

Linux 本机监听为可选的 systemd 套接字服务，依赖 /usr/bin/python3 和 /usr/bin/ss。在主机上安装同版仓库文件后执行以下命令。仅用于本机 Docker，勿用于远程节点。采集程序使用宿主机权限读取监听者名称及 PID，输出不含命令行和环境变量，不监听 TCP 端口。

```sh
sudo install -d -m 0755 /opt/docker-manger-listeners
sudo install -m 0644 backend/host_listeners.py /opt/docker-manger-listeners/
sudo install -m 0644 deploy/systemd/dm-listeners.socket deploy/systemd/dm-listeners@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dm-listeners.socket
```

面板服务的 environment 添加 DM_LISTENER_SOCKET=/run/dm-listeners/ports.sock，volumes 添加 /run/dm-listeners:/run/dm-listeners:ro，重建面板。套接字仅 root 可读写。未启用时仅查询 Docker，已配置但不可用时阻止新安装及从镜像部署。端口推荐和自动分配保守排除不同地址或协议上的同号端口。短时间内占用仍可能变化，最终由 Docker 绑定决定。回退时撤销面板这两项配置后重建，再停用 dm-listeners.socket。通知页可查看最近 100 次投递的结果，未保留消息正文或密钥。

## v0.27.0-beta.1 主题、命令面板与告警退避

本次测试版包含第 27 至 35 轮。全站新增深色模式与侧边栏一键切换按钮，浏览器端通过 `localStorage`（键 `dm-theme`）持久化偏好，未设置时跟随系统深浅色并在首屏脚本中提前应用，登录页同步防闪烁。

侧边栏新增快捷命令面板入口，支持在任意控制台页面按 `Ctrl+K` / `Cmd+K` 检索并直达导航页、托管项目或切换主题。镜像标签、挂载路径、网络监听地址等代码片段支持点击或键盘回车一键复制并弹出状态提示。应用商店卡片新增来源与状态徽标，工作台优化筛选分段、状态胶囊与窄屏换行。

消息推送新增按通道的告警重试指数退避与失败聚合。单次瞬断仍允许下一轮 30 秒检查立即重试；连续失败第 2 次起按 60 秒、120 秒、240 秒递增退避，上限 1 小时，冷却期内合并抑制重复尝试并在投递记录顶部展示聚合摘要。通道恢复送达或手动「测试已保存通道」成功后自动清零退避。持久化文件仅保留失败次数、冷却时间戳与受控错误原因，不含消息正文、地址或凭据。

仪表盘新增可配置主机资源告警阈值，管理员可在仪表盘折叠面板调整 CPU、内存与 `/data` 数据分区告警阈值（范围 50%–99%，默认 90%），配置持久化至 `/data/monitor-thresholds.json`，与页面内告警提示及消息推送通道实时联动。

容器页新增按特征筛选（健康异常、已发布端口、面板自身）、一键清空筛选与列表健康状态徽标；详情栏新增「导出日志」入口，支持按需下载最近 500 行带时间戳日志（服务端限幅 50–2000 行且单次上限 512 KB，避免占用单 worker 内存）。

空间清理页新增按「可清理优先」「预计回收降序」「占用体积降序」排序及一键清空筛选，方便快速定位最大可回收镜像与构建缓存。

应用保护与数据卷页补充一键清空筛选按钮，镜像更新与消息推送页同步补齐深色主题配色，实现全站控制台页面深浅色一致。

本版不改变现有 `/data` 数据库结构，与 `v0.26.0-beta.2` 数据卷向后兼容。升级前按常规停止 `center` 并备份 `compose.yaml`、`.env` 与 `center-data` 卷，仅重建 `center`；异常时换回 `v0.26.0-beta.2` 镜像并仅重建 `center` 即可。

## v0.28.0-beta.1 全局 UI 与交互升级

本测试版包含第一阶段第 36 至 42 轮：统一全站设计令牌并清除更新/推送页残留旧蓝配色；仪表盘新增 `/proc/net/dev` 宿主机实时上下行流量与按阈值变色的资源容量进度条；导航页新增卡片拖拽排序、背景风格与内外网入口主机一键切换；侧边栏支持桌面端防闪烁折叠与分组收起，控制台子页自动呈现面包屑导航；补充全局顶部加载进度条、分级 Toast 与移动端底部 5 项快捷导航栏及滑出式抽屉菜单。

所有前端偏好（主题、侧栏折叠、分组状态、导航排序、背景、内外网主机名）均保存在浏览器 `localStorage`，不改动既有 `/data` 数据库结构，与 `v0.26.0-beta.2` / `v0.27.0-beta.1` 数据卷完全向后兼容。

## v0.29.0-beta.1 Docker 核心管理能力

本测试版包含第二阶段第 43 至 51 轮：容器页新增列表/卡片视图切换、自定义显示列与脱敏安全详情；新增容器配置在线编辑重建（覆盖镜像、端口、环境变量、挂载、网络、CPU/内存、重启策略与启动命令，先预览差异再重建，自动生成恢复点并在创建或启动失败时自动回滚原容器，面板自身容器禁止编辑）；支持容器克隆与导出 Compose YAML（敏感变量转为 `${KEY}` 占位符）；终端弹窗支持多标签历史、快捷命令与断线重连；新增集中日志中心 `/docker/logs` 与数据卷创建/挂载点检查。

所有容器编辑恢复点保存在 `/data/container-snapshots/`，不改变现有 SQLite 表结构，与既有数据卷完全兼容。

## v0.30.0-beta.1 更新中心与策略持久化说明（R52–R59）
- **策略持久化**：`/data/update-policies.json`（与 `status.db` 中的 `policies` / `stack_updates` 双向同步 `locked` 状态）。
- **单 Worker 安全约束**：面板自身容器受 `takeover.blocked` 保护，禁止进程内自毁重建；通过 `/update-center/panel-version` 提供宿主机 `docker compose pull center && docker compose up -d center` 及 `IMAGE_TAG=<prev> docker compose up -d center` 回退命令。
- **失败隔离**：检测异常严格区分 `rate_limited`、`auth_failed`、`timeout`、`arch_mismatch`、`not_found`，不误显示为“已是当前版本”。

## v0.31.0-beta.1 应用商店与大厂风格 UI 说明（R60–R67）
- **自定义商店持久化**：`/data/custom-store.json` 存储用户收藏应用标识与自定义 Compose 模板。
- **SSRF 防护**：`/workbench/import-github` 严格限制仅允许 `https://github.com/...` 与 `https://raw.githubusercontent.com/...` 地址。
- **侧边栏模块分组**：工作台（仪表盘、应用导航）、容器引擎（容器实例、Compose 编排、镜像仓库、实时日志）、存储与网络（数据卷、虚拟网络、端口映射、空间治理）、应用与运维（应用商店、镜像更新中心、备份与保护、告警与通知、系统设置）。

## v0.32.0-beta.1 自动化运维与通知说明（R68–R74）
- **持久化文件**：
  - `/data/scheduled-tasks.json`：定时任务配置与最近执行状态。
  - `/data/auto-recovery.json`：容器异常自动恢复策略（默认关闭，保护面板自身与排除列表容器）。
  - `/data/remote-backups.json`：WebDAV / S3 远程备份目标（仅允许 HTTPS，凭据不回显）。
  - `/data/notification-policy.json`：自定义通知模板、静默时段与消息合并窗口。
  - `/data/audit.sqlite`：操作审计与系统事件（自动保留最近 2000 条）。


## 多主机与系统管理（v0.33.0-beta.1）
- 多主机节点：访问 `/nodes` 添加远程 HTTPS Agent 节点；在远程宿主机执行 `DM_AGENT_TOKEN=... python3 dm_agent.py` 并通过反代暴露 HTTPS。
- 系统管理与迁移：访问 `/system` 配置多用户角色、启用 TOTP 两步验证、设置代理与镜像加速器，或导出/校验/导入脱敏配置包（导入前自动生成 `/data/migration-snapshots/` 回滚快照）。


## 系统诊断、安全审计与配置自愈（v1.0.0）
- 访问 `/diagnostics` 查看安全审计评分、宿主机双架构/NAS 兼容性与缓存/存储指标。
- 若遇异常断电导致 `/data/*.json` 损坏，点击「配置自检与自愈」（或调用 `POST /system/api/self-heal`），系统会自动将损坏文件移入 `/data/quarantine/` 并恢复安全默认值，确保面板正常启动。
