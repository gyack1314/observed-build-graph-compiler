"""把发布制品的来源记录渲染成可读到配方行的追溯文本。"""
from __future__ import annotations

import json

from .engine import Store


def render_provenance(store: Store, scope: str, name: str) -> str:
    digest = store.get_ref(scope, name)
    if digest is None:
        raise KeyError(f"没有已发布的制品 {scope}::{name}")
    pub = store.get_release(scope, name)

    lines = []
    lines.append(f"制品 {scope}::{name}")
    lines.append(f"  内容摘要 sha256={pub.get('digest', digest)}")
    lines.append(
        f"  配方 {pub.get('recipe')} (内容哈希 {pub.get('recipe_content_hash', '')[:12]})"
        f"  发布声明行 {pub.get('publish_line')}"
    )
    lines.append(
        f"  运行 {pub.get('run_id')}  站点 {pub.get('site')}  配置指纹 {pub.get('config_fingerprint')}"
    )
    lines.append("  采用的步骤版本与实际观察：")
    for step in pub.get("steps", []):
        lines.append(
            f"    - 行 {step['line']:>3}  {step['artifact']} = {step['op']}"
            f" v{step['op_version']}  [{step['status']}]"
        )
        for fact in step.get("facts", []):
            location = f" <- 配方行 {fact['line']}" if fact.get("line") else ""
            if fact["kind"] == "absent":
                lines.append(f"        负观察 absent: {fact['path']}{location}")
            elif fact["kind"] == "listing":
                lines.append(
                    f"        目录清单 listing: {fact['path']} 摘要={fact['sha256'][:12]}{location}"
                )
            else:
                lines.append(
                    f"        {fact['kind']}: {fact['path']} sha256={str(fact['sha256'])[:12]}{location}"
                )
        for path in step.get("dynamic_paths", []):
            lines.append(f"        动态依赖闭合: {path}")
    for item in pub.get("ignored_changes", []):
        lines.append(f"  忽略变化: {item['path']} —— {item['reason']}")
    return "\n".join(lines)


def render_report(run) -> str:
    """渲染一次场景运行的构建报告。"""
    state = run
    report = state.report
    if report is None:
        return f"运行 {state.run_id}: 尚未 finish"
    lines = [
        f"运行 {state.run_id} (site={state.site}) -> {report.status}",
    ]
    if report.error:
        lines.append(f"  诊断: {report.error}")
    for step in report.steps:
        tag = {
            "reused": "缓存命中",
            "rebuilt": "重新构建",
            "blocked": "阻塞",
            "invalidated": "已失效",
        }.get(step.status, step.status)
        extra = f" 尝试={step.attempts}" if step.attempts else ""
        if step.note:
            extra += f" ({step.note})"
        lines.append(
            f"  行 {step.decl.line:>3} {step.decl.scope}::{step.decl.name}"
            f" {step.decl.op} v{step.action_version} -> {tag}{extra}"
        )
        for fact in step.facts:
            if fact.kind == "absent":
                lines.append(f"      负观察: {fact.path} (行 {fact.line})")
            else:
                lines.append(
                    f"      {fact.kind}: {fact.path} {str(fact.sha256)[:10]} (行 {fact.line})"
                )
    for item in report.boundary_invalidations:
        lines.append(f"  边界失效: {item.get('message', item)}")
    for item in report.ignored_changes:
        lines.append(f"  忽略变化: {item['path']} —— {item['reason']}")
    if report.published:
        lines.append(f"  已发布: {', '.join(report.published)}")
    return "\n".join(lines)
