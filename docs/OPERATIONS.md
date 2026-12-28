# LyDeck 安装、升级、运维与恢复手册

本文适用于生产环境的安装加固、升级备份、故障回退与账户恢复。快速一键部署请直接参阅 [README 快速部署](../README.md#-快速部署)。

> 本文以默认服务名 `center` 和项目目录 `/opt/lydeck` 举例；已有实例请沿用原项目名、目录、端口与挂载路径。

---

## 1. 生产安装与反向代理加固

1. 确认宿主机已安装 Docker Engine 与 Docker Compose v2（`docker info`、`docker compose version`）。
2. 公网服务器推荐使用 [`deploy/compose/linux-proxy.yaml`](../deploy/compose/linux-proxy.yaml)（默认仅监听 `127.0.0.1:8090`），并在 `.env` 中设置强密码（`chmod 600 .env`）：
   ```dotenv
   ADMIN_PASSWORD=请替换为高强度随机密码
   LAN_HOST=127.0.0.1
   BIND_IP=127.0.0.1
   PANEL_PORT=8090
   TZ=Asia/Shanghai
   DM_TRUST_PROXY=1
   DM_SECURE_COOKIE=1
   ```
3. 配合 HTTPS 反向代理暴露域名，参考 [`deploy/reverse-proxy/Caddyfile.example`](../deploy/reverse-proxy/Caddyfile.example) 或 [`deploy/reverse-proxy/nginx.conf.example`](../deploy/reverse-proxy/nginx.conf.example)（务必保留 WebSocket 与流式响应配置以支持 Web 终端和实时日志）。
4. 首次登录后建议立即在「安全与权限」修改初始密码、开启 TOTP 两步验证（2FA）并离线保存 8 个一次性恢复码。
5. 如需从源码本地构建，请使用仓库根目录的 [`compose.dev.yaml`](../compose.dev.yaml)：
   ```sh
   docker compose -f compose.dev.yaml config --quiet
   docker compose -f compose.dev.yaml up -d --build center
   ```

---

## 2. 面板升级前备份

升级前请等待所有更新、部署与备份任务完成，核对磁盘剩余空间。以下示例假设面板运行在当前目录并使用 `./data`：

```sh
set -eu
umask 077
backup=$(mktemp -d "$HOME/lydeck-backup.XXXXXXXX")
echo "备份目录：$backup"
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

> 备份包含账户密钥、凭据与 `backup-bundle.key`，请存放在仅管理员可读且不在构建上下文中的安全目录。

---

## 3. 更换面板版本与回退

### 方式 A：面板内置一键升级（推荐）
在面板右上角打开「系统更新」，点击检查并确认升级。使用单个普通 `compose.yaml` 且 `image:` 为固定版本号时，新容器通过健康检查后会自动同步更新 Compose 文件中的镜像标签。

### 方式 B：命令行手动升级
编辑 `compose.yaml` 中 `center` 的 `image:` 为 `:latest` 或目标发布版本（如 `ghcr.io/edcv593/lydeck:v2.18.5`），然后执行：

```sh
docker compose config --quiet
docker compose pull center
docker compose up -d --no-deps center
docker compose ps center
docker compose logs --tail 50 center
```

### 版本回退
1. 停止 `center`，保留当前 `compose.yaml`、`.env` 与升级后的 `data` 副本。
2. 恢复旧版 `compose.yaml` 与 `.env`（或将 `image:` 改为升级前打标的 `docker-manger-local:lydeck-backup.XXXXXXXX`）。
3. 若升级涉及数据结构变化，先将当前 `data` 改名保留，再解包旧的 `data.tar.gz`（保持权限）。
4. 运行 `docker compose up -d --no-deps --no-build --pull never center` 验证登录、容器列表与备份记录。**切勿执行 `docker compose down -v`。**

---

## 4. 登录和账户恢复

浏览器访问 `/login`，默认管理员用户名为 `admin`，初始密码来自 `ADMIN_PASSWORD`。普通会话最长 12 小时，勾选「记住登录」最长 30 天。在面板内修改密码后，部署环境变量中的初始密码即失效。

> 仅在全链路 HTTPS 访问下设置 `DM_SECURE_COOKIE=1`；纯 HTTP 内网访问请务必保持 `0`。

### 开启 2FA 与恢复码自助找回
启用 2FA 后请立即离线保存 8 个一次性恢复码（在「安全与权限 → 两步验证」可随时重新生成，旧码自动作废）：

| 情况 | 登录页操作 | 恢复结果 |
| --- | --- | --- |
| 忘记密码 | 点击「忘记密码？」输入用户名、一条恢复码、动态验证码与新密码 | 保留 2FA，已用恢复码作废 |
| 手机 / 验证器丢失 | 点击「无法使用验证器？」输入用户名、一条恢复码与当前密码 | 解除原 2FA，整组旧码失效，登录后请立即重绑 |
| 未开启 2FA 或两项凭据均丢失 | 联系其他管理员，或由宿主机管理员执行下方终端恢复命令 | — |

### 宿主机终端恢复内置 `admin`
在面板 Compose 项目目录执行（密码仅在交互终端内输入，不暴露在进程参数中；如修改过服务名请替换 `center`）：

```sh
# 仅重设密码（保留 2FA 绑定）
sudo docker compose exec center python -m recovery reset-password

# 仅当验证器不可用时解除 2FA（需输入 RESET admin 确认）
sudo docker compose exec center python -m recovery reset-2fa
```

非 Compose 部署请使用 `sudo docker exec -it lydeck python -m recovery reset-password`。重置成功后所有浏览器会话立即失效，并写入操作审计与「账户安全」通知。

---

## 5. 常见故障与自愈

- **异常断电导致 `/data/*.json` 损坏**：访问 `/diagnostics` 点击「配置自检与自愈」（或调用 `POST /system/api/self-heal`），损坏文件将自动移入 `/data/quarantine/` 并恢复安全默认值。
- **商店预检失败**：核对不支持字段、缺失依赖、挂载路径与必填变量，修复后点击「重新检查」。
- **镜像更新失败**：在「任务记录」查看详细报错与自动回滚状态；镜像回滚不会撤销数据库内部变更，高风险升级前请先执行项目数据备份。
- **私有 GHCR 镜像检测超时**：在「系统设置 → 镜像仓库认证」一键绑定 GitHub Token 后，可通过本机代理或 Cloud Relay（`v2.2.0+`）按需 HTTPS 透传鉴权完成检测与拉取。

---

## 6. 仪表盘采样与可选宿主机端口监听

### 仪表盘资源采样
单进程 Gunicorn 每 5 秒采集宿主机 CPU、内存、`/proc/net/dev` 实时流量与 `/data` 分区容量，每分钟写入 `/data/metrics.sqlite`（保留 7 天），告警阈值可在仪表盘直接调整（50%–99%，默认 90%）。

### 可选 Linux 宿主机端口监听服务
仅适用于本机 Linux Docker（不用于远程节点），让端口冲突检测能同时识别宿主机非 Docker 进程占用的端口（依赖 `/usr/bin/python3` 与 `/usr/bin/ss`）：

```sh
sudo install -d -m 0755 /opt/docker-manger-listeners
sudo install -m 0644 backend/host_listeners.py /opt/docker-manger-listeners/
sudo install -m 0644 deploy/systemd/dm-listeners.socket deploy/systemd/dm-listeners@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dm-listeners.socket
```

在面板服务 `environment` 添加 `DM_LISTENER_SOCKET=/run/dm-listeners/ports.sock`，`volumes` 添加 `/run/dm-listeners:/run/dm-listeners:ro` 并重建面板即可生效。

---

## 7. `/data` 持久化目录说明

| 文件 / 目录 | 用途 |
| --- | --- |
| `account.sqlite` | 管理员/子账户密码哈希、2FA 密钥、恢复码与会话记录（**最高敏感，严禁泄露**） |
| `backup-bundle.key` | 项目签名备份包导入/导出校验密钥（**跨机恢复必备，务必备份**） |
| `center.sqlite` / `status.db` | 托管项目、导航链接、容器接管记录与版本检查缓存 |
| `audit.sqlite` / `metrics.sqlite` | 操作审计日志（保留最近 2000 条）与 7 天主机监控指标 |
| `backups/` / `container-snapshots/` | 项目备份快照与容器编辑重建恢复点 |
| `global-settings.json` / `registry-auth/` | 网络代理、云中继设置与仓库登录认证 |

> 历史测试版验收记录已归档至 [`docs/archive/`](archive/)，完整版本变更请查阅 [`CHANGELOG.md`](../CHANGELOG.md)。
