#!/usr/bin/env python3
"""DXF Doctor — DXF 图纸质量诊断工具。

基于国家/行业/地方制图标准，对 DXF 文件进行规范性合规检查。
核心功能：多段线闭合检查（按图层配置）、图层命名合规、标注一致性、图纸卫生检查。

依赖: ezdxf>=1.0

用法:
    python dxf_doctor.py <dxf_file> [--preset 控规|修规|施工图|通用]
                                     [--closure-layers "用地边界*,道路红线*"]
                                     [--exempt-layers "道路中心线*"]
                                     [--json]
"""

import sys
import io
import json
import os
import argparse
from pathlib import Path
from collections import Counter
from fnmatch import fnmatch

# Windows GBK 编码修复
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
if sys.stderr.encoding and sys.stderr.encoding.lower() != "utf-8":
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

try:
    import ezdxf
except ImportError:
    print(json.dumps({"error": "ezdxf 未安装，请运行: pip install ezdxf"}, ensure_ascii=False))
    sys.exit(1)


# ============================================================
# 预设配置加载
# ============================================================

def load_presets() -> dict:
    """加载预设配置文件。"""
    presets_path = Path(__file__).parent / "presets.json"
    if presets_path.exists():
        with open(presets_path, "r", encoding="utf-8") as f:
            return json.load(f)
    # 内置默认预设（presets.json 不存在时的兜底）
    return {
        "通用": {
            "standard": "GB/T 18617.1-2002",
            "closure_required_layers": [],
            "closure_exempt_layers": []
        }
    }


def get_preset(name: str, presets: dict) -> dict:
    """获取指定预设，不存在时返回通用预设。"""
    if name in presets:
        return presets[name]
    # 尝试模糊匹配
    for key in presets:
        if name in key or key in name:
            return presets[key]
    return presets.get("通用", {"standard": "", "closure_required_layers": [], "closure_exempt_layers": []})


# ============================================================
# 图层名匹配
# ============================================================

def layer_matches(layer_name: str, patterns: list) -> bool:
    """检查图层名是否匹配任一通配符模式（大小写不敏感）。"""
    name_upper = layer_name.upper()
    for pat in patterns:
        if fnmatch(name_upper, pat.upper()):
            return True
    return False


# ============================================================
# 诊断引擎
# ============================================================

def diagnose(filepath: str, preset_name: str = "通用",
             extra_closure_layers: list = None,
             extra_exempt_layers: list = None) -> dict:
    """对 DXF 文件执行全面诊断，返回结构化报告。"""

    presets = load_presets()
    preset = get_preset(preset_name, presets)

    # 合并闭合配置
    closure_required = list(preset.get("closure_required_layers", []))
    closure_exempt = list(preset.get("closure_exempt_layers", []))
    if extra_closure_layers:
        closure_required.extend(extra_closure_layers)
    if extra_exempt_layers:
        closure_exempt.extend(extra_exempt_layers)

    report = {
        "file": os.path.basename(filepath),
        "file_size_kb": round(os.path.getsize(filepath) / 1024, 1),
        "preset": preset_name,
        "standard": preset.get("standard", ""),
        "summary": {"errors": 0, "warnings": 0, "info": 0},
        "diagnostics": [],
        "stats": {},
    }

    try:
        doc = ezdxf.readfile(filepath)
    except Exception as e:
        report["diagnostics"].append({
            "severity": "error",
            "category": "file",
            "message": f"无法读取文件: {e}",
            "fix_hint": "确认文件为有效的 DXF 格式。如为 DWG 格式，请先在 CAD 中另存为 DXF。"
        })
        report["summary"]["errors"] = 1
        return report

    msp = doc.modelspace()
    entities = list(msp)

    # 基础统计
    entity_counter = Counter(e.dxftype() for e in entities)
    layer_entity_count = Counter(e.dxf.layer for e in entities if hasattr(e.dxf, "layer"))

    report["stats"] = {
        "total_entities": len(entities),
        "total_layers": len(list(doc.layers)),
        "entity_types": dict(entity_counter.most_common(15)),
        "entities_per_layer": dict(layer_entity_count.most_common(20)),
    }

    # ---- 执行各项检查 ----
    _check_closure(report, doc, entities, closure_required, closure_exempt)
    _check_layer_naming(report, doc, preset)
    _check_zero_layer(report, layer_entity_count, len(entities))
    _check_dim_consistency(report, doc, entities, entity_counter)
    _check_text_height(report, doc)
    _check_hygiene(report, doc, entities, entity_counter)

    # 汇总统计
    sev_map = {"error": "errors", "warning": "warnings", "info": "info"}
    for d in report["diagnostics"]:
        key = sev_map.get(d["severity"])
        if key:
            report["summary"][key] += 1

    return report


