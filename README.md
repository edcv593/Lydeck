<p align="center"><img src="static/lydeck.svg" width="88" height="88" alt="LyDeck Logo"></p>
<h1 align="center">LyDeck</h1>
<p align="center">
  <strong>面向国内 NAS 与 Linux 服务器的自托管 Docker 管理面板</strong><br>
  一站式容器管理 · 无损可视化 Compose 编排 · 50+ 精选应用商店 · 智能镜像更新 · 系统体检 · 数据备份
</p>

<p align="center">
  <a href="https://github.com/edcv593/Lydeck/releases"><img src="https://img.shields.io/badge/version-v2.37.0-0f766e?style=flat-square" alt="Version"></a>
  <img src="https://img.shields.io/badge/arch-amd64%20%7C%20arm64-2563eb?style=flat-square" alt="Multi-Arch">
  <img src="https://img.shields.io/badge/Docker-Compose%20v2-0db7ed?style=flat-square&logo=docker&logoColor=white" alt="Docker Compose">
  <a href="https://afdian.com/a/lydeck"><img src="https://img.shields.io/badge/%E7%88%B1%E5%8F%91%E7%94%B5-%E8%B5%9E%E5%8A%A9%20%2F%20%E4%BA%91%E5%8A%A0%E9%80%9F-946ce6?style=flat-square" alt="Afdian"></a>
</p>

<p align="center">
  <a href="#-快速部署">快速部署</a> ·
  <a href="#-主流-nas-适配指南">NAS 适配</a> ·
  <a href="#-核心功能一览">核心功能</a> ·
  <a href="#-环境变量说明">环境变量</a> ·
  <a href="docs/usage.md">使用指南</a> ·
  <a href="docs/OPERATIONS.md">运维与恢复</a> ·
  <a href="CHANGELOG.md">更新日志</a>
</p>

