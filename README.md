# meta-rules-dat-loon

自动追踪 [MetaCubeX/meta-rules-dat](https://github.com/MetaCubeX/meta-rules-dat) 的 `meta` 分支，读取其 `geo/` 与 `geo-lite/` 下的 `classical/*.list` 以及 `asn/*.list` 转换为 **Loon 原生兼容格式**，并发布到本仓库的 `meta` 分支（输出时去掉 `classical/` 层级以缩短 Loon 引用路径）。

## 分支说明

- **`main` 分支**：仅存放转换脚本、正则映射表与 GitHub Actions 工作流（不存放生成的规则产物）。
- **`meta` 分支**：由 GitHub Actions 自动强推单 commit 产物（保持仓库体积精简），目录结构如下：
  - `geo/geosite/*.list`（对应上游 `geo/geosite/classical/*.list`）
  - `geo/geoip/*.list`（对应上游 `geo/geoip/classical/*.list`）
  - `geo-lite/geosite/*.list`（对应上游 `geo-lite/geosite/classical/*.list`）
  - `geo-lite/geoip/*.list`（对应上游 `geo-lite/geoip/classical/*.list`）
  - `asn/*.list`（对应上游 `asn/*.list`）
  - `CONVERSION_REPORT.md`（同步与正则转换审计报告）

## 转换策略

1. **防 DNS 泄露 & IPv6 修正**：
   - 上游 `geoip/classical/*.list` 中的 IPv6 网段误用 `IP-CIDR,` 前缀且默认不含 `no-resolve`；
   - 上游 `asn/*.list` 为裸 IPv4 / IPv6 CIDR（无规则类型前缀、无 `no-resolve`）；
   - 转换后全部修正/规范化为标准的 `IP-CIDR,`（IPv4）与 `IP-CIDR6,`（IPv6），并统一追加 `,no-resolve`。
2. **`DOMAIN-REGEX` 兼容处理**（Loon 原生分流不支持 `DOMAIN-REGEX`）：
   - 优先应用 [regex_overrides.json](./regex_overrides.json) 中的人工核验映射；
   - 其余简单正则仅在可无损安全转为至少保留两段字面后缀（如 `*.example.com`）的 `DOMAIN-WILDCARD` 时自动转换；
   - 无法安全转换的正则将被剔除并记录至 `meta` 分支的 `CONVERSION_REPORT.md`，便于按需补充到 `regex_overrides.json`。
3. **无损去重瘦身**：
   - 移除同文件内重复条目，以及已被 `DOMAIN-SUFFIX` 覆盖的冗余 `DOMAIN` 与子级后缀。

## 自动同步时间

- 上游 `MetaCubeX/meta-rules-dat` 工作流（`.github/workflows/run.yml`）定时为 `cron: "30 22 * * *"`（UTC 22:30 / 北京时间 06:30）。
- 本仓库定时为 `cron: "30 23 * * *"`（UTC 23:30 / 北京时间 07:30），延后 1 小时，每 24 小时执行一次，并支持手动 `workflow_dispatch`。

> 提示：上游因 GitHub 队列及构建耗时，实际提交时间有时会晚于 06:30 UTC+8（例如 09:27 UTC+8）。若后续希望当天同步到最新提交，只需将 `.github/workflows/sync.yml` 中的 `cron` 调整为如 `"0 2 * * *"`（北京时间 10:00）。

## Loon 引用示例

可直接将 Mihomo `.mrs` 链接的仓库替换为 `realcwj/meta-rules-dat-loon` 并把后缀改为 `.list`：

```ini
[Remote Rule]
https://raw.githubusercontent.com/realcwj/meta-rules-dat-loon/meta/geo/geosite/google.list, policy=Google服务, tag=google, enabled=true
https://raw.githubusercontent.com/realcwj/meta-rules-dat-loon/meta/geo/geoip/telegram.list, policy=社交与通讯, tag=telegram-ip, enabled=true
```

## 本地调试

```bash
git clone --depth=1 --filter=blob:none --no-checkout --branch meta \
  https://github.com/MetaCubeX/meta-rules-dat.git upstream
git -C upstream sparse-checkout init --no-cone
git -C upstream sparse-checkout set \
  '/geo/geosite/classical/*.list' \
  '/geo/geoip/classical/*.list' \
  '/geo-lite/geosite/classical/*.list' \
  '/geo-lite/geoip/classical/*.list' \
  '/asn/*.list'
git -C upstream checkout meta

python scripts/convert.py \
  --src upstream --dst output \
  --regex-map regex_overrides.json
```