# ============================================================
# 检查1：多段线闭合
# ============================================================

def _check_closure(report, doc, entities, required_layers, exempt_layers):
    """按图层配置检查多段线闭合状态。"""

    # 收集所有多段线
    polylines = [e for e in entities if e.dxftype() in ("LWPOLYLINE", "POLYLINE")]
    if not polylines:
        report["diagnostics"].append({
            "severity": "info",
            "category": "closure",
            "message": "图中无多段线实体，跳过闭合检查",
            "fix_hint": ""
        })
        return

    unclosed_details = {}  # layer -> list of detail dicts

    # 如果没有配置闭合要求图层，做全局统计（仅提示）
    if not required_layers:
        unclosed = []
        for pl in polylines:
            if not _is_closed(pl):
                unclosed.append(pl)
        if unclosed:
            total = len(polylines)
            ratio = len(unclosed) / total * 100
            report["diagnostics"].append({
                "severity": "info",
                "category": "closure",
                "message": f"全局多段线闭合统计：{len(unclosed)}/{total} 条未闭合（{ratio:.1f}%）",
                "fix_hint": "如需按图层检查闭合，请指定 --closure-layers 参数或使用预设"
            })
        return

    # 按图层分组检查
    for pl in polylines:
        layer = pl.dxf.layer
        # 豁免图层跳过
        if layer_matches(layer, exempt_layers):
            continue
        # 只检查要求闭合的图层
        if not layer_matches(layer, required_layers):
            continue

        if not _is_closed(pl):
            # 收集未闭合多段线的定位信息（不单独报 error，统一在汇总中报）
            start, end = _get_polyline_endpoints(pl)
            handle = pl.dxf.handle if hasattr(pl.dxf, "handle") else "N/A"
            unclosed_details.setdefault(layer, []).append({
                "handle": str(handle),
                "start": [round(start[0], 2), round(start[1], 2)] if start else None,
                "end": [round(end[0], 2), round(end[1], 2)] if end else None,
            })

    # 按图层汇总闭合统计
    layer_stats = {}
    for pl in polylines:
        layer = pl.dxf.layer
        if not layer_matches(layer, required_layers) or layer_matches(layer, exempt_layers):
            continue
        if layer not in layer_stats:
            layer_stats[layer] = {"total": 0, "unclosed": 0}
        layer_stats[layer]["total"] += 1
        if not _is_closed(pl):
            layer_stats[layer]["unclosed"] += 1

    # 如果配置了闭合要求但没有匹配到任何图层，提示用户
    if required_layers and not layer_stats:
        report["diagnostics"].append({
            "severity": "info",
            "category": "closure",
            "message": f"当前预设的闭合要求图层（{', '.join(required_layers[:3])}...）未匹配到实际图层",
            "fix_hint": "图层命名可能与预设不同，建议用 --closure-layers 手动指定需要闭合检查的图层名"
        })

    for layer, stats in layer_stats.items():
        if stats["unclosed"] > 0:
            ratio = stats["unclosed"] / stats["total"] * 100
            diag = {
                "severity": "error",
                "category": "closure",
                "layer": layer,
                "message": f"图层「{layer}」：{stats['unclosed']}/{stats['total']} 条多段线未闭合（{ratio:.1f}%）",
                "fix_hint": f"在 CAD 中使用 QSELECT，选择图层={layer}，类型=多段线，闭合=否，批量选中后用 PEDIT 闭合"
            }
            # 附带前几条未闭合线的定位坐标（最多5条）
            if layer in unclosed_details:
                diag["details"] = unclosed_details[layer][:5]
            report["diagnostics"].append(diag)


def _is_closed(entity) -> bool:
    """检查多段线是否闭合。"""
    if entity.dxftype() == "LWPOLYLINE":
        return bool(entity.dxf.flags & 1)
    elif entity.dxftype() == "POLYLINE":
        return bool(entity.dxf.flags & 1)
    return False


