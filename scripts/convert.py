#!/usr/bin/env python3
"""
将 MetaCubeX/meta-rules-dat (meta 分支) 中的 classical 规则列表全量转换为 Loon 原生兼容格式。

转换范围与输出路径（从上游 classical 读取，输出时去掉 classical 一级目录以缩短 Loon 引用路径）:
  - geo/geosite/classical/*.list      -> geo/geosite/*.list
  - geo/geoip/classical/*.list        -> geo/geoip/*.list
  - geo-lite/geosite/classical/*.list -> geo-lite/geosite/*.list
  - geo-lite/geoip/classical/*.list   -> geo-lite/geoip/*.list
  - asn/*.list                        -> asn/*.list（上游为裸 IPv4/IPv6 CIDR 行，转换为 IP-CIDR / IP-CIDR6 并统一追加 ,no-resolve）

核心转换规则:
  1. IP-CIDR / IP-CIDR6:
     - 自动识别 IPv6 网段，修正上游误标为 IP-CIDR 的 IPv6 规则为 IP-CIDR6；
     - 统一补充 ,no-resolve 参数，避免未命中域名规则时触发多余本地 DNS 查询导致泄露。
  2. DOMAIN-REGEX（Loon 原生分流不支持）:
     - 优先使用 regex_overrides.json 中的人工核验映射；
     - 否则仅对结构简单且至少保留两段字面后缀的安全正则自动转换为 DOMAIN-WILDCARD；
     - 其余无法安全等价转换的正则会被剔除并记录至 CONVERSION_REPORT.md。
  3. 无损去重瘦身:
     - 去除重复规则；
     - 去除已被同文件 DOMAIN-SUFFIX 覆盖的冗余 DOMAIN / 子级 DOMAIN-SUFFIX；
     - 去除已被同文件 DOMAIN-WILDCARD / DOMAIN-SUFFIX 覆盖的冗余结果。
  4. 仅使用 Python 标准库，无任何第三方依赖。
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import re
import shutil
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


TARGET_CLASSICAL_MAPPINGS = (
    ("geo/geosite/classical", "geo/geosite"),
    ("geo/geoip/classical", "geo/geoip"),
    ("geo-lite/geosite/classical", "geo-lite/geosite"),
    ("geo-lite/geoip/classical", "geo-lite/geoip"),
)

TARGET_BARE_CIDR_MAPPINGS = (
    ("asn", "asn"),
)

ALL_OUTPUT_DIRS = tuple(dst for _, dst in (*TARGET_CLASSICAL_MAPPINGS, *TARGET_BARE_CIDR_MAPPINGS))

# 安全的通配符字符集检查：至少包含两段字面后缀（例如 *.example.com），防止误生成 *.com / * 之类的过宽规则
WILDCARD_SAFE_RE = re.compile(r"^[a-z0-9*.-]+$")

# 按长度降序替换常见可无损泛化为 '*' 的正则片段（前提：末尾必须保留 >=2 段字面域后缀）
REGEX_REPLACEMENTS = (
    (r"\[0-9\]\+", "*"),
    (r"\[0-9\]", "*"),
    (r"\[a-z0-9-\]\+", "*"),
    (r"\[a-z0-9\]\+", "*"),
    (r"\[a-z\]\+", "*"),
    (r"\[a-f0-9\]\+", "*"),
    (r"\[\^\\\.\]\+", "*"),
    (r"\[\^\\\.\]\*", "*"),
    (r"\\d\+", "*"),
    (r"\\d\*", "*"),
    (r"\\d", "*"),
    (r"\\w\+", "*"),
    (r"\\w\*", "*"),
    (r"\\S\+", "*"),
    (r"\.\+", "*"),
    (r"\.\*", "*"),
)


def try_convert_regex_to_wildcard(raw_pattern: str) -> str | None:
    """
    保守地将简单 DOMAIN-REGEX 转换为 Loon DOMAIN-WILDCARD。
    只有转换结果完全不含残余正则元字符且最右侧 '*' 之后至少保留两段字面域名标签时才返回，否则返回 None。
    """
    pat = raw_pattern.strip()
    if not pat:
        return None

    # 处理常见的开头/结尾锚点及子域前缀分组
    if pat.startswith("(^|\\.)"):
        pat = "*" + pat[len("(^|\\.)") :]
    elif pat.startswith("(?:^|\\.)"):
        pat = "*" + pat[len("(?:^|\\.)") :]
    if pat.startswith("^"):
        pat = pat[1:]
    if pat.endswith("$"):
        pat = pat[:-1]

    # 替换安全原子
    s = pat
    for token, repl in REGEX_REPLACEMENTS:
        s = re.sub(token, repl, s)

    # 还原字面点号与短横线
    s = s.replace(r"\.", ".").replace(r"\-", "-")

    # 若仍存在任何反斜杠或正则元字符，保守放弃
    if any(ch in s for ch in ("\\", "|", "(", ")", "[", "]", "{", "}", "+", "?", "^", "$")):
        return None

    s = s.lower()
    while "**" in s:
        s = s.replace("**", "*")
    s = s.strip(".")
    if not s or not WILDCARD_SAFE_RE.match(s):
        return None

    # 若无 '*'，则可视作普通域名，交给调用方作为精确匹配处理
    if "*" not in s:
        return f"DOMAIN,{s}"

    # 安全护栏：最右侧含 '*' 的标签之后必须至少保留 2 段纯字面标签（例如 *.foo.com）
    labels = s.split(".")
    last_star_idx = max(i for i, lbl in enumerate(labels) if "*" in lbl)
    tail_labels = labels[last_star_idx + 1 :]
    if len(tail_labels) < 2 or any(not lbl for lbl in tail_labels):
        return None

    # 不允许连续空标签
    if any(not lbl for lbl in labels):
        return None

    return f"DOMAIN-WILDCARD,{s}"


def is_domain_covered_by_suffixes(domain: str, suffixes: set[str], allow_self: bool) -> bool:
    if allow_self and domain in suffixes:
        return True
    idx = domain.find(".")
    while idx != -1:
        if domain[idx + 1 :] in suffixes:
            return True
        idx = domain.find(".", idx + 1)
    return False


@dataclass
class ConversionStats:
    total_files: int = 0
    total_rules_out: int = 0
    dedup_dropped: int = 0
    ipv6_fixed: int = 0
    no_resolve_added: int = 0
    regex_override_hit: int = 0
    regex_override_dropped: int = 0
    regex_auto_wildcard: int = 0
    regex_dropped_unknown: int = 0
    unsupported_dropped: int = 0
    empty_files: list[str] = field(default_factory=list)
    unknown_regexes: Counter[str] = field(default_factory=Counter)
    unknown_regex_files: dict[str, list[str]] = field(default_factory=dict)
    unsupported_rules: Counter[str] = field(default_factory=Counter)
    auto_converted_samples: dict[str, str] = field(default_factory=dict)
    dir_counts: Counter[str] = field(default_factory=Counter)


def convert_file(
    src_file: Path,
    rel_path: str,
    regex_overrides: dict[str, list[str]],
    stats: ConversionStats,
) -> list[str]:
    """转换单个 classical .list 文件，返回去重且 Loon 原生兼容的规则行列表。"""
    raw_lines = src_file.read_text(encoding="utf-8", errors="ignore").splitlines()

    suffixes: set[str] = set()
    exacts: set[str] = set()
    keywords: set[str] = set()
    wildcards: set[str] = set()
    v4_nets: list[str] = []
    v4_seen: set[str] = set()
    v6_nets: list[str] = []
    v6_seen: set[str] = set()
    passthrough: list[str] = []
    passthrough_seen: set[str] = set()

    def add_rule(rule_line: str) -> None:
        parts = [p.strip() for p in rule_line.split(",")]
        if len(parts) < 2:
            return
        rtype = parts[0].upper()
        val = parts[1].strip()
        if not val:
            return

        if rtype == "DOMAIN":
            d = val.lower().rstrip(".")
            if d:
                exacts.add(d)
        elif rtype == "DOMAIN-SUFFIX":
            d = val.lower().rstrip(".")
            if d:
                suffixes.add(d)
        elif rtype == "DOMAIN-KEYWORD":
            kw = val.lower()
            if kw:
                keywords.add(kw)
        elif rtype == "DOMAIN-WILDCARD":
            wc = val.lower().rstrip(".")
            if wc:
                wildcards.add(wc)
        elif rtype in ("IP-CIDR", "IP-CIDR6"):
            try:
                net = ipaddress.ip_network(val, strict=False)
            except ValueError:
                stats.unsupported_dropped += 1
                stats.unsupported_rules[rule_line] += 1
                return
            had_no_resolve = any(p.lower() == "no-resolve" for p in parts[2:])
            if not had_no_resolve:
                stats.no_resolve_added += 1
            cidr_str = str(net)
            if net.version == 6:
                if rtype == "IP-CIDR":
                    stats.ipv6_fixed += 1
                if cidr_str not in v6_seen:
                    v6_seen.add(cidr_str)
                    v6_nets.append(f"IP-CIDR6,{cidr_str},no-resolve")
            else:
                if cidr_str not in v4_seen:
                    v4_seen.add(cidr_str)
                    v4_nets.append(f"IP-CIDR,{cidr_str},no-resolve")
        elif rtype in ("USER-AGENT", "URL-REGEX"):
            norm = f"{rtype},{val}"
            if norm not in passthrough_seen:
                passthrough_seen.add(norm)
                passthrough.append(norm)
        else:
            stats.unsupported_dropped += 1
            stats.unsupported_rules[rule_line] += 1

    raw_domain_count_before = 0
    for raw in raw_lines:
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        parts = [p.strip() for p in s.split(",", 1)]
        if len(parts) < 2:
            stats.unsupported_dropped += 1
            stats.unsupported_rules[s] += 1
            continue
        rtype = parts[0].upper()
        val = parts[1].strip()
        if rtype == "DOMAIN-REGEX":
            key = f"DOMAIN-REGEX,{val}"
            if key in regex_overrides:
                repls = regex_overrides[key]
                if repls:
                    stats.regex_override_hit += 1
                    for r in repls:
                        add_rule(r)
                else:
                    stats.regex_override_dropped += 1
                continue
            converted = try_convert_regex_to_wildcard(val)
            if converted:
                stats.regex_auto_wildcard += 1
                if len(stats.auto_converted_samples) < 50:
                    stats.auto_converted_samples[key] = converted
                add_rule(converted)
            else:
                stats.regex_dropped_unknown += 1
                stats.unknown_regexes[key] += 1
                stats.unknown_regex_files.setdefault(key, [])
                if len(stats.unknown_regex_files[key]) < 5:
                    stats.unknown_regex_files[key].append(rel_path)
            continue

        if rtype in ("DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD", "DOMAIN-WILDCARD"):
            raw_domain_count_before += 1
        add_rule(s)

    # 无损去重：移除已被同文件 DOMAIN-SUFFIX 覆盖的子级后缀与精确域名
    minimal_suffixes = sorted(
        d for d in suffixes if not is_domain_covered_by_suffixes(d, suffixes, allow_self=False)
    )
    minimal_suffix_set = set(minimal_suffixes)
    minimal_exacts = sorted(
        d for d in exacts if not is_domain_covered_by_suffixes(d, minimal_suffix_set, allow_self=True)
    )
    kept_domain_count = len(minimal_suffixes) + len(minimal_exacts) + len(keywords) + len(wildcards)
    if raw_domain_count_before > kept_domain_count:
        stats.dedup_dropped += raw_domain_count_before - kept_domain_count

    out: list[str] = []
    out.extend(f"DOMAIN-SUFFIX,{d}" for d in minimal_suffixes)
    out.extend(f"DOMAIN,{d}" for d in minimal_exacts)
    out.extend(f"DOMAIN-WILDCARD,{w}" for w in sorted(wildcards))
    out.extend(f"DOMAIN-KEYWORD,{k}" for k in sorted(keywords))
    out.extend(passthrough)
    out.extend(v4_nets)
    out.extend(v6_nets)
    return out


def convert_bare_cidr_file(
    src_file: Path,
    stats: ConversionStats,
) -> list[str]:
    """转换上游裸 CIDR 格式文件（例如 asn/AS*.list）为带 no-resolve 的 IP-CIDR / IP-CIDR6 列表。"""
    v4_nets: list[str] = []
    v4_seen: set[str] = set()
    v6_nets: list[str] = []
    v6_seen: set[str] = set()

    for raw in src_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        try:
            net = ipaddress.ip_network(s, strict=False)
        except ValueError:
            stats.unsupported_dropped += 1
            stats.unsupported_rules[s] += 1
            continue
        cidr_str = str(net)
        stats.no_resolve_added += 1
        if net.version == 6:
            stats.ipv6_fixed += 1
            if cidr_str not in v6_seen:
                v6_seen.add(cidr_str)
                v6_nets.append(f"IP-CIDR6,{cidr_str},no-resolve")
        else:
            if cidr_str not in v4_seen:
                v4_seen.add(cidr_str)
                v4_nets.append(f"IP-CIDR,{cidr_str},no-resolve")

    return v4_nets + v6_nets


def render_meta_readme(upstream_sha: str, upstream_date: str, stats: ConversionStats) -> str:
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        "# meta-rules-dat-loon (`meta` 分支)",
        "",
        "本分支由 GitHub Actions 自动同步并清洗自 [MetaCubeX/meta-rules-dat](https://github.com/MetaCubeX/meta-rules-dat/tree/meta) 的 `meta` 分支，输出 **Loon 原生兼容** 的 `.list` 规则集。",
        "",
        "- **目录结构**：读取上游 `classical/` 与 `asn/` 后输出（去掉 `classical/` 层级以缩短引用路径：`geo/geosite/*.list`、`geo/geoip/*.list`、`geo-lite/geosite/*.list`、`geo-lite/geoip/*.list`、`asn/*.list`）。",
        "- **清洗规则**：",
        "  - `DOMAIN-REGEX` → 人工核验映射 / 保守安全自动转为 `DOMAIN-WILDCARD`，无法安全转换的条目剔除并写入 [CONVERSION_REPORT.md](./CONVERSION_REPORT.md)；",
        "  - `geoip` 中的 IPv6 网段由误标的 `IP-CIDR,` 修正为 `IP-CIDR6,`；",
        "  - `asn/*.list` 中的裸 IPv4 / IPv6 CIDR 转换为 `IP-CIDR,` / `IP-CIDR6,`；",
        "  - 所有 `IP-CIDR` / `IP-CIDR6` 统一追加 `,no-resolve`，防止未命中域名规则时触发多余本地 DNS 解析；",
        "  - 同文件内无损去重（剔除已被 `DOMAIN-SUFFIX` 覆盖的冗余 `DOMAIN` 与子级后缀）。",
        "",
        "## 最新同步信息",
        f"- **上游 commit**: `{upstream_sha or 'local'}` ({upstream_date or 'unknown'})",
        f"- **构建时间**: {now_utc}",
        f"- **规则文件总数**: {stats.total_files}",
        f"- **输出规则总行数**: {stats.total_rules_out:,}",
        f"- **修正/转换 IPv6 (`IP-CIDR6`)**: {stats.ipv6_fixed:,}",
        f"- **补齐 `no-resolve`**: {stats.no_resolve_added:,}",
        f"- **去重移除冗余域名规则**: {stats.dedup_dropped:,}",
        f"- **剔除未转换 `DOMAIN-REGEX`**: {stats.regex_dropped_unknown:,}（详见 [CONVERSION_REPORT.md](./CONVERSION_REPORT.md)）",
        "",
        "## 目录文件数",
    ]
    for d in ALL_OUTPUT_DIRS:
        lines.append(f"- `{d}/`: {stats.dir_counts.get(d, 0)} 个 `.list` 文件")
    lines.append("")
    return "\n".join(lines)


def render_report(upstream_sha: str, upstream_date: str, stats: ConversionStats) -> str:
    lines = [
        "# 转换审计报告 (CONVERSION_REPORT)",
        "",
        f"- 上游 commit: `{upstream_sha or 'local'}` ({upstream_date or 'unknown'})",
        f"- 转换文件数: `{stats.total_files}`",
        f"- 输出规则总行数: `{stats.total_rules_out:,}`",
        f"- 修正/转换 IPv6 → `IP-CIDR6`: `{stats.ipv6_fixed:,}`",
        f"- 追加 `no-resolve`: `{stats.no_resolve_added:,}`",
        f"- 去重精简域名规则: `{stats.dedup_dropped:,}`",
        f"- 命中人工映射 `DOMAIN-REGEX`: `{stats.regex_override_hit}`（安全丢弃冗余 `{stats.regex_override_dropped}`）",
        f"- 自动转换为 `DOMAIN-WILDCARD` 的 `DOMAIN-REGEX`: `{stats.regex_auto_wildcard}`",
        f"- 剔除无法安全转换的 `DOMAIN-REGEX`: `{stats.regex_dropped_unknown}`（去重后 `{len(stats.unknown_regexes)}` 种）",
        f"- 剔除其他不兼容规则: `{stats.unsupported_dropped}`",
        f"- 转换后为空的文件数: `{len(stats.empty_files)}`",
        "",
    ]

    if stats.auto_converted_samples:
        lines.append("## 自动转换的 `DOMAIN-REGEX` -> `DOMAIN-WILDCARD` 示例")
        lines.append("")
        for k, v in sorted(stats.auto_converted_samples.items()):
            lines.append(f"- `{k}`  →  `{v}`")
        lines.append("")

    if stats.unknown_regexes:
        lines.append("## 未能安全转换而被剔除的 `DOMAIN-REGEX`")
        lines.append("")
        lines.append("如其中包含关键域名，可补充到 `main` 分支的 `regex_overrides.json`：")
        lines.append("")
        for rx, cnt in stats.unknown_regexes.most_common():
            files = ", ".join(stats.unknown_regex_files.get(rx, []))
            lines.append(f"- `{rx}` (出现 {cnt} 次; 文件示例: {files})")
        lines.append("")

    if stats.unsupported_rules:
        lines.append("## 其他不兼容规则（已剔除）")
        lines.append("")
        for rule, cnt in stats.unsupported_rules.most_common(50):
            lines.append(f"- `{rule}` ({cnt} 次)")
        lines.append("")

    if stats.empty_files:
        lines.append("## 转换后无有效规则的文件")
        lines.append("")
        for f in stats.empty_files[:100]:
            lines.append(f"- `{f}`")
        lines.append("")

    return "\n".join(lines)


def load_regex_overrides(path: Path | None) -> dict[str, list[str]]:
    if path is None or not path.exists():
        return {}
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    exact = data.get("exact") or {}
    return {str(k).strip(): [str(x).strip() for x in v] for k, v in exact.items() if isinstance(v, list)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Convert MetaCubeX/meta-rules-dat (meta) classical lists for Loon")
    parser.add_argument("--src", required=True, help="上游 MetaCubeX/meta-rules-dat (meta) 检出目录")
    parser.add_argument("--dst", required=True, help="Loon 规则输出目录")
    parser.add_argument("--regex-map", default="", help="regex_overrides.json 路径")
    parser.add_argument("--upstream-sha", default="", help="上游 commit SHA")
    parser.add_argument("--upstream-date", default="", help="上游 commit 时间")
    args = parser.parse_args()

    src_root = Path(args.src).resolve()
    dst_root = Path(args.dst).resolve()
    regex_map_path = Path(args.regex_map).resolve() if args.regex_map else None
    regex_overrides = load_regex_overrides(regex_map_path)

    if dst_root.exists():
        shutil.rmtree(dst_root)
    dst_root.mkdir(parents=True, exist_ok=True)

    stats = ConversionStats()
    header_tag = f"# Converted from MetaCubeX/meta-rules-dat@{(args.upstream_sha[:7] if args.upstream_sha else 'meta')} for Loon\n"

    mappings = [
        (src_dir, dst_dir, False) for src_dir, dst_dir in TARGET_CLASSICAL_MAPPINGS
    ] + [
        (src_dir, dst_dir, True) for src_dir, dst_dir in TARGET_BARE_CIDR_MAPPINGS
    ]

    for src_rel_dir, dst_rel_dir, is_bare_cidr in mappings:
        in_dir = src_root / src_rel_dir
        if not in_dir.exists():
            continue
        out_dir = dst_root / dst_rel_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        for src_file in sorted(in_dir.glob("*.list")):
            rel_path = f"{dst_rel_dir}/{src_file.name}"
            if is_bare_cidr:
                converted_lines = convert_bare_cidr_file(src_file, stats)
            else:
                converted_lines = convert_file(src_file, rel_path, regex_overrides, stats)
            stats.total_files += 1
            stats.dir_counts[dst_rel_dir] += 1
            stats.total_rules_out += len(converted_lines)
            out_file = out_dir / src_file.name
            if converted_lines:
                out_file.write_text(header_tag + "\n".join(converted_lines) + "\n", encoding="utf-8", newline="\n")
            else:
                stats.empty_files.append(rel_path)
                out_file.write_text(
                    header_tag + "# No Loon-compatible rules remained after conversion.\n",
                    encoding="utf-8",
                    newline="\n",
                )

    (dst_root / "README.md").write_text(
        render_meta_readme(args.upstream_sha, args.upstream_date, stats),
        encoding="utf-8",
        newline="\n",
    )
    (dst_root / "CONVERSION_REPORT.md").write_text(
        render_report(args.upstream_sha, args.upstream_date, stats),
        encoding="utf-8",
        newline="\n",
    )

    print(
        f"[OK] 转换完成: {stats.total_files} 个文件, {stats.total_rules_out:,} 条规则 | "
        f"IPv6修正 {stats.ipv6_fixed:,} | 补no-resolve {stats.no_resolve_added:,} | "
        f"去重 {stats.dedup_dropped:,} | regex映射 {stats.regex_override_hit} / 冗余丢弃 {stats.regex_override_dropped} / "
        f"自动转通配 {stats.regex_auto_wildcard} / 未知剔除 {stats.regex_dropped_unknown} ({len(stats.unknown_regexes)}种)"
    )


if __name__ == "__main__":
    main()
