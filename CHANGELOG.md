# Changelog

All notable changes to **LyDeck** (formerly **Docker Manger**) are documented in this file.

## [v2.14.4] - 2026-12-23

- 重构系统设置「爱发电赞助 & 云加速自动授权」卡片界面：采用左栏开发者说明与三步激活指引 + 右栏分档方案卡片（月度 ¥9.90 / 年度 ¥68.00 / 永久 ¥98.00 / 体验卡 ¥1.90 / 自选金额随缘打赏），并与云加速中继实时同步价格和额度。
- 配套 Cloud Relay 2.1.3：`/relay/v1/plans` 返回各档位价格与阶梯配置，默认永久会员门槛同步为 ¥98.00。

## [v2.14.3] - 2026-12-23

- 修复「系统更新与重启」弹窗中勾选「发现新版本时自动在后台预拉取镜像」或「每 6 小时自动检查」后，被状态轮询重绘自动取消勾选的问题；勾选即自动保存，并防止过期轮询覆盖新配置。
- 修复系统更新设置保存时未传 `image_repo` 会覆盖已有仓库配置的问题，同时修复「更新渠道」标签换行样式。

## [v2.14.2] - 2026-12-23

- 独立容器更新前预检主网络与本地目标镜像，精准匹配 NetworkMode 主网络并区分各阶段回滚失败原因，避免将网络或通用 404 误报为镜像不存在。
- 强化 ntfy 通知目标地址标准化与回执 JSON 校验，按通道隔离合并窗口并在发送失败后允许立即重试，投递记录区分并展示静默/未订阅/已关闭/重复等跳过原因。
- 修复主程序自更新 GitHub Release 说明获取代码不可达缺陷，并在升级后与无更新状态下清零残留拉取层数计数。
- 修复更新完成后 `checks` 检查状态与 `version_cache` 不同步及已删除容器缓存残留问题。
- 接入 Gunicorn 错误日志并放宽反代请求头限制（16KB），避免大请求头触发 400 警告并确保运行警告写入容器日志。

## [v2.14.1] - 2026-12-22

- 修复自动检查调度，按面板时区判断 Cron 与维护窗口，显示执行状态。
- 独立接管容器可单独开启同标签自动更新。默认关闭，保留锁定、授权和回滚保护。
- 改进镜像删除、接管重绑、Compose 编辑器错误提示及 GitHub 文件识别。

## [v2.14.0] - 2026-12-22

- 应用商店安装单服务和多服务应用时，管理员可为每个挂载单独选择 Docker 宿主机目录，保留手动输入。
- 支持逐级浏览、筛选和返回上一级，提供常用路径及已有挂载快捷入口。额外数据盘可通过 LYDECK_FOLDER_ROOTS 配置，多个路径用冒号分隔。
- 浏览使用临时只读容器，不创建宿主机目录。选择前请核对目标路径，应用写入权限仍需单独确认。

## [v2.13.5] - 2026-12-22

- 首页显示云加速套餐、剩余检测次数与拉取流量。
- 镜像检查显示检测路径。中继检测额度用完后自动改用本机网络，保留已配置的代理。
- 仓库限流时显示后台复查倒计时，恢复后自动更新列表。复查只检测版本，不执行容器更新。
- 配套 Cloud Relay 2.1.2 增加检测额度错误码，面板兼容旧版中继。

## [v2.13.4] - 2026-12-21

- 接管容器在停机前检查备份挂载。管理员填写的新增宿主机目录缺失时自动创建并测试读写。原有挂载缺失时停止更新。
- 按现有绑定目录推荐同级路径，点击后才填入。留空仍沿用 Docker 匿名卷。
- 支持单文件挂载备份与恢复，共用来源只备份一次，新增空目录仅保留恢复所需的目录记录。
- 挂载错误提示显示容器内路径与分类原因，不回显原始 Docker 错误或凭据。

## [v2.13.3] - 2026-12-21

- 接管容器升级时保留全部原有挂载。新增声明目录可使用 Docker 匿名卷，后续重建按卷名复用。取消声明不会删除已有挂载。
- 镜像预览显示新增和取消声明的目录。若目标镜像尚未就绪，管理员可先拉取再查看。单项更新可为新增目录指定已有宿主机数据路径。
- 启动前检查挂载，启动后再次核对。异常提示包含容器内目录与差异类别。特权容器新增挂载、路径重叠及意外权限变化仍会阻止切换。

## [v2.13.2] - 2026-12-21

- 云中继拉取遇到临时网络故障时重试，连续失败后退避 45 秒。连通性检测增加带授权的 Registry v2 入口检查。
- 接管容器和托管项目校验发现本地镜像与预览不符时，尝试其他配置来源，Docker Hub 镜像还可尝试源站。只有通过原预览摘要校验才继续，目标变化需重新预览。
- 配套 Cloud Relay 2.1.1 支持绕过摘要缓存重新核验，补齐 GHCR 通配请求的 OCI 清单格式，修正 HEAD 长度并对临时上游错误重试。保留 TLS 验证。

## [v2.13.1] - 2026-12-21

- 同名容器重建后，管理员可单独确认重新绑定。核实旧容器不存在后保留项目与历史，解除旧回滚点和特权授权。重复接管跳过，失败接管支持重试。
- 已接管容器和托管项目逐项更新完成后同步新容器 ID 和镜像，重新检测版本，无需等待整批结束。
- 运行配置校验识别等价的 IP 地址、重复映射和默认桥接网络。发生差异时指出字段并保留自动回滚。
- 应用商店批量预检点击即显示进度，网络异常、会话失效或请求失败时提示原因并允许重试。

## [v2.13.0] - 2026-12-21

- 单个容器接管改为后台任务。提交成功后可离开页面，随时返回任务历史查看结果或取消排队。
- 新增一键批量接管，支持按搜索和筛选结果全选或逐项勾选，每批最多 100 个。跳过重复任务，单项失败不影响其他容器。
- 接管只登记管理关系，不重启容器、不更新镜像、不修改外部 Compose。特权容器仍需单独授权。面板重启后请核对未完成任务。

## [v2.12.0] - 2026-12-21