def _get_polyline_endpoints(entity):
    """获取多段线的起点和终点坐标。"""
    try:
        if entity.dxftype() == "LWPOLYLINE":
            points = list(entity.get_points(format="xy"))
            if len(points) >= 2:
                return points[0], points[-1]
        elif entity.dxftype() == "POLYLINE":
            vertices = list(entity.vertices)
            if len(vertices) >= 2:
                start = (vertices[0].dxf.location.x, vertices[0].dxf.location.y)
                end = (vertices[-1].dxf.location.x, vertices[-1].dxf.location.y)
                return start, end
    except Exception:
        pass
    return None, None


# ============================================================
# 检查2：图层命名合规
# ============================================================

def _check_layer_naming(report, doc, preset):
    """检查图层命名是否符合规范。"""
    standard = preset.get("standard", "")
    layers = list(doc.layers)

    # 拼音/无意义命名检测（启发式）
    import re
    pinyin_pattern = re.compile(r'^[a-z]+\d*$', re.IGNORECASE)
    meaningless_names = []
    system_layers = {"0", "DEFPOINTS", "DEFPOINTS-0"}

    for layer in layers:
        name = layer.dxf.name
        if name.upper() in {n.upper() for n in system_layers}:
            continue

        # 检测纯拼音+数字命名（如 biaozhuxian1, tuceng2）
        # 排除常见英文缩写（如 DIM, TEXT, HATCH, WALL）
        common_english = {"DIM", "TEXT", "HATCH", "WALL", "DOOR", "WINDOW",
                          "COLUMN", "BEAM", "SLAB", "GRID", "AXIS", "ROAD",
                          "PIPE", "ELEC", "CENTER", "BORDER", "FRAME", "TITLE",
                          "NOTE", "REF", "TEMP", "ANNO", "VIEWPORT", "SECTION"}
        name_clean = re.sub(r'[\d_\-]', '', name).upper()
        if name_clean and name_clean not in common_english:
            if pinyin_pattern.match(name) and len(name) > 4:
                meaningless_names.append(name)

    if meaningless_names:
        report["diagnostics"].append({
            "severity": "warning",
            "category": "layer_naming",
            "message": f"检测到可能的拼音/无意义图层命名：{', '.join(meaningless_names[:5])}",
            "fix_hint": "建议使用中文或规范英文缩写命名图层，参考 CJJ/T 97 附录 A 或企业制图标准"
        })

    # 检查空图层（有定义无实体）
    entity_layers = set()
    msp = doc.modelspace()
    for e in msp:
        if hasattr(e.dxf, "layer"):
            entity_layers.add(e.dxf.layer)

    empty_layers = []
    for layer in layers:
        name = layer.dxf.name
        if name.upper() in {n.upper() for n in system_layers}:
            continue
        if name not in entity_layers:
            empty_layers.append(name)

    if empty_layers:
        report["diagnostics"].append({
            "severity": "info",
            "category": "layer_naming",
            "message": f"存在 {len(empty_layers)} 个空图层（有定义无实体）：{', '.join(empty_layers[:8])}",
            "fix_hint": "使用 PURGE 命令清理未使用的图层，保持文件整洁"
        })


# ============================================================
# 检查3：0层实体占比
# ============================================================

def _check_zero_layer(report, layer_entity_count, total):
    """检查0层实体占比是否过高。"""
    if total == 0:
        return

    zero_count = layer_entity_count.get("0", 0)
    defpoints_count = layer_entity_count.get("Defpoints", 0)
    problematic = zero_count + defpoints_count
    ratio = problematic / total * 100

    if ratio > 80:
        report["diagnostics"].append({
            "severity": "error",
            "category": "layer_usage",
            "message": f"[CJJ/T 97 附录A] {problematic}/{total} 个实体（{ratio:.1f}%）在 0 层或 Defpoints 层",
            "fix_hint": "0 层应仅作为块插入基准层，Defpoints 层为系统图层。请将实体按功能分配到专用图层。"
        })
    elif ratio > 50:
        report["diagnostics"].append({
            "severity": "warning",
            "category": "layer_usage",
            "message": f"0 层/Defpoints 层实体占比偏高：{problematic}/{total}（{ratio:.1f}%）",
            "fix_hint": "建议按要素类型建立专用图层，将实体从 0 层移出"
        })


# ============================================================
# 检查4：标注样式一致性
# ============================================================