> 💜 **[爱发电赞助 / 打赏](https://afdian.com/a/lydeck)** · LyDeck 面板本体完全免费开源，可独立使用。如果项目帮你省下了管理 NAS 与 Docker 容器的时间，欢迎在爱发电请作者喝杯咖啡，或按需赞助 **Cloud Relay 云加速会员**（支持面板内订单号自动验单秒激活，详见[云加速使用说明](#cloud-relay)）。

---

## 容器管理与 Compose 深度治理

容器列表支持安全路径校验的只读文件浏览、敏感值脱敏预览、单文件下载/上传、上下游依赖与共享网络卷关系分析（不泄露宿主机路径）及终端 Shell 白名单优化。项目详情页新增「Compose 深度治理」面板：自动识别原始 Compose 来源元数据、从运行容器反推生成脱敏 Compose（支持一键纳管）、持续检测并高亮运行态与 Compose 差异、保留最近 30 版修改历史与一键回退部署、可视化环境变量编辑（掩码保护原值）、多服务 `depends_on` 启动顺序编排与循环依赖拦截，以及签名 `.tar.gz` 项目迁移包导出与安全预览导入。

## 智能日志与问题诊断中心

运行日志页升级为统一日志与诊断中心，聚合运行日志、容器异常、镜像检测、Docker 操作、镜像拉取、恢复与业务探针、Cloud Relay 状态、定时任务、通知投递与操作审计等 10 类来源，并标记 `app_version` 区分当前版与历史版。内置 10 类异常自动识别（含 HTTP 429 退避恢复时间估算）、同指纹降噪合并、已恢复问题自动归档、页面可配保留天数与容量上限，以及一键生成脱敏诊断报告（Markdown / JSON，自动汇总环境版本、异常归因、体检摘要、业务探针、脱敏节点状态与日志片段）。

## 业务巡检与恢复

系统体检 → 业务健康 → 恢复策略中心。管理员可调整全局开关、更新保护与巡检策略，查看建议、助手资源和恢复审计。模拟只预演业务巡检，不触发实际恢复。已授权容器不再由全局策略重启，即使暂停巡检也会保留授权。未授权容器仍遵循全局策略，请在开启前检查排除列表。

在系统体检的「业务健康」中查看异常线索、复查期限与近 1/7/30 天统计。自动重启需要逐容器授权，仅适用于持续不健康且符合安全条件的 Docker 服务。多个容器同时失败时暂缓重启。验证窗口为连续恢复次数加 3 个巡检周期，另加 60 秒。超时后请检查依赖和应用日志。


## 应用商店智能适配

Dify、Nginx Proxy Manager、Silo、SQLBot、Stirling PDF、Zfile 的部分可写目录默认填入 `@volume`，由 Compose 管理项目卷，首次挂载时可保留镜像自带文件。可改填已准备好的宿主机目录。此规则不会迁移已有数据。


预检报告将「规划通过待验架构」与已核验的安装项分开统计。过期结果只作历史参考，历史冲突复核前不自动放行。开启目录自动同步时，优先核对安装规划通过的应用，再复核历史冲突和过期镜像。每轮最多 6 个引用，每个仓库按连续成功次数从 1 个提升到 4 个。慢响应和失败会降速，限流遵守冷却时间。标签复核仍需查询仓库，固定摘要命中缓存无需再次访问，在「本地安装规划与镜像检测」可关闭。深度扫描另行控制。

使用镜像默认配置时，可写文件在确认部署后初始化为独立外部数据卷（需要支持 volume.subpath 的 Docker 和 Compose）。该卷不会随项目删除，部署失败也可能保留，可通过 lydeck.config.project 标签查找。应用用户或文件权限有特殊要求时请指定已有文件。


1. 在「同步目录 → 本地安装规划与镜像检测」推荐公共目录，核对路径与权限再保存。应用私有数据按项目隔离。
2. 在安装表单确认挂载和参数。明确标注可生成的密码留空即可，同一变量会共用凭据。已有数据库请填写原密码。模板内置配置会保留，部分只读配置可点击「使用镜像默认配置」从本地镜像复制普通文本（单个最多 64 KiB）。副本随项目保存，敏感文件请用已有路径。
3. 点击「检查安装环境」验证最终 Compose、端口和挂载。ARM64 可勾选已验证的 LinuxServer 备用源，仅对支持的 latest 映射生效。预检不启动应用，不能保证实际启动成功。
4. 升级后首批预检建立基线，后续可在预检报告筛选「安装退化」与「新增可安装」。分级历史保留最近 30 批，配置变化也可能引起分级变化。

## 应用商店修复中心

支持识别数据库、媒体库及常用应用数据目录。高级安装草稿可补全时区、应用名和常用目录变量，保留用户设置和凭据占位符。架构信息缺失时通过匿名 Buildx 补查配置元数据。GHCR、LSCR 独立控制频率。预检报告可按镜像异常筛选并查看重试时间。跨仓库候选需用户核实并手动选择。

### 本地规划与按需检测

在「同步目录 → 本地安装规划与镜像检测」设置音乐、电影、电视剧、照片、字体和 AI 模型共享路径。分类目录优先，保留模板只读标记。未配置的普通可写数据目录按应用和服务隔离规划，敏感路径或用途不明的挂载需人工复核。识别为配置文件的普通安装挂载必须指向宿主机已有文件。

在预检报告展开应用的「架构缓存」，可查看来源、查询时间和有效期。管理员可重新验证单个应用（每次最多 8 个镜像，跳过仓库冷却和最近一分钟已查项），也可只清理过期结果。

打开应用商店的同步菜单，展开「本地安装规划与镜像检测」，配置应用根目录（默认 `/srv/docker`）、媒体库、下载、备份、公共目录、时区和用户组。共享路径留空时按应用隔离，显式指定后多个应用可能共享读写数据。保存后刷新页面，新设置不会迁移已安装项目。普通安装可按需生成数据库密码，确认各字段需要相同密码后使用。

默认同步目录后只做本地预检，不批量查询镜像仓库。普通安装预览、高级安装提交时优先使用本机镜像和未过期缓存。完整数字版本缓存 30 天、摘要 365 天、浮动标签和其他标签 24 小时。缓存仅用于判断平台，安装仍可能需要拉取镜像。开启「后台深度检测」才会分批查询全部支持的公开镜像，独立于定时同步开关。

- 可直接部署：镜像与主机已核对，无需额外调整。
- 可自动安装：能自动规划目录、端口或需要在安装时核对架构。此数与直接部署分开统计。
- 需填写参数：补充参数、检查设备授权或复核宿主机条件。
- 高级安装：需核对高级草稿或原生 Compose。
- 当前不兼容：存在已知阻断原因，可查看报告中的候选镜像和处理建议。

规划路径不代表已获得写权限。安装前请核对镜像、端口和挂载，原生 Compose 保持原文。

保持商店自动同步开启，升级后后台会自动进行全量预检。旧缓存仅在通过结构及权限校验后计入可用，未记录的上游路径不会猜测。兼容性报告分别展示安装路径与宿主机检查结果，可筛选端口、架构、磁盘和运行时问题。普通镜像优先核对本地架构，未验证的远程镜像在安装阶段复核。预检不会拉起测试容器。

标准 1Panel PHP 模板通过高级安装使用官方 PHP-FPM 镜像，默认 127.0.0.1:18080 转发到 9000，/srv/docker/php/www 只读映射到 /www。FastCGI 需配套 Web 服务器，请核对站点路径与扩展。原来的 1Panel 配置、Supervisor、扩展和调试权限不会自动带入，PHP 5 和 7 仅作为旧项目候选。

在「兼容性报告」查看按应用去重的自动适配成果和推荐版本。单次历史批次仅反映该批尝试。预检优先选择普通、高级及原生 Compose 路径，支持查看另有可用版本的应用。Snipe-IT 邮件和 Mailserver 未启用的部分功能可跳过，启用时请补齐凭据。构建型模板可在修复中心核对预构建镜像，架构匹配后再生成草稿，仍需核对扩展与挂载。

启用商店自动同步后，后台预检会自动适配 Host 网络下无效的端口映射，以及空环境文件、显式变量和允许的基础默认值。规则升级后会自动复检历史阻塞项。原生 Compose 保留上游原文，设备和权限仍需确认。

如需补充参数，管理员进入应用商店，打开「修复中心」，按问题类型筛选并重新预检。选择应用预览变更，补全环境变量或指定带版本的预构建镜像，再打开 Compose 草稿核对。请按需填写变量，检查设备、目录和实际监听端口。环境文件不自动复制密码，部署后填写的值会进入项目配置。撤销仅针对未部署草稿，操作记录不保存变量值。预检不会执行上游 Dockerfile，也不代表应用已成功启动。

## ✨ 核心功能一览

| 模块 | 核心能力 |
| --- | --- |
| **🐳 容器与无损 Compose 编排** | 管理容器启停/日志/Web 终端/在线编辑重建/克隆与导出；**模块化可视化 Compose 编排器**支持占位变量高亮、随机密钥生成、源码双向无损同步与「保存并立即重新部署」 |
| **🛒 NAS 专属应用商店** | 内置 **50+ 款国内 NAS 高频应用精选源**（Strmbank 影栈、Symedia、AutoSymlink、MoviePilot V2、CloudDrive2、OpenList、Emby、qBittorrent 等，支持**断网本地兜底**），并兼容在线同步 **1Panel / CasaOS / 飞牛**社区模板；同步后自动预检并跨来源去重。普通安装使用参数表单，高级安装由管理员确认敏感权限，原生 Compose 保留上游原文供编辑。升级后点击「批量预检适配」更新旧分类 |
| **🔄 智能镜像更新中心** | 区分同标签更新（如 `:latest`）与跨版本升级，支持**批量后台接管/更新**、实时行内更新进度与失败回滚；支持为单个容器设置自动/强制远程/仅本地/暂停 4 档检测模式与版本锁定 |
| **🩺 系统体检与运行日志** | 一键扫描容器健康、失效接管、外部重建/仓库迁移（五级风险评估 + 差异预览 + 可选低风险自动恢复）、镜像/备份空间与通知投递；集中查看与导出脱敏运行日志 |
| **🖥️ 主流 NAS 深度适配** | 内置极空间 / 群晖 / 飞牛 / 威联通 / 绿联保留端口与浏览器黑名单预警 + **🎲 全场景随机空闲端口**；**宿主机目录选择器**原生支持极空间存储池 `/tmp/zfsv3/...` 与 FUSE/网盘子挂载直选 |
| **🚀 网络加速与云中继** | 统一支持 HTTP/SOCKS5 代理、多仓库镜像源与 **Cloud Relay 云加速**（含私有 GHCR / Docker Hub 按需 HTTPS 透传鉴权，不落盘不缓存），国内 NAS 免折腾检测并更新镜像 |
| **🧭 个人导航页 & 多套主题** | 内置高颜值个人起始页（自定义网址书签/分组/容器直达/内外网反代自动发现/实时时钟）；提供 **简约 / 赛博机甲 HUD 2.0 / 护眼 / 液态风景** 4 套主题与自定义壁纸 |
| **🔐 备份、通知与安全运维** | 项目数据卷与 MySQL/MariaDB 逻辑备份（签名归档与一键恢复）、定时任务与空间清理、远程 Agent 多主机管理、RBAC 多用户与 2FA + 一次性恢复码；支持 **企业微信双向交互机器人**、Telegram、ntfy、Bark、Webhook |

---

## 🚀 快速部署

发布镜像支持 **`linux/amd64`** 与 **`linux/arm64`**（兼容 x86 NAS、树莓派、ARM 服务器与主流 Linux 发行版）。

> [!IMPORTANT]
> 1. **镜像标签说明**：`ghcr.io/edcv593/lydeck:latest` 始终指向**最新正式稳定版**（仅在发布正式 `v*` 标签时更新，开发分支 `main` 不会覆盖 `:latest`）。如需在生产环境严格锁定版本并启用内置「系统更新」自动同步改写 Compose 文件，也可将 `:latest` 替换为具体版本号（如 `:v2.18.5`）。
> 2. **安全提醒**：面板挂载 `/var/run/docker.sock`，具备宿主机容器管理权限，仅向可信管理员开放。公网访问请务必使用 HTTPS 反向代理并开启两步验证（2FA）。

### 方式一：NAS 图形化面板一键粘贴（推荐极空间 / 群晖 / 飞牛 / 威联通 / 绿联 / 1Panel）

无需手动创建 `.env` 文件，直接复制下方配置（对应仓库中的 [`deploy/compose/nas-quick.yaml`](deploy/compose/nas-quick.yaml)）粘贴到 NAS 的 Docker Compose 创建框中，**只需修改 `ADMIN_PASSWORD` 和 `LAN_HOST` 两行**即可启动：

```yaml
services:
  center:
    image: ghcr.io/edcv593/lydeck:latest
    container_name: lydeck
    restart: unless-stopped
    ports:
      - "8090:8090"
    environment:
      TZ: Asia/Shanghai
      ADMIN_PASSWORD: "ChangeMe_2026!"   # ← 请务必改为强密码
      LAN_HOST: "192.168.1.10"           # ← 改为你的 NAS 局域网 IP
      APP_BIND_IP: "0.0.0.0"             # ← 新部署应用默认允许局域网访问
      # 如需在目录选择器置顶常用路径，取消下行注释：
      # LYDECK_FOLDER_ROOTS: "/volume1/docker:/mnt/media"
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ./data:/data
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/login', timeout=5)"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 15s
```

启动后在浏览器访问 `http://<你的NAS局域网IP>:8090/login`，默认用户名 `admin`，密码为你设置的 `ADMIN_PASSWORD`。

---

### 方式二：Linux / NAS SSH 一键交互部署脚本

自动检测 Docker Compose v2、探测本机局域网 IP、生成高强度随机密码并写入受保护的 `.env`（`0600` 权限）：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/edcv593/Lydeck/main/scripts/install.sh)
```

<details>
<summary>查看非交互自动化部署参数（适合批量装机 / VPS 脚本）</summary>

```bash
# NAS / 局域网直接监听 0.0.0.0:8090
curl -fsSL https://raw.githubusercontent.com/edcv593/Lydeck/main/scripts/install.sh | \
  bash -s -- --dir /opt/lydeck --port 8090 --bind 0.0.0.0 --lan-host 192.168.1.10 --yes

