#!/usr/bin/env python3
"""
[阶段 1：一手原始材料接入与口语去 AI 味剧本检查器]
拒绝二手模板填空，直接从一手原始材料抽取客户真实语言与物证：
1. 原始评论区 / 微信客服导出 / 收银台高频提问文本 -> 提取客户原话顾虑动词、高频追问与真实痛点词组。
2. 原始不可伪造物证目录 (发票/原料/对比照/检测单) -> 建立物证资产索引。
3. 剧本「口语化 + 留存节拍 + 实证锚点」静态检查器：
   - 单句有效字数 > 16 字预警（一口气断句红线）
   - 拦截书面语/AI陈词滥调（赋能/综上所述/不仅如此/痛点/打造/90%的人/别再无效努力 等）
   - 检验首句物理锚点、每 6–8 秒模式中断 (Micro-Hook) 与连续平铺缺乏数字/实物证据警告
输出：pipeline/00_raw_intel.json 与 pipeline/00_script_lint.md
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import re
import sys
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from common import http_request_bytes, read_json, sha256_file, write_json

try:
    import vision_backend  # type: ignore
except Exception:
    vision_backend = None  # type: ignore

PAIN_TRIGGERS = [
    "怕", "坑", "贵", "假", "拼接", "预制", "冻肉", "冷冻", "添加剂", "多久",
    "地址", "在哪", "价格", "多少钱", "真假", "靠谱", "退", "包退", "售后", "翻车",
    "后悔", "智商税", "踩雷", "踩坑", "新鲜", "坏了", "偷工", "减料", "套路", "隐形",
    "质保", "保修", "教程", "零基础", "平替", "避坑", "虚标", "溢价", "对比", "实测",
    "原厂", "收费",
]

AI_CLICHE_BLACKLIST = [
    "综上所述", "赋能", "抓手", "不仅如此", "与此同时", "痛点", "打造",
    "90%的人", "别再无效努力", "让我们一起", "众所周知", "总而言之",
    "接下来让我们", "不容错过", "深度剖析", "闭环思维", "干货满满",
]

MICRO_HOOK_CUES = (
    "但是", "其实", "结果", "没想到", "记住", "关键", "你看", "看我", "真相",
    "为什么", "千万别", "反而", "到底", "?", "？", "!", "！",
)

PROOF_KEYWORDS = {
    "发票": "财务/进货凭证",
    "进货": "进货单据",
    "账单": "成本账单",
    "对比": "前后对比",
    "原料": "原材料实拍",
    "后厨": "制作环境",
    "检测": "检验/检测报告",
    "检疫": "检验/检测报告",
    "聊天": "真实客户反馈",
    "订单": "真实成交单据",
}

IMAGE_PROOF_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
TEXT_PROOF_EXTS = {".txt", ".json", ".csv", ".md"}
PROOF_SCAN_EXTS = IMAGE_PROOF_EXTS | TEXT_PROOF_EXTS | {".mp4", ".mov", ".pdf", ".xlsx"}
_PROOF_CACHE_JSON_NAMES = {
    "proof_ocr_cache.json",
    "ocr_cache.json",
    "_ocr_cache.json",
    "proof_cache.json",
    "extracted_cache.json",
}

_DATE_FULL_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?")
_DATE_MD_RE = re.compile(r"(?<!\d)\d{1,2}月\d{1,2}日")
_PRICE_PREFIX_RE = re.compile(
    r"(?:[¥￥]|RMB\s*|人民币\s*)\d+(?:,\d{3})*(?:\.\d{1,2})?"
    r"(?:\s*/\s*(?:公斤|斤|个|份|杯|盒|件|套|次|小时|天|月|年|平米|平|㎡))?"
)
_NUM_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9])\d+(?:,\d{3})*(?:\.\d+)?\s*"
    r"(?:[%％]|(?:元|块|块钱)\s*/\s*(?:公斤|斤|个|份|杯|盒|件|套|次|小时|天|月|年|平米|平|㎡)|"
    r"块钱|万元|千元|亿元|元|块|倍|折|成|公斤|kg|KG|斤|克|mg|g|毫升|ml|mL|升|L|"
    r"小时|分钟|秒|天|周|个月|年|平方米|平米|平|㎡|厘米|毫米|公里|km|cm|mm|米|℃|度|"
    r"张|份|盒|件|套|位|人|家|次|单|桌|间|项|款|包|瓶|袋|支)"
)
_KV_NUM_RE = re.compile(
    r"(?:单价|总价|合计|实付|金额|价格|售价|成本|进价|报价|费用|均价|原价|现价|毛利|好评率|合格率|含肉量|甲醛|净重|重量|数量)"
    r"\s*[:：]\s*(\d+(?:,\d{3})*(?:\.\d+)?)"
)
_FACT_SIGNAL_KEYWORDS = (
    "合格", "未检出", "阴性", "零添加", "无添加", "防腐剂", "现切", "现做", "现炒",
    "当天", "清晨", "原厂", "防伪", "质保", "保修", "包退", "明码", "实测", "对比",
    "单价", "合计", "总价", "进货", "检测", "检疫", "报告", "发票", "批次", "产地",
    "配料", "成分", "免费", "赔付", "好评", "复购", "标准", "实付", "成本",
)

_OBJECTION_CLUSTERS: Tuple[Dict[str, Any], ...] = (
    {
        "key": "price_cost",
        "triggers": ("贵", "多少钱", "价格", "收费", "隐形", "套路", "溢价", "智商税", "平替", "加价", "成本", "划算"),
        "fear": "担心价格虚高、有隐形加价或花冤枉钱",
        "evidence_cues": (
            "元", "块", "¥", "￥", "单价", "合计", "总价", "实付", "成本", "进价",
            "报价", "费用", "明码", "发票", "账单", "进货", "折", "省", "免费",
        ),
        "hint_store": "把进货单、账单或价目表摊在桌上近景拍清，逐行对着镜头算清真实成本和售价",
        "hint_creator": "桌面俯拍真实账单或比价明细，逐项圈出实际花费和差价",
    },
    {
        "key": "freshness_material",
        "triggers": ("冻肉", "冷冻", "预制", "拼接", "添加剂", "新鲜", "原料", "防腐剂", "现切", "现做", "隔夜"),
        "fear": "担心买到不新鲜、冷冻预制或偷换原料的东西",
        "evidence_cues": (
            "鲜", "现切", "现炒", "现做", "当天", "清晨", "零添加", "无添加", "防腐剂",
            "冷鲜", "原料", "配料", "产地", "屠宰", "检疫", "保质", "日期", "斤", "克",
        ),
        "hint_store": "清晨开箱验货或操作台近景特写，把当日单据日期、配料表和实物细节同框拍清",
        "hint_creator": "桌面近距离对比展示原料、配料表与实物细节，边摸边拆讲清差别",
    },
    {
        "key": "quality_auth",
        "triggers": ("真假", "假", "原厂", "偷工", "减料", "虚标", "材质", "质量", "检测", "合格", "安全", "甲醛"),
        "fear": "担心以次充好、参数虚标或买到次品假货",
        "evidence_cues": (
            "检测", "检验", "检疫", "合格", "未检出", "报告", "原厂", "防伪", "实测",
            "材质", "成分", "标准", "甲醛", "纯度", "克重", "%", "％", "批次",
        ),
        "hint_store": "把检测报告结论页、防伪标识和拆开的实物摆在一起拍特写对照",
        "hint_creator": "把检测数据页、实测工具读数和实物细节同框拍特写对照",
    },
    {
        "key": "after_sales_trust",
        "triggers": ("靠谱", "退", "包退", "售后", "翻车", "后悔", "踩雷", "踩坑", "坏了", "质保", "保修", "避坑"),
        "fear": "担心买完翻车没保障、出问题找不到人处理",
        "evidence_cues": (
            "质保", "保修", "包退", "退款", "售后", "赔付", "承诺", "合同",
            "好评", "回头", "复购", "理赔", "保单", "免费", "年", "天",
        ),
        "hint_store": "把售后兜底条款、旧件复检记录或真实老客聊天反馈摆上桌当面念清",
        "hint_creator": "把长期使用后的实物现状或真实反馈截图直接摆在画面里逐条核对",
    },
    {
        "key": "process_access",
        "triggers": ("地址", "在哪", "多久", "教程", "零基础", "对比", "实测", "怎么", "排队", "停车"),
        "fear": "担心过程麻烦、白跑一趟或实际效果跟说的不一样",
        "evidence_cues": (
            "小时", "分钟", "天数", "步", "步骤", "地址", "停车", "车位", "营业",
            "实测", "对比", "之前", "之后", "预约", "公里",
        ),
        "hint_store": "实拍现场环境、计时过程或完整操作步骤，让观众一眼看到真实耗时与结果",
        "hint_creator": "桌面实拍完整操作步骤与计时对比，把前后变化放进同一画面",
    },
)

_OBJ_STOP_TOKENS = frozenset({
    "你们", "我们", "大家", "这个", "那个", "什么", "怎么", "为什么", "是不是", "有没有",
    "能不能", "会不会", "到底", "请问", "一下", "真的", "还是", "觉得", "可以", "应该",
    "东西", "地方", "时候", "问题", "老板", "家里", "一般", "非常", "特别",
})

_PLAIN_CN_DISPLAY_MAP: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_])OCR(?![A-Za-z0-9_])", re.IGNORECASE), "图片文字识别"),
    (re.compile(r"(?<![A-Za-z0-9_])A-?roll(?![A-Za-z0-9_])", re.IGNORECASE), "真人出镜"),
    (re.compile(r"(?<![A-Za-z0-9_])B-?roll(?![A-Za-z0-9_])", re.IGNORECASE), "特写实拍"),
    (re.compile(r"(?<![A-Za-z0-9_])style[_-]?\d+(?![A-Za-z0-9_])", re.IGNORECASE), "所选画面款式"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:LUFS|LUT|J-cut|L-cut|Room\s*Tone|Micro-Hook)(?![A-Za-z0-9_])", re.IGNORECASE), "剪辑细节"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:5A|A[1-5])(?![A-Za-z0-9_])", re.IGNORECASE), "对应阶段"),
    (re.compile(r"水桶流|漏斗流"), "发片节奏"),
    (re.compile(r"人设"), "个人风格"),
    (re.compile(r"爆点前置"), "开头先亮重点"),
    (re.compile(r"钩子"), "开头抓人点"),
    (re.compile(r"完播率"), "看完比例"),
)


def _sanitize_plain_cn_display(text: str) -> str:
    """将用户可读摘要中偶发的内部方法论黑话转为大白话，不改动底层原始数据。"""
    out = str(text or "")
    for pat, repl in _PLAIN_CN_DISPLAY_MAP:
        out = pat.sub(repl, out)
    return out


def _is_proof_cache_file(fp: Path) -> bool:
    low = fp.name.lower()
    if low in _PROOF_CACHE_JSON_NAMES:
        return True
    if low.endswith((".ocr.json", ".ocr.txt", ".extracted.json", ".extracted.txt")):
        return True
    if re.search(r"\.(?:jpg|jpeg|png|webp|pdf)\.(?:txt|json)$", low):
        return True
    return False


def _coerce_cached_text(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        for key in ("full_text", "extracted_text", "ocr_text", "text", "content"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for key in ("texts", "lines"):
            seq = raw.get(key)
            if isinstance(seq, list):
                parts: List[str] = []
                for item in seq:
                    if isinstance(item, str) and item.strip():
                        parts.append(item.strip())
                    elif isinstance(item, dict):
                        t = str(item.get("text") or item.get("content") or "").strip()
                        if t:
                            parts.append(t)
                if parts:
                    return "\n".join(parts)
    if isinstance(raw, list):
        parts = []
        for item in raw:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                t = str(item.get("text") or item.get("content") or "").strip()
                if t:
                    parts.append(t)
        if parts:
            return "\n".join(parts)
    return ""


def _load_sidecar_preextracted_text(
    file_path: Path,
    *,
    max_text_bytes: int = 32768,
    preextracted_cache: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """读取内存预提取缓存、同目录同名 sidecar 或目录级 OCR 缓存。"""
    lookup_keys = (file_path.name, file_path.stem, str(file_path))

    def _lookup_mapping(mapping: Any) -> str:
        if not isinstance(mapping, dict):
            return ""
        containers = [mapping]
        for subk in ("files", "items", "assets"):
            sub = mapping.get(subk)
            if isinstance(sub, dict):
                containers.append(sub)
        for box in containers:
            for k in lookup_keys:
                if k in box:
                    txt = _coerce_cached_text(box[k])
                    if txt:
                        return txt
        return ""

    if preextracted_cache:
        hit = _lookup_mapping(preextracted_cache)
        if hit:
            return hit, "preextracted_cache"

    sidecars = (
        file_path.with_name(f"{file_path.name}.json"),
        file_path.with_name(f"{file_path.name}.txt"),
        file_path.with_name(f"{file_path.stem}.ocr.json"),
        file_path.with_name(f"{file_path.stem}.ocr.txt"),
        file_path.with_name(f"{file_path.stem}.extracted.json"),
        file_path.with_name(f"{file_path.stem}.extracted.txt"),
    )
    for sc in sidecars:
        if not sc.is_file():
            continue
        try:
            raw_s = sc.read_bytes()[:max_text_bytes].decode("utf-8-sig", errors="replace").strip()
            if not raw_s:
                continue
            if sc.suffix.lower() == ".json":
                txt = _coerce_cached_text(json.loads(raw_s))
            else:
                txt = raw_s
            if txt:
                return txt, "preextracted_cache"
        except Exception:
            continue

    parent = file_path.parent
    for cache_name in sorted(_PROOF_CACHE_JSON_NAMES):
        cp = parent / cache_name
        if not cp.is_file():
            continue
        try:
            doc = json.loads(cp.read_bytes()[: max_text_bytes * 4].decode("utf-8-sig", errors="replace"))
            hit = _lookup_mapping(doc)
            if hit:
                return hit, "preextracted_cache"
        except Exception:
            continue
    return "", ""


def _call_vlm_proof_extract(
    image_path: Path,
    *,
    endpoint: str,
    model: str,
    api_key: str = "",
) -> Tuple[str, str]:
    """可选外部 OpenAI 兼容视觉接口，仅在显式配置 SVS_VLM_ENDPOINT 时调用。"""
    if not endpoint or not image_path.is_file():
        return "", "not_configured"
    ext = image_path.suffix.lower()
    mime = {".png": "image/png", ".webp": "image/webp"}.get(ext, "image/jpeg")
    try:
        b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
    except Exception as exc:
        return "", f"read_error:{type(exc).__name__}"

    body = json.dumps({
        "model": model or "qwen2.5vl:7b",
        "messages": [{
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "请逐行如实抄录图片里清晰可见的文字、价格数字、比率、日期和关键结论，"
                        "看不清的跳过，严禁猜测或编造。"
                    ),
                },
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ],
        }],
        "temperature": 0.1,
        "max_tokens": 400,
    }).encode("utf-8")
    url = endpoint.rstrip("/") + "/chat/completions"
    req_headers: Dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        req_headers["Authorization"] = f"Bearer {api_key}"
    try:
        raw_bytes = http_request_bytes(url, data=body, headers=req_headers, method="POST", timeout=30)
        doc = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        msg = (doc.get("choices") or [{}])[0].get("message") or {}
        txt = str(msg.get("content") or "").strip()
        return (txt, "ok") if txt else ("", "empty")
    except Exception as exc:
        return "", f"failed:{type(exc).__name__}"


def _flatten_json_proof_lines(obj: Any, prefix: str = "", out: Optional[List[str]] = None) -> List[str]:
    if out is None:
        out = []
    if len(out) >= 120:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k).strip()
            if ks.lower() in ("sha256", "path", "source_path", "source_sha256", "base64"):
                continue
            if isinstance(v, (str, int, float, bool)):
                vs = str(v).strip()
                if vs:
                    out.append(f"{ks}：{vs}" if ks else vs)
            elif isinstance(v, (dict, list)):
                _flatten_json_proof_lines(v, prefix=ks, out=out)
    elif isinstance(obj, list):
        for item in obj:
            if len(out) >= 120:
                break
            if isinstance(item, dict):
                pairs = []
                for k, v in item.items():
                    if isinstance(v, (str, int, float, bool)) and str(v).strip():
                        if str(k).lower() not in ("id", "sha256", "path"):
                            pairs.append(f"{k}：{str(v).strip()}")
                if pairs:
                    out.append("，".join(pairs))
                else:
                    _flatten_json_proof_lines(item, prefix=prefix, out=out)
            elif isinstance(item, (str, int, float)) and str(item).strip():
                val = str(item).strip()
                out.append(f"{prefix}：{val}" if prefix else val)
    elif isinstance(obj, (str, int, float)) and str(obj).strip():
        out.append(str(obj).strip())
    return out


def _read_text_proof_lines(file_path: Path, max_text_bytes: int = 32768) -> Tuple[str, List[str]]:
    with file_path.open("rb") as fh:
        raw_bytes = fh.read(max(256, int(max_text_bytes)))
    raw_text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not raw_text:
        return "", []
    ext = file_path.suffix.lower()
    if ext == ".json":
        try:
            doc = json.loads(raw_text)
            lines = _flatten_json_proof_lines(doc)
            if lines:
                return "\n".join(lines), lines
        except Exception:
            pass
    elif ext == ".csv":
        try:
            rows = [
                [c.strip() for c in r]
                for r in csv.reader(raw_text.splitlines())
                if any(c.strip() for c in r)
            ]
            if rows:
                header = rows[0]
                looks_like_header = (
                    len(rows) >= 2
                    and any(re.search(r"[\u4e00-\u9fffA-Za-z]", c) for c in header)
                    and not all(re.fullmatch(r"[\d.,%¥￥]+", c) for c in header if c)
                )
                lines: List[str] = []
                if looks_like_header:
                    for row in rows[1:]:
                        pairs = [
                            f"{header[i]}：{row[i]}"
                            for i in range(min(len(header), len(row)))
                            if header[i] and row[i]
                        ]
                        if pairs:
                            lines.append("，".join(pairs))
                else:
                    lines = [" | ".join(c for c in r if c) for r in rows]
                if lines:
                    return "\n".join(lines), lines
        except Exception:
            pass
    cleaned_lines: List[str] = []
    for ln in raw_text.splitlines():
        s = re.sub(r"^\s*(?:#{1,6}\s*|[-*•>]\s*)", "", ln).strip()
        if not s or re.fullmatch(r"[-=|:_\s]{3,}", s):
            continue
        if "|" in s and s.count("|") >= 2:
            cells = [c.strip() for c in s.strip("|").split("|") if c.strip()]
            if cells and not all(re.fullmatch(r"[:\-]+", c) for c in cells):
                s = "，".join(cells)
            else:
                continue
        cleaned_lines.append(s)
    return "\n".join(cleaned_lines), cleaned_lines


def _extract_numbers_dates_facts(
    text: str,
    structured_lines: Optional[List[str]] = None,
) -> Tuple[List[str], List[str], List[str]]:
    """从提取文本中抽取真实价格/比率/数量数字、日期与可核验事实陈述。"""
    src = str(text or "").strip()
    if not src:
        return [], [], []

    dates: List[str] = []
    full_date_spans: List[Tuple[int, int]] = []
    for m in _DATE_FULL_RE.finditer(src):
        tok = m.group(0).strip()
        full_date_spans.append(m.span())
        if tok not in dates:
            dates.append(tok)
    for m in _DATE_MD_RE.finditer(src):
        if any(a <= m.start() and m.end() <= b for a, b in full_date_spans):
            continue
        tok = m.group(0).strip()
        if tok not in dates:
            dates.append(tok)

    # 屏蔽完整日期区间，避免将 2026年 误拆成独立数量数字
    masked_chars = list(src)
    for a, b in full_date_spans:
        for idx in range(a, b):
            masked_chars[idx] = " "
    masked = "".join(masked_chars)

    found_spans: List[Tuple[int, int, str]] = []
    for pat in (_PRICE_PREFIX_RE, _NUM_UNIT_RE):
        for m in pat.finditer(masked):
            s0, s1 = m.span()
            if any(not (s1 <= a or s0 >= b) for a, b, _ in found_spans):
                continue
            tok = re.sub(r"\s+", "", m.group(0))
            if tok:
                found_spans.append((s0, s1, tok))
    for m in _KV_NUM_RE.finditer(masked):
        s0, s1 = m.span(1)
        if any(not (s1 <= a or s0 >= b) for a, b, _ in found_spans):
            continue
        tok = re.sub(r"\s+", "", m.group(0))
        if tok:
            found_spans.append((m.start(), m.end(), tok))

    found_spans.sort(key=lambda x: x[0])
    numbers: List[str] = []
    for _, _, tok in found_spans:
        if tok not in numbers:
            numbers.append(tok)

    raw_lines = list(structured_lines) if structured_lines else src.splitlines()
    cand_clauses: List[str] = []
    for ln in raw_lines:
        clean = re.sub(r"\s+", " ", str(ln or "")).strip()
        if not clean:
            continue
        if len(clean) > 90:
            for sub in re.split(r"[。；;]+", clean):
                sub = sub.strip()
                if sub:
                    cand_clauses.append(sub)
        else:
            cand_clauses.append(clean)

    facts: List[str] = []
    for clause in cand_clauses:
        eff = re.sub(r"[\s，。！？、；：“”‘’（）().,!?;:|_\-]+", "", clause)
        if len(eff) < 4:
            continue
        has_num = any(n in re.sub(r"\s+", "", clause) for n in numbers)
        has_date = any(d in clause for d in dates)
        has_kw = any(kw in clause for kw in _FACT_SIGNAL_KEYWORDS)
        has_kv = bool(re.search(r"[\u4e00-\u9fffA-Za-z]{2,}\s*[:：]\s*\S+", clause))
        if has_num or has_date or has_kw or has_kv:
            item = clause[:80].strip()
            if item and item not in facts:
                facts.append(item)
            if len(facts) >= 20:
                break
    return numbers, dates, facts


def extract_proof_asset_content(
    file_path: Union[Path, str],
    *,
    max_text_bytes: int = 32768,
    preextracted_cache: Optional[Dict[str, Any]] = None,
    vlm_endpoint: Optional[str] = None,
    vlm_model: Optional[str] = None,
    vlm_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """多模态一手物证内容解析器（绝不只靠文件名瞎猜，OCR 不可用时诚实标 unavailable）。"""
    p = Path(file_path)
    if not p.is_file():
        return {
            "extracted_text": "",
            "extracted_numbers": [],
            "extracted_dates": [],
            "extracted_facts": [],
            "extraction_source": "missing",
            "ocr_status": "error",
            "vlm_status": "skipped",
            "diagnostic": f"file not found: {p.name}",
        }

    ext = p.suffix.lower()
    if ext in TEXT_PROOF_EXTS:
        extracted_text, structured_lines = _read_text_proof_lines(p, max_text_bytes=max_text_bytes)
        nums, dates, facts = _extract_numbers_dates_facts(extracted_text, structured_lines=structured_lines)
        return {
            "extracted_text": extracted_text,
            "extracted_numbers": nums,
            "extracted_dates": dates,
            "extracted_facts": facts,
            "extraction_source": f"text_read:{ext.lstrip('.')}",
            "ocr_status": "not_applicable",
            "vlm_status": "skipped",
            "diagnostic": "",
        }

    # 1) 优先查同目录预提取文本/JSON 缓存（支持图片与 PDF 等文件）
    cached_text, cached_src = _load_sidecar_preextracted_text(
        p,
        max_text_bytes=max_text_bytes,
        preextracted_cache=preextracted_cache,
    )
    if cached_text:
        nums, dates, facts = _extract_numbers_dates_facts(cached_text)
        return {
            "extracted_text": cached_text,
            "extracted_numbers": nums,
            "extracted_dates": dates,
            "extracted_facts": facts,
            "extraction_source": cached_src,
            "ocr_status": "cached",
            "vlm_status": "skipped",
            "diagnostic": "",
        }

    if ext in IMAGE_PROOF_EXTS:
        ocr_status = "unavailable"
        ocr_backend = ""
        ocr_diag = ""
        ocr_text = ""

        if vision_backend is not None and hasattr(vision_backend, "run_ocr"):
            try:
                ocr_res = vision_backend.run_ocr(p)
                if isinstance(ocr_res, dict):
                    ocr_backend = str(ocr_res.get("backend") or "").strip()
                    ocr_diag = str(ocr_res.get("diagnostic") or "").strip()
                    if ocr_res.get("ok"):
                        ocr_status = "ok"
                        ocr_text = str(ocr_res.get("full_text") or "").strip()
                        if not ocr_text and isinstance(ocr_res.get("texts"), list):
                            ocr_text = "\n".join(
                                str(t.get("text") or "").strip()
                                for t in ocr_res["texts"]
                                if isinstance(t, dict) and str(t.get("text") or "").strip()
                            )
                    else:
                        raw_st = str(ocr_res.get("status") or "unavailable").strip().lower()
                        ocr_status = raw_st if raw_st in ("unavailable", "error") else "unavailable"
            except Exception as exc:
                ocr_status = "unavailable"
                ocr_diag = f"run_ocr exception: {type(exc).__name__}"
        else:
            ocr_diag = "vision_backend module unavailable"

        if ocr_text:
            nums, dates, facts = _extract_numbers_dates_facts(ocr_text)
            src_tag = f"vision_ocr:{ocr_backend}" if ocr_backend else "vision_ocr"
            return {
                "extracted_text": ocr_text,
                "extracted_numbers": nums,
                "extracted_dates": dates,
                "extracted_facts": facts,
                "extraction_source": src_tag,
                "ocr_status": ocr_status,
                "vlm_status": "skipped",
                "diagnostic": ocr_diag,
            }

        # 2) OCR 无文本或不可用时，若显式配置 SVS_VLM_ENDPOINT 则尝试视觉模型抄录
        eff_endpoint = str(vlm_endpoint if vlm_endpoint is not None else os.environ.get("SVS_VLM_ENDPOINT", "")).strip()
        eff_model = str(vlm_model if vlm_model is not None else os.environ.get("SVS_VLM_MODEL", "qwen2.5vl:7b")).strip()
        eff_key = str(vlm_api_key if vlm_api_key is not None else os.environ.get("SVS_VLM_API_KEY", "")).strip()
        vlm_status = "not_configured"
        if eff_endpoint:
            vlm_text, vlm_status = _call_vlm_proof_extract(
                p,
                endpoint=eff_endpoint,
                model=eff_model,
                api_key=eff_key,
            )
            if vlm_text:
                nums, dates, facts = _extract_numbers_dates_facts(vlm_text)
                return {
                    "extracted_text": vlm_text,
                    "extracted_numbers": nums,
                    "extracted_dates": dates,
                    "extracted_facts": facts,
                    "extraction_source": "vlm_endpoint",
                    "ocr_status": ocr_status,
                    "vlm_status": vlm_status,
                    "diagnostic": ocr_diag,
                }

        # OCR 不可用且无缓存/VLM 时，诚实标 unavailable，绝不编造图内文字或数字
        return {
            "extracted_text": "",
            "extracted_numbers": [],
            "extracted_dates": [],
            "extracted_facts": [],
            "extraction_source": f"vision_ocr:{ocr_backend}" if (ocr_status == "ok" and ocr_backend) else "unavailable",
            "ocr_status": ocr_status,
            "vlm_status": vlm_status,
            "diagnostic": ocr_diag,
        }

    return {
        "extracted_text": "",
        "extracted_numbers": [],
        "extracted_dates": [],
        "extracted_facts": [],
        "extraction_source": "unsupported_binary",
        "ocr_status": "not_applicable",
        "vlm_status": "skipped",
        "diagnostic": f"binary format {ext} requires pre-extracted text cache",
    }


def build_verifiable_facts_ledger(proof_assets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """从真实提取出内容的物证构建可核验事实台账（无真实提取内容绝不入账）。"""
    ledger: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str]] = set()
    idx = 0
    for asset in proof_assets or []:
        if not isinstance(asset, dict):
            continue
        proof_id = str(asset.get("id") or "")
        filename = str(asset.get("filename") or "")
        proof_type = str(asset.get("proof_type") or "实景物证")
        ext_src = str(asset.get("extraction_source") or "unavailable")
        asset_nums = [str(x) for x in (asset.get("extracted_numbers") or []) if str(x).strip()]
        asset_dates = [str(x) for x in (asset.get("extracted_dates") or []) if str(x).strip()]
        asset_facts = [str(x).strip() for x in (asset.get("extracted_facts") or []) if str(x).strip()]
        if not asset_facts and (asset_nums or asset_dates):
            summary = "、".join([*asset_dates[:2], *asset_nums[:4]])
            if summary:
                asset_facts = [summary]
        for fact in asset_facts:
            key = (proof_id, fact)
            if key in seen:
                continue
            seen.add(key)
            idx += 1
            norm_fact = re.sub(r"\s+", "", fact)
            matched_nums = [n for n in asset_nums if n in norm_fact]
            matched_dates = [d for d in asset_dates if d in fact]
            ledger.append({
                "id": f"vfact_{idx:03d}",
                "fact": fact,
                "numbers": matched_nums,
                "dates": matched_dates,
                "proof_id": proof_id,
                "proof_filename": filename,
                "proof_type": proof_type,
                "extraction_source": ext_src,
                "verified": True,
            })
    return ledger


def _extract_quote_terms(quote: str) -> List[str]:
    cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", str(quote or ""))
    tokens: List[str] = []
    for seg in cleaned.split():
        if re.fullmatch(r"[A-Za-z0-9]{2,}", seg):
            if seg.lower() not in tokens:
                tokens.append(seg.lower())
        elif re.search(r"[\u4e00-\u9fff]", seg):
            if 2 <= len(seg) <= 4 and seg not in _OBJ_STOP_TOKENS and seg not in tokens:
                tokens.append(seg)
            for n in (2, 3):
                for i in range(0, max(0, len(seg) - n + 1)):
                    sub = seg[i : i + n]
                    if sub not in _OBJ_STOP_TOKENS and sub not in tokens:
                        tokens.append(sub)
    return tokens[:24]


def _classify_objection_cluster(quote: str, triggers: List[str]) -> Dict[str, Any]:
    best: Optional[Dict[str, Any]] = None
    best_hits = 0
    for cluster in _OBJECTION_CLUSTERS:
        hits = sum(1 for kw in cluster["triggers"] if kw in quote or kw in triggers)
        if hits > best_hits:
            best_hits = hits
            best = cluster
    if best is not None:
        return best
    return {
        "key": "general_trust",
        "triggers": (),
        "fear": "担心实际体验跟宣传有落差，拿不准值不值得信任",
        "evidence_cues": ("实测", "对比", "合格", "单价", "日期", "好评", "原厂", "当天", "%", "％", "元"),
        "hint_store": "用近景实拍现场操作、真实单据或实物细节，把顾客担心的那一点当面讲清",
        "hint_creator": "用桌面特写展示真实过程、对比数据或实物细节，把观众担心的那一点讲透",
    }


def build_objection_graph(
    pain_phrases: List[Dict[str, Any]],
    customer_questions: List[str],
    proof_assets: List[Dict[str, Any]],
    *,
    track: str = "store",
) -> List[Dict[str, Any]]:
    """基于物证真实提取内容（而非仅文件名）将顾客异议/提问与物证配对，构建结构化 Objection Graph。"""
    candidates: List[Dict[str, Any]] = []
    seen_quotes: set[str] = set()
    for p in pain_phrases or []:
        q = str(p.get("quote") or "").strip()
        if not q or q in seen_quotes:
            continue
        seen_quotes.add(q)
        candidates.append({
            "quote": q,
            "source_ids": list(p.get("source_ids") or []),
            "triggers": list(p.get("triggers") or []),
            "is_question": bool(p.get("is_question", False)),
            "score": float(p.get("score") or 1.0),
        })
    for q in customer_questions or []:
        qs = str(q or "").strip()
        if not qs or qs in seen_quotes:
            continue
        seen_quotes.add(qs)
        hits = [kw for kw in PAIN_TRIGGERS if kw in qs]
        candidates.append({
            "quote": qs,
            "source_ids": [],
            "triggers": hits,
            "is_question": True,
            "score": float(len(hits) * 2 + 1),
        })

    # 仅允许真实提取出文字/事实/数字的物证参与配对，严禁凭文件名虚报有物证支撑
    usable_proofs: List[Tuple[Dict[str, Any], str, List[str], List[str]]] = []
    for asset in proof_assets or []:
        if not isinstance(asset, dict):
            continue
        ext_txt = str(asset.get("extracted_text") or "").strip()
        ext_facts = [str(f).strip() for f in (asset.get("extracted_facts") or []) if str(f).strip()]
        ext_nums = [str(n).strip() for n in (asset.get("extracted_numbers") or []) if str(n).strip()]
        ext_dates = [str(d).strip() for d in (asset.get("extracted_dates") or []) if str(d).strip()]
        blob = "\n".join([ext_txt, *ext_facts, *ext_nums, *ext_dates]).strip()
        if not blob:
            continue
        usable_proofs.append((asset, blob, ext_facts, ext_nums))

    graph: List[Dict[str, Any]] = []
    for cand in candidates:
        quote = cand["quote"]
        triggers = cand["triggers"]
        cluster = _classify_objection_cluster(quote, triggers)
        q_terms = _extract_quote_terms(quote)
        cues = tuple(cluster["evidence_cues"])

        matched_scored: List[Tuple[float, Dict[str, Any], List[str], List[str]]] = []
        for asset, blob, ext_facts, ext_nums in usable_proofs:
            blob_low = blob.lower()
            direct_hits = [t for t in q_terms if t.lower() in blob_low]
            trig_hits = [t for t in triggers if t in blob]
            cue_hits = [c for c in cues if c in blob]
            score = len(direct_hits) * 3.0 + len(trig_hits) * 2.0 + len(cue_hits) * 1.5
            strong_match = (
                len(direct_hits) >= 1
                or len(trig_hits) >= 1
                or len(cue_hits) >= 2
                or (len(cue_hits) >= 1 and bool(ext_nums) and cluster["key"] in ("price_cost", "quality_auth"))
            )
            if strong_match and score >= 2.0:
                matched_scored.append((score, asset, ext_facts, ext_nums))

        matched_scored.sort(key=lambda x: (-x[0], str(x[1].get("filename") or "")))
        matched_ids: List[str] = []
        concrete_evidence: List[str] = []
        for _, asset, ext_facts, ext_nums in matched_scored[:3]:
            aid = str(asset.get("id") or "")
            if aid and aid not in matched_ids:
                matched_ids.append(aid)
            ranked_facts = sorted(
                ext_facts,
                key=lambda f: -(
                    sum(2 for t in q_terms if t.lower() in f.lower())
                    + sum(1 for c in cues if c in f)
                    + (1 if any(n in re.sub(r"\s+", "", f) for n in ext_nums) else 0)
                ),
            )
            for f in ranked_facts[:2]:
                if f not in concrete_evidence:
                    concrete_evidence.append(f)
            if not ranked_facts and ext_nums:
                ev = "、".join(ext_nums[:3])
                if ev and ev not in concrete_evidence:
                    concrete_evidence.append(ev)

        evidence_backed = bool(matched_ids and concrete_evidence)
        base_hint = cluster["hint_creator"] if track == "creator" else cluster["hint_store"]
        scene_hint = base_hint if evidence_backed else f"当前缺对应实证，建议补拍：{base_hint}"
        priority = round(
            min(
                100.0,
                max(1, len(cand["source_ids"])) * 4.0
                + cand["score"] * 3.0
                + (3.0 if cand["is_question"] else 0.0)
                + (5.0 if evidence_backed else 0.0),
            ),
            2,
        )
        graph.append({
            "id": "",
            "customer_quote": quote,
            "underlying_fear": cluster["fear"],
            "matched_proof_ids": matched_ids,
            "concrete_evidence": concrete_evidence[:4],
            "shootable_scene_hint": scene_hint,
            "evidence_backed": evidence_backed,
            "priority_score": priority,
            "triggers": triggers,
            "source_ids": cand["source_ids"],
        })

    graph.sort(key=lambda x: (-x["priority_score"], not x["evidence_backed"], len(x["customer_quote"])))
    for i, node in enumerate(graph[:20], start=1):
        node["id"] = f"obj_{i:03d}"
    return graph[:20]

_TS_PREFIX_RE = re.compile(
    r"^\[?\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?\]?\s*"
)


def _clean_utterance(raw_line: str) -> str:
    line = raw_line.strip()
    if not line:
        return ""
    # 剥离聊天记录常见导出前缀（精确匹配 YYYY-MM-DD HH:MM(:SS)，不贪婪吞掉无方括号整行文本）
    m_ts = _TS_PREFIX_RE.match(line)
    has_ts = bool(m_ts)
    if m_ts:
        line = line[m_ts.end():]
    if has_ts:
        line = re.sub(r"^[^：:\n]{1,18}[：:]\s*", "", line)
    else:
        line = re.sub(r"^(?:用户\w*|客户\w*|网友\w*|买家\w*|顾客\w*|客服\w*|@[^\s：:]{1,16})[：:]\s*", "", line)
    return line.strip()


def _is_url_or_num_token(val: str) -> bool:
    s = val.strip()
    return not s or s.isdigit() or s.startswith(("http://", "https://", "www."))


def read_source_utterances(files: List[Path]) -> List[Dict[str, Any]]:
    utterances: List[Dict[str, Any]] = []

    def add(raw: str, file: Path, digest: str, locator: str, metadata: Dict[str, Any]) -> None:
        clean = _clean_utterance(raw)
        if len(clean) < 3 or _is_url_or_num_token(clean) or clean.startswith(("#", "---")):
            return
        role = str(
            metadata.get("role")
            or metadata.get("speaker_role")
            or metadata.get("角色")
            or metadata.get("发言人")
            or ""
        ).strip().lower()
        role_map = {"客服": "support", "agent": "support", "客户": "customer", "用户": "customer", "viewer": "customer"}
        roles = {"support", "customer"}
        role = role_map.get(role, role)
        if role not in roles:
            raw_s = raw.lstrip()
            m_ts = _TS_PREFIX_RE.match(raw_s)
            prefix = raw_s[m_ts.end():] if m_ts else raw_s
            if re.match(r"^\s*客服[^：:]{0,16}[：:]", prefix):
                role = "support"
            elif re.match(r"^\s*(?:用户|客户|顾客|买家|网友)[^：:]{0,16}[：:]", prefix):
                role = "customer"
            else:
                role = "unknown"
        utterances.append({
            "id": f"{digest[:16]}:{locator}",
            "source_path": str(file.resolve()), "source_sha256": digest, "locator": locator,
            "quote": clean, "role": role,
            "timestamp": metadata.get("timestamp") or metadata.get("created_at") or metadata.get("时间") or metadata.get("发布时间"),
            "participant_id": metadata.get("participant_id") or metadata.get("author_id") or metadata.get("user_id") or metadata.get("用户id") or metadata.get("作者id") or metadata.get("昵称"),
            "record_id": metadata.get("id") or metadata.get("message_id"),
        })
    for fp in files:
        if not fp.exists():
            continue
        suf = fp.suffix.lower()
        digest = sha256_file(fp)
        if suf == ".csv":
            with fp.open("r", encoding="utf-8-sig", errors="ignore") as f:
                rows = list(csv.reader(f))
                if not rows:
                    continue
                text_col: Optional[int] = None
                header = [c.strip().lower() for c in rows[0]]
                for idx, col_name in enumerate(header):
                    if any(k in col_name for k in ("comment", "content", "text", "msg", "quote", "评论", "内容", "问题", "原话")):
                        text_col = idx
                        break
                data_rows = rows[1:] if text_col is not None else rows
                if text_col is None and data_rows:
                    col_scores = []
                    max_cols = max(len(r) for r in data_rows)
                    for ci in range(max_cols):
                        vals = [r[ci].strip() for r in data_rows if ci < len(r)]
                        valid = [v for v in vals if not _is_url_or_num_token(v)]
                        avg_l = (sum(len(v) for v in valid) / len(valid)) if valid else 0.0
                        zh_bonus = 1.5 if any(re.search(r"[\u4e00-\u9fff]", v) for v in valid) else 0.3
                        col_scores.append((avg_l * zh_bonus, ci))
                    text_col = max(col_scores)[1] if col_scores else 0
                first_record = 2 if len(data_rows) < len(rows) else 1
                for record_number, row in enumerate(data_rows, first_record):
                    if text_col is not None and text_col < len(row):
                        add(row[text_col], fp, digest, f"csv:{record_number}", dict(zip(header, row)) if first_record == 2 else {})
        elif suf == ".json":
            raw = read_json(fp)
            if isinstance(raw, dict):
                preferred = ("comments", "messages", "items", "utterances", "sentences")
                key = next((k for k in (*preferred, *raw) if isinstance(raw.get(k), list) and raw[k]), None)
                cand_list = raw[key] if key else []
                root = "/" + key.replace("~", "~0").replace("/", "~1") if key else ""
            else:
                root = ""
                cand_list = raw if isinstance(raw, list) else []
            for index, item in enumerate(cand_list):
                fields = item if isinstance(item, dict) else {}
                txt = fields.get("text") or fields.get("content") or fields.get("comment") or (item if isinstance(item, str) else "")
                add(str(txt), fp, digest, f"json:{root}/{index}", fields)
        else:
            for line_no, raw in enumerate(fp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                add(raw, fp, digest, f"line:{line_no}", {})
    return list({row["id"]: row for row in utterances}.values())


def extract_raw_intel(
    comments_files: List[Path],
    proof_dir: Optional[Path] = None,
    track: str = "store",
    verified_customer_export: bool = False,
    target_platform: str = "",
) -> Dict[str, Any]:
    source_rows = read_source_utterances(comments_files)
    usable_rows = [row for row in source_rows if row["role"] != "support"]
    by_quote: Dict[str, List[str]] = {}
    for row in usable_rows:
        by_quote.setdefault(row["quote"], []).append(row["id"])
    utterances = list(by_quote)
    trigger_counts: Counter[str] = Counter()
    pain_phrases: List[Dict[str, Any]] = []
    customer_questions: List[str] = []

    store_boost = {"地址", "在哪", "价格", "多少钱", "冻肉", "预制", "新鲜", "售后", "退", "隐形"}
    for u in utterances:
        hits = [kw for kw in PAIN_TRIGGERS if kw in u]
        for kw in hits:
            trigger_counts[kw] += (2 if (track == "store" and kw in store_boost) else 1)
        is_q = any(q in u for q in ("?", "？", "吗", "怎么", "多少", "哪", "是不是", "能不能", "会不会", "有没"))
        if is_q and u not in customer_questions:
            customer_questions.append(u)
        if hits or is_q:
            pain_phrases.append({
                "quote": u,
                "source_ids": by_quote[u],
                "triggers": hits,
                "is_question": is_q,
                "score": len(hits) * 2 + (1 if is_q else 0),
            })

    pain_phrases.sort(key=lambda x: (-x["score"], len(x["quote"])))

    proof_assets: List[Dict[str, Any]] = []
    if proof_dir and proof_dir.exists():
        for f in sorted(proof_dir.iterdir()):
            if not f.is_file() or f.suffix.lower() not in PROOF_SCAN_EXTS or _is_proof_cache_file(f):
                continue
            label = "实景物证"
            for k, v in PROOF_KEYWORDS.items():
                if k in f.name:
                    label = v
                    break
            extracted = extract_proof_asset_content(f)
            if label == "实景物证" and extracted.get("extracted_text"):
                for k, v in PROOF_KEYWORDS.items():
                    if k in extracted["extracted_text"]:
                        label = v
                        break
            digest = sha256_file(f)
            proof_assets.append({
                "id": f"proof:{digest[:16]}",
                "sha256": digest,
                "locator": "asset",
                "filename": f.name,
                "path": str(f.resolve()),
                "ext": f.suffix.lower(),
                "proof_type": label,
                "extracted_text": extracted["extracted_text"],
                "extracted_numbers": extracted["extracted_numbers"],
                "extracted_dates": extracted["extracted_dates"],
                "extracted_facts": extracted["extracted_facts"],
                "extraction_source": extracted["extraction_source"],
                "ocr_status": extracted["ocr_status"],
            })

    verifiable_facts_ledger = build_verifiable_facts_ledger(proof_assets)
    objection_graph = build_objection_graph(
        pain_phrases[:20],
        customer_questions[:15],
        proof_assets,
        track=track,
    )

    top_keywords = [k for k, _ in trigger_counts.most_common(10)]
    return {
        "step": "00_raw_intel",
        "track": track,
        "target_platform": str(target_platform or "").strip().lower(),
        "verified_by_real_users": bool(verified_customer_export and usable_rows),
        "source_utterances": source_rows,
        "identified_participant_count": len({str(row["participant_id"]) for row in usable_rows if row["participant_id"]}),
        "utterance_count": len(utterances),
        "top_pain_triggers": [{"word": k, "count": c} for k, c in trigger_counts.most_common(12)],
        "pain_keywords": top_keywords,
        "raw_pain_phrases": pain_phrases[:20],
        "customer_questions": customer_questions[:15],
        "proof_assets": proof_assets,
        "objection_graph": objection_graph,
        "verifiable_facts_ledger": verifiable_facts_ledger,
    }


_EXAGGERATED_CLAIMS = ("全网第一", "100%有效", "必火", "绝对能爆", "震惊全网", "99%的人都不知道", "最强没有之一")
_PLATFORM_RESIDUE_MAP = {
    "xiaohongshu": ("左下角小黄车", "一键三连", "投币收藏", "点进橱窗"),
    "bilibili": ("左下角小黄车", "点进橱窗", "主页笔记"),
    "douyin": ("一键三连", "投币", "主页笔记"),
    "shipinhao": ("左下角小黄车", "一键三连", "投币"),
}
_DANGLING_START_RE = re.compile(r"^(?:这个|那个|它|这里|那样)[，,。]?")


def _item_text(it: Dict[str, Any]) -> str:
    return str(it.get("text") or it.get("show") or it.get("say") or "").strip()


def lint_script(script_items: List[Dict[str, Any]], raw_intel: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """对口播台词做口语化断句、去 AI 陈词滥调、实证锚点、四轮审稿与 6–8 秒留存节拍体检。"""
    issues: List[Dict[str, Any]] = []
    valid_items = [it for it in script_items if not it.get("is_filler", False) and _item_text(it)]

    if valid_items:
        first_txt = _item_text(valid_items[0])
        if re.match(r"^(大家好|哈喽|hello|今天我们来|今天给大家|我是)", first_txt, re.IGNORECASE):
            issues.append({
                "line": 1,
                "severity": "error",
                "code": "weak_opening",
                "text": first_txt,
                "message": "开头 3 秒别寒暄或自我介绍，直接抛具体问题、数字或顾客最关心的原话。",
            })

    target_platform = str((raw_intel or {}).get("target_platform") or "").strip().lower()
    seen_norms: List[Tuple[int, set]] = []
    chars_since_hook = 0
    dry_abstract_run = 0
    full_chunks: List[str] = []

    for idx, it in enumerate(valid_items, start=1):
        txt = _item_text(it)
        full_chunks.append(txt)
        eff_chars = re.sub(r"[\s，。！？、；：“”‘’（）.,!?;:]+", "", txt)
        char_len = len(eff_chars)

        if char_len > 16:
            issues.append({
                "line": idx,
                "severity": "warn",
                "code": "too_long_breath",
                "text": txt,
                "message": f"这句有 {char_len} 个字，一口气念太长，建议拆成两句短话，字幕也更好看。",
            })

        cliches = [c for c in AI_CLICHE_BLACKLIST if c in txt]
        if cliches:
            issues.append({
                "line": idx,
                "severity": "error",
                "code": "ai_cliche",
                "text": txt,
                "message": f"出现了书面套话 {cliches}，建议换成平时跟客人聊天的大白话。",
            })

        for bad_claim in _EXAGGERATED_CLAIMS:
            if bad_claim in txt:
                issues.append({
                    "line": idx,
                    "severity": "error",
                    "code": "exaggerated_claim",
                    "text": txt,
                    "message": f"包含无法兑现的夸大说法「{bad_claim}」，建议改成可核验的具体事实或实测数据。",
                })

        if idx == 1 and _DANGLING_START_RE.match(txt):
            issues.append({
                "line": idx,
                "severity": "warn",
                "code": "dangling_pronoun",
                "text": txt,
                "message": "第一句用「这个/那个/它」开头指向不明确，建议直接说出具体东西的名字。",
            })

        if target_platform in _PLATFORM_RESIDUE_MAP:
            for res_w in _PLATFORM_RESIDUE_MAP[target_platform]:
                if res_w in txt:
                    issues.append({
                        "line": idx,
                        "severity": "warn",
                        "code": "platform_residue",
                        "text": txt,
                        "message": f"当前目标平台为 {target_platform}，但句子里留有其他平台话术「{res_w}」，建议改掉。",
                    })

        if char_len >= 8:
            cur_set = set(eff_chars)
            for prev_i, prev_set in seen_norms:
                overlap = len(cur_set & prev_set) / max(1, len(cur_set | prev_set))
                if overlap >= 0.82:
                    issues.append({
                        "line": idx,
                        "severity": "warn",
                        "code": "redundant_paragraph",
                        "text": txt,
                        "message": f"与第 {prev_i} 句意思高度重复，做一遍“删除测试”：若没有新增例子或限制条件建议删掉。",
                    })
                    break
            seen_norms.append((idx, cur_set))

        has_concrete = bool(re.search(r"\d+|半|两|三|块|元|年|天|小时|分钟|秒|斤|克|米|厘米|后厨|门店|合同|报告|票|图|表|实测|拆", txt))
        if has_concrete:
            dry_abstract_run = 0
        else:
            dry_abstract_run += 1
            if dry_abstract_run >= 4:
                issues.append({
                    "line": idx,
                    "severity": "warn",
                    "code": "abstract_fluff",
                    "text": txt,
                    "message": "连着 4 句没给具体数字、时间或实拍细节，容易显得在讲大道理，建议补一个实拍细节。",
                })
                dry_abstract_run = 0

        emo = str(it.get("emotion", "info"))
        has_hook_cue = emo in ("hook", "twist", "persona", "cta") or any(c in txt for c in MICRO_HOOK_CUES)
        if idx > 1:
            if has_hook_cue:
                chars_since_hook = 0
            else:
                chars_since_hook += char_len
                if chars_since_hook > 34:
                    issues.append({
                        "line": idx,
                        "severity": "warn",
                        "code": "missing_micro_hook",
                        "text": txt,
                        "message": f"连着约 {chars_since_hook/4.5:.1f} 秒（{chars_since_hook}字）一直在平铺直叙，建议在这里加一句转折、反问或切出一个实物特写抓回注意力。",
                    })
                    chars_since_hook = 0

    pain_kws = (raw_intel or {}).get("pain_keywords", [])
    full_txt = "".join(full_chunks)
    matched_pains = [k for k in pain_kws if k in full_txt]

    errors = sum(1 for i in issues if i["severity"] == "error")
    warns = sum(1 for i in issues if i["severity"] == "warn")
    return {
        "passed": errors == 0,
        "error_count": errors,
        "warn_count": warns,
        "sentence_count": len(valid_items),
        "matched_raw_pain_keywords": matched_pains,
        "issues": issues,
    }


_HOLLOW_OPENING_GREETING_RE = re.compile(
    r"^(?:大家好|哈喽|hello|hi|今天我们来|今天给大家|今天分享|欢迎来到|我是)",
    re.IGNORECASE,
)
_HOLLOW_OPENING_PHRASES: Tuple[str, ...] = (
    "90%的人",
    "99%的人",
    "很多人不知道",
    "别再无效努力",
    "你一定要看完",
    "建议先收藏",
    "不看后悔",
    "干货满满",
    "深度剖析",
    "一招教你",
    "彻底搞懂",
    "一次看懂",
    "看完就明白",
    "全网最全",
    "手把手教你月入",
    "震惊全网",
    "绝对能爆",
    "必火",
)
_HOLLOW_OPENING_REGEXES: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("空洞模板句式", re.compile(r"做好.{1,12}这处.{1,12}最关键")),
    ("营销号反问套话", re.compile(r"为什么大家总在.{1,14}吃亏")),
)
_ATTRIBUTION_FALLACY_REGEXES: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("单一条件包赢归因", re.compile(r"(?:只要|只要你|只要照着).{1,18}(?:就一定|绝对能|必爆|稳赚|立马翻倍|就能月入|100%)")),
    ("武断单因归咎", re.compile(r"(?:一定是因为|全是因为|唯一原因就是|做不好就是因为|卖不动就是因为|没流量就是因为|一定是开头不够)")),
    ("绝对化一刀切结论", re.compile(r"(?:所有视频都必须|人人都能|闭眼就能|躺着就能|无脑照抄就能)")),
    ("复盘归因谬误", re.compile(r"(?:标题越夸张越好|加(?:炫酷)?转场就能解决|有回看(?:峰值)?就一定是爆点|多喊几遍.{0,8}(?:关注|下单))")),
    ("无依据比例泛化", re.compile(r"(?:90%|99%)(?:的人)?(?:都|全|失败|亏|错)")),
    ("夸大绝对承诺", re.compile(r"(?:全网第一|100%有效|绝对能爆|必火|最强没有之一)")),
)
_ZH_NUM_UNIT_RE = re.compile(
    r"(?:[一二两三四五六七八九十百千万半]+)\s*"
    r"(?:元|块|块钱|斤|公斤|克|两|小时|分钟|秒|天|周|个月|年|倍|折|成|平|平米|张|份|个|步|招|条|笔|项|次|款|种|件|盘|杯|盒|套)"
)
_CONCRETE_ANCHOR_CUES = (
    "别再", "不要再", "其实", "反而", "没想到", "宁可", "凭什么", "为什么", "最怕",
    "踩坑", "踩雷", "翻车", "差了", "一半", "当场", "直接", "拆开", "上秤",
    "实测", "对比", "进货单", "发票", "检测", "检疫", "报告", "后厨", "配料表",
    "旧件", "账单", "摊开", "算细账", "真假", "多少钱", "?", "？",
)
_OPEN_PROMISE_CUES = (
    "?", "？", "为什么", "怎么", "秘密", "真相", "成本", "算账", "算细账",
    "差价", "实测", "对比", "揭秘", "拆开", "避坑", "真假", "分辨", "哪",
    "几步", "三步", "3步", "三个", "3个", "三条", "3条", "三招", "3招", "三笔", "3笔", "四个", "4个",
)
_MULTI_POINT_PROMISE_RE = re.compile(r"(?:[3-9]|[三四五六七八九])\s*(?:个|步|招|条|笔|点|项|款|种|件)")
_PURE_CTA_CUES = ("关注", "点赞", "点个赞", "收藏", "评论区", "私信", "留言", "下期", "转发", "主页", "扣1", "扣数字")
_BODY_PAYOFF_CUES = (
    "因为", "所以", "其实", "靠的是", "核心在", "你看", "按", "比如", "举个例子",
    "第一", "第二", "第三", "步骤", "先", "再", "最后", "对比", "实测", "拆开",
    "摸", "称", "测", "单据", "发票", "检测", "检疫", "报告", "合格", "配料",
    "原料", "售后", "质保", "包退", "原厂", "现切", "现做", "现炒", "桌上",
    "手头", "现场", "兜底", "规矩", "成本", "单价", "利润", "差价", "分钟", "小时",
)
_GENERIC_FLUFF_ONLY_RE = re.compile(
    r"^(?:其实|总之|所以|大家|平时|买东西|做生意|选的时候)?.*(?:多注意|多留心眼|擦亮眼睛|看重品质|品质很好|都很重要|别上当|一定要小心|值得关注)[。！!？?]*$"
)


def _normalize_script_sentences(script_sentences_or_text: Any) -> List[Dict[str, Any]]:
    """统一规整文本、字符串列表、句子字典列表或脚本对象为标准句子列表。"""
    if script_sentences_or_text is None:
        return []
    raw_items: List[Any] = []
    if isinstance(script_sentences_or_text, str):
        for blk in script_sentences_or_text.splitlines():
            blk = blk.strip()
            if not blk:
                continue
            pieces = [p.strip() for p in re.split(r"(?<=[。！？!?])\s*", blk) if p.strip()]
            raw_items.extend(pieces or [blk])
    elif isinstance(script_sentences_or_text, dict):
        seq = (
            script_sentences_or_text.get("sentences")
            or script_sentences_or_text.get("segments")
            or script_sentences_or_text.get("lines")
            or []
        )
        raw_items = list(seq) if isinstance(seq, list) else []
    elif isinstance(script_sentences_or_text, (list, tuple)):
        raw_items = list(script_sentences_or_text)
    else:
        return []

    out: List[Dict[str, Any]] = []
    for item in raw_items:
        if isinstance(item, str):
            txt = item.strip()
            if txt:
                out.append({"text": txt})
        elif isinstance(item, dict):
            if item.get("is_filler", False):
                continue
            txt = _item_text(item)
            if not txt:
                continue
            rec: Dict[str, Any] = {"text": txt}
            for k in ("start_sec", "end_sec", "dur", "emotion"):
                if k in item and item[k] is not None:
                    rec[k] = item[k]
            out.append(rec)
    return out


_CLICHE_FAKE_NUM_RE = re.compile(
    r"(?:9[0589]\s*[%％]\s*(?:的人)?|100\s*[%％]\s*(?:有效|能爆|必火|包治|赚钱|靠谱)|全网第[一1]|第[一1]名)"
)


def _strip_cliche_numbers(text: str) -> str:
    """剔除“90%的人/100%有效”等营销号虚数套话，避免误判为可核验数字。"""
    return _CLICHE_FAKE_NUM_RE.sub("", str(text or ""))


def _sentence_has_concrete_signal(txt: str) -> bool:
    s = _strip_cliche_numbers(txt).strip()
    if not s:
        return False
    if (
        _PRICE_PREFIX_RE.search(s)
        or _NUM_UNIT_RE.search(s)
        or _DATE_FULL_RE.search(s)
        or _DATE_MD_RE.search(s)
        or _ZH_NUM_UNIT_RE.search(s)
    ):
        return True
    return bool(re.search(
        r"\d+|半|两|三|块|元|年|天|小时|分钟|秒|斤|克|米|厘米|后厨|单据|合同|报告|发票|配料|原料|旧件|账单|实测|对比|拆开|上秤|桌上|手头|现场",
        s,
    ))


def _is_pure_cta_sentence(txt: str) -> bool:
    s = str(txt or "").strip()
    if not s:
        return False
    has_cta = any(c in s for c in _PURE_CTA_CUES)
    if not has_cta:
        return False
    if _PRICE_PREFIX_RE.search(s) or _NUM_UNIT_RE.search(s) or _ZH_NUM_UNIT_RE.search(s):
        return False
    if any(k in s for k in ("单价", "成本", "进货", "检测", "检疫", "合格", "配料", "原厂", "实测", "对比", "第一", "第二")):
        return False
    return True


def audit_opening_promise(
    script_sentences_or_text: Any,
    raw_intel: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """开头承诺审计：落地 script-craft-and-platforms.md 的前 3 秒具体锚点、正文兑现度、可核验事实与反归因谬误检查。"""
    sents = _normalize_script_sentences(script_sentences_or_text)
    if not sents:
        return {
            "passed": False,
            "score": 0,
            "opening_text": "",
            "opening_type": "empty",
            "opening_has_concrete_anchor": False,
            "has_hollow_marketing_opening": False,
            "hollow_hits": [],
            "promise_fulfilled": False,
            "payoff_sentence_indices": [],
            "payoff_gap_reason": "还没有口播文案，无法核对开头承诺与正文兑现情况。",
            "has_verifiable_fact": False,
            "matched_ledger_facts": [],
            "unbacked_claim_warning": False,
            "has_attribution_fallacy": False,
            "fallacy_hits": [],
            "issues": [{
                "code": "empty_script",
                "severity": "error",
                "message": "口播文案还是空的，请先写清开头第一句和正文支撑细节。",
            }],
            "plain_cn_summary": "当前还没有口播稿内容，先把开头第一句和正文依据写出来再检查。",
        }

    # 划定前 ~3 秒开头句与正文句
    has_ts = all("start_sec" in s for s in sents)
    if has_ts:
        first_end = float(sents[0].get("end_sec") or 0.0)
        if first_end >= 2.5:
            opening_sents = [sents[0]]
        else:
            opening_sents = [s for s in sents if float(s.get("start_sec") or 0.0) < 3.0]
            if not opening_sents:
                opening_sents = [sents[0]]
            elif len(opening_sents) == len(sents) and len(sents) >= 2:
                opening_sents = [sents[0]]
            elif len(opening_sents) > 2 and len(sents) >= 3:
                opening_sents = opening_sents[:2]
    else:
        first_eff = re.sub(r"[\s，。！？、；：“”‘’（）.,!?;:]+", "", sents[0]["text"])
        if len(first_eff) < 8 and len(sents) >= 3:
            opening_sents = sents[:2]
        else:
            opening_sents = [sents[0]]

    opening_count = len(opening_sents)
    opening_text = " ".join(s["text"] for s in opening_sents).strip()
    body_sents = sents[opening_count:]
    full_text = "\n".join(s["text"] for s in sents)

    # 1) 空洞营销号开场白检测
    hollow_hits: List[str] = []
    m_greet = _HOLLOW_OPENING_GREETING_RE.match(opening_text)
    if m_greet:
        hollow_hits.append(m_greet.group(0))
    for ph in _HOLLOW_OPENING_PHRASES:
        if ph in opening_text and ph not in hollow_hits:
            hollow_hits.append(ph)
    for label, pat in _HOLLOW_OPENING_REGEXES:
        m = pat.search(opening_text)
        if m:
            hit_str = m.group(0)
            if hit_str not in hollow_hits:
                hollow_hits.append(hit_str)
    has_hollow = bool(hollow_hits)

    # 2) 前 3 秒是否有具体冲突 / 数字 / 反常识事件 / 顾客痛点原话（先剥离营销号虚数套话）
    clean_opening = _strip_cliche_numbers(opening_text)
    has_opening_num = bool(
        _PRICE_PREFIX_RE.search(clean_opening)
        or _NUM_UNIT_RE.search(clean_opening)
        or _DATE_FULL_RE.search(clean_opening)
        or _DATE_MD_RE.search(clean_opening)
        or _ZH_NUM_UNIT_RE.search(clean_opening)
    )
    has_opening_cue = any(c in clean_opening for c in _CONCRETE_ANCHOR_CUES)
    raw_pain_kws = [str(k) for k in ((raw_intel or {}).get("pain_keywords") or []) if str(k).strip()]
    has_intel_echo = any(k in clean_opening for k in raw_pain_kws)
    opening_has_concrete_anchor = (has_opening_num or has_opening_cue or has_intel_echo) and not (
        has_hollow and not has_opening_num
    )

    if has_hollow and not has_opening_num:
        opening_type = "hollow_template"
    elif has_opening_num:
        opening_type = "data_contrarian"
    elif has_opening_cue or has_intel_echo:
        opening_type = "conflict_or_question"
    else:
        opening_type = "weak_flat"

    # 3) 正文是否真正兑现开头承诺
    opening_terms = _extract_quote_terms(opening_text)
    payoff_indices: List[int] = []
    payoff_gap_reason = ""
    wants_multi_points = bool(_MULTI_POINT_PROMISE_RE.search(opening_text))
    opened_promise = any(c in opening_text for c in _OPEN_PROMISE_CUES) or wants_multi_points

    if not body_sents:
        if opened_promise or not _sentence_has_concrete_signal(opening_text):
            promise_fulfilled = False
            payoff_gap_reason = "开头抛出了问题或承诺，但后面没有正文展开兑现。"
        else:
            promise_fulfilled = True
    else:
        for offset, b_sent in enumerate(body_sents, start=opening_count + 1):
            b_txt = b_sent["text"]
            if _is_pure_cta_sentence(b_txt):
                continue
            if _GENERIC_FLUFF_ONLY_RE.match(b_txt) and not _sentence_has_concrete_signal(b_txt):
                continue
            is_concrete = _sentence_has_concrete_signal(b_txt)
            has_payoff_cue = any(c in b_txt for c in _BODY_PAYOFF_CUES)
            has_term_echo = any(t in b_txt for t in opening_terms)
            if is_concrete or has_payoff_cue or (has_term_echo and len(b_txt) >= 8):
                payoff_indices.append(offset)

        if not payoff_indices:
            promise_fulfilled = False
            payoff_gap_reason = "开头抛出了承诺或悬念，但正文只有空泛表态或求关注，没有给出具体事实、数字或步骤来兑现。"
        elif wants_multi_points:
            # 开头承诺了“3个/三步”等多条要点时，正文需有至少 2 个实质展开句或编号分点
            body_joined = "\n".join(s["text"] for s in body_sents)
            numbered_marks = len(re.findall(r"(?:第一|第二|第三|第四|[1-4][、.．]|先[^，。]{1,8}再)", body_joined))
            if len(payoff_indices) < 2 and numbered_marks < 2:
                promise_fulfilled = False
                payoff_gap_reason = "开头承诺了多条干货或步骤，但正文没有逐条展开兑现，建议补齐细节或收敛开头承诺。"
            else:
                promise_fulfilled = True
        else:
            promise_fulfilled = True

    # 4) 是否至少含可核验具体事实 / 物证台账支撑（先剥离营销号虚数套话）
    clean_full = _strip_cliche_numbers(full_text)
    full_nums, full_dates, _ = _extract_numbers_dates_facts(clean_full)
    has_script_concrete_fact = bool(
        full_nums
        or full_dates
        or any(_sentence_has_concrete_signal(s["text"]) for s in sents)
    )
    matched_ledger_facts: List[str] = []
    ledger = list((raw_intel or {}).get("verifiable_facts_ledger") or [])
    proof_assets = list((raw_intel or {}).get("proof_assets") or [])
    if not ledger and proof_assets:
        ledger = build_verifiable_facts_ledger(proof_assets)

    norm_full = re.sub(r"\s+", "", full_text)
    for entry in ledger:
        if not isinstance(entry, dict):
            continue
        fact_s = str(entry.get("fact") or "").strip()
        e_nums = [str(n) for n in (entry.get("numbers") or []) if str(n).strip()]
        e_dates = [str(d) for d in (entry.get("dates") or []) if str(d).strip()]
        hit = False
        if any(n in norm_full for n in e_nums) or any(d in full_text for d in e_dates):
            hit = True
        else:
            f_terms = _extract_quote_terms(fact_s)
            if sum(1 for t in f_terms if t in full_text) >= 2:
                hit = True
        if hit and fact_s and fact_s not in matched_ledger_facts:
            matched_ledger_facts.append(fact_s)

    has_verifiable_fact = bool(has_script_concrete_fact or matched_ledger_facts)
    # 若脚本出现明确数字/比率主张，但 raw_intel 存在且没有任何实证台账支撑，做诚实提醒
    unbacked_claim_warning = bool(
        raw_intel is not None
        and (full_nums or full_dates)
        and len(ledger) == 0
        and len(proof_assets) == 0
    )

    # 5) 因果归因谬误检测
    fallacy_hits: List[str] = []
    for label, pat in _ATTRIBUTION_FALLACY_REGEXES:
        for m in pat.finditer(full_text):
            hit_s = f"{label}（「{m.group(0)}」）"
            if hit_s not in fallacy_hits:
                fallacy_hits.append(hit_s)
    has_attribution_fallacy = bool(fallacy_hits)

    issues: List[Dict[str, Any]] = []
    if has_hollow:
        issues.append({
            "code": "hollow_marketing_opening",
            "severity": "error",
            "message": f"开头 3 秒出现空洞营销号套话（{'、'.join(hollow_hits[:3])}），建议删掉套话，直接抛真实数字、具体冲突或大家最关心的一句原话。",
        })
    if not opening_has_concrete_anchor:
        issues.append({
            "code": "weak_opening_anchor",
            "severity": "error",
            "message": "开头 3 秒缺少具体数字、反常识对照或明确场景事件，观众划过时抓不住看下去的理由。",
        })
    if not promise_fulfilled:
        issues.append({
            "code": "unfulfilled_opening_promise",
            "severity": "error",
            "message": payoff_gap_reason or "开头承诺的内容在正文没有真正兑现，建议补上实拍细节或收敛开头说法。",
        })
    if not has_verifiable_fact:
        issues.append({
            "code": "missing_verifiable_fact",
            "severity": "error",
            "message": "整篇口播缺少可核验的具体数字、时间、对比过程或单据实证，容易显得像空讲道理。",
        })
    if has_attribution_fallacy:
        issues.append({
            "code": "attribution_fallacy",
            "severity": "error",
            "message": f"存在武断因果或绝对化说法（{'；'.join(fallacy_hits[:2])}），建议改成有前提条件的实测结果，避免透支信任。",
        })
    if unbacked_claim_warning:
        issues.append({
            "code": "unbacked_numeric_claim",
            "severity": "warn",
            "message": f"台词里提到了具体数字（{'、'.join(full_nums[:3])}），目前还没有对应的单据或实拍截图佐证，建议开拍时把原件或实测过程一起入镜。",
        })

    score = 100
    if has_hollow:
        score -= 25
    if not opening_has_concrete_anchor:
        score -= 20
    if not promise_fulfilled:
        score -= 30
    if not has_verifiable_fact:
        score -= 15
    if has_attribution_fallacy:
        score -= 25
    if unbacked_claim_warning:
        score -= 5
    score = max(0, min(100, score))

    error_count = sum(1 for i in issues if i["severity"] == "error")
    passed = error_count == 0
    if passed:
        if matched_ledger_facts:
            summary = f"开头承诺明确，正文第 {', '.join(str(i) for i in payoff_indices[:3])} 句已兑现，并对应上 {len(matched_ledger_facts)} 条一手实证。"
        elif payoff_indices:
            summary = f"开头直接亮出了具体切入点，正文第 {', '.join(str(i) for i in payoff_indices[:3])} 句给出了具体事实兑现，无空洞营销套话。"
        else:
            summary = "开头表意具体、无空洞营销套话，可直接按实拍细节推进。"
    else:
        summary = "；".join(i["message"] for i in issues if i["severity"] == "error")[:140]

    return {
        "passed": passed,
        "score": score,
        "opening_text": opening_text,
        "opening_type": opening_type,
        "opening_has_concrete_anchor": opening_has_concrete_anchor,
        "has_hollow_marketing_opening": has_hollow,
        "hollow_hits": hollow_hits,
        "promise_fulfilled": promise_fulfilled,
        "payoff_sentence_indices": payoff_indices,
        "payoff_gap_reason": payoff_gap_reason,
        "has_verifiable_fact": has_verifiable_fact,
        "matched_ledger_facts": matched_ledger_facts,
        "unbacked_claim_warning": unbacked_claim_warning,
        "has_attribution_fallacy": has_attribution_fallacy,
        "fallacy_hits": fallacy_hits,
        "issues": issues,
        "plain_cn_summary": _sanitize_plain_cn_display(summary),
    }


def recommend_length_stop_loss(
    inventory: Optional[Any] = None,
    raw_intel: Optional[Dict[str, Any]] = None,
    script_sentences: Optional[Any] = None,
) -> Dict[str, Any]:
    """干瘪素材长度止损门禁：有效镜头稀缺、素材时长不足、缺具象物证或口播注水时，建议压到紧凑高密度时长。"""
    # 1) 解析素材盘点（兼容 00_inventory.json 的 clips 与 01_manifest.json 的 items）
    raw_clips: List[Dict[str, Any]] = []
    has_inventory = False
    if isinstance(inventory, dict):
        seq = inventory.get("clips") if isinstance(inventory.get("clips"), list) else inventory.get("items")
        if isinstance(seq, list):
            has_inventory = True
            raw_clips = [c for c in seq if isinstance(c, dict)]
    elif isinstance(inventory, (list, tuple)):
        has_inventory = True
        raw_clips = [c for c in inventory if isinstance(c, dict)]

    visual_clips = [c for c in raw_clips if str(c.get("media_type") or "") != "audio_voiceover"]
    usable_clips = [
        c for c in visual_clips
        if c.get("usable", True) is not False and str(c.get("video_grade") or "usable").lower() != "ng"
    ]
    usable_clip_count = len(usable_clips)
    usable_aroll_count = sum(
        1 for c in usable_clips
        if str(c.get("role") or c.get("suggested_role") or "") in ("a_roll", "a_roll_candidate")
    )
    usable_broll_count = max(0, usable_clip_count - usable_aroll_count)

    dur_vals: List[float] = []
    for c in usable_clips:
        raw_d = c.get("duration_sec", c.get("dur"))
        try:
            dv = float(raw_d) if raw_d is not None else 0.0
        except (TypeError, ValueError):
            dv = 0.0
        if dv > 0.0:
            dur_vals.append(dv)
    has_dur_info = len(dur_vals) > 0
    usable_visual_dur_sec = round(sum(dur_vals), 1)

    # 2) 解析口播稿时长与水分度
    sents = _normalize_script_sentences(script_sentences)
    explicit_dur = 0.0
    for s in sents:
        if s.get("dur") is not None:
            try:
                explicit_dur += max(0.0, float(s["dur"]))
            except (TypeError, ValueError):
                pass
        elif s.get("start_sec") is not None and s.get("end_sec") is not None:
            try:
                explicit_dur += max(0.0, float(s["end_sec"]) - float(s["start_sec"]))
            except (TypeError, ValueError):
                pass

    total_eff_chars = sum(
        len(re.sub(r"[\s，。！？、；：“”‘’（）.,!?;:]+", "", s["text"]))
        for s in sents
    )
    if explicit_dur > 0.5:
        current_est_sec = round(explicit_dur, 1)
    elif total_eff_chars > 0:
        current_est_sec = round(total_eff_chars / 4.2, 1)
    elif has_dur_info:
        current_est_sec = usable_visual_dur_sec
    else:
        current_est_sec = 0.0

    concrete_sents = sum(
        1 for s in sents
        if _sentence_has_concrete_signal(s["text"]) and not _is_pure_cta_sentence(s["text"])
    )
    fluff_ratio = round(1.0 - (concrete_sents / len(sents)), 3) if sents else 0.0
    fluff_issue_count = 0
    if sents:
        lres = lint_script(sents, raw_intel=raw_intel)
        fluff_codes = {"abstract_fluff", "redundant_paragraph", "missing_micro_hook", "ai_cliche", "weak_opening"}
        fluff_issue_count = sum(1 for iss in (lres.get("issues") or []) if iss.get("code") in fluff_codes)

    # 3) 解析一手实证充实度
    proof_assets = list((raw_intel or {}).get("proof_assets") or [])
    ledger = list((raw_intel or {}).get("verifiable_facts_ledger") or [])
    backed_proof_count = sum(
        1 for a in proof_assets
        if isinstance(a, dict) and (a.get("extracted_facts") or a.get("extracted_numbers") or a.get("extracted_text"))
    )
    has_any_proof = bool(backed_proof_count > 0 or len(ledger) > 0 or len(proof_assets) > 0)
    has_verified_proof = bool(backed_proof_count > 0 or len(ledger) > 0)

    # 4) 四维止损门禁判定
    reason_codes: List[str] = []
    reasons: List[str] = []

    scarce_clips = bool(
        has_inventory
        and (
            usable_clip_count <= 2
            or (usable_clip_count <= 3 and usable_broll_count == 0 and current_est_sec > 25.0)
            or (current_est_sec >= 28.0 and usable_clip_count < max(3, int(current_est_sec / 9.0)))
        )
    )
    if scarce_clips:
        reason_codes.append("scarce_clips")
        if usable_clip_count == 0:
            reasons.append("当前没有筛选出可直接使用的实拍画面，先补拍特写或缩短为极简版本。")
        elif usable_broll_count == 0:
            reasons.append(f"可用实拍素材只有 {usable_clip_count} 段且缺少特写空镜切换，拉长画面容易发闷。")
        else:
            reasons.append(f"可用实拍镜头只有 {usable_clip_count} 段，画面变化偏少，硬拉长容易重复切镜。")

    insufficient_dur = bool(
        has_inventory
        and (
            usable_clip_count == 0
            or (
                has_dur_info
                and (
                    usable_visual_dur_sec < 18.0
                    or (current_est_sec > 0.0 and usable_visual_dur_sec < current_est_sec * 0.85)
                )
            )
        )
    )
    if insufficient_dur:
        reason_codes.append("insufficient_media_duration")
        if current_est_sec > 0.0 and usable_visual_dur_sec < current_est_sec * 0.85:
            reasons.append(
                f"可用画面累计只有约 {usable_visual_dur_sec:.0f} 秒，撑不起约 {current_est_sec:.0f} 秒的口播时长。"
            )
        elif has_dur_info:
            reasons.append(f"可用实拍素材总时长只有约 {usable_visual_dur_sec:.0f} 秒，只够支撑紧凑短片。")

    high_fluff = bool(
        len(sents) >= 4
        and (
            (fluff_ratio >= 0.60 and current_est_sec >= 24.0)
            or (fluff_issue_count >= 2 and current_est_sec >= 22.0)
            or (current_est_sec >= 32.0 and concrete_sents <= 2)
        )
    )
    if high_fluff:
        reason_codes.append("high_script_fluff")
        reasons.append(
            f"口播里具体数字或实拍细节只占 {concrete_sents}/{len(sents)} 句，铺垫和重复话偏多，删掉水分会更有力。"
        )

    no_concrete_proof = bool(
        raw_intel is not None
        and not has_verified_proof
        and (
            (current_est_sec >= 28.0 and not has_any_proof)
            or (current_est_sec >= 32.0 and not has_verified_proof)
            or (not has_verified_proof and (scarce_clips or insufficient_dur or (len(sents) >= 4 and fluff_ratio >= 0.55)))
        )
    )
    if no_concrete_proof:
        reason_codes.append("no_concrete_proof")
        reasons.append("缺少可读出具体数字或细节的票据、对比照或实测凭证，篇幅越长越容易显得空泛。")

    triggered = bool(reason_codes)

    if triggered:
        cap = 25
        if has_dur_info and 0.0 < usable_visual_dur_sec < 25.0:
            cap = min(cap, max(12, int(round(usable_visual_dur_sec))))
        if scarce_clips and usable_clip_count > 0:
            cap = min(cap, max(15, usable_clip_count * 8 + 4))
        if high_fluff:
            cap = min(cap, max(18, min(25, concrete_sents * 4 + 12)))
        if no_concrete_proof and current_est_sec >= 28.0:
            cap = min(cap, 24)
        if has_dur_info and 0.0 < usable_visual_dur_sec < 18.0:
            recommended_max_sec = max(12, min(20, cap))
        else:
            recommended_max_sec = max(18, min(25, cap))
        if current_est_sec >= 22.0 and recommended_max_sec >= current_est_sec:
            recommended_max_sec = max(18, int(round(current_est_sec * 0.72)))

        if current_est_sec > recommended_max_sec + 2.0:
            plain_cn_advice = (
                f"当前素材或实证密度撑不起约 {int(round(current_est_sec))} 秒的篇幅，别硬凑长视频，"
                f"砍到 {recommended_max_sec} 秒以内更耐看，只保留最实在的 1～2 个细节。"
            )
        else:
            plain_cn_advice = (
                f"当前可用素材或实证偏单薄，别硬凑长视频，直接做成 {recommended_max_sec} 秒以内的紧凑版本更耐看，"
                "等补齐实拍特写或真实单据再拉长。"
            )
    else:
        recommended_max_sec = int(round(max(30.0, min(60.0, current_est_sec + 5.0 if current_est_sec > 0 else 45.0))))
        plain_cn_advice = "当前镜头数量、实证细节和口播密度都够扎实，按现在节奏正常剪就行，不需要硬砍时长。"

    return {
        "triggered": triggered,
        "recommended_max_sec": recommended_max_sec,
        "current_est_sec": current_est_sec,
        "plain_cn_advice": _sanitize_plain_cn_display(plain_cn_advice),
        "reasons": [_sanitize_plain_cn_display(r) for r in reasons],
        "reason_codes": reason_codes,
        "metrics": {
            "usable_clip_count": usable_clip_count,
            "usable_aroll_count": usable_aroll_count,
            "usable_broll_count": usable_broll_count,
            "usable_visual_dur_sec": usable_visual_dur_sec,
            "backed_proof_count": backed_proof_count,
            "ledger_fact_count": len(ledger),
            "script_sentence_count": len(sents),
            "concrete_sentence_count": concrete_sents,
            "fluff_ratio": fluff_ratio,
        },
    }


def render_confirm_plan_intel_sections(
    *,
    start_sec_no: int,
    raw_intel: Optional[Dict[str, Any]] = None,
    script_items: Optional[Any] = None,
    inventory: Optional[Any] = None,
    track: str = "store",
) -> Tuple[List[str], int, Dict[str, Any]]:
    """为 00_confirm_plan.md 生成通俗大白话的【一手实证与开头兑现自检】和【节奏与时长止损建议】小节。"""
    ri = raw_intel if isinstance(raw_intel, dict) else {}
    proof_assets = list(ri.get("proof_assets") or [])
    ledger = list(ri.get("verifiable_facts_ledger") or [])
    if not ledger and proof_assets:
        ledger = build_verifiable_facts_ledger(proof_assets)
    objection_graph = list(ri.get("objection_graph") or [])
    if not objection_graph and (ri.get("raw_pain_phrases") or ri.get("customer_questions")):
        objection_graph = build_objection_graph(
            list(ri.get("raw_pain_phrases") or []),
            list(ri.get("customer_questions") or []),
            proof_assets,
            track=track,
        )
    has_real_intel = bool(
        proof_assets
        or ledger
        or objection_graph
        or ri.get("raw_pain_phrases")
        or ri.get("customer_questions")
        or int(ri.get("utterance_count") or 0) > 0
    )

    sents = _normalize_script_sentences(script_items)
    opening_audit = audit_opening_promise(sents, raw_intel=ri if has_real_intel else None) if sents else None
    stop_loss = recommend_length_stop_loss(
        inventory=inventory,
        raw_intel=ri if raw_intel is not None else None,
        script_sentences=sents,
    )

    show_intel_sec = has_real_intel or bool(opening_audit and not opening_audit.get("passed"))
    show_pacing_sec = bool(stop_loss.get("triggered")) or has_real_intel

    lines: List[str] = []
    sec_no = int(start_sec_no)
    who_cn = "观众" if track == "creator" else "顾客"

    if show_intel_sec:
        lines.append("")
        lines.append(f"## {sec_no}. 一手实证与开头兑现自检")

        # 1) 从截图/单据里读出的真实数字与事实
        all_nums: List[str] = []
        for asset in proof_assets:
            if isinstance(asset, dict):
                for n in (asset.get("extracted_numbers") or []):
                    ns = _sanitize_plain_cn_display(str(n).strip())
                    if ns and ns not in all_nums:
                        all_nums.append(ns)
        for item in ledger:
            if isinstance(item, dict):
                for n in (item.get("numbers") or []):
                    ns = _sanitize_plain_cn_display(str(n).strip())
                    if ns and ns not in all_nums:
                        all_nums.append(ns)

        if all_nums:
            lines.append(f"- **从单据/截图里读出的真实数字**：{'、'.join(all_nums[:8])}")
        if ledger:
            lines.append(f"- **已核对的可展示实证（共 {len(ledger)} 条）**：")
            for entry in ledger[:4]:
                fact_s = _sanitize_plain_cn_display(str(entry.get("fact") or "").strip())
                fn_s = _sanitize_plain_cn_display(str(entry.get("proof_filename") or "").strip())
                src_note = f"（来源：{fn_s}）" if fn_s else ""
                if fact_s:
                    lines.append(f"  - {fact_s}{src_note}")
        if proof_assets:
            unavail_imgs = sum(
                1 for a in proof_assets
                if isinstance(a, dict) and str(a.get("ocr_status") or "") == "unavailable"
            )
            if unavail_imgs:
                lines.append(
                    f"- **图片文字读取提醒**：有 {unavail_imgs} 张图片凭证当前未能自动读出图内文字，"
                    "关键数字请人工看原图核对，系统绝不替你编造。"
                )

        # 2) 顾客/观众原话与实证配对
        if objection_graph:
            lines.append(f"- **{who_cn}高频原话与实证配对**：")
            for node in objection_graph[:3]:
                q_txt = _sanitize_plain_cn_display(str(node.get("customer_quote") or "").strip())
                if not q_txt:
                    continue
                if node.get("evidence_backed"):
                    ev_list = [_sanitize_plain_cn_display(str(e)) for e in (node.get("concrete_evidence") or [])[:2]]
                    lines.append(f"  - 「{q_txt}」→ ✅ 已有实证支撑：{'；'.join(ev_list)}")
                else:
                    hint_s = _sanitize_plain_cn_display(str(node.get("shootable_scene_hint") or "").strip())
                    lines.append(f"  - 「{q_txt}」→ ⚠️ 暂缺对应实证（{hint_s}）")
        elif ri.get("customer_questions"):
            qs = [_sanitize_plain_cn_display(str(q).strip()) for q in ri["customer_questions"][:3] if str(q).strip()]
            if qs:
                lines.append(f"- **{who_cn}常问原话**：{' ｜ '.join(f'「{q}」' for q in qs)}")

        # 3) 开头承诺与兑现自检
        if opening_audit:
            if opening_audit["passed"]:
                lines.append(f"- **开头承诺与兑现自检**：✅ {opening_audit['plain_cn_summary']}")
            else:
                lines.append(f"- **开头承诺与兑现提醒**：⚠️ {opening_audit['plain_cn_summary']}")
                for iss in (opening_audit.get("issues") or [])[:3]:
                    msg = _sanitize_plain_cn_display(str(iss.get("message") or "").strip())
                    if msg and msg not in opening_audit["plain_cn_summary"]:
                        lines.append(f"  - ⚠️ {msg}")
        sec_no += 1

    if show_pacing_sec:
        lines.append("")
        lines.append(f"## {sec_no}. 节奏与时长止损建议")
        if stop_loss["triggered"]:
            lines.append(f"- **止损建议**：⚠️ {stop_loss['plain_cn_advice']}")
            cur_sec = float(stop_loss.get("current_est_sec") or 0.0)
            rec_sec = int(stop_loss.get("recommended_max_sec") or 22)
            if cur_sec > 0.0:
                lines.append(
                    f"- **建议目标时长**：当前预计约 **{cur_sec:.0f} 秒** → 建议先收紧到 **{rec_sec} 秒以内** 的高密度版本"
                )
            else:
                lines.append(f"- **建议目标时长**：先做成 **{rec_sec} 秒以内** 的高密度短版本")
            for r in (stop_loss.get("reasons") or [])[:4]:
                lines.append(f"  - {r}")
        else:
            lines.append(f"- **当前节奏评估**：✅ {stop_loss['plain_cn_advice']}")
        sec_no += 1

    return lines, sec_no, {
        "opening_audit": opening_audit,
        "length_stop_loss": stop_loss,
        "show_intel_section": show_intel_sec,
        "show_pacing_section": show_pacing_sec,
    }


def export_script_deliverables(
    out_dir: Path,
    title: str,
    sentences: List[Dict[str, Any]],
    opening_candidates: Optional[List[Dict[str, str]]] = None,
    platform: str = "douyin",
    todo_items: Optional[List[str]] = None,
    proof_assets: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, str]:
    """
    口播文案双文件解耦导出：
    1. 00_口播纯享稿.txt：零 Markdown、零停顿符与画面提示，过滤废话句，直接放进提词器顺口开念；
    2. 00_拍摄执行方案.md：含 3 选 1 开头候选（标出兑现段）、带停顿/画面配合逐字稿、易卡句提醒与原始凭证核验槽位。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    active_sents = [s for s in sentences if not s.get("is_filler", False)]
    clean_lines = [
        str(s.get("say") or s.get("text") or s.get("show") or "").strip()
        for s in active_sents
        if str(s.get("say") or s.get("text") or s.get("show") or "").strip()
    ]
    pure_txt_p = out_dir / "00_口播纯享稿.txt"
    pure_txt_p.write_text("\n".join(clean_lines) + "\n", encoding="utf-8")

    cands = opening_candidates or [
        {"type": "数据反常识（推荐）", "text": clean_lines[0] if clean_lines else title, "payoff": "第 2 段直接给出真实对照"},
        {"type": "具体场景切入", "text": f"你有没有遇到过这种情况：{clean_lines[0] if clean_lines else title}", "payoff": "第 2–3 段给出解法"},
        {"type": "常见误解纠偏", "text": "很多人以为不是这样，但实际测下来恰恰相反", "payoff": "第 2 段用实拍验证"},
    ]
    hard_to_read = [ln for ln in clean_lines if len(re.sub(r"[\s，。！？、]", "", ln)) > 16][:2]
    total_chars = sum(len(re.sub(r"[\s，。！？、]", "", ln)) for ln in clean_lines)
    est_sec = round(total_chars / 4.2, 1)

    auto_todos = list(todo_items or [])
    proof_count = len(proof_assets or [])
    for idx, ln in enumerate(clean_lines, 1):
        if re.search(r"\d+(?:\.\d+)?[%％倍元块斤克万亿小时分钟天年]", ln) and proof_count == 0:
            auto_todos.append(f"第 {idx} 句含具体数字/对比（「{ln[:18]}」），请准备对应实拍特写或单据原件，若无则收敛表述")
            if len(auto_todos) >= 5:
                break

    plat_cn = {"douyin": "抖音", "xiaohongshu": "小红书", "shipinhao": "视频号", "bilibili": "B站"}.get(
        str(platform or "").lower(), str(platform or "通用平台")
    )
    md_lines = [
        f"# 《{title}》口播拍摄执行方案",
        "",
        f"- **适配平台**：{plat_cn} | **全稿字数**：约 `{total_chars}` 字 | **预计口播时长**：约 `{est_sec}` 秒 | **已关联物证**：`{proof_count}` 件",
        "- **开念纯享稿**：直接打开同目录 `00_口播纯享稿.txt`（零符号干扰，手机照着念就行）",
        "",
        "## 一、开头 3 选 1 候选（已标出正文兑现位置）",
        *[f"{i}. **【{c.get('type', '候选')}】** {c.get('text', '')}（兑现：{c.get('payoff', '正文展开')}）" for i, c in enumerate(cands[:3], 1)],
        "",
        "## 二、带停顿与画面配合的逐字稿",
        *[f"{i}. {ln}  〔画面：匹配实拍特写或重点图解〕" for i, ln in enumerate(clean_lines, 1)],
        "",
        "## 三、开录前防卡壳提醒",
        *(
            [f"- 偏长易喘气句（建议中间停半拍）：「{ln}」" for ln in hard_to_read]
            if hard_to_read
            else ["- 全稿均为短句，正常语速顺口可读。"]
        ),
        "",
        "## 四、发布前待补 / 凭证核验清单",
        *([f"- [ ] {x}" for x in auto_todos] if auto_todos else ["- 已备齐核验材料，确认片中数字准确即可开拍。"]),
        "",
    ]
    plan_md_p = out_dir / "00_拍摄执行方案.md"
    plan_md_p.write_text("\n".join(md_lines), encoding="utf-8")
    return {"pure_script_txt": str(pure_txt_p.resolve()), "execution_plan_md": str(plan_md_p.resolve())}


