# LyDeck Cloud Relay — 云加速与会员中转网关

独立的海外加速中转服务，专为国内 NAS / 家宽环境部署的 LyDeck 面板提供：

1. **镜像版本高速检测**（`POST /relay/v1/inspect`）：支持 Docker Hub / GHCR / Quay / LSCR / K8s / GCR，内置 10 分钟全局缓存，极省流量且防 Docker Hub 429 限流。
2. **应用商店与自更新加速**（`GET /relay/v1/fetch`）：白名单中转 GitHub API / `raw.githubusercontent.com`，解决 1Panel / CasaOS / 飞牛商店同步及面板自更新检查超时。
3. **单域名多仓库镜像拉取反代**（`GET /v2/<registry>/<repo>/...`）：服务端自动跟随 CDN 重定向并流式转发，国内 NAS 无需配置多套域名即可拉取 `docker.io` 与 `ghcr.io` 等镜像。
4. **会员授权 Key 与配额后台**（`/admin`）：支持签发体验版 / Pro / VIP / 终身会员 Key，独立控制到期时间、每日检测次数上限、每日拉取流量上限（MB）及一键续期/停用。

## 快速部署（海外 VPS，如新加坡 / 大阪）

```bash
cd cloud_relay
cat <<'EOF' > .env
RELAY_ADMIN_SECRET=你的管理员密钥
EOF
docker compose up -d --build
```

配合 Caddy 暴露单个 HTTPS 域名（如 `relay.625426.xyz`）：

```caddyfile
relay.625426.xyz {
    reverse_proxy 127.0.0.1:18095 {
        flush_interval -1
    }
}
```

访问 `https://relay.625426.xyz/admin` 签发会员授权 Key，填入国内 NAS 的 LyDeck **「系统设置 → 网络代理与加速 → 云加速会员通道」** 即可秒通。

## 2.1.0 镜像加速

KSpeeder 自带支持。中继管理员可在 /admin 维护自定义仓库，写入 /data/registries.txt，所有有权限的会员共享。每行一个可信公网域名，限 20 个，仅支持 443 端口、可匿名读取且无需重定向的 HTTPS Registry v2 仓库。不要添加内部或敏感仓库。删除域名后新请求立即停止转发。

LyDeck 2.10.0 中保存云中继设置并启用镜像拉取后，可用“测试镜像清单”验证授权和清单读取。独立容器优先尝试中继，再尝试已配置的镜像源及 Docker 默认路径。后者可能使用宿主机的镜像加速设置。镜像摘要不符时不会切换。测试不拉取镜像层，也不替代 Docker 端到端验证。