- 登录页新增账户恢复。忘记密码时使用恢复码和动态验证码重设密码，验证器丢失时使用恢复码和当前密码解除绑定。恢复后所有用户需重新登录。
- 开启 2FA 时提供 8 个一次性恢复码。已有 2FA 用户升级后请到「安全与权限」的两步验证页生成并离线保存。
- 支持宿主机交互式重置内置 admin 密码或解除 2FA。恢复操作写入审计，已有通知渠道请勾选「账户安全」事件。详见 [恢复指南](https://github.com/edcv593/Lydeck/blob/v2.12.0/docs/OPERATIONS.md#登录和账户恢复)。

## [v2.11.4] - 2026-12-21

- 更新 LyDeck 品牌图标，登录页、侧栏、浏览器标签和仓库首页统一使用新版 SVG。
- 44 个后端模块移入 `backend/`，测试、文档及部署文件分别归入 `tests/`、`docs/` 和 `deploy/`。生产镜像排除测试和开发资料。
- 重写 README，补充安装、更新与备份指南。保留旧版升级助手使用的 Compose 同步入口，现有面板可通过内置更新升级。

## [v2.11.3] - 2026-12-20

- 启动用户变更、特权容器授权、更新和回滚改用面板内确认框，分开展示容器名、启动用户变化和风险提示。
- 支持一键复制容器名。浏览器限制剪贴板时自动选中名称，方便手动复制。输入完整名称并匹配后才能确认，保留服务端校验。

## [v2.11.2] - 2026-12-20

- 修复镜像更新中心特权容器名称竖排、镜像地址重叠和操作列错位。隐藏复选框时保留列宽，单独授权与批量更新限制保持不变。

## [v2.11.1] - 2026-12-20

- 独立接管容器更新和回滚时跟随镜像默认用户、工作目录和环境变量，保留可识别的自定义值。与旧镜像默认值相同的显式设置无法区分。
- 启动用户变化时需管理员单独输入容器名确认。首次拉取后发现变化会在停机前中止，请重新预览。go-music-dl 请先检查 /data 和 /home/appuser/data 的映射及备份。
- 管理员可在任务历史查看回滚前退出码、OOM 和最后 50 行中的已识别错误摘要，不保存原始日志。

## [v2.11.0] - 2026-12-20

- 镜像更新中心支持逐容器特权授权、撤销与审计，默认拒绝。管理员授权后仍需逐次输入容器名确认，禁止自动与批量更新。重建后需重新授权。
- 已托管服务使用项目 Compose；外部容器按 Docker 运行配置独立重建，不写外部 Compose。核验权限、设备和挂载，失败尝试恢复原容器或项目镜像。回滚不会撤销应用对数据的写入。
- 共享命名空间、Docker Socket 等原有高风险限制继续生效。

## [v2.10.0] - 2026-12-20

- Cloud Relay 2.1.0 支持 KSpeeder 和管理员维护的公网 HTTPS 仓库，面板按中继授权选择加速源。
- 新增镜像清单连通性测试。独立更新记录实际拉取路径和回退原因，保留摘要校验。

## [v2.9.9] - 2026-12-20

- 修复非流式加速拉取未执行的问题。校验本地标签写入成功，保留镜像摘要校验。
- 分开提示预览摘要变化和本地拉取结果不一致，细分容器更新失败阶段。

## [v2.9.8] - 2026-12-20

- 独立更新和回滚同步镜像默认健康检查命令、间隔与重试参数，修复 AVDB 升级后仍执行旧 Python 探针导致的回滚。
- 保留自定义健康检查、显式禁用和单独调整的检查参数。

## [v2.9.7] - 2026-12-20

- 独立更新与回滚跟随镜像默认入口和命令变化，保留与旧镜像不同的自定义启动参数。
- 跳过 Compose 自动命名的本地构建镜像，避免中继误报仓库认证失败。
- 区分启动程序缺失与镜像标签不存在。

## [v2.9.6] - 2026-12-20
- 消息推送支持单独关闭和重新启用已配置的外部通道，保留凭据及订阅事件。关闭后暂停自动投递、监控告警和批量测试，仍可手动测试单个通道。
- 统一通过各通道的地址解析逻辑选择投递目标，覆盖使用 Topic 的 ntfy，并增加更新成功、失败、暂停与恢复的回归测试。

## [v2.9.5] - 2026-12-19
- **全面修复监控/多网络/单文件挂载容器（如 `komari-agent`）更新重建失败并透出真实 Docker 报错原因**：
  - `project_backups.py` 更新前快照遇到单文件 bind 挂载（如 `/etc/localtime`、`config.yml` 等非目录挂载）自动跳过（退出码 42），不再因 `tar -C /payload` 报 `Not a directory` 导致整次更新回滚。
  - `takeover.py` 自动跳过宿主机系统目录挂载（`/proc`、`/sys`、`/dev`、`/etc` 等监控 Agent 常见挂载）的更新前归档；创建容器时自动拆分多网络（先挂主网再 `connect` 附加网）并剥离 Docker 新版废弃的 `Config.MacAddress` 字段。
  - `update_center.py` `reason()` 遇到未命中的 Docker Engine API 异常时自动脱敏透出真实 `explanation`，不再笼统只显示「Docker 操作失败」。

## [v2.9.4] - 2026-12-19
- **大幅提速主程序自更新与云加速镜像拉取**：
  - `.github/workflows/image.yml` 启用 Buildx GHA 分层缓存（`cache-from: type=gha` / `cache-to: type=gha,mode=max`）并优化 `Dockerfile` 层序（将静态 `terminal-vendor` 层移至 `COPY . .` 之前），后续版本升级时底层 Python / Docker CLI / 依赖层保持一致哈希实现增量复用，只需拉取最后 1 个约 400KB 的代码层，拉取速度提升 10 倍以上。
  - `cloud_relay/relay_server.py`（`2.0.2`）升级为长连接复用池（`HTTPAdapter(pool_connections=32, pool_maxsize=64)`）、256 KB 大块流式转发与 `X-Accel-Buffering: no`，减少 TLS 握手与反代缓冲延迟。
  - `self_update.py` 细化字节级实时下载进度（实时显示 `已下载 / 总 MB`），不再在大层下载期间卡在同一百分比。

## [v2.9.3] - 2026-12-19
- **彻底修复 GHCR 容器（如 `komari-agent`）经云加速更新时误走失效代理报错的问题**：
  - `updates.py` `check()` 在比对 containerd OCI Index 本地摘要（`repository@sha256:...`）时改为统一走 `cli_config_digest()`（优先云加速通道），不再直接运行 `docker manifest inspect` 撞上容器内残留的失效本地代理；同步升级 `cloud_relay/relay_server.py`（`2.0.1`）的 `_split_ref()` 支持 `@sha256:...` 精确摘要查询。
  - `updates.py` `cli(["pull", target])` 启用云加速后优先改走 Docker Engine SDK `net_accel.pull_image_accelerated()`（通过本机 `docker.sock` 直传认证，彻底避免容器内 `docker login` 受残留 `HTTPS_PROXY` 影响报错）。

## [v2.9.2] - 2026-12-19
- **修复原生 `ntfy` 通道仅测试成功但实际事件未触发推送的 Bug**：
  - `delivery.py` `send()` 原先筛选 `EXTRA_CHANNELS` 时漏判了 `ntfy` 使用的 `topic` 字段，导致更新完成/失败等实际事件仅推企业微信与 Bark 而跳过 `ntfy`；现统一遍历 `ALL_CHANNELS` 并由 `endpoint()` 判断激活状态。
- **修复 `network_mode: host` 外部接管容器（如 `komari-agent`）更新重建失败**：
  - `takeover.py` `config()` 与 `signature()` 兼容 `NetworkMode=host/none` 及 `Ports=None`，重建 host 网络容器时自动剥离冲突的 `Hostname`、`Domainname`、`PortBindings` 与 `EndpointsConfig`，解决 Docker 报错 `conflicting options: hostname and the network mode` 触发回滚的问题。

## [v2.9.1] - 2026-12-19
- **同步官方 GitHub / GHCR 默认仓库地址为 `edcv593/Lydeck`**：
  - 将面板自更新（`self_update.py`）、更新中心版本检查（`update_center.py` / `update_policy.py`）、AI 自动提 Issue（`ai_assistant.py`）与文档默认仓库统一切换为 `edcv593/Lydeck` 及 `ghcr.io/edcv593/lydeck`。
  - `self_update.load_state()` 自动将旧配置中持久化保存的 `ghcr.io/edcv593/docker-manger` 无感迁移为 `ghcr.io/edcv593/lydeck`，旧版本实例无需手动改配置即可继续一键自更新。

## [v2.9.0] - 2026-12-19
- **一键绑定 GitHub 账号（GHCR 仓库免手填配置）**：
  - 「系统设置 → 镜像仓库认证」新增独立「一键绑定 GitHub（GHCR）」卡片：提供预选 `read:packages` 权限的 GitHub Token 生成直链，粘贴 PAT 后自动调用 GitHub API 识别用户名并登录 `ghcr.io`（国内直连超时时支持补充用户名一键直绑）。
- **云加速会员体系全面升级：免费每日 3 次 + 爱发电自动验单发授权（Cloud Relay v2.0.0）**：
  - 完整落地 5 档会员套餐体系：**免费版（每设备每日 3 次机会）**、**体验卡（1 天）**、**月度会员（1 个月）**、**年度会员（1 年）**、**永久会员（终身不限）**。
  - 新增 `POST /relay/v1/free-claim`（按实例设备 ID 免费领取每日 3 次体验授权，防同设备/同 IP 滥用）与 `GET /relay/v1/plans`（动态同步套餐与赞助页链接）。
  - 完整接入**爱发电（Afdian）自动付费验单发码**：支持客户端输入爱发电订单号实时校验（`POST /relay/v1/afdian/redeem`，标准 MD5 签名查询爱发电开放接口，按方案 ID 或金额阶梯自动签发/叠加续期，严格防重刷）及官方 Webhook 回调（`POST /afdian/webhook`）。
  - 云加速管理后台 `/admin` 新增「爱发电自动发卡与免费额度配置」可视化表单与「爱发电订单核销记录」审计列表；LyDeck 面板内置「🎁 免费领取（每日 3 次）」与「⚡ 爱发电验单并自动授权」一键闭环。

## [v2.8.6] - 2026-12-19
- **镜像更新中心新增「🚀 一键批量更新」与「全选可更新」**：
  - `templates/updates.html` 顶部操作栏新增显著的「🚀 一键批量更新 (N)」主按钮，底部悬浮操作栏新增「全选可更新」快捷按钮。
  - `static/updates.js` 支持点击「🚀 一键批量更新」后自动选中当前所有可更新容器（含未托管的外部容器，自动静默秒级接管并选定推荐目标版本），统一核对镜像后一次确认全部加入后台 FIFO 异步队列；预览弹窗改为展示真实容器名，且多容器批量预览时单个失败会自动跳过而不阻塞其余容器提交。

## [v2.8.5] - 2026-12-19
- **修复更新含大容量媒体/下载目录的容器（如 `mdc`、`qbittorrent`、`moviepilot`）时备份超时回滚**：
  - `project_backups.py` 为更新前自动快照新增毫秒级目录体积/文件数预检（默认上限 `256 MB` / `5000` 文件 / 扫描上限 `5` 秒，可通过环境变量 `PRE_UPDATE_BACKUP_MAX_MB` 调整）：配置目录照常快速归档，超过阈值的大容量媒体/下载挂载自动跳过并记录在快照 `manifest.json`，彻底解决更新媒体类容器卡在「停止原容器并备份可写挂载」240 秒超时的痛点（宿主挂载目录本身在重建容器时不受影响）。
- **修复后台队列更新执行期间点击单行「⬆ 更新」无响应的问题**：
  - `static/updates.js` 移除单行 `.row-update-btn` 点击回调及历史记录「重新预览 / 回滚镜像」按钮残留的 `busy` 拦截，当已有容器正在后台拉取或重建时，可直接点击其他容器的「⬆ 更新」核对预览并追加进入后台 FIFO 队列。

## [v2.8.4] - 2026-12-19
- **修复 host 网络 / 自定义主机名部署（如极空间、群晖、飞牛 NAS）下更新容器必然回滚失败的根因**：
  - `project_backups.py` 的更新前快照辅助容器原先直接通过 `engine.containers.get(socket.gethostname())` 获取面板自身镜像；在 `network_mode: host` 或自定义 `hostname` 环境下 `socket.gethostname()` 返回宿主机名而非容器 ID，导致每次更新执行到备份阶段即抛出 `404 No such container` 并被误报为「镜像或标签不存在」而回滚。
  - 新增 `_helper_image(engine)` 多级回退（环境变量 → `socket.gethostname()` → `self_update.find_self_container()` → 本地 LyDeck 镜像匹配），同步修复 `storage_ops.py` 卷快照在 host 网络下的面板识别问题。
  - `update_center.py` 精细化错误归因（不再将 `No such container` 误归类为「镜像或标签不存在」），`takeover.py` 失败回滚时记录完整异常日志便于排查。
- **优化 Bark 推送配置与诊断体验**：
  - `delivery.py` 保存 Bark 通道时自动兼容粘贴完整推送链接（如 `https://bark.example.com/<DeviceKey>`）并智能拆分服务器地址与设备 Key；收到 HTTP 400 时直接展示 Bark 服务端返回的具体错误原因（如 Device Key 无效）。

## [v2.8.3] - 2026-12-19
- **云加速全面覆盖 Docker Hub 版本标签与镜像详情查询**：
  - 修复启用 LyDeck 云加速会员通道后，带数字版本标签的 Docker Hub 镜像（如 `mariadb:10.11`、`linuxserver/qbittorrent:5.1.0`、`mysql:5.7`）因跨版本标签查询与详情查询直连 `hub.docker.com` 而出现「标签 · 无法查询镜像仓库 / 检测失败」的问题。
  - `net_accel.py` 新增 `relay_fetch_json()` 并在 `dockerhub.py` `read()` 接入云加速通道（`trust_env=False` 直连网关，完整保留多架构筛选与推送时间/体积详情），同时在 `updates.py` `version_tags()` 增加 `relay_inspect(..., need_tags=True)` 兜底。
  - `cloud_relay/relay_server.py` 升级至 `1.0.1`：`/relay/v1/fetch` 对 `hub.docker.com` / `ghcr.io` 元数据请求仅校验 `inspect` 权限，避免未勾选「商店加速」时影响版本检测。

## [v2.8.2] - 2026-12-19
- **多容器后台异步更新队列 & 非阻塞秒级接管**：
  - `update_center.py` 解除 `/update-center/adopt` 对全局 `m.operations` 锁的依赖（改用独立轻量 `adopt_lock`），彻底修复当其他容器正在后台拉取更新时点击「一键接管 / 接管并预览更新」卡死在「正在接管容器…」的问题。
  - 将 `/update-center/submit` 升级为**可持续追加的后台 FIFO 异步队列**：后台已有更新任务运行时，用户无需等待上一批完成，可继续接管、预览并将更多容器追加进后台队列（仅防同一容器重复入队），页面实时展示「进行中 / 排队数」并支持离开页面后台持续执行。
  - `static/updates.js` 解除 `busy` 期间对「预览更新」「提交队列」「重试异常」按钮的锁定，并让弹窗「接管并预览更新」直接针对当前容器弹出预览。

## [v2.8.1] - 2026-12-19
- **修复连接云加速网关时出现 `InvalidSchema` 并内置 SOCKS5 代理依赖**：
  - `net_accel.py` 中所有发往云加速会员网关（Cloud Relay）的请求改用独立 `trust_env=False` 会话直连，不再被宿主机/容器残留的 `ALL_PROXY` / `socks5://` 环境变量或失效本地代理拦截。
  - `Dockerfile` 内置 `PySocks==1.7.1`，使「本地网络代理」配置 `socks5://` / `socks5h://` 时也可开箱即用。

## [v2.8.0] - 2026-12-19
- **全链路网络加速中心 & 独立云加速会员中转网关（LyDeck Cloud Relay）**：
  - 新增统一出站加速引擎 `net_accel.py` 并全面接入 `dockerhub.py`、`registries.py`、`updates.py`、`online_store.py` 与 `self_update.py`：在「系统设置 → 网络代理与加速」保存的 HTTP/HTTPS/SOCKS5 代理、按仓库定向映射的镜像加速器（如 `ghcr.io=https://...`）与云加速会员通道均实时生效，无需重启容器。
  - 新增独立可部署云加速会员中转网关 `cloud_relay/`（含 `relay_server.py`、`Dockerfile`、`compose.yaml` 与内置 `/admin` 会员签发后台）：支持签发体验版 / Pro / VIP / 终身会员 License Key、有效期与每日检测/拉取流量配额控制，提供 10 分钟全局缓存的跨仓库版本检测（`POST /relay/v1/inspect`）、抗 SSRF 白名单商店与自更新加速（`GET /relay/v1/fetch`）以及单域名 OCI Registry v2 拉取反代（`GET /v2/<registry>/<repo>/...`，服务端自动跟随 CDN 重定向并流式转发）。
  - 升级「系统设置 → 网络代理与加速」界面，新增「LyDeck 云加速 / 会员中转通道」授权验证与延迟/配额展示、一键测速诊断（并发探测 Docker Hub / GHCR / GitHub / 云加速通道），并在「镜像更新中心」新增「⚡ 网络加速」快捷入口；所有授权 Key 在设置接口与配置导出包中严格脱敏。

## [v2.7.2] - 2026-12-19
- **接管单容器更新通知显示真实容器名 + Webhook 原生 UTF-8 JSON**：
  - `update_center.py` 新增 `_display_target()` 解析接管单容器（`adopt-*`）的真实容器名：更新完成 / 回滚 / 失败通知标题与正文直接显示真实名称（如 `✅ 更新完成 moviepilot`、`容器 moviepilot 已完成更新`），不再暴露内部哈希编号。
  - `delivery.py` 的自定义 Webhook 改为 `ensure_ascii=False` 序列化原始 UTF-8 字节流发送（`Content-Type: application/json; charset=utf-8`），彻底消除中文与 Emoji 的 `\uXXXX` 转义，并确保 `X-DM-Signature-256` HMAC 签名与实际发送的请求体字节完全一致。

## [v2.7.1] - 2026-12-18
- **过滤自更新临时容器，避免污染导航页**：导航页与项目概览自动排除瞬态升级守护容器（`lydeck-self-updater-*`）及旧版回滚过渡容器（`*-pre-upgrade-*`），彻底消除面板一键自更新重启后短暂出现 `Lydeck Self Updater` 卡片或误显示 `LyDeck · 部分运行 (2 个容器)` 的视觉干扰。

## [v2.7.0] - 2026-12-18
- **导航页全面升级为真正的个人主页与网址导航门户**：
  - 新增自定义网址书签持久化模块 `nav_bookmarks.py` 与 `/nav/bookmarks` 全套接口（增删改、自定义分组、标星收藏、JSON 批量导入导出与协议安全校验）：不仅展示本机自动发现的 Docker 容器应用，还可收录路由器 / OpenWrt、NAS、Proxmox VE、Cloudflare、GitHub、AI 工具或任意外部/内网网站。
  - 书签支持 **内外网双地址**，与导航页顶部的「自动 / 内网 / 外网」切换无缝联动；支持 Emoji 快捷图标、自定义图片图标与站点 Favicon 自动拉取（离线自动优雅降级为彩色首字母图标）。
  - 导航页顶部新增实时数字时钟与中文时段问候，清晰区分「＋ 添加网址」与「＋ 部署应用」双入口；筛选栏新增「全部 / 🔖 网址导航 / 🐳 容器应用 / ★ 收藏 / 可更新 / 未运行」与分组胶囊栏；首次使用时提供一键 Homelab 常用模板快速收录，站内实时检索同时覆盖网址书签与容器应用。

## [v2.6.2] - 2026-12-18
- **修复多主机一键接入在反代 Basic Auth / HTTPS 场景下报 `curl 401` 的问题**：
  - `multi_host.py` 新增 `_detect_public_origin(request)`：在生成远程节点一键安装命令与自动回连地址时，优先识别浏览器 `Origin`、`X-Forwarded-Proto` / `X-Forwarded-Host`（以及 `Forwarded`），在 Caddy / Nginx / Cloudflare 等 HTTPS 反代后正确生成 `https://` 地址而非 `http://`。
  - 新增 **「⚡ 离线一键 (systemd · 防 401)」** 自包含部署命令（`echo '<base64>' | base64 -d | sudo bash`），在新建节点向导与已有节点「接入命令」弹窗中均提供一键复制：无需通过 `curl` 从面板下载安装脚本，彻底绕过外层 Caddy Basic Auth / Cloudflare Access 导致的 `401 Unauthorized`；安装并启动 `lydeck-agent.service` 后自动尝试回连面板，若回调被外层鉴权拦截则会直接打印本机 `https://<IP>:18443` 地址供一键探测上线。

## [v2.6.1] - 2026-12-18
- **进一步增强外网地址自动识别（Caddy 2019 实时 API + 多上游端口 + IPv6 回环）**：
  - `nav_discovery.py` 新增直连读取宿主机 Caddy v2 实时配置接口（`http://127.0.0.1:2019/config/` 与 `host.docker.internal:2019/config/`，0.6 秒超时只读查询），宿主机运行 Caddy 时**无需挂载 `/etc/caddy` 目录**即可直接识别全部反代外网域名。
  - 修复 Caddyfile / Caddy JSON / Nginx 单站点存在多个 `reverse_proxy` / `proxy_pass` 时（如 MoviePilot `/api` 指向 `3001`、`/` 指向 `3000`）仅记录首个上游导致漏识别的问题，并补齐 IPv6 `[::1]` 回环地址、`https://...:443` 默认端口规范化与嵌套 `subroute` 精确域名覆盖。
  - 管理弹窗点击「↻ 自动识别」未能识别到外网地址时，实时提示具体诊断原因（未检测到反代规则或端口未命中）。

## [v2.6.0] - 2026-12-18
- **AI 故障诊断 → GitHub 报修 → Agent 自动修复 → 推送新版闭环流水线**：
  - `/ai` 页面新增「🛠️ AI 诊断 → GitHub 报修 → Agent 自动修复」专属工作台与 5 步闭环进度条：自动采集脱敏主机/版本/容器上下文，调用已接入 AI 模型生成结构化根因分析与修复建议（未配置 AI 也可生成标准脱敏报修模板），支持配置写保护 GitHub PAT 直接调用 API 建单并自动附带 `auto-fix` 标签，或零配置一键跳转预填 GitHub Issue 页面，同时支持实时同步追踪关联 PR 状态。
  - 新增 GitHub Actions 自动修复工作流 `.github/workflows/ai-issue-autofix.yml` 与零依赖安全修复脚本 `scripts/ai_autofix_agent.py`：监听 `auto-fix` 标签或 `/autofix` 评论（严格限制仅仓库 Owner / Collaborator 触发，严禁修改 `.github/` 与 `Dockerfile`），自动定位源码、生成精确补丁并运行全量 `unittest discover`（失败自动重试 2 轮），仅在全量测试通过后自动提 PR。
  - 新增可选自动发版工作流 `.github/workflows/auto-release-on-autofix.yml`：当 `auto-fix` PR 审核合并到 `main` 且开启仓库变量 `AUTO_TAG_RELEASE=true` 时，自动递增 patch 版本号打 Tag 并联动 `image.yml` 推送新版 `ghcr.io` 多架构镜像，无缝衔接 LyDeck 面板一键自更新重启。

## [v2.5.0] - 2026-12-18
- **全模块精美通知模板与智能标题重构**：
  - 统一重构所有 11 类系统通知（镜像更新、更新完成、更新失败、版本回滚、备份异常、空间清理、CPU/内存/磁盘告警、容器异常、异常恢复与通道测试），标题采用「**场景图标 + 模块名称 + 核心对象**」结构（如 `🐳 镜像更新 docker.stirlingpdf.com/stirlingtools/stirling-pdf:latest`、`✅ 更新完成 moviepilot`、`🧹 空间清理 已释放 486.20 MiB`、`🔥 CPU 告警 当前 94.2%`），正文语言更贴切清晰并附带操作指引。
  - `ntfy` 通道自动按事件类型匹配专属图标 Tag 并智能避免标题重复显示 Emoji；`update_center.py` 投递回执同步兼容 ntfy / Bark / 钉钉 / SMTP 全部扩展通道；站内通知中心同步应用新的场景标题。
  - `/notifications` 模板与预览页升级为仿真消息卡片预览，并新增「恢复默认精美模板」快捷按钮与 `{icon}` / `{subject_suffix}` / `{app_name}` 模板变量支持（完全兼容旧版自定义模板）。

## [v2.4.0] - 2026-12-18
- **多主机节点免填接入地址 + 一键安装自动回连上线**：
  - 接入远程节点时 `Agent 接入地址` 改为选填：只需输入节点名称（如 `大阪`）点击「🚀 生成一键安装命令」，立即生成 1 小时免登录签名的 `curl -fsSL '...' | sudo bash` 一键安装命令（以及离线 Docker 启动命令）。
  - 新增免登录签名自动注册回调接口 `POST /nodes/agent/register?t=<signed>`（双重校验签名令牌与节点专属 Bearer Token）：一键安装脚本在目标主机装好并启动 `lydeck-agent.service` 后，自动识别本机公网 / Tailscale / 内网 IP 并回传面板，自动补全节点 `endpoint` 并探测上线，面板页面同步自动轮询刷新，全程无需手填 IP 或端口。

## [v2.3.0] - 2026-12-18
- **修复自更新浮窗主按钮文字配色异常**：锁定 `#dm-self-update-card .dm-su-btn.primary` 及其内部 `span` / `svg` 为纯白高对比度（避免被页面全局样式覆盖成深青色），亮色与深色模式均清晰可读。
- **导航页新增聚合搜索引擎**：在导航页顶部集成多引擎搜索栏，内置 **Google / 必应 / 百度 / GitHub / Docker Hub / 站内应用筛选**，并支持自定义搜索引擎模板（`{q}` 占位符）与偏好记忆。
- **外网地址自动识别深度增强与可视化诊断**：
  - `nav_discovery.py` 新增支持 **Caddy 通配符域名 + `@matcher host` + `handle` 块**、**Caddy v2 `autosave.json`**、**Nginx `upstream` 引用解析**、**容器桥接网络 IP + 端口匹配**、**子域名 ↔ 容器/项目名规范化匹配**、更多安全后缀环境变量识别，以及非系统反代容器挂载目录自动扫描。
  - 新增 `GET/POST /nav/discovery` 并在导航页 `⚙` 设置弹窗中内置反代嗅探诊断面板，可实时查看识别到的外网路由数量、来源与示例，并持久化配置自定义反代配置路径。

## [v2.2.1] - 2026-12-18
- **修复自更新在 cgroup v2 / `network_mode: host` / 自定义主机名下找不到「立即重启」按钮的问题**：
  - `self_update.py` 增强 `find_self_container()` 容器自检链路：新增 `/proc/self/mountinfo`（cgroup v2 必含 64 位容器 ID）、`PANEL_CONTAINER_NAME` / `PANEL_CONTAINER_ID` 环境变量、自定义 `Config.Hostname` 匹配以及挂载 `docker.sock` 的 LyDeck 容器特征识别，彻底解决 Ubuntu 24.04 / 现代 NAS 下误报「未定位到当前面板容器」导致不显示「立即重启」按钮的问题。
  - 修复独立升级守护容器重建 `network_mode: host` 面板容器时因携带 `Config.Hostname` / `PortBindings` / `NetworkingConfig` 触发 Docker API 冲突的问题。
  - 修复「系统更新与重启」弹窗底部「关闭」按钮样式错位（分离 `.dm-su-close` 与 `data-su-close`）。

## [v2.2.0] - 2026-12-18
- **2FA 离线二维码扫码绑定 + 按账户独立 2FA**：
  - 新增零依赖纯 Python ISO/IEC 18004 二维码生成器 `qrcode_svg.py`，`/system/api/2fa/setup` 同步返回 `qr_svg` 与 `qr_data_uri`，在「安全与权限 → 两步验证」直接呈现高对比度白底二维码（深色模式下亦可正常扫码）与一键复制密钥。
  - 将 TOTP 2FA 升级为按登录账户独立管理：内置 `admin` 与管理员子账户（如 `edcv593`）均可各自绑定/验证/关闭 2FA，且互不影响登录，管理员列表同时支持一键「重置 2FA」。
- **多用户 RBAC 与内置 `admin` 完整管理**：
  - 修复管理员角色子账户（`role == 'admin'`）在 `/account` 被误拦的问题：现在所有管理员账户均可在 `/account` 自助修改密码，并直达「安全与权限」页。
  - 「安全与权限 → 多用户与角色」账户列表补齐完整操作：子账户支持「编辑（角色/重置密码/启停）」「停用/启用」「重置 2FA」「删除」；内置 `admin` 支持在线「改密」以及在存在其他启用管理员时支持「停用/启用」（后端严格防止删停最后一个启用管理员或当前登录账户）。

## [v2.1.0] - 2026-12-18
- **内置站内系统通知中心 & 仪表盘/全站实时铃铛**：
  - `delivery.py` 新增默认开启的内置站内收件箱（`panel_notifications` 持久化表 + `/notifications/inbox`、`/notifications/inbox/read`、`/notifications/inbox/clear`、`/notifications/panel` 接口），系统触发镜像更新、空间清理、备份失败、容器/资源告警等事件时自动入库（不受外部静默时段屏蔽）。
  - 全站顶栏（仪表盘、导航页、容器/镜像/清理/通知等页面）与左侧导航栏统一接入实时未读铃铛与下拉通知抽屉，支持全部/未读筛选、点击直达并标为已读、全部已读与清空已读。
  - 仪表盘新增「系统通知」动态卡片，实时展示最新站内系统消息与未读统计。
  - `/notifications` 渠道列表将「站内系统通知（系统内置）」置顶并独立分组，同时为「自定义 Webhook」补充明确说明，彻底区分面板内置通知与外部 HTTP 回调通道。

## [v2.0.0] - 2026-12-18
- **导航页全自动内外网入口嗅探（零配置反代识别 + 极简卡片 UI）**：
  - 新增 `nav_discovery.py` 被动路由识别引擎（带 60 秒缓存，支持宿主机与 Docker 容器内配置文件免挂载只读读取）：自动解析 **Caddyfile**、**Nginx / OpenResty / Nginx Proxy Manager**、**FRP（`frpc.toml` / `frpc.ini`）**、**Cloudflared** 以及 **Traefik / Caddy-Docker-Proxy / Homepage / LyDeck 标签** 和容器 **环境变量**（如 `DOMAIN`、`NTFY_BASE_URL`、`EXTERNAL_URL`、`VIRTUAL_HOST` 等），同时自动推导 `network_mode: host` 容器内网入口。
  - 导航页默认全自动识别内外网入口，全面移除工具栏「⚡ 一键嗅探内网入口」与每张卡片上的「⚡ 嗅探入口」冗余按钮；全部单容器与多容器卡片均提供「管理」按钮可随时修改地址，弹窗内保留「↻ 自动识别」按需重识。
  - 优化工具栏「自动 / 内网 / 外网」切换逻辑：优先使用自动识别或已保存的内外网地址，无外网路由时自动隐藏失效外链，切到内网模式时即时展示内网入口。

## [v1.9.1] - 2026-12-18
- **空间清理悬浮进度卡片按需展示**：修复进入 `/docker/cleanup` 时常驻显示历史「最近一次清理完成」浮窗遮挡列表的问题；改为仅在有清理任务运行中（及本次运行刚结束时）显示右下角进度浮窗，完成后支持点击 `×` 关闭或刷新，平时进入页面保持清爽无遮挡。

## [v1.9.0] - 2026-12-18
- **多主机节点接入与管理体验全面升级**：
  - **免登录签名一键安装脚本**：新增 `GET /nodes/agent/install?t=<signed>`（1 小时有效期、无需登录态，彻底解决原 `curl /nodes/agent/script` 报 401 的问题），内嵌完整 Agent 并自动注册启动 `lydeck-agent.service`。
  - **内置自签 HTTPS + 离线 Docker 一键启动 + 内网/Tailscale HTTP**：Agent v1.4 原生支持 `DM_AGENT_SELF_SIGNED=1` 自动签发 TLS 证书（免装 Caddy/Nginx），节点支持勾选「信任自签 HTTPS 证书」与「允许内网 / Tailscale 私有地址使用 HTTP」（公网仍强制 HTTPS），并提供离线自包含 `docker run` 部署命令（兼容极空间/飞牛/群晖 NAS）。
  - **3 步引导接入向导与完整节点运维**：新增保存前连通性测试（`POST /nodes/api/test-endpoint`）、已有节点随时查看部署命令（`GET /nodes/api/<id>/deploy-kit`）、Token 一键轮换（`POST /nodes/api/<id>/rotate-token`）、节点在线编辑弹窗、中文状态展示与可视化多选远程更新弹窗（替代原生 `window.prompt`）。

## [v1.8.0] - 2026-12-18
- **原生 ntfy 通知通道**：在 `delivery.py` 与 `/notifications` 新增原生 ntfy 推送支持（支持官方 `ntfy.sh` 与自建 HTTP/HTTPS 实例、自动拆分完整 Topic URL、Bearer Token / Basic Auth 认证、自动告警高优先级、自定义 Tags 图标标签以及点击通知直达对应面板页面）。
- **空间清理进度卡片移至右下角**：将 `/docker/cleanup` 后台清理进度条 `#sp-job` 改为右下角毛玻璃悬浮卡片，清理期间页面不再向下跳动，完整适配深色模式与移动端。
- **镜像更新中心顶部 UI 升级**：将 `/update-center` 顶部标题栏升级为统一薄荷青渐变横幅卡片，统一「面板版本 / 更新策略 / 任务记录 / 检测周期 / 立即检测」为整齐的 `36px` 胶囊控件组并优化说明条样式。

## [v1.7.3] - 2026-12-18
- **数据卷安全清理与批量删除**：
  - 后端新增 `POST /docker/volumes/delete`（单条/批量安全删除）与 `POST /docker/volumes/prune-unused`（支持预览 `dry_run` 与仅清理 64 位匿名哈希卷 `anonymous_only`），严格校验运行中及已停止容器挂载引用，受引用数据卷自动跳过保护。
  - `/docker/volumes` 页面新增顶部「🧹 清理未使用卷」一键预览清理弹窗、表格内「全选当前未引用卷 / 删除已选」批量操作条，以及未引用数据卷行内「删除」按钮，清理完成后自动刷新列表。

## [v1.7.2] - 2026-12-18
- **容器实例卡片视图与工具栏 Bug 修复**：
  - 修复 `workspace.css` 中 `:is(.fleet-tools,#fleet-list,#fleet-detail)` 优先级膨胀导致工具栏出现双层边框、以及 `显示列` 下拉菜单被下方容器列表遮挡且未点击外部自动关闭的问题。
  - 重构容器卡片视图布局：复选框与底部操作栏（`更新` / `日志` / `详情`）对齐至同一底栏基线并添加分隔线，修复卡片内镜像更新徽标右侧溢出截断问题，并隐藏容器无健康检查时显示的原始 `none` 文案。

## [v1.7.1] - 2026-12-18
- **应用导航工具栏布局与样式重构**：修复 `#nav-bg-mode` 下拉框被全局 `width: 100%` 撑满导致右侧控件折行成三排的问题；统一 `.library-tools` 为单行磨砂工具条，对齐左侧状态分段（全部应用/收藏/可更新/未运行）与右侧操作控件（一键嗅探内网入口、自动/内网/外网切换、背景风格下拉、重置排序、视图切换）为统一 `34px` 高度与圆角胶囊样式，并同步适配深色模式。

## [v1.7.0] - 2026-12-17
- **LyDeck 面板页面内自检测与一键升级重启（类 MoviePilot 体验）**：新增 `self_update.py` 与全局浮窗卡片/侧边栏版本入口，支持每 6 小时自动检测远程新版本（可选后台自动预拉取镜像）、自动保留当前版本回滚镜像（`lydeck-rollback/panel:*`）、右下角弹出「主程序更新包已准备完成」卡片（支持「忽略 / 稍后重启 / 立即重启」），点击「立即重启」后通过独立自清理守护容器安全切换新镜像并保留全部挂载/端口/网络配置，新容器异常时自动回退旧容器，前端自动重连并在新版本上线后自动刷新。
- **修复 `/update-center/panel-version` 远程标签排序**：改用 `update_policy.pick_latest_panel_tag` 语义化挑选最新版本，避免 `sha-*` 标签误判。

## [v1.6.3] - 2026-12-17
- **镜像更新中心自动刷新与即时重检**：更新/回滚批次完成后不再要求手动点击「刷新页面」，自动隐藏过期的行内更新按钮，900ms 后自动刷新列表（保留当前搜索条件、避让已打开弹窗），刷新后展示完成横幅并对刚更新的项目自动触发状态复检；后端更新成功后立即唤醒 `discovery.wake` 刷新缓存。
- **已接管容器名称展示优化**：隐藏内部接管项目哈希（如 `Adopt 0fa9696e2b23ccc23f03 · container`），在容器列表与更新历史中直接显示清晰的应用/容器名称。

## [v1.6.2] - 2026-12-17

### Added
- **应用导航自动识别内网端口 + 内网一键嗅探设置入口**：重构 `app.py` 内网端口识别（覆盖常见 Web 端口及单非数据库 TCP 端口，自动区分 `http`/`https`）；新增 `POST /nav/sniff-lan` 并发本地回环 HTTP/HTTPS 嗅探端点，在导航页顶栏提供「⚡ 一键嗅探内网入口」、无入口运行中卡片提供「⚡ 嗅探入口」、管理弹窗内提供「⚡ 嗅探内网端口」，自动识别并写入内网访问地址。

### Changed
- **仪表盘结构与节奏优化**：补齐顶部主机横幅 3×2 第 6 项版本指标与在线圆点；将 6 张快捷入口卡移至「主机情况」与「容器指标卡」之间，并与 6 列 KPI 卡对齐为统一圆角卡片网格。
- **精简应用导航冗余按钮**：移除单容器无入口卡片上同时出现且指向同一弹窗的重复「设置入口」按钮，改为直达「⚡ 嗅探入口」操作。

## [v1.6.1] - 2026-12-16

### Added
- **应用商店全量 Compose 自由编排与一键部署**：新增 `POST /store/raw-compose` 与 `POST /workbench/compose-deploy`，任意社区应用（含 `host` 网络、`devices` 硬件直通、`privileged` 特权、UDP 端口、Docker Socket 挂载、无端口后台服务及复杂多服务编排）均可一键拉取并自动清理平台胶水（`1panel-network`、`x-casaos`、`${TRIM_PKGVAR}` 等）后，在升级版「Compose 编排与一键部署」弹窗中自由修改任意字段并直接部署为托管项目（完整纳入启停、日志、终端、更新、备份与卸载生命周期）。
- **商店卡片与诊断弹窗直达 Compose 部署**：所有被表单预检标记为「不兼容」的应用卡片与诊断弹窗均新增「Compose 部署 / 用 Compose 编辑并部署 →」主入口，所有社区应用卡片均支持直接切换「Compose」模式部署。
- **商店表单适配扩展**：`online_store.py` 扩展支持常见安全标准字段（`cpu_shares`、`mem_reservation`、`pid`、`ipc`、`runtime`、`group_add`、`ulimits`、`sysctls`、`expose` 等）及单服务 `networks` 自动转栈解析。

## [v1.6.0] - 2026-12-16

### Added
- **容器实例页更新感知与一键直达**：`console_views.container_rows()` 接入 `discovery` 缓存与托管 Compose 服务定义，在 `/docker/containers` 直接展示每台容器的更新徽标（同标签更新 / 跨版本候选标签）、新增「有可用更新」特征筛选、行内「更新」快捷链接与详情区高亮「立即更新 / 升级」按钮；彻底解决长回滚镜像名显示及列溢出重叠问题。
- **镜像更新中心单行一键更新与深链自动选中**：`/update-center` 每条可更新容器行新增直接「⬆ 更新 / ⬆ 升级」按钮（点击即自动选中推荐版本并拉起预览确认弹窗，无需先勾选再滚到底部）；支持 `?q=<名称>&autoselect=1` 深链自动筛选、高亮并预选目标版本。
- **Compose 编排页更新数据统一与弹窗精修**：`home()` 与 `project_detail()` 自动合并 `discovery` 检测结果到 `project_image_checks`，修复外层显示「N 项可更新」而「更新与回滚」弹窗内仍显示「待检查」的不一致问题；展开行还原真实镜像名并新增单服务「去更新 ↗」入口；精修弹窗操作区，直达更新中心或项目内跨版本升级。
- **本地镜像页「立即更新」高亮联动**：`console_views.images()` 补充候选版本字段，侧栏在镜像有更新时将「更新中心」升级为高亮主按钮「⬆ 立即更新 ↗」并自动定位预选目标容器，同步展示具体候选标签。

### Fixed
- 修复 `storage.py` 批量删除镜像时误将本地开发标签 `docker-manger-local:*` 与部署回滚快照 `docker-manger-rollback/` 一同排除导致无法删除的问题。

## [v1.5.1] - 2026-12-16

### Added
- **容器删除入口（单容器 & 批量删除）**：`POST /containers/remove` 支持安全移除已停止/已退出/已创建的容器（默认保留数据卷与宿主机挂载目录，运行中容器需先停止，面板自身容器严格受保护）；`/docker/containers` 新增「删除容器」与「批量删除」按钮，项目详情页容器卡片同步新增「删除容器」。
- **应用 / 项目一键卸载**：新增 `POST /workbench/project/<project>/uninstall`，在项目详情页顶部与容器页危险操作区提供「卸载应用 / 删除项目容器」按钮及二次输入项目名确认弹窗（支持可选清理 Compose 命名数据卷，默认保留宿主机挂载目录、数据卷与历史备份，禁止卸载面板自身）；应用商店已安装卡片新增「卸载」快捷入口并自动弹出确认窗口。

### Fixed
- 修复应用商店已安装但已停止的应用卡片仍显示「运行中 · 可直接访问」的状态文案问题，现准确区分为「已安装 · 已停止」。

## [v1.5.0] - 2026-12-16

### Added
- **LyDeck 品牌重构与向后兼容**：新增 `brand.py` 集中管理品牌常量（`APP_NAME="LyDeck"`、`APP_SLUG="lydeck"`），全站模板、导航、通知文案、2FA `otpauth://` 发行方、AI 运维提示与导出文件名（`lydeck-config.json`）统一升级为 **LyDeck**；完整兼容既有 `docker-manger-rollback/`、`docker-manger-local:`、`docker-manger-config/v1`、`dm_session` 与 `/data` 数据卷。
- **持久化后台清理队列与断点自恢复**：`storage.py` 新增 SQLite 持久化后台清理任务队列、面板重启自动恢复（含 `pending` 项安全跳过防重复删除）、近 50 次清理历史记录与清理完成通知推送。
- **本地镜像批量删除与保留近 N 版治理**：新增 `POST /docker/images/batch-delete`，支持「勾选批量删除」与「每仓库保留最近 N 个标签」预览确认和持久化后台清理；自动排除运行/停止容器引用、固定镜像与回滚镜像；新增表头本页全选复选框（`#im-check-all`）、筛选结果跨分页一键全选（`#im-select-all-btn`）、实时进度横幅与完成后自动刷新列表。
- **统一全局后台任务中心**：新增 `GET /docker/tasks/status` 聚合空间清理、批量删镜像与镜像拉取（含层进度与百分比）状态；全站任意页面实时显示侧栏徽章、右下角进度卡片与去重完成通知。
- **多用户 RBAC 真实登录与权限收紧**：打通 `accounts.py` 与 `system_admin.py` 子用户登录（表单 + Basic Auth）、角色同步与禁用/删除即时吊销会话；收紧 `operator` / `viewer` 路由守卫与 `/account` 非主管理员视图。
- **底层安全与并发加固**：全站 6 个 SQLite 数据库统一启用 `WAL` + `busy_timeout=5000`；新增 `DM_TRUST_PROXY` 开关接入 `ProxyFix`；响应头补齐 `Content-Security-Policy` 与 `X-Content-Type-Options: nosniff`；`panel_revision` 改为自动扫描 `static/` 内容哈希；移除废弃 `datetime.utcnow()`。
- **R112 远程重建容器 ID 保护**：强化远程节点重建替换时的容器 ID 核对与隔离故障恢复验证。

### Fixed
- 修复全局完成通知浮窗因使用 `<aside>` 标签命中 `panel.css` 侧栏 `height: 100vh` 规则导致纵向拉伸的问题。
- 修复本地镜像页后台批量删除完成后顶部提示未更新且列表未自动刷新的问题。

## [v1.4.0] - 2026-12-16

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

## [v1.3.0] - 2026-12-15

### Added
- **R91–R92 远程节点更新/回滚与故障隔离（Agent v1.3）**：支持远程更新计划预览（`plan_token`）、自动备份、`-rollback-` 重命名重建、健康检查与失败自动回滚；补齐批量更新逐节点故障隔离、幂等键去重、`viewer` 403 鉴权拦截及 `offline`/`timeout`/`auth_error` 状态持久化。
- **跨页容器别名与备注**：新增 `container_meta.py`（`/data/container-meta.json`）及 `/docker/containers/meta` 接口，在容器实例、实时日志与多主机控制台统一展示自定义别名和备注，采用主题化 `<dialog>` 弹窗编辑。
- **R93–R94 列表分页与 4 源应用商店审计**：`/docker/networks`、`/docker/ports`、`/notifications` 新增客户端分页；新增 `store_quality_audit.py` 覆盖精选/飞牛/1Panel/CasaOS 4 源质量抽样与冲突拦截。
- **R96 配置迁移增强**：`/system/api/import/preview` 与 `/apply` 支持 `path_map` 路径前缀映射、冲突项明细预览、目标实例既有密钥/密码哈希保留、失败自动原子回滚及 `POST /system/api/import/rollback` 按快照恢复。
- **R97–R98 候选版独立演练与 72h 观察脚本**：新增 `scripts/rc1_drill.sh`（独立容器完成安装→升级→回滚并逐容器核对既有容器 ID/启动时间/挂载零变化）与 `scripts/soak_check.sh`。

### Fixed
- **R95 通知重启后去重**：合并去重缓存持久化至 `push-dedup.json`，修复进程重启后重复告警穿透窗口的问题。
- **精选源 404 自动兜底与首页排序**：默认精选源远端 `404/410` 时自动回退至内置 `curated_store_starter` 模板；补齐 `browse_catalog()` 对 `curated` 来源的优先级映射。
- **迁移快照文件名冲突**：快照名加入随机后缀，避免同秒连续导入覆盖前序回滚点。
- **节点页交互与回滚镜像可读性**：接入远程节点表单移至顶部并默认折叠；回滚快照标签自动解析还原原始镜像名称。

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