def render_lint_markdown(lint_res: Dict[str, Any], raw_intel: Dict[str, Any]) -> str:
    track = str(raw_intel.get("track") or "store")
    who_cn = "观众" if track == "creator" else "顾客"
    honest_banner = (
        ""
        if raw_intel.get("verified_by_real_users")
        else f"> ⚠️ **实话提醒**：当前还没导入真实评论区或互动记录，这次的选题角度主要靠行业经验推演，**还没经过真实{who_cn}提问验证**。\n\n"
    )
    code_zh = {
        "weak_opening": "开头太客套",
        "too_long_breath": "句子偏长",
        "ai_cliche": "书面套话",
        "abstract_fluff": "缺少具体细节",
        "missing_micro_hook": "平铺缺少转折",
        "exaggerated_claim": "夸大无法兑现",
        "dangling_pronoun": "开句指代不明",
        "platform_residue": "跨平台话术残留",
        "redundant_paragraph": "段落意思重复",
    }
    sev_zh = {"error": "建议必改", "warn": "优化提醒"}
    ledger = list(raw_intel.get("verifiable_facts_ledger") or [])
    obj_graph = list(raw_intel.get("objection_graph") or [])
    lines = [
        f"# {who_cn}原话提炼与口播稿体检报告",
        "",
        honest_banner.rstrip("\n"),
        f"- **读入{who_cn}原话数**：{raw_intel.get('utterance_count', 0)} 条 | 实拍凭证材料：{len(raw_intel.get('proof_assets', []))} 件 | 已提取可核验事实：{len(ledger)} 条",
        f"- **是否来自真实{who_cn}反馈**：{'✅ 是，已拿到真实原话' if raw_intel.get('verified_by_real_users') else '⚠️ 暂未导入真实评论，先按经验推演'}",
        f"- **{who_cn}最常问的关键词**：{', '.join(raw_intel.get('pain_keywords', [])) or '（尚未导入评论记录）'}",
        f"- **口播稿体检结论**：{'✅ 自然顺口，可以直接拍' if lint_res['passed'] else '❌ 有几处套话或开头太客套，建议先改再拍'} "
        f"（必改 {lint_res['error_count']} 处 / 建议优化 {lint_res['warn_count']} 处）",
        "",
    ]
    if ledger:
        lines += ["## 从实证材料里提取出的可核验事实"]
        for entry in ledger[:6]:
            fact_s = _sanitize_plain_cn_display(str(entry.get("fact") or "").strip())
            fn_s = _sanitize_plain_cn_display(str(entry.get("proof_filename") or "").strip())
            if fact_s:
                lines.append(f"- {fact_s}" + (f"（来源：{fn_s}）" if fn_s else ""))
        lines.append("")

    if obj_graph:
        lines += [f"## {who_cn}异议与实证配对清单"]
        for node in obj_graph[:6]:
            q_txt = _sanitize_plain_cn_display(str(node.get("customer_quote") or "").strip())
            if not q_txt:
                continue
            if node.get("evidence_backed"):
                ev_s = "；".join(_sanitize_plain_cn_display(str(e)) for e in (node.get("concrete_evidence") or [])[:2])
                lines.append(f"- 「{q_txt}」→ ✅ 已有实证：{ev_s}")
            else:
                hint_s = _sanitize_plain_cn_display(str(node.get("shootable_scene_hint") or "").strip())
                lines.append(f"- 「{q_txt}」→ ⚠️ 暂缺对应实证（{hint_s}）")
        lines.append("")
    elif raw_intel.get("customer_questions"):
        lines += [f"## {who_cn}高频原话提问（可以直接拿来做开头第一句）"]
        for q in raw_intel["customer_questions"][:6]:
            lines.append(f"- 「{_sanitize_plain_cn_display(str(q))}」")
        lines.append("")

    if lint_res["issues"]:
        lines += [
            "## 逐句修改建议",
            "",
            "| 句号 | 重要度 | 问题类型 | 原句 | 修改建议 |",
            "| :---: | :---: | :--- | :--- | :--- |",
        ]
        for iss in lint_res["issues"]:
            lines.append(
                f"| 第{iss['line']}句 | {sev_zh.get(iss['severity'], iss['severity'])} | {code_zh.get(iss['code'], iss['code'])} | "
                f"{iss['text']} | {iss['message']} |"
            )
    else:
        lines.append("整篇口播稿口语自然、断句顺畅、节奏起伏到位，可以直接开拍。")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="一手原始材料接入与口语去AI味剧本检查器")
    parser.add_argument("--comments-file", nargs="*", default=[], help="同行评论区/客服聊天导出文件(.txt/.md/.csv/.json)")
    parser.add_argument("--verified-customer-export", action="store_true", help="确认导出文件来自真实客户互动")
    parser.add_argument("--proof-dir", help="门店原始物证材料目录")
    parser.add_argument("--script-json", help="待体检口播文案 JSON")
    parser.add_argument("--track", choices=["store", "creator"], default="store")
    parser.add_argument("--platform", default="", help="目标发布平台(douyin/xiaohongshu/shipinhao/bilibili)，用于检查跨平台残留话术")
    parser.add_argument("--export-script-dir", help="可选：导出 00_口播纯享稿.txt 与 00_拍摄执行方案.md 的目录")
    parser.add_argument("--title", default="", help="可选：拍摄执行方案标题")
    parser.add_argument("--output", required=True, help="输出 00_raw_intel.json 路径")
    args = parser.parse_args()

    comment_paths = [Path(p) for p in args.comments_file]
    proof_p = Path(args.proof_dir) if args.proof_dir else None
    intel = extract_raw_intel(
        comment_paths,
        proof_dir=proof_p,
        track=args.track,
        verified_customer_export=args.verified_customer_export,
        target_platform=args.platform,
    )

    script_items: List[Dict[str, Any]] = []
    if args.script_json and Path(args.script_json).exists():
        raw_script = read_json(Path(args.script_json))
        script_items = (
            raw_script.get("sentences") or raw_script.get("segments") or []
            if isinstance(raw_script, dict)
            else raw_script
        )
        lint_res = lint_script(script_items, raw_intel=intel)
        intel["opening_promise_audit"] = audit_opening_promise(script_items, raw_intel=intel)
        intel["length_stop_loss"] = recommend_length_stop_loss(raw_intel=intel, script_sentences=script_items)
    else:
        lint_res = lint_script([], raw_intel=intel)

    intel["script_lint"] = lint_res
    out_json = Path(args.output)
    write_json(out_json, intel)
    lint_md = out_json.parent / "00_script_lint.md"
    lint_md.write_text(render_lint_markdown(lint_res, intel), encoding="utf-8")
    if args.export_script_dir and script_items:
        exp = export_script_deliverables(
            Path(args.export_script_dir),
            title=args.title or (Path(args.script_json).stem if args.script_json else "口播视频"),
            sentences=script_items,
            platform=args.platform or "douyin",
            proof_assets=intel.get("proof_assets"),
        )
        print(f"[raw_intel] 已导出照念顺口稿与拍摄方案 -> {exp['pure_script_txt']}")
    print(
        f"[raw_intel] 已整理顾客原话 {intel['utterance_count']} 条 / 实拍凭证 {len(intel['proof_assets'])} 件 / "
        f"可核验事实 {len(intel.get('verifiable_facts_ledger') or [])} 条，"
        f"口播稿体检：必改 {lint_res['error_count']} 处 / 建议优化 {lint_res['warn_count']} 处 -> {out_json}"
    )


if __name__ == "__main__":
    main()
