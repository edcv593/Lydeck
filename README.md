<p align="center"><img src="static/lydeck.svg" width="88" height="88" alt=""></p>
<h1 align="center">LyDeck</h1>

面向 NAS 和 Linux 服务器的自托管 Docker 管理面板。可在浏览器里管理容器和 Compose 项目，检查镜像更新，备份数据，并在更新失败时查看诊断和回滚记录。

[快速安装](#快速安装) · [使用指南](docs/usage.md) · [升级与恢复](docs/OPERATIONS.md) · [版本下载](https://github.com/edcv593/Lydeck/releases) · [更新日志](CHANGELOG.md)

💜 **[爱发电赞助 / 打赏](https://afdian.com/a/lydeck)** · LyDeck 面板本体完全免费开源。如果项目帮你省下了管理 NAS 与 Docker 容器的时间，欢迎在爱发电请作者喝杯咖啡，或按需赞助 **云加速会员**（支持面板内订单号自动验单秒激活）。

## 能做什么

| 场景 | 操作 |
| --- | --- |
| 管理现有容器 | 查看状态、端口、网络、挂载和日志，接管支持的容器，或通过 Compose 管理多服务项目 |
| 更新镜像 | 区分同标签更新与跨版本升级，预览变更，按项目设置手动、自动或锁定策略 |
| 系统体检 | 检查容器、接管记录、镜像、定时任务、备份空间及通知，按需修复失效接管 |
| 运行日志 | 按来源、时间和结果筛选，复制和导出脱敏记录，清理过期运行日志 |
| 处理高风险变更 | 特权容器单独授权，启动用户变化时核对权限和挂载，可复制容器名完成确认 |
| 备份和恢复 | 为受管项目备份可写目录和命名卷，支持指定 MySQL 或 MariaDB 数据库的逻辑备份 |
| 接收通知 | 按事件配置企业微信、Telegram、ntfy、Bark 等渠道，查看投递结果与失败原因 |

### 从系统体检开始

管理员打开「应用与运维 → 系统体检」，点击「重新体检」读取本机快照。勾选「只看需处理项」可定位异常。若容器已在外部重建，先核对名称、镜像和挂载。早期版本没有保存配置摘要，需逐条输入容器名确认。重新绑定或解除接管会将旧回滚点归档，仅供查看和校验，不重启容器。

在「镜像更新中心 → 检测设置」可为单个容器选择自动识别、强制远程检测、仅本地管理或暂停检测。设置按容器名和镜像仓库保存，仓库变更后需确认新来源。后两项跳过远程版本检测和自动更新，多服务项目存在跳过项时不会自动整组部署。需要恢复时选回自动识别。

「运行日志」记录升级后的调度结果和面板请求错误，同时汇总已有任务、通知及审计记录。清理运行日志仅删除面板自身的过期运行记录。

## 快速安装

以下示例适用于新安装的 Linux 主机，需要 Docker Engine 和 Docker Compose v2。发布镜像支持 `linux/amd64` 和 `linux/arm64`。已有实例请直接阅读[更新与恢复](#更新与恢复)。

> 面板挂载 Docker 套接字，能够管理宿主机上的容器和挂载。仅向可信管理员开放。示例只监听本机，远程使用建议配置 HTTPS 反向代理和双因素认证。

在空目录中创建 `compose.yaml`，使用已发布的固定版本。其他版本可从[发布页](https://github.com/edcv593/Lydeck/releases)选择。

```yaml
services:
  center:
    image: ghcr.io/edcv593/lydeck:v2.17.3
    restart: unless-stopped
    ports:
      - "${BIND_IP:-127.0.0.1}:8090:8090"
    environment:
      ADMIN_PASSWORD: ${ADMIN_PASSWORD:?Set ADMIN_PASSWORD}
      LAN_HOST: ${LAN_HOST:?Set LAN_HOST}
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ./data:/data
```

在同一目录执行以下命令。先把示例中的 `192.168.1.10` 改成宿主机的局域网地址。`BIND_IP` 决定面板监听哪个地址。如需从局域网直接访问，可将两者都设成 NAS 的局域网 IP。

```sh
umask 077
# 仅在首次部署时创建 .env，保留已有配置
test -f .env || printf 'ADMIN_PASSWORD=%s\nLAN_HOST=192.168.1.10\nBIND_IP=127.0.0.1\n' "$(openssl rand -hex 24)" > .env
docker compose config --quiet
docker compose up -d
docker compose ps
```

本机访问 [http://127.0.0.1:8090/login](http://127.0.0.1:8090/login)，局域网访问时换成实际监听地址。首次使用 `admin` 和 `.env` 中生成的密码登录。请妥善保存 `.env` 和 `./data`。

## 后台接管

在「镜像更新」中搜索容器，点击「批量接管」，核对列表并勾选需要的项目，每批最多 100 个。接管只登记管理关系，不会更新镜像、重启容器或改写外部 Compose。特权容器需单独授权。

看到提交成功提示后即可离开页面。返回「任务记录」可查看每项结果或取消排队。若面板本身重启，未完成的任务需核对后重新提交。选择「接管并预览更新」时请留在当前页完成预览确认，离开后不会自动更新。

## 更新与恢复

**首次升级到 v2.12.0**　已开启 2FA 的用户请先到「安全与权限 → 两步验证」生成并离线保存 8 个一次性恢复码。在消息推送中订阅「账户安全」事件。忘记密码、丢失验证器或无法登录时，请参阅[账户恢复指南](docs/OPERATIONS.md#登录和账户恢复)。

- **更新面板**　从内置更新页面检查版本，确认后升级。使用单个 Compose 文件并直接写入固定镜像版本时，升级助手会在健康检查通过后尝试同步版本。运行 `docker compose config --images` 核对结果。
- **更新业务容器**　先预览目标镜像，核对运行用户、可写挂载和备份。若首次拉取后发现启动用户变化，原容器会继续运行，请管理员单独重新预览并确认。
- **恢复数据**　回滚镜像不能撤销数据库迁移或卷内写入。升级前请独立备份数据，并保留面板数据目录中的 `backup-bundle.key`。详见[项目数据备份](docs/usage.md#项目数据备份)。

## 💜 爱发电赞助与云加速

LyDeck 面板本体完全免费开源。为解决国内 NAS 直连 Docker Hub / GHCR / GitHub 超时或限流问题，项目提供可选的 **Cloud Relay 云加速中转**（支持自建 [cloud_relay/](cloud_relay/README.md)，也支持在爱发电赞助官方中继节点，面板内粘贴订单号秒级自动授权）：

| 方案 | 金额 | 权益说明 |
| --- | --- | --- |
| 🎁 免费体验 | 免费 | 每台设备每日 3 次检测 + 200 MB 镜像拉取加速，面板内一键领取 |
| 📅 月度会员 | ¥ 9.90 / 月 | 30 天有效 · 每日 300 次检测 + 3 GB 拉取加速 |
| 🌟 年度会员 | ¥ 68.00 / 年 | 购买一次即 1 年有效（无需每月续费）· 每日 3,000 次检测 + 6 GB 拉取 · 优先反馈 BUG/需求 |
| 👑 永久会员 | ¥ 98.00 永久 | 限时优惠，购买一次终身有效（无需每月支付）· 检测不限次 + 每日 10 GB 公平拉取 · 优先反馈 BUG/需求 |
| ☕ 自选金额 | 随缘打赏 | 纯支持作者持续维护，不含会员激活码 |

👉 前往爱发电主页：**[https://afdian.com/a/lydeck](https://afdian.com/a/lydeck)**（赞助后在面板「系统设置 → 网络代理与加速」粘贴订单号即可自动激活或叠加续期）。

## 开发与自建

仓库里的 [compose.yaml](compose.yaml) 默认从源码构建。按上文准备 `.env`，在仓库根目录执行 `docker compose up -d --build`。源码构建和 `main` 镜像用于开发验证，正式部署建议固定版本。

后端模块统一放在 `backend/`。从仓库根目录直接启动 Gunicorn 时使用 `gunicorn --pythonpath backend app:app`，需预先配置环境变量和数据目录。容器部署已包含模块路径设置。

使用 Python 3.12 在仓库根目录运行测试，部分用例需要 Linux 和网络访问。

```sh
python -m pip install Flask==3.1.2 docker==7.1.0 PyYAML==6.0.2 PySocks==1.7.1
python -m unittest discover -v
```

[后端源码](backend/) · [前端模板](templates/) · [静态资源](static/) · [测试用例](tests/) · [应用模板](catalog/) · [Cloud Relay 部署](cloud_relay/README.md) · [主机监听服务](deploy/systemd/) · [历史验收资料](docs/archive/)
