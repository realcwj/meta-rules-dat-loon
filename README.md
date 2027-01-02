# meta-rules-dat-loon (`meta` 分支)

本分支由 GitHub Actions 自动同步并清洗自 [MetaCubeX/meta-rules-dat](https://github.com/MetaCubeX/meta-rules-dat/tree/meta) 的 `meta` 分支，输出 **Loon 原生兼容** 的 `.list` 规则集。

- **目录结构**：读取上游 `classical/` 与 `asn/` 后输出（去掉 `classical/` 层级以缩短引用路径：`geo/geosite/*.list`、`geo/geoip/*.list`、`geo-lite/geosite/*.list`、`geo-lite/geoip/*.list`、`asn/*.list`）。
- **清洗规则**：
  - `DOMAIN-REGEX` → 人工核验映射 / 保守安全自动转为 `DOMAIN-WILDCARD`，无法安全转换的条目剔除并写入 [CONVERSION_REPORT.md](./CONVERSION_REPORT.md)；
  - `geoip` 中的 IPv6 网段由误标的 `IP-CIDR,` 修正为 `IP-CIDR6,`；
  - `asn/*.list` 中的裸 IPv4 / IPv6 CIDR 转换为 `IP-CIDR,` / `IP-CIDR6,`；
  - 所有 `IP-CIDR` / `IP-CIDR6` 统一追加 `,no-resolve`，防止未命中域名规则时触发多余本地 DNS 解析；
  - 同文件内无损去重（剔除已被 `DOMAIN-SUFFIX` 覆盖的冗余 `DOMAIN` 与子级后缀）。

## 最新同步信息
- **上游 commit**: `5eb241fc01bb0fcccf8e0d317b7287b534b62309` (2027-01-02T02:50:36Z)
- **构建时间**: 2027-01-02 03:36:43 UTC
- **规则文件总数**: 86615
- **输出规则总行数**: 2,415,190
- **修正/转换 IPv6 (`IP-CIDR6`)**: 878,828
- **补齐 `no-resolve`**: 2,162,650
- **去重移除冗余域名规则**: 5,442
- **剔除未转换 `DOMAIN-REGEX`**: 283（详见 [CONVERSION_REPORT.md](./CONVERSION_REPORT.md)）

## 目录文件数
- `geo/geosite/`: 2067 个 `.list` 文件
- `geo/geoip/`: 261 个 `.list` 文件
- `geo-lite/geosite/`: 59 个 `.list` 文件
- `geo-lite/geoip/`: 12 个 `.list` 文件
- `asn/`: 84216 个 `.list` 文件
