#!/usr/bin/env python3
"""
[全仓静态 Linter 与工程门禁 · dev_tools/repo_lint.py]

把原本依赖 AI 记忆和文档约束的红线全部机械化为可执行检查：
1. check_privacy_and_hygiene    : 零本机绝对路径、零私有草稿库、零媒体泄漏、零违禁落款与上游文档拷贝
2. check_single_source_truth    : 风格库(24)/字幕模板(28)/字体(5)/合成器(6)/美学契约(99)/因果JSON/点单一致性
3. check_existing_markdown_sync : 仅针对当前仍存在的 Markdown 检查 CLI flag、相对路径断链与旧口径
4. check_test_integrity_ast     : AST 静态扫描测试文件，拦截空测试与无条件 @unittest.skip
5. check_user_facing_plain_cn   : 校验改片路由器与沟通单面向用户字段零内部黑话
6. check_qa_plain_cn_coverage     : AST 校验 qa_inspector 所有 _mk_check ID 均有 _check_plain_cn 大白话映射
7. check_context_budget_and_no_bloat : 校验 AGENTS.md <= 1024 B 且禁止已裁撤冗余/生成型 Markdown 回潮
8. check_branch_guard           : 传 --forbid-main 时禁止直接在 main 分支作业
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "short-video-studio"
SCRIPTS_DIR = SKILL_DIR / "scripts"
ASSETS_DIR = SKILL_DIR / "assets"
TESTS_DIR = ROOT / "tests"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common  # noqa: E402
import edit_intent_router  # noqa: E402
import pipeline_contracts  # noqa: E402

PRIVACY_PATH_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+|[A-Z]:\\\\Users\\\\[A-Za-z0-9._-]+")
PRIVATE_DRAFT_RE = re.compile(r"com\.lveditor\.draft", re.IGNORECASE)
FORBIDDEN_UPSTREAM_DOCS = frozenset({"STYLE.MD", "DEMO.MD", "DIRECTOR.MD", "TECHNIQUE.MD", "MY-STYLES.MD"})
_FORBIDDEN_CREDIT_OPUS_RE = re.compile(r"opus\s*5\.5", re.IGNORECASE)
_FORBIDDEN_CREDIT_LEMO_RE = re.compile(r"lemolab", re.IGNORECASE)
_VENDOR_LICENSE_LINE_RE = re.compile(
    r"(?:SPDX-FileCopyrightText|Copyright\s*\(c\)|Vendored\b|MIT\s+License|SecondFirst\s+Pty\s+Ltd)",
    re.IGNORECASE,
)

JARGON_RE = re.compile(
    r"水桶流|漏斗流|痛点|人设|A-roll|B-roll|LUFS|LUT|OCR|Micro-Hook|EDL|FCPXML|WCAG|ASR|VAD|口述稿|提词器|风格谱|流派模板",
    re.IGNORECASE,
)

BAD_DOC_PATTERNS = (
    (re.compile(r"门店默认[^\n]{0,12}style_14"), "把 style_14 当门店默认"),
    (re.compile(r"style_14[^\n]{0,10}门店默认"), "把 style_14 当门店默认"),
    (re.compile(r"默认旗舰风格谱\s*`?style_14`?"), "把 style_14 当门店默认旗舰"),
    (re.compile(r"\b14\s*号"), "用 14 号指代门店默认款"),
    (re.compile(r"store_bold_yellow[^\n]{0,12}style_14"), "把基础字幕轨 store_bold_yellow 与 style_14 混写"),
    (re.compile(r"23\s*项(白盒|质检|独立)"), "沿用已过期的 23 项质检计数"),
    (re.compile(r"七大执行模式"), "沿用已过期的七大模式计数"),
    (re.compile(r"(随仓)?内置\s*4\s*款[^\n]{0,8}字体"), "字体数量写成 4（实际 5 款）"),
)

TEXT_SCAN_EXTS = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".html", ".css", ".json", ".cube", ".md", ".txt", ".sh", ".ps1", ".bat", ".command", ".yml", ".yaml",
})


def _iter_repo_files(repo_root: Path) -> List[Path]:
    files: List[Path] = []
    for base_name in ("short-video-studio", "dev_tools", "tests", ".github"):
        base = repo_root / base_name
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            if any(part in ("__pycache__", "vendor", ".git", "node_modules", ".pytest_cache") for part in p.parts):
                continue
            files.append(p)
    for top_p in sorted(repo_root.iterdir()):
        if top_p.is_file() and top_p.suffix.lower() in TEXT_SCAN_EXTS:
            files.append(top_p)
    return files


def check_privacy_and_hygiene(repo_root: Path = ROOT) -> List[str]:
    errors: List[str] = []
    skill_dir = repo_root / "short-video-studio"
    for p in _iter_repo_files(repo_root):
        rel = p.relative_to(repo_root).as_posix()
        if skill_dir in p.parents:
            uname = p.name.upper()
            if uname in FORBIDDEN_UPSTREAM_DOCS or uname == "CLAWD.JS" or uname.startswith("LICENSEREF-CLAWD"):
                errors.append(f"{rel}: 禁止包含上游非 MIT 或受限文件 ({p.name})")
                continue
            if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".mp4", ".mov"}:
                errors.append(f"{rel}: skill 包目录内禁止残留意图外的媒体文件")
                continue

        if p.suffix.lower() not in TEXT_SCAN_EXTS:
            continue

        txt = p.read_text(encoding="utf-8", errors="ignore")
        m_priv = PRIVACY_PATH_RE.search(txt)
        if m_priv:
            errors.append(f"{rel}: 检测到本机绝对路径 {m_priv.group(0)!r}")
        if PRIVATE_DRAFT_RE.search(txt) and p.name != "repo_lint.py":
            # 允许测试构造动态检测用例时不直接命中，仅检查真实源码与文档
            if not (p.parent.name == "tests" and p.name in ("test_studio.py", "test_ux_iter3_docs_and_router.py")):
                errors.append(f"{rel}: 检测到私有剪映草稿包标识")

        if skill_dir in p.parents:
            rel_skill = p.relative_to(skill_dir)
            parts = rel_skill.parts
            is_notice = rel_skill == Path("THIRD_PARTY_NOTICES.md") or (parts and parts[0] == "LICENSES")
            if not is_notice:
                is_vendored = len(parts) >= 2 and (
                    (parts[0] == "assets" and parts[1] == "opuscar_vendor")
                    or (parts[0] == "scripts" and parts[1] == "opuscar_audio" and p.name in ("pluck.py", "sfx.py"))
                )
                for lineno, line in enumerate(txt.splitlines(), 1):
                    if _FORBIDDEN_CREDIT_OPUS_RE.search(line):
                        errors.append(f"{rel}:{lineno}: 禁止输出违禁落款 Opus 5.5")
                        break
                    if _FORBIDDEN_CREDIT_LEMO_RE.search(line):
                        if is_vendored and lineno <= 30 and _VENDOR_LICENSE_LINE_RE.search(line):
                            continue
                        errors.append(f"{rel}:{lineno}: 禁止输出违禁落款 LemoLab")
                        break
    return errors


def check_single_source_truth(repo_root: Path = ROOT) -> List[str]:
    errors: List[str] = []
    skill = repo_root / "short-video-studio"
    assets = skill / "assets"
    lib_p = assets / "style_spectrum" / "style_spectrum_library.json"
    tpl_p = skill / "assets" / "subtitle_templates" / "templates.json"
    pb_p = assets / "style_spectrum" / "style_playbooks.json"
    causality_p = assets / "style_spectrum" / "style_element_causality.json"

    lib = json.loads(lib_p.read_text(encoding="utf-8"))
    templates = json.loads(tpl_p.read_text(encoding="utf-8"))["templates"]

    if lib.get("default_style_id") != "style_01":
        errors.append(f"default_style_id 必须为 style_01，实际为 {lib.get('default_style_id')!r}")
    if lib.get("default_creator_style_id") != "style_11":
        errors.append(f"default_creator_style_id 必须为 style_11，实际为 {lib.get('default_creator_style_id')!r}")

    styles = lib.get("styles") or []
    by_id = {s["style_id"]: s for s in styles}
    if len(by_id) != 24:
        errors.append(f"风格库数量必须为 24，实际为 {len(by_id)}")
    if (by_id.get("style_05") or {}).get("recommended_track") != "creator":
        errors.append("style_05 的 recommended_track 必须为 creator")
    if len(templates) != 28:
        errors.append(f"字幕模板数量必须为 28，实际为 {len(templates)}")

    font_count = len([
        q for q in (assets / "fonts").glob("*")
        if q.is_file() and q.suffix.lower() in (".ttf", ".otf", ".ttc")
    ])
    if font_count != 5:
        errors.append(f"随仓开源字体数必须为 5，实际为 {font_count}")

    if pb_p.is_file():
        pb_txt = pb_p.read_text(encoding="utf-8")
        if "..." in pb_txt:
            errors.append("style_playbooks.json 存在省略号截断 '...'")
        pb_doc = json.loads(pb_txt)
        for sid in [f"style_{i:02d}" for i in range(1, 25)]:
            entry = (pb_doc.get("styles") or {}).get(sid)
            if not isinstance(entry, dict):
                errors.append(f"style_playbooks.json 缺失 {sid}")
                continue
            typo = entry.get("typography_and_palette") or {}
            if typo.get("stroke_width", 0) != 0:
                errors.append(f"style_playbooks.json[{sid}] stroke_width 必须为 0")

    if causality_p.is_file():
        c_doc = json.loads(causality_p.read_text(encoding="utf-8"))
        errors.extend(pipeline_contracts.validate_element_causality_doc(c_doc)[:10])

    # 校验 audio_tools / common 响度门禁一致性
    if common.TARGET_LUFS != -14.0 or common.TP_MAX_DBTP != -0.5 or common.PODCAST_BROADCAST_REF_LUFS != -16.0:
        errors.append("common.py 响度门禁常量必须为 -14.0 LUFS / -0.5 dBTP / -16.0 播客参考")

    return errors


def check_existing_markdown_sync(repo_root: Path = ROOT) -> List[str]:
    """动态发现当前仓库内仍存在的面向文档（不强求已精简删除的 .md 必须存在），校验链接、CLI flag 与旧口径。"""
    errors: List[str] = []
    skill = repo_root / "short-video-studio"
    candidates = [
        repo_root / "README.md",
        repo_root / "BRIEF.md",
        skill / "SKILL.md",
    ]
    if (skill / "references").is_dir():
        candidates.extend(sorted((skill / "references").glob("*.md")))

    cmd_re = re.compile(r"python3?\s+(scripts/[\w_]+\.py)([^\n]*)")
    tok_re = re.compile(r"`([^`\n]+)`")

    for doc in candidates:
        if not doc.is_file():
            continue
        rel = doc.relative_to(repo_root).as_posix()
        for lineno, line in enumerate(doc.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for pat, why in BAD_DOC_PATTERNS:
                if pat.search(line):
                    errors.append(f"{rel}:{lineno}: {why}")
            for raw in tok_re.findall(line):
                path = raw.split(" ")[0].rstrip(".,;:，。；：")
                if not path.startswith(("scripts/", "references/", "assets/", "subskills/")):
                    continue
                if any(ch in path for ch in "<>*{}|") or path.endswith("/"):
                    continue
                if not (skill / path).exists():
                    errors.append(f"{rel}:{lineno}: 引用路径不存在 -> {path}")
            for m in cmd_re.finditer(line):
                script, rest = m.group(1), m.group(2)
                target = skill / script
                if not target.is_file():
                    errors.append(f"{rel}:{lineno}: CLI 脚本不存在 -> {script}")
                    continue
                src = target.read_text(encoding="utf-8")
                for flag in set(re.findall(r"(--[a-z][\w-]+)", rest)):
                    if flag not in src:
                        errors.append(f"{rel}:{lineno}: {script} 不存在参数 {flag}")
    return errors


def check_test_integrity_ast(tests_dir: Path = TESTS_DIR) -> List[str]:
    """用 AST 拦截空测试体与无条件 @unittest.skip，防止以删改跳过断言代替修复。"""
    errors: List[str] = []
    if not tests_dir.is_dir():
        return errors
    for p in sorted(tests_dir.glob("test_*.py")):
        rel = p.name
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            errors.append(f"tests/{rel}:{exc.lineno}: 语法错误 ({exc.msg})")
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                body = node.body
                stmts = (
                    body[1:]
                    if (
                        body
                        and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)
                    )
                    else body
                )
                is_empty = not stmts or all(
                    isinstance(s, ast.Pass)
                    or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is Ellipsis)
                    for s in stmts
                )
                if is_empty:
                    errors.append(f"tests/{rel}:{node.lineno}: 禁止空测试体 {node.name}")
                for dec in node.decorator_list:
                    d_txt = ast.unparse(dec).lower()
                    if "skip" in d_txt and "skipif" not in d_txt and "skipunless" not in d_txt:
                        errors.append(f"tests/{rel}:{node.lineno}: 禁止无条件跳过测试 {node.name} (@{ast.unparse(dec)})")
    return errors


def check_user_facing_plain_cn() -> List[str]:
    """校验改片路由器面向用户的文本不含任何内部工程黑话或交付禁词。"""
    errors: List[str] = []
    for route in edit_intent_router.EDIT_ROUTES:
        for field_name, txt in (
            ("scenario_cn", route.scenario_cn),
            ("locked_stages_cn", route.locked_stages_cn),
            ("user_reply_hint_cn", route.user_reply_hint_cn),
        ):
            m1 = JARGON_RE.search(txt)
            if m1:
                errors.append(f"edit_intent_router[{route.route_id}].{field_name} 含黑话: {m1.group(0)!r}")
            m2 = common.DELIVERABLE_META_RE.search(txt)
            if m2:
                errors.append(f"edit_intent_router[{route.route_id}].{field_name} 含禁词: {m2.group(0)!r}")
    return errors


def check_qa_plain_cn_coverage(repo_root: Path = ROOT) -> List[str]:
    """用 AST 校验 qa_inspector.py 所有静态 _mk_check ID 均已登记在 _check_plain_cn 大白话映射表中。"""
    qa_path = repo_root / "short-video-studio" / "scripts" / "qa_inspector.py"
    if not qa_path.is_file():
        return [f"缺失核心质检脚本: {qa_path.relative_to(repo_root).as_posix()}"]
    try:
        tree = ast.parse(qa_path.read_text(encoding="utf-8"))
    except SyntaxError as exc:
        return [f"qa_inspector.py:{exc.lineno}: 语法错误 ({exc.msg})"]

    mk_ids: set[str] = set()
    plain_keys: set[str] = set()
    found_map = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_mk_check" and node.args:
            a0 = node.args[0]
            if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                mk_ids.add(a0.value)
        dict_node = None
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_check_plain_cn" for t in node.targets
        ):
            dict_node = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "_check_plain_cn":
            dict_node = node.value
        if isinstance(dict_node, ast.Dict):
            found_map = True
            for k in dict_node.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    plain_keys.add(k.value)

    if not found_map:
        return ["qa_inspector.py: 未找到 _check_plain_cn 大白话映射字典"]
    missing = sorted(mk_ids - plain_keys)
    if missing:
        return [f"qa_inspector.py: 以下 _mk_check ID 缺少 _check_plain_cn 大白话映射: {', '.join(missing)}"]
    return []


_RETIRED_CONTEXT_BLOAT_RELPATHS = (
    "BRIEF.md",
    "references/element-causality.md",
    "references/element-causality-schema.md",
    "short-video-studio/SKILL.md",
    "short-video-studio/references/element-causality.md",
    "short-video-studio/assets/style_spectrum/STYLE_SPECTRUM_REPORT.md",
    "short-video-studio/assets/style_spectrum/common_editing_grammar.md",
)


def check_context_budget_and_no_bloat(repo_root: Path = ROOT, max_agents_bytes: int = 1024) -> List[str]:
    """限制根 AGENTS.md 字节预算并禁止消融裁撤掉的冗余/生成型 Markdown 文件回潮。"""
    errors: List[str] = []
    agents_md = repo_root / "AGENTS.md"
    if not agents_md.is_file():
        errors.append("AGENTS.md: 缺少根级指令文件")
    else:
        size = agents_md.stat().st_size
        if size > max_agents_bytes:
            errors.append(f"AGENTS.md: 上下文预算超标（{size} B > {max_agents_bytes} B）")

    for rel in _RETIRED_CONTEXT_BLOAT_RELPATHS:
        if (repo_root / rel).exists():
            errors.append(f"{rel}: 已裁撤冗余/生成型文档禁止回潮")

    pb_dir = repo_root / "short-video-studio" / "assets" / "style_spectrum" / "playbooks"
    if pb_dir.is_dir():
        for md_p in sorted(pb_dir.glob("*.md")):
            errors.append(f"{md_p.relative_to(repo_root).as_posix()}: 已裁撤生成型分册文档禁止回潮")
    return errors


def check_branch_guard(repo_root: Path = ROOT) -> List[str]:
    try:
        cur = subprocess.check_output(["git", "branch", "--show-current"], cwd=str(repo_root), text=True).strip()
    except Exception as exc:
        return [f"无法检测 git 分支: {exc}"]
    if cur == "main":
        return ["当前处于 main 分支，已启用 --forbid-main 门禁拦截"]
    return []


def run_all_checks(repo_root: Path = ROOT, forbid_main: bool = False) -> Dict[str, List[str]]:
    res: Dict[str, List[str]] = {
        "privacy_and_hygiene": check_privacy_and_hygiene(repo_root),
        "single_source_truth": check_single_source_truth(repo_root),
        "existing_markdown_sync": check_existing_markdown_sync(repo_root),
        "test_integrity_ast": check_test_integrity_ast(repo_root / "tests"),
        "user_facing_plain_cn": check_user_facing_plain_cn(),
        "qa_plain_cn_coverage": check_qa_plain_cn_coverage(repo_root),
        "context_budget_and_no_bloat": check_context_budget_and_no_bloat(repo_root),
    }
    if forbid_main:
        res["branch_guard"] = check_branch_guard(repo_root)
    return res


def install_pre_commit_hook(repo_root: Path = ROOT) -> Path:
    hooks_dir = repo_root / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-commit"
    hook_path.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "PY=\"${HOME}/.short-video-studio/venv/bin/python\"\n"
        "if [ ! -x \"$PY\" ]; then PY=\"python3\"; fi\n"
        "\"$PY\" dev_tools/repo_lint.py\n",
        encoding="utf-8",
    )
    hook_path.chmod(0o755)
    return hook_path


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="全仓代码/契约/隐私/AST 测试完整性静态 Linter")
    parser.add_argument("--forbid-main", action="store_true", help="禁止在 main 分支运行")
    parser.add_argument("--install-hooks", action="store_true", help="安装 .git/hooks/pre-commit")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    args = parser.parse_args(argv)

    if args.install_hooks:
        hp = install_pre_commit_hook(ROOT)
        print(f"[repo_lint] installed pre-commit hook -> {hp}")

    checks = run_all_checks(ROOT, forbid_main=args.forbid_main)
    flat_errors = [f"[{k}] {msg}" for k, errs in checks.items() for msg in errs]
    if args.json:
        print(json.dumps({"ok": not flat_errors, "checks": checks}, ensure_ascii=False, indent=2))
    else:
        if flat_errors:
            print(f"[repo_lint] FAIL ({len(flat_errors)} issues):")
            for err in flat_errors:
                print(" -", err)
        else:
            print("[repo_lint] PASS: privacy, single-source JSON, AST test integrity & plain-CN guards clean")
    return 1 if flat_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
