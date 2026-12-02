#!/usr/bin/env python3
"""
[入口 1：账号主页四件套定位 + 4 周大白话内容日历 + 从零开拍策划包]
依据 methodology-cheatsheet.md 与 script-craft-and-platforms.md：
1. build_account_positioning : 商业前置两问 + 6 维受众画像 + 主页四件套 -> 00_account_positioning.{md,json}
2. build_4w_calendar         : 按三阶段发片配比生成 4 周 12–16 条大白话日历 -> 00_content_calendar_4w.{md,json}
                             强制通过「事件一句话」必填校验与方法论黑话清零校验
3. run_entry_new_planning    : 串联可选 raw_intel_ingest、首条口播双文件导出、generate_shot_card 与 00_confirm_plan.md
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPTS_ROOT = Path(__file__).resolve().parent
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))

from common import (
    default_style_id,
    estimate_task_eta,
    load_style_spectrum_entry,
    maybe_reexec_in_venv,
    read_json,
    write_json,
)

if __name__ == "__main__":
    maybe_reexec_in_venv()

from generate_shot_card import generate_shot_card
from raw_intel_ingest import (
    _sanitize_plain_cn_display,
    export_script_deliverables,
    lint_script,
    render_confirm_plan_intel_sections,
    render_lint_markdown,
)

# 严禁出现在面向用户交付物中的中文内部方法论黑话（英文缩写统一由下方带词界正则精确拦截，避免误杀正常英文词与 snake_case 键名）
JARGON_BLACKLIST: Tuple[str, ...] = (
    "水桶流",
    "漏斗流",
    "人设",
    "钩子",
    "爆点前置",
    "完播率",
)
_JARGON_REGEXES: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("5A阶段缩写", re.compile(r"(?<![A-Za-z0-9_])(?:5A|A[1-5])(?![A-Za-z0-9_])", re.IGNORECASE)),
    ("内部风格编号", re.compile(r"(?<![A-Za-z0-9_])style[_-]?\d+(?![A-Za-z0-9_])", re.IGNORECASE)),
    ("英文轨道缩写", re.compile(r"(?<![A-Za-z0-9_])[AB]-?roll(?![A-Za-z0-9_])", re.IGNORECASE)),
    ("音画术语缩写", re.compile(r"(?<![A-Za-z0-9_])(?:LUFS|LUT|OCR|J-cut|L-cut|Room\s*Tone|Micro-Hook)(?![A-Za-z0-9_])", re.IGNORECASE)),
)

STAGE_RATIOS: Dict[int, List[Tuple[str, float]]] = {
    1: [
        ("拉新让更多人认识", 0.50),
        ("建信任记住老板", 0.30),
        ("打消顾虑促咨询", 0.20),
    ],
    2: [
        ("拉新让更多人认识", 0.30),
        ("建信任记住老板", 0.40),
        ("打消顾虑促咨询", 0.30),
    ],
    3: [
        ("建信任记住老板", 0.20),
        ("打消顾虑促咨询", 0.30),
        ("照顾老客", 0.30),
        ("宠粉互动", 0.20),
    ],
}

STAGE_NAMES_CN: Dict[int, str] = {
    1: "阶段一（刚起号冷启动：先把周围人拉进来认识你）",
    2: "阶段二（稳态成长放量：让人记住你并主动来问）",
    3: "阶段三（成熟门店复购：服务老客并激活回头客）",
}

CREATOR_STAGE_RATIOS: Dict[int, List[Tuple[str, float]]] = {
    1: [
        ("前3秒留住新观众", 0.50),
        ("干货有用愿收藏", 0.30),
        ("表达观点攒关注", 0.20),
    ],
    2: [
        ("前3秒留住新观众", 0.30),
        ("干货有用愿收藏", 0.40),
        ("表达观点攒关注", 0.30),
    ],
    3: [
        ("干货有用愿收藏", 0.30),
        ("表达观点攒关注", 0.30),
        ("追更系列留老粉", 0.20),
        ("评论区宠粉互动", 0.20),
    ],
}

CREATOR_STAGE_NAMES_CN: Dict[int, str] = {
    1: "阶段一（个人账号起步：前3秒留住人，让陌生人记住你）",
    2: "阶段二（个人账号涨粉：高频实用干货，让人愿意收藏加关注）",
    3: "阶段三（个人账号长青：系列专题追更，攒出一批铁杆老粉）",
}

CREATOR_INDUSTRY_DEFAULTS: Dict[str, Dict[str, str]] = {
    "general": {
        "industry_cn": "实用干货与个人经验分享",
        "sample_name": "爱说实话的阿明",
        "offer": "用大白话拆解日常实用技巧与避坑经验",
        "payer": "喜欢看实在对比、想少走弯路的同频关注者",
        "years": "实操研究 5 年",
        "price": "每周稳定更新 3–4 条真实对比与省钱思路",
        "contact": "先点关注不迷路，想看什么话题评论区点菜",
        "material": "实测记录、常用工具清单和对比表",
        "pain": "怕看半天理论用不上、怕踩进花哨营销坑",
    },
    "catering": {
        "industry_cn": "家常美食与厨房实测分享",
        "sample_name": "下班爱做饭的王姐",
        "offer": "在家就能复刻的家常菜做法与食材挑选实测",
        "payer": "爱自己做饭、图好吃又省事的同频吃货",
        "years": "钻研做饭 8 年",
        "price": "用普通菜场食材做出稳稳的好味道",
        "contact": "喜欢这期做法记得先收藏，想看什么菜评论区点菜",
        "material": "生熟食材对比、火候细节、调料比例",
        "pain": "怕跟着教程做翻车、买到不新鲜或踩雷食材",
    },
    "auto_repair": {
        "industry_cn": "用车知识与养车避坑科普",
        "sample_name": "爱拆解车况的李哥",
        "offer": "讲透家用车日常保养门道与常见故障自查",
        "payer": "不想在养车上花冤枉钱的家用车车主",
        "years": "摸车讲车 10 年",
        "price": "只讲听得懂的养车干货与真实配件差别",
        "contact": "遇到什么车况问题评论区留车型，下期帮你拆",
        "material": "新旧配件对比、仪表盘提示灯、常用小工具",
        "pain": "怕看不懂保养手册、白花冤枉钱",
    },
}

INDUSTRY_DEFAULTS: Dict[str, Dict[str, str]] = {
    "general": {
        "industry_cn": "本地生活与实体服务",
        "sample_name": "城南老张实在建材铺",
        "offer": "主打靠谱好用的核心产品与上门售后",
        "payer": "周边 5 公里图省心、怕踩坑的实在买家",
        "years": "8 年老店",
        "price": "基础款几十元起，大件按实测明码标价",
        "contact": "地图搜店名直达，私信发城市和需求先帮估算",
        "material": "进货单据、新旧对比和干活现场",
        "pain": "怕买贵买假、怕装完出问题找不到人",
    },
    "catering": {
        "industry_cn": "餐饮美食实体店",
        "sample_name": "王姐牛油老灶火锅",
        "offer": "每天现炒锅底、鲜切肉品与实在双人餐",
        "payer": "附近上班族、家庭聚餐和爱吃新鲜现做的回头客",
        "years": "开了 8 年的老店",
        "price": "人均 65–85 元，菜量足不搞虚价",
        "contact": "搜店名就能导航，门口好停车，来店前可先留位",
        "material": "清晨鲜货上秤、现炒锅底、后厨明档操作台",
        "pain": "怕吃到冷冻拼接肉、怕进店有隐形消费",
    },
    "auto_repair": {
        "industry_cn": "汽车维修与保养门店",
        "sample_name": "李哥十年透明养车坊",
        "offer": "透明小保养、底盘异响排查与原厂配件更换",
        "payer": "周边车主、上班通勤族和怕被小病大修坑的司机",
        "years": "修车 12 年",
        "price": "常规保养 200 多元起，旧件摆桌当面核对",
        "contact": "发车型和公里数先帮你看该换什么，不乱推销",
        "material": "新旧配件当面对比、防伪码、拆下来的故障旧件",
        "pain": "怕去店里被吓唬着换一堆不该换的件",
    },
    "coffee_bakery": {
        "industry_cn": "茶饮咖啡与烘焙甜品店",
        "sample_name": "青禾手冲咖啡烘焙社",
        "offer": "现磨现萃手冲饮品、减糖现烤面包与双人下午茶",
        "payer": "附近上班族、爱喝真鲜奶真食材的年轻街坊",
        "years": "做豆烘焙 6 年",
        "price": "一杯现做二三十元，配料表和动物奶油直接摆柜台看",
        "contact": "搜店名看营业时间，路过门口可提前点好自提不排队",
        "material": "咖啡豆烘焙曲线、现挤鲜奶与出炉切面包热气镜头",
        "pain": "怕喝到植脂末香精勾兑、怕买到放隔夜的冷硬面包",
    },
    "home_furnishing": {
        "industry_cn": "家居建材与全屋定制门店",
        "sample_name": "安居全屋定制与家居馆",
        "offer": "实木定制柜、耐脏擦洗沙发软床与旧房整体焕新",
        "payer": "同城新房业主、旧房想翻新的改善家庭与本地熟客",
        "years": "扎根家居行业 15 年",
        "price": "板材五金与面料等级当面摊开算清，不报低价再加项",
        "contact": "发户型尺寸或预约到展厅坐坐摸摸面料，先免费算方案",
        "material": "沙发面料耐脏实测、柜体封边剖面图、展厅实景与客户接待现场",
        "pain": "怕展厅看着好看装回家货不对板、怕增项不断和甲醛味重",
    },
    "beauty_salon": {
        "industry_cn": "美业护肤与美发美甲养生馆",
        "sample_name": "静安纯手法护肤养发馆",
        "offer": "减法清洁护肤、肩颈经络理疗与不强推办卡的美发造型",
        "payer": "注重皮肤与头皮状态的周边白领及熟客老姐们",
        "years": "实操手艺 9 年",
        "price": "单次体验与套餐项目明码贴墙上，不拿仪器吓唬人开大卡",
        "contact": "到店前发想要改善的问题先帮看适合哪种项目，约好直接做",
        "material": "一对一手法特写、当面拆封一次一换用具、做完当场自然对比",
        "pain": "怕一进门就被围着推销办大卡、怕用到刺激性杂牌产品",
    },
    "retail_apparel": {
        "industry_cn": "服装鞋包与实体零售店",
        "sample_name": "拾月实在穿搭与百货店",
        "offer": "微胖显瘦版型实穿搭配、真金真料日用品与实在质保选品",
        "payer": "图合身耐穿、看重实物质感不想网上来回退货的街坊",
        "years": "看版选品 10 年",
        "price": "同品质线下直接试穿合身再带走，标签标死面料成分",
        "contact": "告诉我身高体重或日常场景先给你留几套合适尺码，来店直接试",
        "material": "不同身形真人上身试穿、凑近看走线不起球面料、细节实拍",
        "pain": "怕网购图文严重色差、买回来版型垮塌洗两次就变形",
    },
    "fitness_sports": {
        "industry_cn": "健身瑜伽与运动场馆",
        "sample_name": "燃点体态与力量训练馆",
        "offer": "下班后小班体态塑形、一对一零基础安全力量课与减脂陪伴",
        "payer": "想改善腰背不适的上班族、零基础想安全动起来的附近居民",
        "years": "带训 8 年",
        "price": "按月/按节清晰收费，不靠签长期死合同锁客",
        "contact": "带一双干净运动鞋就能来先做一次动作评估体验",
        "material": "学员真实动作发力细节、教练手把手纠偏动作、前后体态变化",
        "pain": "怕一进来只让刷卡却没人真教、怕动作做错练伤膝盖腰椎",
    },
    "pet_service": {
        "industry_cn": "宠物洗护与寄养门店",
        "sample_name": "毛爪透明洗护宠物店",
        "offer": "全程可看透明洗护吹毛、防应激温和美容与独立消毒寄养",
        "payer": "把猫狗当家人、对店里卫生和手法极度在意的同城养宠人",
        "years": "专做宠物洗护 7 年",
        "price": "按体重毛量透明写清洗护加项标准，不临时坐地起价",
        "contact": "发宠物照片与胆小习惯提前沟通，到店错峰安排减少应激",
        "material": "进门前垫爪消毒细节、轻柔吹水修毛画面、独立洗护台透明环境",
        "pain": "怕洗护过程粗暴吓坏猫狗、怕交叉传染皮肤病",
    },
    "medical_clinic": {
        "industry_cn": "口腔护理与中医理疗诊所",
        "sample_name": "杏林齿科与传统调理馆",
        "offer": "细致无恐洁牙检查、能保尽量保真牙的方案与辨证温和调理",
        "payer": "看重医生真实经验与耐心沟通的周边家庭、长辈和年轻患者",
        "years": "一线接诊 16 年",
        "price": "检查片子与处理步骤拍清讲明后再做决定，不强迫升级高价项目",
        "contact": "有具体哪里不舒服先留言问清该挂哪一类检查，避免白跑一趟",
        "material": "诊室一次性器械当面拆封、医生拿模型或草本原材大白话讲解",
        "pain": "怕看小毛病被过度开发一堆昂贵项目、怕医生没讲清楚就动手",
    },
    "education_art": {
        "industry_cn": "教培美育与琴棋书画馆",
        "sample_name": "墨竹美育与器乐练习社",
        "offer": "稳打基本功的少儿书画课堂、成人零基础钢琴吉他与陪练",
        "payer": "希望孩子踏实学出真本事、不想瞎花钱考假证的本地家长",
        "years": "一线授课 11 年",
        "price": "小班固定老师跟到底，不靠营销课频繁换兼职老师",
        "contact": "带孩子周末过来坐二十分钟试试手感与课堂氛围再决定",
        "material": "老师亲自握笔示范落笔细节、教室安静练习过程与阶段前后作业对比",
        "pain": "怕交了一整年费用没学出真变化、怕班里孩子太多老师顾不过来",
    },
    "local_lifestyle": {
        "industry_cn": "花艺摄影与茶室民宿空间",
        "sample_name": "南山小院茶宿与花艺馆",
        "offer": "现包不烂尾主题花束、自然不摆拍写真跟拍与周末放空茶宿",
        "payer": "过节送礼求体面不踩雷、想找真实好去处放松的本地熟人圈",
        "years": "主理手作与空间 9 年",
        "price": "实物用多少枝花/住几晚包含什么当场说清，不玩模糊精修加价套路",
        "contact": "发你的预算和喜欢的色调风格，做好先拍实图给你看再发货或留房",
        "material": "清晨挑选新鲜花枝剪刺特写、客房床品实拍与推窗见景的实景视频",
        "pain": "怕花到手里蔫一半、怕照片全是网图滤镜、现场空间跟图完全两码事",
    },
}

_SHOOTING_SUGGESTIONS = (
    "边干活边拍（手里干着活顺嘴聊，最自然不尴尬）",
    "近距离俯拍实物（手机架高一拃对着桌面拍细节，不用露全脸）",
    "店里边走边聊（带一点自然走动感，把门面和人一起带出来）",
    "副驾或吧台侧拍（手机斜放旁边，像跟熟人面对面聊天）",
)

_CREATOR_SHOOTING_SUGGESTIONS = (
    "书桌前边示范边聊（手里拿着实物或笔记顺嘴聊，最自然不尴尬）",
    "近距离俯拍桌面实物（手机架高一拃对着桌面拍对比细节，不用露全脸）",
    "室内或街头边走边聊（带一点自然生活呼吸感，像跟朋友面对面聊天）",
    "桌角或窗边侧拍（手机斜放旁边平视微侧，自在不僵硬）",
)


def _stage_ratios_for(track: str) -> Dict[int, List[Tuple[str, float]]]:
    return CREATOR_STAGE_RATIOS if track == "creator" else STAGE_RATIOS


def _stage_names_for(track: str) -> Dict[int, str]:
    return CREATOR_STAGE_NAMES_CN if track == "creator" else STAGE_NAMES_CN


def _industry_defaults_for(track: str, industry: str) -> Dict[str, str]:
    table = CREATOR_INDUSTRY_DEFAULTS if track == "creator" else INDUSTRY_DEFAULTS
    return table.get(industry, table["general"])


def find_jargon_hits(text: str) -> List[str]:
    """扫描面向用户文本中的内部方法论黑话与英文缩写。"""
    s = str(text or "")
    hits: List[str] = []
    for word in JARGON_BLACKLIST:
        if word.lower() in s.lower():
            hits.append(word)
    for label, pat in _JARGON_REGEXES:
        for m in pat.finditer(s):
            hits.append(f"{m.group(0)}({label})")
    return list(dict.fromkeys(hits))


def validate_plain_cn(text: str, context: str = "交付文本") -> None:
    """强校验面向用户文本不含黑话，命中即报错拦截。"""
    hits = find_jargon_hits(text)
    if hits:
        raise ValueError(f"{context} 检测到未转译的内部黑话，禁止直接输出给用户：{', '.join(hits)}")


def validate_one_sentence_event(event: str, item_label: str = "该条选题") -> str:
    """强制通过「一句话说清发生了什么事」自检，拒绝空口号或空白。"""
    clean = re.sub(r"\s+", " ", str(event or "")).strip()
    if not clean:
        raise ValueError(f"{item_label} 缺少必填的「一句话讲清什么事」描述。")
    zh_chars = re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", clean)
    if len(zh_chars) < 6:
        raise ValueError(f"{item_label} 的「一句话讲清什么事」过于空泛（{clean!r}），请写清具体人物、动作或现场事件。")
    validate_plain_cn(clean, context=f"{item_label}事件描述")
    return clean


def _safe_style_label(style_id: str, track: str) -> str:
    entry = load_style_spectrum_entry(style_id) if style_id else None
    if entry and entry.get("style_name_cn"):
        name = str(entry["style_name_cn"]).strip()
        if not find_jargon_hits(name):
            return name
    return "门店实在实景款" if track == "store" else "个人清亮口播款"


def build_account_positioning(
    pipeline_dir: Path,
    *,
    track: str = "store",
    account_name: str = "",
    industry: str = "general",
    offer: str = "",
    audience: str = "",
    city: str = "",
    years_in_biz: str = "",
    price_range: str = "",
    contact_hint: str = "",
) -> Dict[str, Any]:
    """生成入口 1 账号定位方案与主页四件套（00_account_positioning.md + .json）。"""
    pipeline_dir = Path(pipeline_dir)
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    ind_cfg = _industry_defaults_for(track, industry)

    eff_offer = str(offer or ind_cfg["offer"]).strip()
    eff_payer = str(audience or ind_cfg["payer"]).strip()
    eff_city = str(city or ("同城本地" if track == "store" else "全国同频观众")).strip()
    eff_years = str(years_in_biz or ind_cfg["years"]).strip()
    eff_price = str(price_range or ind_cfg["price"]).strip()
    eff_contact = str(contact_hint or ind_cfg["contact"]).strip()

    if account_name and account_name.strip():
        eff_name = account_name.strip()
    else:
        eff_name = ind_cfg["sample_name"]

    validate_plain_cn(eff_name, "账号名称")
    validate_plain_cn(eff_offer, "主推产品/服务")
    validate_plain_cn(eff_payer, "受众描述")

    if track == "store":
        avatar_plan = "二选一别混用：① 多店或连锁用简洁门店字标；② 单店靠老板本人出镜带店，直接用老板半身正脸干活照。"
        banner_plan = "主页最上方 5:1 宽横幅只放门店热气腾腾的实景或老板干活现场照，不要贴大字标语口号。"
        track_goal = "帮实体店同城获客（靠真实细节和老板靠谱感让人评论问价、私信留资或直接到店）"
        bio_lines = [
            f"① 干这行多久背书：{eff_city}{eff_years}，手艺和口碑攒下来的老店",
            f"② 想做成的事：坚持「{eff_offer}」，不搞隐形套路让街坊放心",
            f"③ 招牌与价位：{eff_price}",
            f"④ 怎么找过来：{eff_contact}",
        ]
    else:
        avatar_plan = "用本人光线自然、五官清楚的半身笑脸照，背景干净好认，让人刷到第二次能记住这张脸。"
        banner_plan = "主页最上方 5:1 宽横幅放工作桌面、书房或实地拍摄场景照，一眼看懂你在分享什么。"
        track_goal = "帮个人账号涨粉建立信任（靠高密度实用干货和真实看法让人愿意点关注、追下一期）"
        bio_lines = [
            f"① 凭什么听你讲：专注{ind_cfg['industry_cn']}一线实操，{eff_years}攒下的真经验",
            f"② 账号只干一件事：用大白话拆解「{eff_offer}」，帮你少花冤枉钱",
            f"③ 常发什么内容：每周 3–4 条真实实测、踩坑总结与省钱做法",
            f"④ 交流方式：{eff_contact}",
        ]

    audience_profile = {
        "年龄": "25–48 岁主力决策与消费人群" if track == "store" else "18–45 岁爱看实用干货与真实对比的活跃观众",
        "性别": "男女皆有，按具体买单人偏重（到店消费多由当家做主的人拍板）" if track == "store" else "男女皆有，以爱动手、爱比对细节的同频人群为主",
        "地理位置": f"{eff_city}及周边 3–10 公里常住人群" if track == "store" else "不限城市，全国关注同类实用经验的人群",
        "职业": "周边上班族、个体经营者或刚需家庭成员" if track == "store" else "职场上班族、学生、自由职业与爱钻研实操的同好",
        "收入消费力": f"看重性价比与明明白白消费（匹配：{eff_price}）" if track == "store" else f"愿意为省时间、少踩坑的干货点赞收藏（内容节奏：{eff_price}）",
        "家庭角色": "家里管采购、挑靠谱店家或替全家把关的人" if track == "store" else "日常爱先查资料做功课、替自己和家人避坑把关的人",
    }

    payload: Dict[str, Any] = {
        "step": "00_account_positioning",
        "track": track,
        "track_goal_cn": track_goal,
        "industry": industry,
        "industry_cn": ind_cfg["industry_cn"],
        "business_two_questions": {
            "what_to_sell": eff_offer,
            "who_pays": eff_payer,
        },
        "audience_six_dimensions": audience_profile,
        "homepage_four_pieces": {
            "avatar": avatar_plan,
            "account_name": eff_name,
            "banner": banner_plan,
            "bio_four_lines": bio_lines,
        },
        "three_values_rule": "每条视频开拍前至少占一条：有用处（省钱避坑）、有兴趣（新鲜反差）、有共鸣（说出心里话）。",
    }

    md_lines = [
        "# 账号定位与主页门面方案（开号先改这四处）",
        "",
        f"- **账号方向**：{track_goal}",
        f"- **所属行业**：{ind_cfg['industry_cn']}",
        "",
        "## 一、 动笔前先想清两件事",
        f"1. **顾客/观众要买什么**：{eff_offer}",
        f"2. **主要赚谁的钱**：{eff_payer}",
        "",
        "## 二、 主页四个位置怎么改（起号第一步）",
        f"1. **头像**：{avatar_plan}",
        f"2. **账号名称（建议格式：行业 + 品类 + 昵称）**：`{eff_name}`",
        f"3. **主页顶部横幅图（5:1 宽条）**：{banner_plan}",
        "4. **个人简介（按这四行写清楚）**：",
        *[f"   - {ln}" for ln in bio_lines],
        "",
        "## 三、 平时主要拍给谁看（六个日常维度）",
        *[f"- **{k}**：{v}" for k, v in audience_profile.items()],
        "",
        "> 每一条片子发出前都对照三件事：**有用处**（帮人省钱避坑）、**有兴趣**（看到新鲜反差）、**有共鸣**（说中顾客委屈），至少占一样才开拍。",
        "",
    ]
    md_text = "\n".join(md_lines)
    validate_plain_cn(md_text, "00_account_positioning.md")

    write_json(pipeline_dir / "00_account_positioning.json", payload)
    (pipeline_dir / "00_account_positioning.md").write_text(md_text, encoding="utf-8")
    return payload


def _allocate_stage_goals(stage: int, total: int, track: str = "store") -> List[str]:
    ratios = _stage_ratios_for(track).get(stage)
    if not ratios:
        raise ValueError(f"stage 必须为 1/2/3，收到：{stage}")
    raw_counts = [(goal, total * r) for goal, r in ratios]
    floors = [int(cnt) for _, cnt in raw_counts]
    remainder = total - sum(floors)
    fracs = sorted(
        [(cnt - int(cnt), -idx, idx) for idx, (_, cnt) in enumerate(raw_counts)],
        reverse=True,
    )
    for _, _, idx in fracs[:remainder]:
        floors[idx] += 1
    # 交错排布，保证每周 3–4 条里角色分布均衡
    buckets = [[goal] * cnt for (goal, _), cnt in zip(ratios, floors)]
    out: List[str] = []
    while any(buckets):
        for b in buckets:
            if b:
                out.append(b.pop(0))
    return out


def _default_calendar_templates(
    track: str,
    industry: str,
    topic: str,
    offer: str,
    raw_intel: Optional[Dict[str, Any]],
) -> Dict[str, List[Dict[str, str]]]:
    ind = _industry_defaults_for(track, industry)
    mat = ind["material"]
    pain = ind["pain"]
    focus = str(topic or offer or ind["offer"]).strip()
    cust_qs = [str(q).strip() for q in ((raw_intel or {}).get("customer_questions") or []) if str(q).strip()]
    if not cust_qs:
        for node in ((raw_intel or {}).get("objection_graph") or []):
            if isinstance(node, dict) and str(node.get("customer_quote") or "").strip():
                cust_qs.append(str(node["customer_quote"]).strip())
    q0 = _sanitize_plain_cn_display(cust_qs[0]) if cust_qs else f"大家最常问的「{pain}」到底怎么分辨"

    if track == "creator":
        return {
            "前3秒留住新观众": [
                {
                    "type": "现场对比实测",
                    "appeal": "反常识对比",
                    "event": f"把两种常见做法摆在桌上一同实测，当场亮出{focus}的真实差距",
                    "opening": "狠数字堆前面（一开口先甩真实时间、成本或对比结果）",
                    "title": f"都说{focus}差不多，今天放一起测完才发现差这么多",
                    "outcome": "用直白对比画面在前 3 秒留住滑过的陌生观众",
                },
                {
                    "type": "拆解常见误区",
                    "appeal": "点名一类人",
                    "event": f"对着工作台手拿实物点名新手最容易花冤枉钱的三步，讲清{q0}",
                    "opening": "替观众说出心里话（一上来直接说中大家最烦的那件事）",
                    "title": f"刚开始接触{ind['industry_cn'][:4]}的人，这3个弯路我替你先踩了",
                    "outcome": "让刷到的人觉得句句说中自己，停下来看完并顺手转发",
                },
                {
                    "type": "教实用知识",
                    "appeal": "揭秘内幕",
                    "event": f"用三样随手能拿到的{mat}做演示，30 秒看懂{pain}怎么避开",
                    "opening": "不字开头（直接否定网上最容易误导人的说法）",
                    "title": f"别再照着盲目学了！30秒看懂真正省心省钱的做法",
                    "outcome": "靠低门槛实用技巧拿到高停留和高点赞",
                },
                {
                    "type": "晒实操过程",
                    "appeal": "前后反差",
                    "event": f"把调整前后的真实状态并排放在同一镜头里，记录{focus}一步步变顺的全过程",
                    "opening": "把最意外的对比结果画面直接放最开头",
                    "title": "按老办法折腾半天没用，改了这一步当场见效",
                    "outcome": "强反差开场锁住前 3 秒注意力，带出账号记忆点",
                },
            ],
            "干货有用愿收藏": [
                {
                    "type": "清单一步步教",
                    "appeal": "清单步骤",
                    "event": f"对着笔记本和手头{mat}逐项打勾，按顺序拆解{focus}的三个关键动作",
                    "opening": "直接报数给框架（今天只讲三步，照着做不翻车）",
                    "title": f"建议先存下来！{focus}照着这三步走基本不出错",
                    "outcome": "信息密、条理清，让观众愿意点收藏留着下次对照用",
                },
                {
                    "type": "实操踩坑复盘",
                    "appeal": "算钱对比",
                    "event": f"把买过用过的{mat}摊开逐个算细账，对比哪些钱真不用花",
                    "opening": "直接亮出实测花了多少钱、省下多少时间",
                    "title": "实测花掉小几百后，我把最不值得买的三样直接挑出来了",
                    "outcome": "靠真实成本账单赢取信任，显著拉高收藏与转发",
                },
                {
                    "type": "手把手示范",
                    "appeal": "拆解细节",
                    "event": f"俯拍桌面一镜到底演示遇到「{q0}」时手头每一步怎么处理",
                    "opening": "先给出最常见卡点画面，再直接给可抄作业的解法",
                    "title": "每次遇到这一步就卡住？按我这个顺序半分钟理顺",
                    "outcome": "可抄作业的保姆级细节让观众顺手收藏并反复回看",
                },
            ],
            "表达观点攒关注": [
                {
                    "type": "讲真实经历",
                    "appeal": "吐槽踩坑",
                    "event": f"坐在工作台前复盘当年刚入坑时因为轻信噱头白折腾的一次真实经历",
                    "opening": "付出代价才明白的实话（讲一件自己吃过亏才立下的原则）",
                    "title": "吃过那次亏之后我才明白：越花哨的说法越要多留个心眼",
                    "outcome": "用真情实感的态度立住个人辨识度，让人愿意点关注",
                },
                {
                    "type": "聊真实看法",
                    "appeal": "反驳误区",
                    "event": f"念出一条评论区常见争议观点，结合手里的{mat}摆事实说明为什么我不跟风",
                    "opening": "先回应质疑（直接把大家吵得最凶的一句话摆在开头）",
                    "title": "很多人劝我别讲这么直白，但我还是想把实话说透",
                    "outcome": "鲜明又不端着的真话筛选出高度认同你的铁粉",
                },
                {
                    "type": "连续专题开篇",
                    "appeal": "系列追更",
                    "event": f"把粉丝最常问的「{pain}」列成清单，开启每周一期实测连载并预告下一期",
                    "opening": "高密信息开场（今天开启系列第1期，先挑最难的一个拆）",
                    "title": "实测系列第1期：把大家最纠结的问题一个个测明白",
                    "outcome": "用连续追更感吸引路人顺手点关注等下一集",
                },
            ],
            "追更系列留老粉": [
                {
                    "type": "长期跟踪回访",
                    "appeal": "时间验证",
                    "event": f"拿出半年前测过的同款{mat}再次检验，对比长期使用后的真实变化",
                    "opening": "先展示半年后依旧顺手或翻车的实物现状",
                    "title": "半年过去了，当时推荐的那一套现在到底还扛不扛用？",
                    "outcome": "用时间验证说话，让老关注者更信任你的长期判断",
                },
                {
                    "type": "专题进阶拆解",
                    "appeal": "追更干货",
                    "event": f"承接上一期高赞反馈，把{focus}里最容易被忽略的进阶细节单独拍成续集",
                    "opening": "直接接上期评论区最高赞那个问题继续往深里聊",
                    "title": "上一期大家问最多的后续细节，今天一次补齐讲透",
                    "outcome": "加深老粉追更习惯与评论区粘性",
                },
            ],
            "评论区宠粉互动": [
                {
                    "type": "帮粉丝做选题",
                    "appeal": "点名回应",
                    "event": "随机挑出三条评论区粉丝发来的真实难题，摆在桌上逐个给出明确解法",
                    "opening": "直接念出粉丝在评论区留下的具体困扰开场",
                    "title": "评论区点菜第1波！把你们发来的三个难题一次摆平",
                    "outcome": "让观众看到留言真有回应，带火评论区互动氛围",
                },
                {
                    "type": "投票定下期",
                    "appeal": "共同参与",
                    "event": f"拿出接下来准备测试的三样{mat}摆成一排，请评论区老粉投票先测哪一个",
                    "opening": "直接把待测清单摆桌面，让观众拍板下期测谁",
                    "title": "下期先测这三样里的哪一个？评论区扣数字我听你们的",
                    "outcome": "拉高评论互动率，顺手锁定下一条高意愿选题",
                },
            ],
        }

    return {
        "拉新让更多人认识": [
            {
                "type": "晒干活过程",
                "appeal": "算钱对比",
                "event": f"老板清晨开档当面拆箱验货并对比一斤成本，把{focus}真料晒在桌上",
                "opening": "狠数字堆前面（一开口先甩真实成本或时间数字）",
                "title": f"天天说{focus}实在，今天把早上进货单和秤直接摆桌上",
                "outcome": "吸引同城路人停下来看手艺和真材实料，扩大认识你的人",
            },
            {
                "type": "聊本地同城",
                "appeal": "点名一类人",
                "event": f"在店门口一边准备开店一边点名本地常踩坑的街坊，提醒{q0}",
                "opening": "替观众说出心里话（先说出大家最烦的那件事）",
                "title": f"本地人在找{ind['industry_cn'][:4]}时，这3笔冤枉钱千万别再花",
                "outcome": "同城路人产生共鸣并转发给身边人，带来本地新客",
            },
            {
                "type": "教实用知识",
                "appeal": "揭秘内幕",
                "event": f"现场拿两样常见材料摆一起对比30秒教人一眼分真假，解决{pain}",
                "opening": "不字开头（直接否定外行最容易信错的说法）",
                "title": f"别再只看表面了！30秒教你自己摸出来到底值不值",
                "outcome": "靠实用小技巧让人顺手收藏并记住你的专业度",
            },
            {
                "type": "晒干活过程",
                "appeal": "前后反差",
                "event": f"把顾客送来前后的真实样子摆在同一画面里，记录亲手处理全过程",
                "opening": "把最意外的对比结果画面直接放最开头",
                "title": f"接手前连顾客自己都想放弃，忙活两小时后现场看变化",
                "outcome": "强反差画面留住滑过的人，顺带展示真手艺",
            },
        ],
        "建信任记住老板": [
            {
                "type": "讲真实故事",
                "appeal": "吐槽踩坑",
                "event": f"老板边收拾桌面边回忆当年刚入行时宁可亏钱重做也不糊弄的一次经历",
                "opening": "付出代价才明白的实话（讲一件自己吃过亏才立下的规矩）",
                "title": "干这行这么多年，有一次宁可倒贴重做我也不肯糊弄",
                "outcome": "让观众看到老板真实脾气和底线，觉得这人靠谱",
            },
            {
                "type": "聊行业看法",
                "appeal": "揭秘内幕",
                "event": f"拿着手头的{mat}正面回应同行低价引流套路，讲清为什么自家坚持不降配",
                "opening": "先回应质疑（直接念一条难听的评论或常见砍价再拆解）",
                "title": "有人嫌我家比别处贵几十块，我直接把里外用料拆开给你看",
                "outcome": "把挑剔观众变成认可你底线的准客户",
            },
            {
                "type": "晒干活过程",
                "appeal": "怀旧回忆",
                "event": f"记录开店第十年依然自己盯进货和收尾的日常一天，说明{focus}为啥稳",
                "opening": "高密信息叠加（时间+地点+手里正在干的难活开场）",
                "title": "早上六点半进货到晚上十点收摊，十年老店每天就盯这三件事",
                "outcome": "持续输出活生生的靠谱老板形象，加深记忆点",
            },
        ],
        "打消顾虑促咨询": [
            {
                "type": "给进店理由",
                "appeal": "算钱对比",
                "event": f"对着价目表和真实分量逐项算账，讲清不同预算进店分别怎么选最划算",
                "opening": "狠数字堆前面（直接说清人均或起步价与包含项目）",
                "title": "第一次来不知道怎么点才不花冤枉钱？按这3档选就够了",
                "outcome": "打消价格与套路顾虑，直接带来私信问价或到店核销",
            },
            {
                "type": "教实用知识",
                "appeal": "比同行更实在",
                "event": f"在操作台旁当面解答「{q0}」，顺带亮出售后兜底承诺",
                "opening": "直接念出顾客最常在评论区问的那句大实话",
                "title": f"最怕{pain}？进门前先看我这三条兜底规矩再决定",
                "outcome": "消除犹豫心态，把观望的人推进评论区咨询",
            },
            {
                "type": "给进店理由",
                "appeal": "点名一类人",
                "event": f"把门头路线、停车位置和进店后怎么接应拍成一镜，减少第一次来的陌生感",
                "opening": "替观众说出心里话（第一次进陌生店怕尴尬不知道咋办）",
                "title": "来之前不用不好意思，停好车进门直接报这句暗号就行",
                "outcome": "降低首次到店门槛，直接促进线下到店",
            },
        ],
        "照顾老客": [
            {
                "type": "讲真实故事",
                "appeal": "比同行更实在",
                "event": "遇到老顾客东西用出小毛病找回来，老板二话不说免费修好还补送小配件",
                "opening": "把老客找上门售后那句实在话直接放开头",
                "title": "三年前的老顾客今天拿回来找我，二话不说按老规矩免费弄好",
                "outcome": "让老客感到被认真对待，放心长期复购和转介绍",
            },
            {
                "type": "晒干活过程",
                "appeal": "前后反差",
                "event": "老客户定期回来复检保养，现场检查使用半年后的真实状态与细节",
                "opening": "先看半年后依然耐用的实物状态开场",
                "title": "老客用了半年回来复查，好东西耐不耐用现场拆开看就知道",
                "outcome": "用老客真实回头印证长期品质",
            },
        ],
        "宠粉互动": [
            {
                "type": "给进店理由",
                "appeal": "点名一类人",
                "event": "老板拿出即将上架的新品或改良配方，请评论区老粉提意见定最终规格",
                "opening": "你信不信对赌（请老粉帮老板拍板新东西该怎么定）",
                "title": "新做的这批货先不急着上架，评论区老铁挑顺眼的才留下来",
                "outcome": "拉高老粉评论互动和二次进店核销意愿",
            },
            {
                "type": "晒干活过程",
                "appeal": "算钱对比",
                "event": "月底整理出几份实打实的老客专属小福利，当面打包交代领取方式",
                "opening": "直接甩出这次给老粉丝留了多少份实在福利",
                "title": "老朋友来店里别空手走，这周留好的实惠直接按清单领",
                "outcome": "激活沉默老客重新联系或到店核销",
            },
        ],
    }


def build_4w_calendar(
    pipeline_dir: Path,
    *,
    track: str = "store",
    stage: int = 1,
    industry: str = "general",
    topic: str = "",
    offer: str = "",
    raw_intel: Optional[Dict[str, Any]] = None,
    weeks: int = 4,
    per_week: int = 3,
    custom_events: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """生成 4 周（12–16 条）大白话内容日历（00_content_calendar_4w.md + .json），内建事件一句话与黑话清零校验。"""
    pipeline_dir = Path(pipeline_dir)
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    if weeks != 4:
        raise ValueError(f"4 周日历固定为 4 周，收到 weeks={weeks}")
    if per_week not in (3, 4):
        raise ValueError(f"每周条数须为 3 或 4（共 12–16 条），收到 per_week={per_week}")
    total_items = weeks * per_week
    if not 12 <= total_items <= 16:
        raise ValueError(f"4 周总条数须在 12–16 条之间，当前={total_items}")

    goals = _allocate_stage_goals(stage, total_items, track=track)
    templates = _default_calendar_templates(track, industry, topic, offer, raw_intel)
    shoot_pool = _CREATOR_SHOOTING_SUGGESTIONS if track == "creator" else _SHOOTING_SUGGESTIONS
    stage_ratios = _stage_ratios_for(track)
    stage_names = _stage_names_for(track)
    counters: Dict[str, int] = {}

    rows: List[Dict[str, Any]] = []
    for idx in range(total_items):
        week_no = (idx // per_week) + 1
        in_week_no = (idx % per_week) + 1
        goal = goals[idx]
        pool = templates[goal]
        c_idx = counters.get(goal, 0)
        counters[goal] = c_idx + 1
        tpl = pool[c_idx % len(pool)]

        custom = (custom_events[idx] if custom_events and idx < len(custom_events) else {}) or {}
        if custom_events is not None and idx < len(custom_events):
            # 若调用方传入自定义条目，必须提供合法且非空的事件一句话
            raw_evt = custom.get("one_sentence_event") or custom.get("event") or ""
            event_desc = validate_one_sentence_event(raw_evt, item_label=f"第{week_no}周第{in_week_no}条")
        else:
            event_desc = validate_one_sentence_event(tpl["event"], item_label=f"第{week_no}周第{in_week_no}条")

        row = {
            "index": idx + 1,
            "week": week_no,
            "slot_label": f"第{week_no}周 · 第{in_week_no}条",
            "goal_plain": str(custom.get("goal_plain") or goal),
            "script_type_plain": str(custom.get("script_type_plain") or tpl["type"]),
            "appeal_plain": str(custom.get("appeal_plain") or tpl["appeal"]),
            "one_sentence_event": event_desc,
            "opening_method": str(custom.get("opening_method") or tpl["opening"]),
            "shooting_suggestion": str(custom.get("shooting_suggestion") or shoot_pool[idx % len(shoot_pool)]),
            "title": str(custom.get("title") or tpl["title"]),
            "expected_outcome": str(custom.get("expected_outcome") or tpl["outcome"]),
        }
        for k, v in row.items():
            if isinstance(v, str):
                validate_plain_cn(v, context=f"第{week_no}周第{in_week_no}条.{k}")
        rows.append(row)

    verified_intel = bool((raw_intel or {}).get("verified_by_real_users"))
    honest_note = (
        "已参考导入的真实评论或观众提问优先安排选题。"
        if verified_intel
        else (
            "⚠️ 实话提醒：当前还没导入真实评论区或粉丝提问，以下 4 周选题先按行业常见场景推演，还没经过真实观众反馈验证。"
            if track == "creator"
            else "⚠️ 实话提醒：当前还没导入真实评论区或客服记录，以下 4 周选题先按行业常见场景推演，还没经过真实顾客提问验证。"
        )
    )
    ratio_desc = " + ".join(f"{int(round(r * 100))}% {g}" for g, r in stage_ratios[stage])
    goal_counts: Dict[str, int] = {}
    for r in rows:
        goal_counts[r["goal_plain"]] = goal_counts.get(r["goal_plain"], 0) + 1

    payload: Dict[str, Any] = {
        "step": "00_content_calendar_4w",
        "track": track,
        "stage": stage,
        "stage_name_cn": stage_names[stage],
        "stage_ratio_cn": ratio_desc,
        "weeks": weeks,
        "per_week": per_week,
        "total_items": total_items,
        "goal_counts": goal_counts,
        "verified_by_real_users": verified_intel,
        "honest_note": honest_note,
        "columns_cn": [
            "周次/序号",
            "这条视频干嘛用",
            "怎么拍的类型",
            "靠什么吸引人",
            "一句话讲清什么事",
            "开头抓人写法",
            "拍法建议",
            "选题标题",
            "预期带来什么结果",
        ],
        "items": rows,
    }

    md_lines = [
        "# 4 周大白话内容日历（按阶段配比直出可拍）",
        "",
        f"- **当前成长阶段**：{stage_names[stage]}",
        f"- **发片配比**：{ratio_desc}（共 {weeks} 周 × 每周 {per_week} 条 = **{total_items} 条**）",
        f"- **各用途条数**：{' ｜ '.join(f'{k} {v} 条' for k, v in goal_counts.items())}",
        f"- **依据说明**：{honest_note}",
        "",
        "| 周次/序号 | 这条视频干嘛用 | 怎么拍的类型 | 靠什么吸引人 | 一句话讲清什么事 | 开头抓人写法 | 拍法建议 | 选题标题 | 预期带来什么结果 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for r in rows:
        cells = [
            r["slot_label"],
            r["goal_plain"],
            r["script_type_plain"],
            r["appeal_plain"],
            r["one_sentence_event"],
            r["opening_method"],
            r["shooting_suggestion"],
            r["title"],
            r["expected_outcome"],
        ]
        safe_cells = [c.replace("|", "｜") for c in cells]
        md_lines.append("| " + " | ".join(safe_cells) + " |")
    md_lines.append("")

    md_text = "\n".join(md_lines)
    validate_plain_cn(md_text, "00_content_calendar_4w.md")

    write_json(pipeline_dir / "00_content_calendar_4w.json", payload)
    (pipeline_dir / "00_content_calendar_4w.md").write_text(md_text, encoding="utf-8")
    return payload


def _trim_to_clause(text: str, max_chars: int = 16, fallback: str = "") -> str:
    """按标点、连接词或完整词边界收束短语，避免硬截断产生半截词。"""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return fallback
    # 1) 优先按从句标点切分，保留完整首句/短语组合（不超 max_chars）
    parts = [p.strip() for p in re.split(r"[，。！？、；：,;!?\n]+", clean) if p.strip()]
    if not parts:
        return fallback
    head = parts[0]
    if len(head) <= max_chars:
        acc = head
        for nxt in parts[1:]:
            if len(acc) + 1 + len(nxt) <= max_chars:
                acc = f"{acc}、{nxt}"
            else:
                break
        return acc
    # 2) 首段超长无标点时，优先在中文连接词/介词前断开（保持动宾完整）
    for m in reversed(list(re.finditer(r"(?:并|与|和|再|还|把|给|或)", head))):
        pos = m.start()
        if 6 <= pos <= max_chars:
            return head[:pos]
    # 3) 兜底尝试按分词词界收束，保证不拦腰劈开双字/多字词
    try:
        import jieba  # 可选依赖，仅无标点/连接词超长句时按需加载
        acc = ""
        for tok in jieba.cut(head, cut_all=False):
            if acc and len(acc) + len(tok) > max_chars:
                break
            acc += tok
        if 6 <= len(acc) <= max_chars:
            return acc
    except Exception:
        pass
    return head[:max_chars]


def _build_first_script_sentences(item: Dict[str, Any], positioning: Dict[str, Any]) -> List[Dict[str, Any]]:
    track = str(positioning.get("track") or "store")
    ind_cfg = _industry_defaults_for(track, str(positioning.get("industry") or "general"))
    two_q = positioning.get("business_two_questions") or {}
    offer = _trim_to_clause(str(two_q.get("what_to_sell") or ind_cfg["offer"]), max_chars=16, fallback=ind_cfg["offer"])
    years = str(((positioning.get("homepage_four_pieces") or {}).get("bio_four_lines") or [""])[0])
    m_yr = re.search(r"(\d+\s*年)", years)
    yr_token = m_yr.group(1).replace(" ", "") if m_yr else ("5年" if track == "creator" else "8年")
    evt = str(item.get("one_sentence_event") or "先把真东西摆上桌")
    short_evt = _trim_to_clause(evt, max_chars=16, fallback="把真实过程和对比摆桌上")
    short_title = _trim_to_clause(str(item.get("title") or evt), max_chars=16, fallback=short_evt)
    ep_idx = int(item.get("index") or 1)

    if track == "creator":
        openings = [
            f"研究这块{yr_token}了，今天把实测真相摊开聊。",
            f"先看这个真实对比：{short_title}。",
            f"第 {ep_idx} 条实话提醒，做之前先看这一眼。",
        ]
        return [
            {"id": "s1", "text": openings[(ep_idx - 1) % len(openings)], "emotion": "hook"},
            {"id": "s2", "text": f"别光听说法，直接看我手头这组：{short_evt}。", "emotion": "info"},
            {"id": "s3", "text": "网上讲得再天花乱坠，自己上手对比过才算数。", "emotion": "twist"},
            {"id": "s4", "text": f"我做分享只认一条理：{offer}。", "emotion": "persona"},
            {"id": "s5", "text": "你平时最常卡在哪一步？评论区告诉我，下期接着拆。", "emotion": "cta"},
        ]

    return [
        {"id": "s1", "text": f"做这行{yr_token}了，今天直接把话摊开说。" if ep_idx == 1 else f"今天聊第 {ep_idx} 件实在事：{short_title}。", "emotion": "hook"},
        {"id": "s2", "text": f"不信的话，看我手上这件：{short_evt}。", "emotion": "info"},
        {"id": "s3", "text": "别再只听别人吹，自己摸一下才算数。", "emotion": "twist"},
        {"id": "s4", "text": f"我们店就认一条理：{offer}。", "emotion": "persona"},
        {"id": "s5", "text": "你平时买的时候最怕哪一点？留言告诉我。", "emotion": "cta"},
    ]


def _build_episode_shots(item: Dict[str, Any], pure_lines: List[str], track: str) -> List[Dict[str, Any]]:
    evt_clause = _trim_to_clause(item.get("one_sentence_event", ""), max_chars=22, fallback="真实过程和对比细节")
    if track == "creator":
        s1_what = f"出镜人微侧身面对镜头，把「{evt_clause}」直接做出来或拿在手里说第一句"
        s3_role = "桌面/生活场景实拍（证明真实靠谱）"
        s3_what = "工作桌面、常用工具、对比笔记或日常真实环境，让观众一眼看出你是真懂真用"
        s3_framing = "退后两步用主摄 1x 拍清环境与桌面全貌，不开广角防变形，主体放中上"
        s4_what = "回到真人面对镜头，重申自己的核心观点并抛一个具体问题引发评论区讨论"
    else:
        s1_what = f"主理人微侧身面对镜头，把「{evt_clause}」直接做出来或拿在手里说第一句"
        s3_role = "门店/干活场景实拍（证明真实靠谱）"
        s3_what = "门头、操作台、工作桌面或顾客实景，让观众一眼看出你是真干活"
        s3_framing = "退后三步用主摄 1x 拍全貌，不开广角防变形，招牌或主体放中上"
        s4_what = "回到真人面对镜头，重申自己的做事底线并抛一个具体问题让评论区聊起来"

    return [
        {
            "shot_no": 1,
            "role": "真人出镜 · 开头 3 秒抓人第一句",
            "what": s1_what,
            "angle_framing": "手机立在眼睛齐高、微侧 15–30° 别死板正怼脸，离人一个手臂远，头顶留一拃空隙",
            "duration_sec": 4.5,
            "backup_takes": 3,
            "diagram_type": "portrait_hook",
            "phone_tips": "竖屏 1080p/30fps（关美颜），脸朝窗户自然光，说错别停直接重念那一句",
            "spoken_line": pure_lines[0] if pure_lines else item["title"],
        },
        {
            "shot_no": 2,
            "role": "细节特写补拍（必须录进现场动作声）",
            "what": "近距离拍实物细节、手里操作动作或单据物证，把现场真声一起录进去",
            "angle_framing": "手机抬高一拃 45° 俯拍，离主体两掌宽，点屏幕锁死对焦与亮度",
            "duration_sec": 5.0,
            "backup_takes": 2,
            "diagram_type": "closeup_detail",
            "phone_tips": "特写务必手肘贴桌稳住，头尾各停稳 1.0 秒再收机（共留 +2.0 秒剪辑余量）",
            "spoken_line": pure_lines[1] if len(pure_lines) > 1 else item["one_sentence_event"],
        },
        {
            "shot_no": 3,
            "role": s3_role,
            "what": s3_what,
            "angle_framing": s3_framing,
            "duration_sec": 5.5,
            "backup_takes": 2,
            "diagram_type": "wide_scene",
            "phone_tips": "边走边拍允许自然轻微手持呼吸感，开头收尾各停稳 1 秒",
            "spoken_line": pure_lines[2] if len(pure_lines) > 2 else "展示真实环境与操作过程",
        },
        {
            "shot_no": 4,
            "role": "真人出镜 · 结尾表态与引导留言",
            "what": s4_what,
            "angle_framing": "身体略微侧转，离手机一个手臂远平视，眼神看镜头小圆孔",
            "duration_sec": 5.0,
            "backup_takes": 2,
            "diagram_type": "portrait_hook",
            "phone_tips": "说完最后一个字微笑停满 1.0–2.0 秒再关录制，防止手挡脸",
            "spoken_line": pure_lines[-1] if pure_lines else "欢迎留言告诉我你最关心的问题",
        },
    ]


def _write_entry_new_confirm_plan(
    pipeline_dir: Path,
    *,
    positioning: Dict[str, Any],
    calendar: Dict[str, Any],
    first_item: Dict[str, Any],
    pure_lines: List[str],
    lint_res: Dict[str, Any],
    style_label: str,
    shot_count: int,
    raw_intel: Optional[Dict[str, Any]] = None,
    script_items: Optional[List[Dict[str, Any]]] = None,
    inventory: Optional[Dict[str, Any]] = None,
) -> Path:
    hp = positioning.get("homepage_four_pieces") or {}
    eta = estimate_task_eta("inventory", duration_sec=25.0, clip_count=shot_count)
    verified_intel = bool(calendar.get("verified_by_real_users"))
    track = str(positioning.get("track") or "store")
    honest_warn = (
        "已导入真实观众/顾客原话作为选题依据。"
        if verified_intel
        else (
            "当前**还没有收到你拍好的视频素材，也还没有导入真实评论区/粉丝提问**；下方内容先按行业实操推演并待你拍板。"
            if track == "creator"
            else "当前**还没有收到你拍好的视频素材，也还没有导入真实顾客评论/客服提问**；下方内容先按行业实操推演并待你拍板。"
        )
    )

    lines = [
        "# 从零起号开拍前确认单（还没正式开拍，先看这一页）",
        "",
        f"> {honest_warn}",
        "",
        "## 1. 账号主页门面与发片节奏",
        f"- **建议账号名称**：`{hp.get('account_name', '')}`",
        f"- **默认成片画面风格**：{style_label}（拍完素材后可随时换款）",
        f"- **4 周发片规划**：已生成 `{calendar.get('total_items', 12)}` 条（{calendar.get('stage_ratio_cn', '')}），完整表格见 `00_content_calendar_4w.md`",
        f"- **逐条分集拍摄卡**：已为全部 `{calendar.get('total_items', 12)}` 条生成独立台词与拍摄卡，放在 `calendar_cards/` 下按第 1–{calendar.get('total_items', 12)} 集查阅",
        f"- **预计后续剪辑耗时**：拍好回传素材后约 **{eta.get('eta_cn', '1 分钟内')}** 出初剪",
        "",
        "## 2. 第一条开拍视频「事件一句话」自检",
        f"- **这条视频干嘛用**：{first_item.get('goal_plain', '')}（{first_item.get('script_type_plain', '')}）",
        f"- **一句话讲清什么事**：{first_item.get('one_sentence_event', '')}",
        f"- **选题标题**：{first_item.get('title', '')}",
        f"- **口播稿体检**：必改 {lint_res.get('error_count', 0)} 处 / 优化提醒 {lint_res.get('warn_count', 0)} 处（已导出照念顺口稿 `00_口播纯享稿.txt` 与 `00_拍摄执行方案.md`）",
        "",
        "## 3. 第一条试拍口播稿（逐句核对）",
        *[f"{i}. {ln}" for i, ln in enumerate(pure_lines, start=1)],
        "",
        "## 4. 手机拍摄任务卡已备好",
        f"- 已按这套台词准备 **{shot_count} 个镜头** 拍摄清单（`shot_card.md` + `shot_sketches/*.svg` 构图示意）。",
        "- 建议拍法：" + str(first_item.get("shooting_suggestion") or "边干活边拍"),
    ]

    next_sec = 5
    extra_lines, next_sec, _ = render_confirm_plan_intel_sections(
        start_sec_no=next_sec,
        raw_intel=raw_intel,
        script_items=script_items if script_items is not None else [{"text": ln} for ln in pure_lines],
        inventory=inventory,
        track=track,
    )
    lines.extend(extra_lines)

    lines.extend([
        "",
        f"## {next_sec}. 下一步只需要回一个字母",
        "- **回 A**：账号定位、4 周计划和第一条台词没问题，我这就照着 `shot_card.md` 去拍",
        "- **回 B**：想改掉哪几条选题或修改口播里的某几句话，直接告诉我",
        "- **回 C**：不想真人出镜拍了，改走全画面特写或动态图解路线",
        "",
    ])
    md_text = "\n".join(lines)
    validate_plain_cn(md_text, "00_confirm_plan.md")
    out_p = pipeline_dir / "00_confirm_plan.md"
    out_p.write_text(md_text, encoding="utf-8")
    return out_p


def run_entry_new_planning(
    pipeline_dir: Path,
    *,
    track: str = "store",
    style_id: Optional[str] = None,
    account_name: str = "",
    industry: str = "general",
    stage: int = 1,
    offer: str = "",
    topic: str = "",
    platform: str = "douyin",
    raw_intel_path: Optional[Path] = None,
    script_json_path: Optional[Path] = None,
    per_week: int = 3,
    city: str = "",
    audience: str = "",
) -> Dict[str, Any]:
    """入口 1 一站式策划：账号定位四件套 + 4 周大白话日历 + 首条口播稿体检导出 + 手机拍摄任务卡 + 确认单。"""
    pipeline_dir = Path(pipeline_dir)
    pipeline_dir.mkdir(parents=True, exist_ok=True)

    raw_intel: Dict[str, Any] = {
        "step": "00_raw_intel",
        "track": track,
        "target_platform": str(platform or "").strip().lower(),
        "verified_by_real_users": False,
        "utterance_count": 0,
        "pain_keywords": [],
        "customer_questions": [],
        "proof_assets": [],
        "objection_graph": [],
        "verifiable_facts_ledger": [],
    }
    if raw_intel_path and Path(raw_intel_path).is_file():
        dst_intel = pipeline_dir / "00_raw_intel.json"
        if Path(raw_intel_path).resolve() != dst_intel.resolve():
            shutil.copy2(raw_intel_path, dst_intel)
        raw_intel = read_json(dst_intel)
    elif (pipeline_dir / "00_raw_intel.json").is_file():
        raw_intel = read_json(pipeline_dir / "00_raw_intel.json")
    else:
        write_json(pipeline_dir / "00_raw_intel.json", raw_intel)

    positioning = build_account_positioning(
        pipeline_dir,
        track=track,
        account_name=account_name,
        industry=industry,
        offer=offer,
        audience=audience,
        city=city,
    )
    calendar = build_4w_calendar(
        pipeline_dir,
        track=track,
        stage=stage,
        industry=industry,
        topic=topic,
        offer=offer,
        raw_intel=raw_intel,
        per_week=per_week,
    )
    first_item = calendar["items"][0]

    script_items: List[Dict[str, Any]] = []
    if script_json_path and Path(script_json_path).is_file():
        raw_sc = read_json(Path(script_json_path))
        script_items = list(
            raw_sc.get("sentences") or raw_sc.get("segments") or []
            if isinstance(raw_sc, dict)
            else raw_sc
        )
    if not script_items:
        script_items = _build_first_script_sentences(first_item, positioning)

    lint_res = lint_script(script_items, raw_intel=raw_intel)
    (pipeline_dir / "00_script_lint.md").write_text(
        render_lint_markdown(lint_res, raw_intel),
        encoding="utf-8",
    )
    exp_script = export_script_deliverables(
        pipeline_dir,
        title=first_item["title"],
        sentences=script_items,
        platform=platform or "douyin",
        proof_assets=raw_intel.get("proof_assets"),
    )

    pure_lines = [
        ln.strip()
        for ln in Path(exp_script["pure_script_txt"]).read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]

    shots = _build_episode_shots(first_item, pure_lines, track=track)
    shot_card_md = pipeline_dir / "shot_card.md"
    eff_ind = industry if industry in INDUSTRY_DEFAULTS else "general"
    generate_shot_card(
        shot_card_md,
        title=first_item["title"],
        track=track,
        shots=shots,
        industry=eff_ind,
        voice_locked=False,
    )

    # 按 4 周日历逐条产出分集口播稿、分镜与拍摄任务卡
    cards_dir = pipeline_dir / "calendar_cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    episode_cards: List[Dict[str, Any]] = []
    for item in calendar["items"]:
        ep_idx = int(item["index"])
        ep_dir = cards_dir / f"ep_{ep_idx:02d}"
        ep_dir.mkdir(parents=True, exist_ok=True)
        if ep_idx == 1 and script_json_path and Path(script_json_path).is_file():
            ep_script = script_items
        else:
            ep_script = _build_first_script_sentences(item, positioning)
        write_json(ep_dir / "script_sentences.json", {"index": ep_idx, "title": item["title"], "sentences": ep_script})
        ep_lint = lint_script(ep_script, raw_intel=raw_intel)
        (ep_dir / "00_script_lint.md").write_text(
            render_lint_markdown(ep_lint, raw_intel),
            encoding="utf-8",
        )
        ep_exp = export_script_deliverables(
            ep_dir,
            title=item["title"],
            sentences=ep_script,
            platform=platform or "douyin",
            proof_assets=raw_intel.get("proof_assets"),
        )
        ep_pure_lines = [
            ln.strip()
            for ln in Path(ep_exp["pure_script_txt"]).read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        ep_shots = _build_episode_shots(item, ep_pure_lines, track=track)
        ep_card_md = ep_dir / "shot_card.md"
        generate_shot_card(
            ep_card_md,
            title=item["title"],
            track=track,
            shots=ep_shots,
            industry=eff_ind,
            voice_locked=False,
        )
        episode_cards.append({
            "index": ep_idx,
            "week": item["week"],
            "slot_label": item["slot_label"],
            "goal_plain": item["goal_plain"],
            "title": item["title"],
            "one_sentence_event": item["one_sentence_event"],
            "shooting_suggestion": item["shooting_suggestion"],
            "pure_script_txt": ep_exp["pure_script_txt"],
            "execution_plan_md": ep_exp["execution_plan_md"],
            "script_lint_md": str(ep_dir / "00_script_lint.md"),
            "shot_card_md": str(ep_card_md),
            "shot_card_json": str(ep_card_md.with_suffix(".json")),
            "shots": ep_shots,
        })

    eff_style_id = style_id or default_style_id(track)
    inv_doc = read_json(pipeline_dir / "00_inventory.json") if (pipeline_dir / "00_inventory.json").is_file() else None
    confirm_md = _write_entry_new_confirm_plan(
        pipeline_dir,
        positioning=positioning,
        calendar=calendar,
        first_item=first_item,
        pure_lines=pure_lines,
        lint_res=lint_res,
        style_label=_safe_style_label(eff_style_id, track),
        shot_count=len(shots),
        raw_intel=raw_intel,
        script_items=script_items,
        inventory=inv_doc,
    )

    return {
        "positioning_md": str(pipeline_dir / "00_account_positioning.md"),
        "positioning_json": str(pipeline_dir / "00_account_positioning.json"),
        "calendar_md": str(pipeline_dir / "00_content_calendar_4w.md"),
        "calendar_json": str(pipeline_dir / "00_content_calendar_4w.json"),
        "pure_script_txt": exp_script["pure_script_txt"],
        "execution_plan_md": exp_script["execution_plan_md"],
        "script_lint_md": str(pipeline_dir / "00_script_lint.md"),
        "shot_card_md": str(shot_card_md),
        "shot_card_json": str(shot_card_md.with_suffix(".json")),
        "confirm_plan_md": str(confirm_md),
        "episode_cards_dir": str(cards_dir),
        "episode_cards": episode_cards,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="入口 1：账号主页四件套定位、4 周大白话内容日历与开拍筹备")
    parser.add_argument("--pipeline-dir", required=True, type=Path, help="项目 pipeline 目录")
    parser.add_argument("--track", choices=["store", "creator"], default="store", help="账号方向：store(门店) / creator(个人博主)")
    parser.add_argument("--account-name", default="", help="建议或已有账号名称")
    parser.add_argument(
        "--industry",
        default="general",
        help="行业标识（general / catering / coffee_bakery / home_furnishing / auto_repair / beauty_salon / retail_apparel / fitness_sports / pet_service / medical_clinic / education_art / local_lifestyle）",
    )
    parser.add_argument("--stage", type=int, choices=[1, 2, 3], default=1, help="账号成长阶段（1冷启动/2稳态成长/3成熟复购）")
    parser.add_argument("--offer", default="", help="主打卖点/产品或服务（客户要买什么）")
    parser.add_argument("--topic", default="", help="首轮聚焦话题")
    parser.add_argument("--city", default="", help="所在城市或同城区域")
    parser.add_argument("--audience", default="", help="主要客群/受众描述（要赚谁的钱）")
    parser.add_argument("--platform", default="douyin", help="目标发布平台")
    parser.add_argument("--raw-intel", help="可选：00_raw_intel.json 路径")
    parser.add_argument("--script-json", help="可选：首条试拍口播稿 JSON")
    parser.add_argument("--per-week", type=int, choices=[3, 4], default=3, help="每周发片条数（3 或 4，对应 4 周 12 或 16 条）")
    args = parser.parse_args()

    res = run_entry_new_planning(
        args.pipeline_dir,
        track=args.track,
        account_name=args.account_name,
        industry=args.industry,
        stage=args.stage,
        offer=args.offer,
        topic=args.topic,
        platform=args.platform,
        raw_intel_path=Path(args.raw_intel) if args.raw_intel else None,
        script_json_path=Path(args.script_json) if args.script_json else None,
        per_week=args.per_week,
        city=args.city,
        audience=args.audience,
    )
    print(f"[plan_account_calendar] 已生成定位、4周日历、口播纯享稿与拍摄任务卡 -> {res['confirm_plan_md']}")


if __name__ == "__main__":
    main()
