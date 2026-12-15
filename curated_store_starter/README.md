# Docker Manger 精选个人商店源 (`edcv593/docker-manger-store`)

本仓库用于作为 Docker Manger 的第 4 个应用商店源（**精选源**），收录经过 ARM64 / AMD64 验证的轻量开箱即用 Compose 模板。

## 目录规范

每个应用放在 `apps/<slug>/` 下：

```text
apps/
  <slug>/
    docker-compose.yml   # 必填：标准单 TCP 端口 Compose 模板
    meta.yml             # 可选：title / categories / description / icon
```

## 快速推送到你的 GitHub 仓库

```bash
cd curated_store_starter
git init -b main
git add .
git commit -m "feat: initialize curated store with 5 verified apps"
git remote add origin https://github.com/edcv593/docker-manger-store.git
git push -u origin main
```

推送完成后，在 Docker Manger 应用商店右上角点击 **「↻ 同步目录 → 同步精选源」** 即可一键同步。