def _check_dim_consistency(report, doc, entities, entity_counter):
    """检查标注样式是否一致。"""
    dim_count = entity_counter.get("DIMENSION", 0)
    if dim_count == 0:
        # 不一定是问题，取决于图纸类型
        return

    # 收集使用的标注样式
    dim_styles_used = Counter()
    for e in entities:
        if e.dxftype() == "DIMENSION":
            style_name = getattr(e.dxf, "dimstyle", "Standard")
            dim_styles_used[style_name] += 1

    if len(dim_styles_used) > 2:
        styles_info = ", ".join(f"{name}({count}个)" for name, count in dim_styles_used.most_common())
        report["diagnostics"].append({
            "severity": "warning",
            "category": "dim_consistency",
            "message": f"使用了 {len(dim_styles_used)} 种标注样式：{styles_info}",
            "fix_hint": "同一图纸应统一使用一种标注样式。用 DIMSTYLE 命令设置默认样式，然后 DIMOVERRIDE 批量更新已有标注"
        })

    # 检查标注箭头类型混用
    arrow_types = set()
    for ds in doc.dimstyles:
        for arrow_attr in ("dimblk", "dimblk1", "dimblk2"):
            arrow = getattr(ds.dxf, arrow_attr, "")
            if arrow:
                arrow_types.add(arrow)

    if len(arrow_types) > 2:
        report["diagnostics"].append({
            "severity": "info",
            "category": "dim_consistency",
            "message": f"标注定义了 {len(arrow_types)} 种箭头类型：{', '.join(arrow_types)}",
            "fix_hint": "建筑图纸推荐统一使用 ArchTick（建筑标记），规划图纸推荐 ClosedFilled（实心箭头）"
        })


# ============================================================
# 检查5：文字高度
# ============================================================

def _check_text_height(report, doc):
    """检查文字高度是否符合最小要求。"""
    # 1. 检查 TextStyle 中固定字高
    for style in doc.styles:
        h = getattr(style.dxf, "height", 0)
        name = style.dxf.name
        if 0 < h < 2.5:
            report["diagnostics"].append({
                "severity": "warning",
                "category": "text_height",
                "message": f"[GB/T 50001 §7.3] 文字样式「{name}」字高 {h}mm，低于最小要求",
                "fix_hint": "汉字字高不应小于 3.5mm，数字/字母不应小于 2.5mm。用 STYLE 命令修改字高"
            })

    # 2. 检查实际 TEXT/MTEXT 实体的字高
    msp = doc.modelspace()
    small_text_count = 0
    total_text_count = 0
    for e in msp:
        if e.dxftype() == "TEXT":
            h = getattr(e.dxf, "height", 0)
            if h > 0:
                total_text_count += 1
                if h < 2.5:
                    small_text_count += 1
        elif e.dxftype() == "MTEXT":
            h = getattr(e.dxf, "char_height", 0)
            if h > 0:
                total_text_count += 1
                if h < 2.5:
                    small_text_count += 1

    if small_text_count > 0 and total_text_count > 0:
        ratio = small_text_count / total_text_count * 100
        report["diagnostics"].append({
            "severity": "warning",
            "category": "text_height",
            "message": f"[GB/T 50001 §7.3] {small_text_count}/{total_text_count} 个文字实体字高低于 2.5mm（{ratio:.0f}%）",
            "fix_hint": "选中小字号文字，用属性面板或 CHPROP 修改字高。汉字不小于 3.5mm，数字不小于 2.5mm"
        })


# ============================================================
# 检查6：图纸卫生
# ============================================================