# 公网 VPS + HTTPS 反向代理安全模式（仅监听 127.0.0.1:8090，自动开启 DM_TRUST_PROXY=1 & DM_SECURE_COOKIE=1）
curl -fsSL https://raw.githubusercontent.com/edcv593/Lydeck/main/scripts/install.sh | \
  bash -s -- --dir /opt/lydeck --proxy --yes
```

</details>

---

### 方式三：标准 Docker Compose + `.env`（推荐 Linux 服务器 / 反向代理）

在空目录中下载根目录的 [`compose.yaml`](compose.yaml)（公网反代安全版见 [`deploy/compose/linux-proxy.yaml`](deploy/compose/linux-proxy.yaml)）和 [`.env.example`](.env.example)：

```bash
mkdir -p /opt/lydeck && cd /opt/lydeck
curl -fsSLO https://raw.githubusercontent.com/edcv593/Lydeck/main/compose.yaml
curl -fsSLO https://raw.githubusercontent.com/edcv593/Lydeck/main/.env.example

umask 077
# 仅首次部署生成 .env，请将 192.168.1.10 改为你的局域网 IP（VPS 反代场景将 BIND_IP 设为 127.0.0.1）
test -f .env || cat > .env <<EOF
ADMIN_PASSWORD=$(openssl rand -hex 16)
LAN_HOST=192.168.1.10
BIND_IP=0.0.0.0
PANEL_PORT=8090
TZ=Asia/Shanghai
EOF

