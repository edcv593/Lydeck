# 远程 LyDeck 面板升级安全校验

基于 v2.27.7。快速切换节点后，迟到的检测/预览/升级响应不再修改当前弹窗；定时重新检测或关闭弹窗也受同一会话约束。普通容器更新和面板升级使用独立入口，面板不会自动加入普通容器批量更新。

- 面板升级提交时携带检测时的完整 Docker 容器 ID、名称、原镜像标签及镜像 ID（SHA256）和明确的目标标签。中心端重新获取容器列表进行核对；Agent 在执行前再次校验，保留原有健康检查和回滚。
- 同节点发现多个运行中的 LyDeck 面板时，禁止一键升级，请分别在各面板使用本地系统更新。不会自动选择第一个容器。
- 旧 Agent 未声明 `bound_panel_update` 时，禁用该节点的一键面板升级。先通过该节点的接入命令升级 Agent，再执行探测，重新检测容器后才可升级。普通容器更新仍可使用。不以 Agent 的文本版本号判断是否具备新能力。
- 关闭弹窗不代表取消已经提交的请求；如果请求超时或关闭后结果未知，应重新检测，避免重复提交。
- 此变更不自动部署、不改变正在运行的服务器。正式发布前须用隔离测试面板、测试 Agent 验证升级、回滚和旧 Agent 提示；不要直接在生产/候选双面板节点测试升级动作。

## 回归

```sh
PYTHONPATH=backend python -m unittest tests.test_lydeck_upgrades tests.test_r112_recovery
# 安装 playwright 与 Chromium 后（CHROMIUM 可指定可执行文件路径）：
PYTHONPATH=backend python -m scripts.test_remote_update_browser
```

Chromium 使用真实渲染的节点页面并拦截所有请求，以可控顺序返回模拟的节点 A/B 扫描结果、预览、升级结果。无远程 Docker 操作。Agent 单测模拟容器创建、切换和原身份变化来检查是否阻止错误请求。