def _check_hygiene(report, doc, entities, entity_counter):
    """检查图纸卫生问题。"""
    header = doc.header

    # 栅格未关闭
    grid = header.get("$GRIDMODE", 0)
    if grid == 1:
        report["diagnostics"].append({
            "severity": "warning",
            "category": "hygiene",
            "message": "栅格(GRID)处于开启状态",
            "fix_hint": "按 F7 或输入 GRID OFF 关闭栅格，提交图纸前应关闭"
        })

    # 捕捉未关闭
    snap = header.get("$SNAPMODE", 0)
    if snap == 1:
        report["diagnostics"].append({
            "severity": "info",
            "category": "hygiene",
            "message": "捕捉(SNAP)处于开启状态",
            "fix_hint": "按 F9 或输入 SNAP OFF 关闭捕捉模式"
        })

    # 残余辅助点
    point_count = entity_counter.get("POINT", 0)
    pdmode = header.get("$PDMODE", 0)
    if point_count > 0 and pdmode not in (0, 1):
        report["diagnostics"].append({
            "severity": "warning",
            "category": "hygiene",
            "message": f"图中有 {point_count} 个点实体，且点样式(PDMODE={pdmode})可见",
            "fix_hint": "提交前将 PDMODE 设为 0（不可见），或删除不需要的辅助点"
        })

    # 重复块定义检测（名称相似）
    block_names = [b.name for b in doc.blocks if not b.name.startswith("*")]
    if len(block_names) > 1:
        # 简单去重检测：去掉末尾数字后名称相同
        import re
        normalized = {}
        for name in block_names:
            base = re.sub(r'\d+$', '', name).strip("_- ")
            if base:
                normalized.setdefault(base, []).append(name)
        duplicates = {k: v for k, v in normalized.items() if len(v) > 2}
        if duplicates:
            dup_info = "; ".join(f"{k} → {', '.join(v[:4])}" for k, v in list(duplicates.items())[:3])
            report["diagnostics"].append({
                "severity": "info",
                "category": "hygiene",
                "message": f"检测到可能的重复块定义：{dup_info}",
                "fix_hint": "使用 PURGE 命令清理未使用的块定义，或手动合并同名块"
            })

    # 匿名块检测（A$C 开头，通常是复制粘贴产生的）
    anon_blocks = [b.name for b in doc.blocks if b.name.startswith("A$C")]
    if len(anon_blocks) > 3:
        report["diagnostics"].append({
            "severity": "info",
            "category": "hygiene",
            "message": f"存在 {len(anon_blocks)} 个匿名块（A$C 开头），可能是跨软件复制粘贴产生",
            "fix_hint": "尽量在同一 CAD 软件中绘制，避免从中望/CAXA 等软件复制粘贴到 AutoCAD"
        })


# ============================================================
# 输出格式化
# ============================================================

def format_report(report: dict) -> str:
    """将诊断报告格式化为可读文本。"""
    lines = []
    s = report["summary"]
    lines.append(f"DXF Doctor 诊断报告: {report['file']}")
    lines.append(f"文件大小: {report['file_size_kb']} KB | 预设: {report['preset']} | 标准: {report['standard']}")
    lines.append(f"诊断结果: {s['errors']} 错误 / {s['warnings']} 警告 / {s['info']} 提示")
    lines.append("")

    # 统计信息
    stats = report.get("stats", {})
    if stats:
        lines.append(f"实体总数: {stats.get('total_entities', 0)} | 图层数: {stats.get('total_layers', 0)}")
        lines.append("")

    # 按严重等级分组输出
    severity_order = {"error": "错误", "warning": "警告", "info": "提示"}
    for sev, label in severity_order.items():
        items = [d for d in report["diagnostics"] if d["severity"] == sev]
        if items:
            lines.append(f"[{label}]")
            for d in items:
                cat = d.get("category", "")
                layer = d.get("layer", "")
                prefix = f"  [{cat}]" if cat else "  "
                if layer:
                    prefix += f"[{layer}]"
                lines.append(f"{prefix} {d['message']}")
                if d.get("fix_hint"):
                    lines.append(f"    修复: {d['fix_hint']}")
            lines.append("")

    if not report["diagnostics"]:
        lines.append("未发现问题，图纸质量良好。")

    return "\n".join(lines)


# ============================================================
# CLI 入口
# ============================================================

def main():
    parser = argparse.ArgumentParser(description="DXF Doctor — 图纸质量诊断工具")
    parser.add_argument("file", help="DXF 文件路径")
    parser.add_argument("--preset", "-p", default="通用",
                        help="预设名称：控规、修规、施工图、通用（默认）")
    parser.add_argument("--closure-layers", "-cl", default="",
                        help="追加要求闭合检查的图层（逗号分隔，支持通配符）")
    parser.add_argument("--exempt-layers", "-el", default="",
                        help="追加豁免闭合检查的图层（逗号分隔，支持通配符）")
    parser.add_argument("--json", action="store_true",
                        help="输出 JSON 格式（默认为可读文本）")
    args = parser.parse_args()

    filepath = str(Path(args.file).resolve())
    if not os.path.exists(filepath):
        print(f"文件不存在: {filepath}")
        sys.exit(1)

    if not filepath.lower().endswith(".dxf"):
        print("错误: 仅支持 DXF 格式。如为 DWG 文件，请先在 CAD 中另存为 DXF。")
        sys.exit(1)

    extra_closure = [s.strip() for s in args.closure_layers.split(",") if s.strip()] if args.closure_layers else []
    extra_exempt = [s.strip() for s in args.exempt_layers.split(",") if s.strip()] if args.exempt_layers else []

    report = diagnose(filepath, args.preset, extra_closure, extra_exempt)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))


if __name__ == "__main__":
    main()
