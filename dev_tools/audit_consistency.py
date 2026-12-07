#!/usr/bin/env python3
"""单源一致性审计：文档里的默认值、数量、路径、命令必须和代码/资产对得上。

跑法：python3 dev_tools/audit_consistency.py
退出码 0 表示全部一致；1 表示有漂移，逐条打印文件与行号。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "short-video-studio"
sys.path.insert(0, str(SKILL / "scripts"))

def _discover_existing_docs() -> list[Path]:
    candidates = [
        ROOT / "README.md",
        ROOT / "BRIEF.md",
        SKILL / "SKILL.md",
        *sorted((SKILL / "references").glob("*.md")),
    ]
    return [p for p in candidates if p.is_file()]


DOCS = _discover_existing_docs()


def get_existing_docs() -> list[Path]:
    return [p for p in DOCS if p.is_file()]

# 已知会误导 agent/用户的漂移写法：v3→v4 把 style_01 与 style_14 的名字整体互换后留下的旧口径。
BAD_PATTERNS = [
    (r"门店默认[^\n]{0,12}style_14", "把 style_14 当门店默认"),
    (r"style_14[^\n]{0,10}门店默认", "把 style_14 当门店默认"),
    (r"默认旗舰风格谱\s*`?style_14`?", "把 style_14 当门店默认旗舰"),
    (r"\b14\s*号", "用 14 号指代门店默认款"),
    (r"store_bold_yellow[^\n]{0,12}style_14", "把基础字幕轨 store_bold_yellow 与 style_14 混写"),
    (r"23\s*项(白盒|质检|独立)", "沿用已过期的 23 项质检计数"),
    (r"七大执行模式", "沿用已过期的七大模式计数"),
    (r"(随仓)?内置\s*4\s*款[^\n]{0,8}字体", "字体数量写成 4（实际 5 款）"),
]


def load_library() -> dict:
    return json.loads((SKILL / "assets/style_spectrum/style_spectrum_library.json").read_text(encoding="utf-8"))


def load_templates() -> dict:
    return json.loads((SKILL / "assets/subtitle_templates/templates.json").read_text(encoding="utf-8"))["templates"]


def check_bad_patterns(errors: list[str]) -> None:
    for doc in get_existing_docs():
        for i, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for pattern, why in BAD_PATTERNS:
                if re.search(pattern, line):
                    errors.append(f"{doc.relative_to(ROOT)}:{i}: {why} -> {line.strip()[:90]}")


def _load_opuscar_catalog_counts() -> tuple[int | None, int | None]:
    cat_p = SKILL / "assets/opuscar_catalog/styles_index.json"
    if not cat_p.is_file():
        return None, None
    try:
        data = json.loads(cat_p.read_text(encoding="utf-8"))
        styles = data.get("styles") or []
        comps = data.get("builtin_compositors") or []
        return len(styles), len(comps)
    except Exception:
        return None, None


def check_counts(errors: list[str], library: dict, templates: dict) -> None:
    style_count = len(library["styles"])
    template_count = len(templates)
    opuscar_style_count, compositor_count = _load_opuscar_catalog_counts()
    # 只数「随包开源字体」那一层：`assets/fonts/jianying/` 是**按剪映原名**随包的
    # 30 套模版所需字体（另一个来源、另一个用途），把它算进「字体数」会让文档口径失真。
    font_count = len([q for q in (SKILL / "assets/fonts").glob("*")
                      if q.is_file() and q.suffix.lower() in (".ttf", ".otf", ".ttc")])
    archetype_count = len(library.get("archetypes") or [])
    rulebook_count = len(library.get("shared_rulebooks") or {})
    for doc in get_existing_docs():
        for i, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for m in re.finditer(r"(\d+)\s*套([^。\n]{0,12}?)风格", line):
                n = int(m.group(1))
                mid = m.group(2)
                if opuscar_style_count is not None and n == opuscar_style_count and re.search(
                    r"美学|动画|BYOL|契约|索引|画风|风格库", mid
                ):
                    continue
                if compositor_count is not None and n == compositor_count and re.search(
                    r"物理|材质|合成器|内置材质", mid
                ):
                    continue
                if n != style_count:
                    errors.append(f"{doc.relative_to(ROOT)}:{i}: 风格数写 {n}，实际 {style_count}")
            if opuscar_style_count is not None:
                for n in re.findall(r"(\d+)\s*[款套][^。\n]{0,8}?美学契约", line):
                    if int(n) != opuscar_style_count:
                        errors.append(f"{doc.relative_to(ROOT)}:{i}: 美学契约数写 {n}，实际 {opuscar_style_count}")
            if compositor_count is not None:
                for n in re.findall(r"(\d+)\s*套[^。\n]{0,8}?物理材质合成器", line):
                    if int(n) != compositor_count:
                        errors.append(f"{doc.relative_to(ROOT)}:{i}: 物理材质合成器数写 {n}，实际 {compositor_count}")
            for n in re.findall(r"(\d+)\s*套[^。\n]{0,10}字幕模板", line):
                if int(n) != template_count:
                    errors.append(f"{doc.relative_to(ROOT)}:{i}: 字幕模板数写 {n}，实际 {template_count}")
            for n in re.findall(r"(\d+)\s*款[^。\n]{0,12}字体", line):
                if int(n) != font_count:
                    errors.append(f"{doc.relative_to(ROOT)}:{i}: 字体数写 {n}，实际 {font_count}")
            for n in re.findall(r"(\d+)\s*大[^。\n]{0,10}(?:包装|视觉)流派", line):
                if int(n) != archetype_count:
                    errors.append(f"{doc.relative_to(ROOT)}:{i}: 流派数写 {n}，实际 {archetype_count}")
            for n in re.findall(r"(\d+)\s*大[^。\n]{0,10}剪辑规则字典", line):
                if int(n) != rulebook_count:
                    errors.append(f"{doc.relative_to(ROOT)}:{i}: 规则字典数写 {n}，实际 {rulebook_count}")


def check_paths(errors: list[str]) -> None:
    token = re.compile(r"`([^`\n]+)`")
    for doc in get_existing_docs():
        for i, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for raw in token.findall(line):
                path = raw.split(" ")[0].rstrip(".,;:，。；：")
                if not path.startswith(("scripts/", "references/", "assets/", "subskills/")):
                    continue
                if any(ch in path for ch in "<>*{}|") or path.endswith("/"):
                    continue
                if not (SKILL / path).exists():
                    errors.append(f"{doc.relative_to(ROOT)}:{i}: 引用的文件不存在 -> {path}")


def check_cli(errors: list[str]) -> None:
    cmd = re.compile(r"python3?\s+(scripts/[\w_]+\.py)([^\n]*)")
    for doc in get_existing_docs():
        for i, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for match in cmd.finditer(line):
                script, rest = match.group(1), match.group(2)
                target = SKILL / script
                if not target.is_file():
                    errors.append(f"{doc.relative_to(ROOT)}:{i}: 命令里的脚本不存在 -> {script}")
                    continue
                source = target.read_text(encoding="utf-8")
                for flag in set(re.findall(r"(--[a-z][\w-]+)", rest)):
                    if flag not in source:
                        errors.append(f"{doc.relative_to(ROOT)}:{i}: {script} 没有参数 {flag}")


def check_menu(errors: list[str]) -> None:
    from apply_style_spectrum import build_style_menu

    library = load_library()
    for track in ("store", "creator"):
        for has_aroll in (True, False):
            menu = build_style_menu(library, track, has_aroll=has_aroll)
            if not 3 <= len(menu) <= 4:
                errors.append(f"风格点单 {track}/aroll={has_aroll}: 只出 {len(menu)} 款，应为 3~4 款")
            for entry in menu:
                sid = entry["style_id"]
                if entry.get("recommended_track") != track:
                    errors.append(f"风格点单 {track}/{sid}: 轨道不符")
                if not has_aroll and str(entry.get("requires_aroll") or "optional") == "required":
                    errors.append(f"风格点单 {track}/无出镜: 混入必须出镜的 {sid}")


FORBIDDEN_UPSTREAM_DOCS = frozenset({
    "STYLE.MD",
    "DEMO.MD",
    "DIRECTOR.MD",
    "TECHNIQUE.MD",
    "MY-STYLES.MD",
})
_COMPLIANCE_TEXT_EXTS = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".html", ".css", ".json", ".md", ".txt", ".sh", ".ps1", ".bat", ".command",
})
_FORBIDDEN_CREDIT_OPUS_RE = re.compile(r"opus\s*5\.5", re.IGNORECASE)
_FORBIDDEN_CREDIT_LEMO_RE = re.compile(r"lemolab", re.IGNORECASE)
_VENDOR_LICENSE_LINE_RE = re.compile(
    r"(?:SPDX-FileCopyrightText|Copyright\s*\(c\)|Vendored\b|MIT\s+License|SecondFirst\s+Pty\s+Ltd)",
    re.IGNORECASE,
)


def check_hygiene(errors: list[str]) -> None:
    private_mac = "/" + "Users/"
    for path in (SKILL / "scripts").rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if private_mac in text or re.search(r"[A-Z]:\\\\Users", text):
            errors.append(f"{path.relative_to(ROOT)}: 含本机绝对路径")


def check_opuscar_compliance(errors: list[str], skill_root: Path | None = None) -> None:
    """版权与落款合规审计：
    1. 严禁 short-video-studio/ 内存在上游 STYLE.md / DEMO.md / DIRECTOR.md / TECHNIQUE.md 等非 MIT 文档拷贝；
    2. 严禁非 THIRD_PARTY_NOTICES.md / LICENSES/ 的面向用户脚本、模板或资产输出 LemoLab / Opus 5.5 落款；
    3. 严禁合规文档与 vendored/catalog/bridge 文件中泄漏个人绝对路径。
    """
    target_skill = skill_root if skill_root is not None else SKILL
    base_root = ROOT if skill_root is None else target_skill.parent
    private_mac = "/" + "Users/"
    if not target_skill.is_dir():
        return

    for path in sorted(target_skill.rglob("*")):
        if not path.is_file():
            continue
        rel_skill = path.relative_to(target_skill)
        rel_disp = path.relative_to(base_root)
        parts = rel_skill.parts
        if any(p in ("__pycache__", "vendor", ".git") for p in parts):
            continue

        # 1. 严禁拷贝上游非 MIT Markdown 或 Clawd 文件
        uname = path.name.upper()
        if uname in FORBIDDEN_UPSTREAM_DOCS or uname == "CLAWD.JS" or uname.startswith("LICENSEREF-CLAWD"):
            errors.append(f"{rel_disp}: 严禁在仓库中包含上游非 MIT 文档或受限素材 ({path.name})")
            continue

        if path.suffix.lower() not in _COMPLIANCE_TEXT_EXTS:
            continue

        text = path.read_text(encoding="utf-8", errors="ignore")

        # 2. 合规声明与 opuscar 目录零个人绝对路径
        is_opuscar_area = (
            rel_skill == Path("THIRD_PARTY_NOTICES.md")
            or (parts and parts[0] == "LICENSES")
            or (len(parts) >= 2 and parts[0] == "assets" and parts[1].startswith("opuscar_"))
            or (len(parts) >= 2 and parts[0] == "scripts" and parts[1].startswith("opuscar"))
        )
        if is_opuscar_area and (private_mac in text or re.search(r"[A-Z]:\\\\Users", text)):
            errors.append(f"{rel_disp}: 合规/美学文件含本机绝对路径")

        # 3. 严禁非 THIRD_PARTY_NOTICES.md / LICENSES/ 出现 LemoLab / Opus 5.5 片尾落款
        is_notice_or_license = (
            rel_skill == Path("THIRD_PARTY_NOTICES.md")
            or (parts and parts[0] == "LICENSES")
        )
        if is_notice_or_license:
            continue

        is_vendored_code = (
            len(parts) >= 2
            and (
                (parts[0] == "assets" and parts[1] == "opuscar_vendor")
                or (parts[0] == "scripts" and parts[1] == "opuscar_audio" and path.name in ("pluck.py", "sfx.py"))
            )
        )
        for lineno, line in enumerate(text.splitlines(), 1):
            if _FORBIDDEN_CREDIT_OPUS_RE.search(line):
                errors.append(f"{rel_disp}:{lineno}: 禁止在面向用户脚本或模板中输出 Opus 5.5 落款")
                break
            if _FORBIDDEN_CREDIT_LEMO_RE.search(line):
                if is_vendored_code and lineno <= 30 and _VENDOR_LICENSE_LINE_RE.search(line):
                    continue
                errors.append(f"{rel_disp}:{lineno}: 禁止在非 THIRD_PARTY_NOTICES.md/LICENSES 文件中输出 LemoLab 落款")
                break


def main() -> int:
    errors: list[str] = []
    library = load_library()
    templates = load_templates()

    default_id = library.get("default_style_id")
    creator_id = library.get("default_creator_style_id")
    if default_id != "style_01":
        errors.append(f"风格库默认门店款是 {default_id}，文档口径是 style_01")
    if creator_id != "style_11":
        errors.append(f"风格库默认博主款是 {creator_id}，文档口径是 style_11")
    tracks = {s["style_id"]: s.get("recommended_track") for s in library["styles"]}
    if tracks.get(default_id) != "store":
        errors.append(f"默认门店款 {default_id} 的轨道是 {tracks.get(default_id)}")
    if tracks.get(creator_id) != "creator":
        errors.append(f"默认博主款 {creator_id} 的轨道是 {tracks.get(creator_id)}")

    check_bad_patterns(errors)
    check_counts(errors, library, templates)
    check_paths(errors)
    check_cli(errors)
    check_menu(errors)
    check_hygiene(errors)
    check_opuscar_compliance(errors)

    active_docs = get_existing_docs()
    print(f"[audit] 文档 {len(active_docs)} 篇 · 风格 {len(library['styles'])} 套 · 字幕模板 {len(templates)} 套")
    if errors:
        print(f"[audit] FAIL：{len(errors)} 处不一致")
        for e in errors:
            print(" -", e)
        return 1
    print("[audit] PASS：默认值、数量、路径、命令、点单菜单与合规红线全部与单源一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