docker compose config --quiet
docker compose up -d
docker compose ps
```

<details>
<summary>查看 Caddy / Nginx HTTPS 反向代理配置示例</summary>

使用反向代理时，请将 `BIND_IP=127.0.0.1`，并在 `.env` 中设置 `DM_TRUST_PROXY=1` 与 `DM_SECURE_COOKIE=1`（仅 HTTPS 生效）。完整模板位于 [`deploy/reverse-proxy/Caddyfile.example`](deploy/reverse-proxy/Caddyfile.example) 与 [`deploy/reverse-proxy/nginx.conf.example`](deploy/reverse-proxy/nginx.conf.example)。

```caddyfile
lydeck.example.com {
    reverse_proxy 127.0.0.1:8090 {
        flush_interval -1
    }
}
```

</details>

---

### 方式四：`docker run` 单命令快速体验

```bash
docker run -d \
  --name lydeck \
  --restart unless-stopped \
  -p 8090:8090 \
  -e TZ=Asia/Shanghai \
  -e ADMIN_PASSWORD="ChangeMe_2026!" \
  -e LAN_HOST="192.168.1.10" \
  -e APP_BIND_IP="0.0.0.0" \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /opt/lydeck/data:/data \
  ghcr.io/edcv593/lydeck:latest
```

---

## 🧰 主流 NAS 适配指南

| 平台 | 推荐配置与避坑贴士 |
| --- | --- |
| **极空间 ZSpace** | 在「Docker → Compose」直接粘贴方式一模板；`./data` 映射到极空间常用目录（如 `/docker/lydeck/data`）。目录选择器已原生识别 `/tmp/zfsv3/...` 存储池与 CloudDrive2/FUSE 网盘挂载；面板端口推荐 `8090` 或 `10000–29999`，自动预警避开极空间保留端口 `5055`/`5056`/`35432` 与 `≥32768` 临时段。 |
| **群晖 DSM** | 在「Container Manager → 项目」粘贴方式一模板，数据目录设为 `/volume1/docker/lydeck/data`，可在环境变量补充 `LYDECK_FOLDER_ROOTS=/volume1/docker:/volume1/video`；内置自动避开群晖 `5000`/`5001`/`5005`/`5006`/`6690`。 |
| **飞牛 fnOS** | 在「Docker → Compose → 新增项目」直接粘贴方式一模板，数据目录如 `/vol1/1000/docker/lydeck/data`；内置自动避开飞牛 `5666`/`5667`/`8000`/`8001`。 |
| **威联通 / 绿联 / Unraid / 1Panel** | 使用方式一粘贴部署即可，内置预警威联通 `8080`/`8081` 与绿联 `9999`/`9443`；如需常用目录在目录选择器置顶，设置 `LYDECK_FOLDER_ROOTS`（多个路径用 `:` 分隔）。 |
| **国内拉取镜像超时？** | 首次拉取可在 Docker 守护进程配置镜像加速或代理；启动面板后进入 **「系统设置 → 网络代理与加速」**，可一键领取免费云加速体验（每日 3 次检测 + 200 MB 拉取）或配置自己的 HTTP/SOCKS5 代理与镜像源。 |

---

## ⚙️ 环境变量说明

完整注释模板见 [`.env.example`](.env.example)。

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `ADMIN_PASSWORD` | **必填** | `admin` 初始登录密码。在面板内修改密码后改由数据库存储，此变量仅用于首次初始化 |
| `LAN_HOST` | `localhost` | 宿主机局域网 IP 或内网域名，用于识别内外网访问并生成容器局域网直达链接（如 `192.168.1.10`） |
| `BIND_IP` | `0.0.0.0` | Compose 端口监听地址：NAS/局域网用 `0.0.0.0`，VPS 搭配反代强烈建议改为 `127.0.0.1` |
| `PANEL_PORT` | `8090` | Compose 宿主机对外访问端口（如与宿主机冲突可改为 `18090` 等） |
| `TZ` | `Asia/Shanghai` | 容器时区，影响定时任务、日志与通知时间 |
| `APP_BIND_IP` | `127.0.0.1` | 通过应用商店部署内置/社区应用时的默认监听地址；局域网 NAS 建议设为 `0.0.0.0` |
| `LYDECK_FOLDER_ROOTS` | 空 | 宿主机目录选择器额外置顶的根目录列表，冒号分隔（如 `/volume1/docker:/mnt/media`） |
| `DM_TRUST_PROXY` | `0` | 反向代理层数（Caddy/Nginx 直连填 `1`，CDN + 反代填 `2`，无反代填 `0`） |
| `DM_SECURE_COOKIE` | `0` | 设为 `1` 时仅允许 HTTPS 传输登录 Cookie；**纯 HTTP 局域网访问请务必保持 `0`** |
| `CHECK_INTERVAL_SECONDS` | `86400` | 镜像更新定时检查周期（秒，默认 24 小时，最低 30） |
| `VERSION_SCAN_SECONDS` | `21600` | 后台版本发现扫描周期（秒，默认 6 小时，最低 900） |
| `BACKUP_UPLOAD_LIMIT_BYTES` | `1073741824` | 导入项目备份包的大小上限（字节，默认 1 GiB） |

---

## 🔄 更新、备份与账户恢复

- **面板在线升级**：点击面板右上角「系统更新」检查新版本并确认升级。使用 `:latest` 或固定版本标签均可直接在线升级；若 Compose 文件使用单个普通 YAML 且直接写入固定版本标签（如 `ghcr.io/edcv593/lydeck:v2.18.5`），升级助手会在健康检查通过后自动同步改写 Compose 文件中的版本号。
- **业务容器更新与回滚**：支持在「镜像更新中心」批量接管、预览变更与后台排队更新。更新前可自动创建卷快照与数据库逻辑备份；**请妥善保管 `./data/backup-bundle.key`** 以便跨机导入签名备份包。
- **2FA 恢复与密码重置**：开启两步验证后请离线保存 8 个一次性恢复码。忘记密码或丢失验证器时，支持登录页恢复码自助找回，或在宿主机执行：
  ```bash
  docker compose exec center python -m recovery reset-password
  docker compose exec center python -m recovery reset-2fa
  ```
  完整运维手册请查阅 [docs/OPERATIONS.md](docs/OPERATIONS.md) 与 [docs/usage.md](docs/usage.md)。

---

<a id="cloud-relay"></a>

## 💜 爱发电赞助与云加速

LyDeck 面板免费开源，可独立使用。**Cloud Relay** 是可选的云加速服务，帮助改善国内 NAS 访问 Docker Hub、GHCR 和 GitHub 时的超时或限流问题（支持公开镜像高速缓存，以及私有 GHCR / Docker Hub 按需 HTTPS 透传鉴权，不缓存不落盘）。

本仓库维护面板和云加速客户端。网关服务端已迁至独立私有仓库，源码、镜像构建和部署文档由该仓库统一维护。已有网关无需因本次仓库调整重新部署。

使用官方中继时，在「网络代理与加速」中配置网关和授权 Key。通过爱发电赞助后，可在面板中粘贴订单号自动验单激活或叠加续期：

| 方案 | 金额 | 权益说明 |
| --- | --- | --- |
| 🎁 免费体验 | 免费 | 每台设备每日 3 次检测 + 200 MB 镜像拉取加速，面板内一键领取 |
| 📅 月度会员 | ¥ 9.90 / 月 | 30 天有效 · 每日 300 次检测 + 3 GB 拉取加速 |
| 🌟 年度会员 | ¥ 68.00 / 年 | 购买一次即 1 年有效（无需每月续费）· 每日 3,000 次检测 + 6 GB 拉取 · 优先反馈 BUG/需求 |
| 👑 永久会员 | ¥ 98.00 永久 | 限时优惠，购买一次终身有效（无需每月支付）· 检测不限次 + 每日 10 GB 公平拉取 · 优先反馈 BUG/需求 |
| ☕ 自选金额 | 随缘打赏 | 纯支持作者持续维护，不含会员激活码 |

👉 前往爱发电主页：**[https://afdian.com/a/lydeck](https://afdian.com/a/lydeck)**（赞助后在面板「系统设置 → 网络代理与加速」粘贴订单号即可自动激活或叠加续期）。

---

## 🛠️ 开发、自建与仓库结构

本地源码开发构建请使用 [`compose.dev.yaml`](compose.dev.yaml)：

```bash
cp .env.example .env
# 编辑 .env 设置 ADMIN_PASSWORD 与 LAN_HOST
docker compose -f compose.dev.yaml up -d --build
```

后端模块统一位于 [`backend/`](backend/)，在仓库根目录使用 Python 3.12 运行全量单元测试（部分用例需要 Linux 环境）：

```bash
python -m pip install Flask==3.1.2 docker==7.1.0 PyYAML==6.0.2 PySocks==1.7.1
PYTHONPATH=backend python -m unittest discover -v
```

### 目录索引

- [`compose.yaml`](compose.yaml) / [`compose.dev.yaml`](compose.dev.yaml) / [`.env.example`](.env.example) — 预构建部署、源码构建与环境变量模板
- [`deploy/compose/`](deploy/compose/) & [`deploy/reverse-proxy/`](deploy/reverse-proxy/) — NAS 零 `.env` 模板、VPS 反代模板、Caddy/Nginx 示例
- [`scripts/install.sh`](scripts/install.sh) — Linux / NAS SSH 一键交互式部署脚本
- [`backend/`](backend/) · [`templates/`](templates/) · [`static/`](static/) · [`tests/`](tests/) — 核心源码与测试
- [`catalog/`](catalog/) · [`curated_store_starter/`](curated_store_starter/) — 内置应用模板与 50 款 NAS 精选商店源码
- [`#cloud-relay`](#cloud-relay) — 云加速使用说明与赞助方案
- [`deploy/systemd/`](deploy/systemd/) — 可选宿主机端口监听 systemd 服务
- [`docs/usage.md`](docs/usage.md) · [`docs/OPERATIONS.md`](docs/OPERATIONS.md) · [`docs/archive/`](docs/archive/) — 使用指南、运维手册与历史验收资料
