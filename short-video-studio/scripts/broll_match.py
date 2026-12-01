#!/usr/bin/env python3
"""
[B-roll 选片的语义匹配器：按这句台词「讲了什么画面」排序素材]

根因说明：当选片环节不看画面描述、只按「谁更稳、谁更锐、谁用得少」轮转素材池时，
很容易出现台词讲「室内座位/装潢」却配了航拍外景、台词讲「特色菜品/原料」却配了大楼外观的错位。

本模块统一提供离线概念空间语义匹配与兼容审计接口：给定一句台词 + 一批候选素材
（带 scene_tags_zh / description / note / OCR / 时长 / 清晰度 / 稳定性），
算出「这条画面像不像在说这句台词」，并排出先后。

设计原则：
1. **纯离线、确定性、无网络、不调大模型**——同样的输入永远同一结果，可复现、可审计。
2. **概念空间而不是字面 tag**：台词是主题词（卡座/装潢/食材/工位），素材侧是画面描述
   （「室内卡座空间」「施工现场远眺」），两边字面未必相交，靠同义词表 + 概念表 + 具象实词搭桥。
3. **粤语要能读**：口播里满是「嘅/咗/喺/𠮶/啲」，剥掉虚词后概念才抽得出来。
4. **档位要诚实**：素材侧真的没有可用描述，或描述与台词没有公共概念，就是 `none`，
   不许为了好看硬凑 `hit`（下游门禁就是查这个，宁可 FAIL 也不许编）。
5. **Agent 覆盖**：若流水线里已经有 `04b_broll_choice.json`（Agent 逐句指定了素材），
   优先采信它，并在结果里标 `source="agent"`，方便回溯「这条是谁选的」。

对外主入口：`score_clip()` 单条打分，`rank_pool()` 整池排序，`match_broll()` 直接取最优，
`check_semantic_gate()` 门禁判定（fail-closed）；同时提供 `relate()`、`legacy_score()`、
`summarize()`、`evaluate_edl()` 供旧 `broll_semantics` 兼容层直接复用。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量集中定义：改权重/阈值只动这里
# ---------------------------------------------------------------------------
AGENT_CHOICE_FILE = "04b_broll_choice.json"

TIER_HIT = "hit"
TIER_WEAK = "weak"
TIER_NONE = "none"

# 档位阈值：**具体**概念对上才算 hit（0.62×kind 系数）；只有泛场景词沾上（如一句讲门头外立面、
# 画面只有「门店」两个字）落在 weak——「同场景」不等于「对得上这句话」。
HIT_MIN = 0.60
WEAK_MIN = 0.18
HIT = HIT_MIN
WEAK = WEAK_MIN

# 打分：强概念按命中顺序递减（第一项最值钱），弱概念与整句重叠只做补充
STRONG_WEIGHTS: Tuple[float, ...] = (0.62, 0.20, 0.08)
# 软命中：概念对上了，但有一边只用了泛称（台词说「门头外立面」，画面标签只有「门店」）
# 这种只能算「同场景」，不能算「对得上这句话」
SOFT_WEIGHTS: Tuple[float, ...] = (0.30, 0.10)
SOFT_CAP = 0.32
SOFT_TERM_FACTOR = 0.55
WEAK_EACH = 0.10
WEAK_CAP = 0.20
# 概念越具体越可信：具体物件/食材/菜名 > 动作 > 泛场景 > 纯人物 > 抽象意图。
# 否则「招牌」碰上一张门店外景就能压过「虾饺」碰上一笼真饺子。
KIND_FACTOR: Dict[str, float] = {
    "entity": 1.00, "action": 0.95, "scene": 0.85, "person": 0.80, "intent": 0.70,
}
KIND_CN: Dict[str, str] = {
    "entity": "实体", "scene": "场景", "action": "动作", "intent": "意图", "person": "人物",
}
OVERLAP_WEIGHT = 0.12
OVERLAP_MIN = 0.25
AGENT_SCORE_BONUS = 0.04  # 标签来自抽帧判读时才加，且只加在「已经有命中」的分数上

# 排序用（语义分是主序，以下只做同分裁决/硬约束）
QUALITY_SHARP_DIV = 200.0
QUALITY_SHARP_CAP = 6.0
QUALITY_STAB = 4.0
AGENT_LABEL_RANK_BONUS = 3.0
REUSE_PEN = 12.0
SHORT_PEN = 15.0
TINY_DUR_SEC = 1.2

# 门禁：默认 fail-closed。命中率不够、或「无依据」镜头超过 1/4，就必须 FAIL
MAX_NONE_RATIO = 0.25
MIN_HIT_RATIO = 0.45

# ---------------------------------------------------------------------------
# 小概念表：concept -> 会出现在台词或素材描述里的字面
#   terms   = 判定「命中这个概念」的字面
#   related = 只能算「沾边」(weak) 的相邻概念名
# 只收「画面能拍出来」的名词/动作；景别词（近景/特写/全景）故意不收——
# 它们每条描述都有，收进来等于给所有素材加分，等于没匹配。
# ---------------------------------------------------------------------------
_CONCEPTS: Dict[str, Dict[str, Any]] = {
    # ---- 门店 / 空间 ----
    "座位卡座": {
        "kind": "entity",
        "terms": ("卡座", "卡位", "散台", "雅座", "座位", "餐桌", "餐台", "台位", "booth"),
        "related": ("空间挑空", "门店外景"),
    },
    "空间挑空": {
        "kind": "entity",
        "terms": ("中空", "挑空", "挑高", "空间展示", "空间", "大厅", "大堂", "厅面", "空旷", "空场地", "毛坯"),
        "related": ("门店外景", "装修进度"),
    },
    "灯笼装饰": {
        "kind": "entity",
        "terms": ("灯笼", "灯饰", "吊灯", "挂饰", "装饰", "造型", "圆窗", "花窗", "圆环", "摆件"),
        "related": ("岭南风格", "装修进度"),
    },
    "岭南风格": {
        "kind": "entity",
        "terms": ("岭南", "中式", "古风", "国潮", "元素"),
        "related": ("灯笼装饰", "装修进度"),
    },
    "门店外景": {
        "kind": "entity",
        # 「招牌」不收：台词里的「招牌菜」和画面里的「招牌」是两回事，收进来只会让门店外景
        # 抢走讲菜品的句子
        "terms": ("门头", "店招", "外立面", "建筑外观", "大楼", "商业街",
                  "店面", "店铺", "酒楼", "食府"),
        # 泛称：店面可以是任何店，「门店」两个字不足以证明画面就是这句说的那家店
        "weak_terms": ("门店", "餐厅", "品牌", "商标", "店"),
        "related": ("街区客流", "座位卡座"),
    },
    "街区客流": {
        "kind": "scene",
        "terms": ("街道", "路人", "客流", "路过", "门口", "广场", "街头"),
        "related": ("门店外景",),
    },
    # ---- 后厨 / 出品 ----
    "厨房后厨": {
        "kind": "entity",
        "terms": ("厨房", "后厨", "灶台", "明档", "备菜", "操作台", "厨师", "案板"),
        "related": ("手工现做", "出餐成品"),
    },
    "手工现做": {
        "kind": "action",
        "terms": ("手工", "现做", "现点", "现制", "现包", "现切", "现杀", "现蒸", "现炸",
                  "包饺子", "包馅", "擀皮", "捏合", "切肉", "切鱼", "剁", "刀工", "手部特写"),
        "related": ("厨房后厨", "点心虾饺"),
    },
    "烹饪火候": {
        "kind": "entity",
        "terms": (
            "炭火", "明火", "炭烤", "烧烤", "烤炉", "烤肉", "烤制", "炙烤",
            "火候", "油锅", "爆炒", "翻炒", "煎炸", "油炸", "焖炖", "炖煮",
            "卤制", "腌制", "铁板",
        ),
        "related": ("厨房后厨", "手工现做", "出餐成品"),
    },
    "点心虾饺": {
        "kind": "entity",
        "terms": ("虾饺", "饺子", "蒸饺", "煎饺", "点心", "蒸笼", "烧卖", "虾"),
        "related": ("手工现做", "早茶饮茶"),
    },
    "排骨凤爪叉烧": {
        "kind": "entity",
        # 不收单字「包」：会误命中「包饺子/包馅/包装」
        "terms": ("排骨", "凤爪", "叉烧", "叉烧包", "包子", "肠粉", "干炒", "炒面", "牛河", "烧味"),
        "related": ("点心虾饺", "早茶饮茶"),
    },
    "早茶饮茶": {
        "kind": "entity",
        "terms": ("早茶", "饮茶", "喝茶", "叹茶", "一盅两件", "茶市", "茶"),
        "related": ("点心虾饺", "排骨凤爪叉烧"),
    },
    "出餐成品": {
        "kind": "entity",
        "terms": ("出餐", "成品", "摆盘", "上菜", "蒸菜", "菜品"),
        # 锅盖/蒸汽本身高度泛化，避免不同菜品仅靠蒸汽压倒物种冲突
        "weak_terms": ("热气", "蒸汽", "揭锅", "锅盖"),
        "related": ("厨房后厨", "点心虾饺"),
    },
    # ---- 食材 / 生鲜 ----
    "禽类家禽": {
        "kind": "entity",
        "terms": ("蒸鸡", "活鸡", "鸡群", "喂鸡", "捉鸡", "抓鸡", "走地鸡", "养殖场", "山上",
                  "白切鸡", "烧鸡", "烤鸡", "鸡"),
        "related": ("食材", "出餐成品"),
    },
    "鱼池海鲜": {
        "kind": "entity",
        "terms": ("鱼池", "海鲜", "海鲜区", "活鱼", "水族箱", "水池", "带子", "蚌", "蟹", "鱼", "水台"),
        "related": ("食材",),
    },
    "食材": {
        "kind": "entity",
        # 「新鲜/溯源」是品质词不是物件：收了它们，「养殖场溯源」会因为「这句说新鲜」判成对上
        "terms": ("食材", "原料", "生肉", "肉片", "禽肉", "金针菇",
                  "羊排", "牛排", "猪排", "排骨", "牛肉", "猪肉", "羊肉", "鸡肉", "青菜", "蔬菜"),
        "related": ("厨房后厨", "出餐成品"),
    },
    # ---- 装修 / 施工 ----
    "装修进度": {
        # 装修/施工/进度 是本句的具体主题（不是泛场景），按具体概念计分
        "kind": "entity",
        # 不收「现场」：几乎每段装修素材都带这两个字，收进来等于给所有素材加分
        "terms": ("装修", "施工", "进度", "工地", "板材", "瓷砖", "管道", "脚手架", "立柱",
                  "墙面", "工艺", "建材", "搬木板", "搬运", "框架", "盯工"),
        "related": ("人物现场解说", "门店外景"),
    },
    "人物现场解说": {
        "kind": "action",
        "terms": ("现场解说", "讲解", "指引", "看图纸", "图纸", "色卡", "选材", "设计细节", "沟通"),
        "related": ("装修进度", "团队工人"),
    },
    "团队工人": {
        "kind": "action",
        "terms": ("工人", "团队", "施工人员", "工匠", "师傅", "管家"),
        "related": ("装修进度",),
    },
    # ---- 航拍 / 宏观 ----
    "航拍": {
        "kind": "scene",
        "terms": ("航拍", "无人机", "dji", "俯瞰", "高空"),
        "related": ("门店外景", "装修进度"),
    },
    # ---- 人物 / 情绪 ----
    "人物出镜": {
        "kind": "person",
        "terms": ("人物出镜", "出镜", "口播", "博主", "男子", "真人", "对镜头", "微笑"),
        "related": (),
    },
    "氛围": {
        "kind": "scene",
        "terms": ("氛围", "舒服", "干净", "明亮", "烟火气", "宽敞", "高大"),
        "related": ("环境",),
    },
    "环境": {
        "kind": "scene",
        "terms": ("环境", "门店环境", "实景"),
        "related": ("氛围", "门店外景"),
    },
    # ---- 门店 / 家具建材与全屋定制 ----
    "家具沙发床": {
        "kind": "entity",
        "terms": (
            "沙发", "真皮沙发", "布艺沙发", "实木床", "软床", "床垫", "床",
            "餐桌", "实木圆桌", "圆桌", "茶桌", "茶台", "茶几", "衣柜", "橱柜",
            "定制柜", "全屋定制", "全屋", "家具", "家居", "柜门", "书柜",
            "卧室", "客厅", "餐厅区", "客厅区",
        ),
        "related": ("面料材质样板", "展厅迎宾活动"),
    },
    "面料材质样板": {
        "kind": "entity",
        "terms": (
            "面料", "布料", "皮质", "真皮", "实木", "木纹", "大理石", "岩板",
            "漆面", "艺术漆", "艺术涂料", "乳胶漆", "样板", "色板", "样块",
            "质感", "耐磨", "耐脏", "防水", "环保", "五金", "铰链", "封边",
            "擦洗", "污渍", "弄脏", "怎么擦",
        ),
        "related": ("家具沙发床", "装修进度"),
    },
    "展厅迎宾活动": {
        "kind": "entity",
        "terms": (
            "展厅", "体验馆", "家居馆", "旗舰店", "品牌家居", "红毯", "横幅",
            "欢迎横幅", "拱门", "花篮", "迎宾", "开业", "剪彩", "签到",
            "门面", "大门", "入口", "通道", "走廊",
        ),
        "related": ("商务探访接待",),
    },
    "商务探访接待": {
        "kind": "action",
        "terms": (
            "商会", "企业商会", "行业商会", "企业家", "来访", "专程", "参观", "考察",
            "探店", "逛店", "洽谈", "接待", "茶歇", "果盘", "点心桌",
            "画册", "围坐", "围观", "握手", "寒暄", "合影", "座谈",
            "发言", "访谈", "口碑", "一屋子人",
        ),
        "weak_terms": ("客人", "来客", "交流"),
        "related": ("展厅迎宾活动", "咨询讲解成交"),
    },
    # ---- 茶饮咖啡与烘焙甜品 ----
    "咖啡茶饮烘焙": {
        "kind": "entity",
        "terms": (
            "咖啡", "拿铁", "美式", "拉花", "意式", "萃取", "手冲", "磨豆",
            "咖啡机", "奶茶", "果茶", "摇茶", "雪克杯", "甜品", "蛋糕", "面包",
            "烘焙", "烤箱", "裱花", "吐司", "可颂", "奶油", "精酿", "调酒",
            "吧台", "饮品",
        ),
        "related": ("门店外景", "体验试用触摸"),
    },
    # ---- 汽车维修与洗美贴膜 ----
    "汽车维修保养": {
        "kind": "entity",
        "terms": (
            "汽车", "车辆", "机油", "保养", "换胎", "轮胎", "刹车", "刹车片",
            "发动机", "底盘", "举升机", "检车", "检测", "维修", "汽修", "技师",
            "修车", "扳手", "故障", "原厂件", "配件", "旧件", "电瓶", "滤芯",
        ),
        "related": ("洗车贴膜美容",),
    },
    "洗车贴膜美容": {
        "kind": "action",
        "terms": (
            "洗车", "精洗", "泡沫", "高压水枪", "打蜡", "镀晶", "车衣",
            "隐形车衣", "贴膜", "改色膜", "抛光", "内饰清洁", "漆面还原",
        ),
        "related": ("汽车维修保养",),
    },
    # ---- 美业护肤与美发美甲养生 ----
    "美发造型": {
        "kind": "action",
        "terms": (
            "剪发", "烫发", "染发", "做造型", "造型", "洗头", "吹风", "理发",
            "发廊", "发型师", "刘海", "发色", "护发", "编发",
        ),
        "related": ("美容护肤美甲养生",),
    },
    "美容护肤美甲养生": {
        "kind": "action",
        "terms": (
            "美容", "护肤", "面部", "皮肤管理", "护理", "敷面膜", "面膜",
            "水光", "补水", "美容仪", "仪器", "spa", "头疗", "按摩",
            "肩颈", "理疗", "养生", "推拿", "艾灸", "拔罐", "刮痧",
            "采耳", "美甲", "美睫", "甲片", "手部护理",
        ),
        "related": ("美发造型", "口腔中医诊所"),
    },
    # ---- 服装鞋包与实体零售 ----
    "服装穿搭鞋包": {
        "kind": "entity",
        "terms": (
            "衣服", "外套", "大衣", "裙子", "连衣裙", "裤子", "牛仔裤",
            "针织", "羽绒服", "西装", "衬衫", "穿搭", "试穿", "试衣",
            "试衣间", "版型", "剪裁", "衣架", "货架", "陈列", "橱窗",
            "皮鞋", "运动鞋", "靴子", "包包", "箱包",
        ),
        "related": ("体验试用触摸",),
    },
    "珠宝黄金配饰": {
        "kind": "entity",
        "terms": (
            "黄金", "金饰", "手镯", "项链", "戒指", "耳环", "钻石",
            "翡翠", "玉石", "珠宝", "首饰", "柜台", "克重", "称重",
            "验货", "镶嵌",
        ),
        "related": ("咨询讲解成交",),
    },
    "眼镜数码维修": {
        "kind": "entity",
        "terms": (
            "眼镜", "镜框", "镜片", "验光", "配镜", "近视", "太阳镜",
            "手机", "换屏", "手机膜", "电池", "主板", "电脑", "维修台",
            "数码", "设计方案",
        ),
        "related": ("咨询讲解成交",),
    },
    # ---- 健身瑜伽与运动场馆 ----
    "健身运动器械": {
        "kind": "action",
        "terms": (
            "健身", "撸铁", "哑铃", "杠铃", "跑步机", "器械", "力量区",
            "有氧", "瑜伽", "普拉提", "拉伸", "私教", "拳击", "搏击",
            "泳池", "游泳", "球馆", "羽毛球", "篮球", "训练", "体测",
            "减脂", "塑形",
        ),
        "related": ("体验试用触摸",),
    },
    # ---- 宠物店与宠物洗护医疗 ----
    "宠物洗护医疗": {
        "kind": "entity",
        "terms": (
            "宠物", "猫咪", "小猫", "猫", "狗狗", "小狗", "狗", "萌宠",
            "宠物店", "洗澡", "吹毛", "修毛", "美容台", "剪指甲",
            "猫粮", "狗粮", "疫苗", "驱虫", "寄养", "猫砂",
        ),
        "related": ("体验试用触摸",),
    },
    # ---- 口腔牙科与中医理疗诊所 ----
    "口腔中医诊所": {
        "kind": "entity",
        "terms": (
            "牙科", "口腔", "看牙", "洗牙", "洁牙", "补牙", "正畸",
            "矫正", "牙套", "种植牙", "拔牙", "牙椅", "诊室", "中医",
            "把脉", "抓药", "中药", "药柜", "针灸", "正骨", "膏方",
        ),
        "related": ("美容护肤美甲养生",),
    },
    # ---- 教培美育与琴棋书画馆 ----
    "教培美育课堂": {
        "kind": "entity",
        "terms": (
            "教室", "课堂", "黑板", "讲台", "学员", "小朋友", "少儿",
            "练字", "书法", "毛笔", "画室", "绘画", "素描", "水彩",
            "钢琴", "吉他", "古筝", "舞蹈", "练功房", "辅导", "考级",
        ),
        "related": ("咨询讲解成交",),
    },
    # ---- 花店摄影与民宿文旅空间 ----
    "花艺绿植": {
        "kind": "entity",
        "terms": (
            "鲜花", "花束", "玫瑰", "康乃馨", "向日葵", "包花", "插花",
            "花艺", "花店", "绿植", "盆栽", "多肉", "花材",
        ),
        "related": (),
    },
    "摄影写真婚纱": {
        "kind": "action",
        "terms": (
            "摄影", "拍照", "相机", "闪光灯", "影棚", "化妆", "跟妆",
            "婚纱", "礼服", "写真", "精修", "修图", "选片", "成片",
        ),
        "related": (),
    },
    "民宿酒店空间": {
        "kind": "entity",
        "terms": (
            "民宿", "酒店", "客房", "房间", "床品", "窗景", "露台",
            "庭院", "书店", "书架", "茶室",
        ),
        "related": ("家具沙发床",),
    },
    # ---- 跨行业通用商业动作 ----
    "体验试用触摸": {
        "kind": "action",
        "terms": (
            "试坐", "试用", "试吃", "试喝", "上手", "体验", "实测",
            "测评", "演示", "擦拭", "拉扯", "按压", "触摸", "摸",
        ),
        "weak_terms": ("测试", "感受", "擦"),
        "related": ("咨询讲解成交",),
    },
    "咨询讲解成交": {
        "kind": "action",
        "terms": (
            "问法", "提问", "解答", "把话说清楚", "说清楚", "看方案",
            "谈单", "签单", "下单", "收银", "打包", "交付", "质保",
            "售后", "老板娘", "店主", "顾问",
        ),
        "weak_terms": ("讲解", "介绍", "沟通", "聊天", "聊聊", "踏实", "诚恳", "实在", "专程"),
        "related": ("商务探访接待",),
    },
    # ---- 生产 / 办公 / 仓储 / 财务法务（合并原 broll_semantics 行业覆盖） ----
    "商品包装": {
        "kind": "entity",
        "terms": ("商品", "货品", "产品", "包装", "款式", "型号", "尺码", "库存", "进货", "新品"),
        "related": ("门店外景", "咨询讲解成交"),
    },
    "生产产线": {
        "kind": "scene",
        "terms": ("车间", "产线", "流水线", "工厂", "机器", "设备", "模具", "加工", "生产"),
        "related": ("工艺工序",),
    },
    "工艺工序": {
        "kind": "action",
        "terms": ("工序", "流程", "步骤", "环节", "打磨", "组装", "装配", "质检", "抽检"),
        "related": ("生产产线",),
    },
    "办公空间": {
        "kind": "scene",
        "terms": ("办公室", "工位", "会议室", "公司", "同事", "上班"),
        "related": ("文档单据",),
    },
    "文档单据": {
        "kind": "entity",
        "terms": ("文档", "合同", "报表", "台账", "账本", "明细", "清单", "发票", "单据", "表格", "资料", "ppt"),
        "related": ("办公空间", "财务法务"),
    },
    "仓库物流": {
        "kind": "scene",
        "terms": ("仓库", "库房", "集装箱", "物流", "快递", "发货", "运输", "货车"),
        "related": ("商品包装",),
    },
    "财务法务": {
        "kind": "entity",
        "terms": ("利润", "报价", "贷款", "利率", "还款", "税务", "合同条款", "律师", "诉讼", "判决", "证据", "毛利", "售价", "定价", "净利"),
        "related": ("文档单据", "价格数字"),
    },
    # ---- 数字 / 钱 ----
    "价格数字": {
        "kind": "intent",
        "terms": ("成本", "价格", "多少钱", "预算", "收费", "单价", "百万", "万块", "块钱"),
        "related": ("财务法务",),
    },
}

# 语气词 / 粤语虚词 / 口语套话：先剥掉，再抽概念（否则「嘅」「咗」会把词切断）
_FILLERS: Tuple[str, ...] = (
    "我哋", "你哋", "佢哋", "大家", "人哋", "呢个", "𠮶个", "嗰个", "咁样", "呢度", "𠮶度", "嗰度",
    "非常之", "我觉得", "即系", "就系", "都系", "仲有", "同埋", "跟住", "其实", "所以", "因为",
    "有啲", "好多", "一个", "依家", "而家", "到时", "不如", "然后", "不过", "可以", "绝对",
    "嘅", "咗", "喺", "咁", "咩", "嗰", "𠮶", "啲", "哋", "噃", "囉", "㗎", "啱", "佢", "係",
    "的", "了", "着", "过", "呢", "吧", "啊", "呀", "啦", "嘛", "就", "都", "还", "很", "也",
)
_FILLER_RE = re.compile("|".join(sorted((re.escape(w) for w in _FILLERS), key=len, reverse=True)))
_PUNCT_RE = re.compile(r"[\s，。、；：！？…,.;:!?\"'“”‘’()（）《》【】\-—~·]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_LATIN_RE = re.compile(r"[A-Za-z]{2,}")

# 景别/运镜/时间等「每条素材都有」的词：算重叠前去掉，避免假重叠
_STOP_TOKENS = frozenset({
    "近景", "中景", "远景", "全景", "特写", "仰拍", "俯拍", "半身", "镜头", "画面", "人物", "出镜",
    "移动", "静止", "推拉", "摇镜", "跟随", "手持", "延时", "升格", "片段", "日常", "花絮",
})
_OPEN_VOCAB_STOP = _STOP_TOKENS | frozenset({
    "我们", "你们", "他们", "自己", "大家", "这个", "那个", "这些", "那些", "这样", "那样",
    "什么", "怎么", "为什么", "因为", "所以", "如果", "虽然", "但是", "不过", "其实", "然后",
    "今天", "上午", "下午", "晚上", "现在", "时候", "地方", "东西", "事情", "问题", "方法",
    "方式", "过程", "结果", "效果", "情况", "品质", "质量", "环境", "空间", "门店", "店铺",
    "店面", "店里", "现场", "实景", "实拍", "视频", "照片", "图片", "可以", "没有", "不要",
    "不是", "不会", "不能", "应该", "需要", "觉得", "喜欢", "希望", "一直", "专门", "专程",
    "随时", "比较", "非常", "很多", "一些", "一点", "一下", "一句", "十句", "一句", "一年",
    "朋友", "老板", "顾客", "客人", "客户", "人员", "大家", "男士", "女士", "男生", "女生",
    "站立", "走动", "坐着", "拿着", "看着", "说着", "做着", "正在", "已经", "开始", "准备",
    "实在", "踏实", "漂亮", "好看", "不错", "有用", "管用",
})

_PRICE_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:万|千|百|元|块|折|%|倍|平|平方米)")

# jieba 可选：有就用（词更准），没有就零依赖兜底（字符 bigram），行为都可复现
_JIEBA_POSSEG = None
try:  # pragma: no cover - 环境相关
    import jieba as _jieba

    try:
        _jieba.setLogLevel(60)  # 关掉「Building prefix dict」噪声，别污染流水线日志
    except Exception:
        pass
    try:
        import jieba.posseg as _jpseg  # type: ignore

        _JIEBA_POSSEG = _jpseg.POSTokenizer(_jieba.Tokenizer())
    except Exception:
        _JIEBA_POSSEG = None
except Exception:  # pragma: no cover - 没有 jieba 也必须能跑
    _jieba = None


# ---------------------------------------------------------------------------
# 文本处理
# ---------------------------------------------------------------------------
def normalize_text(text: str) -> str:
    """剥语气词/粤语虚词/标点，只留能承载概念的字面（「我哋嘅卡座」→「卡座」）。"""
    s = str(text or "").lower()
    s = _FILLER_RE.sub(" ", s)
    s = _PUNCT_RE.sub(" ", s)
    return " ".join(s.split())


def _tokens(text: str) -> List[str]:
    """分词：有 jieba 走 jieba；没有就用 CJK 串 + 截取 2 字词，保证零依赖也确定性。"""
    s = normalize_text(text)
    if not s:
        return []
    out: List[str] = []
    if _jieba is not None:
        try:
            out = [str(t).strip() for t in _jieba.lcut(s, HMM=False)]
        except Exception:
            out = []
    if not out:
        for chunk in _CJK_RE.findall(s):
            if len(chunk) <= 2:
                out.append(chunk)
            else:
                out.extend(chunk[i:i + 2] for i in range(0, len(chunk) - 1))
        out.extend(_LATIN_RE.findall(s))
    return [t for t in out if t and not _PUNCT_RE.fullmatch(t)]


def _lookup_table() -> List[Tuple[str, str]]:
    rows: List[Tuple[str, str]] = []
    for concept, meta in _CONCEPTS.items():
        for term in meta["terms"]:
            rows.append((term, concept))
        for term in meta.get("weak_terms") or ():
            rows.append((term, concept))
    return sorted(rows, key=lambda x: len(x[0]), reverse=True)


_LOOKUP: List[Tuple[str, str]] = _lookup_table()


def concepts_of(text: str) -> Dict[str, List[str]]:
    """把一段文本概念化 → {概念: [命中的字面]}。最长匹配优先，重叠位置不重复计。"""
    s = normalize_text(text)
    if not s:
        return {}
    taken = [False] * len(s)
    out: Dict[str, List[str]] = {}
    for term, concept in _LOOKUP:
        start = s.find(term)
        while start >= 0:
            end = start + len(term)
            if not any(taken[start:end]):
                for i in range(start, end):
                    taken[i] = True
                bucket = out.setdefault(concept, [])
                if term not in bucket:
                    bucket.append(term)
            start = s.find(term, start + 1)
    if _PRICE_RE.search(s):
        out.setdefault("价格数字", []).append(_PRICE_RE.search(s).group(0))
    return out


def concepts_detail(text: str) -> Dict[str, Tuple[str, float]]:
    """概念化并标明字面强度：1.0=具体词（门头/展厅/虾饺），0.55=泛称（门店/餐厅）。"""
    s = normalize_text(text)
    if not s:
        return {}
    taken = [False] * len(s)
    out: Dict[str, Tuple[str, float]] = {}
    for term, concept in _LOOKUP:
        start = s.find(term)
        while start >= 0:
            end = start + len(term)
            if not any(taken[start:end]):
                for i in range(start, end):
                    taken[i] = True
                weak_terms = _CONCEPTS.get(concept, {}).get("weak_terms") or ()
                strength = SOFT_TERM_FACTOR if term in weak_terms else 1.0
                prev = out.get(concept)
                if prev is None or strength > prev[1]:
                    out[concept] = (term, strength)
            start = s.find(term, start + 1)
    if _PRICE_RE.search(s):
        out.setdefault("价格数字", (_PRICE_RE.search(s).group(0), 1.0))
    return out


def _related_of(concept: str) -> Tuple[str, ...]:
    return tuple(_CONCEPTS.get(concept, {}).get("related") or ())


def _kind_factor(concept: str) -> float:
    kind = str(_CONCEPTS.get(concept, {}).get("kind") or "entity")
    return KIND_FACTOR.get(kind, 1.0)


_EXTERIOR_DESC_RE = re.compile(r"外墙|建筑外观|外部|仰拍|仰视|街道|商业街|大楼外观|门店外景|店招|门头|店面")
_INTERIOR_CONTENT_DESC_RE = re.compile(
    r"饮茶|早茶|喝茶|卡座|大厅|大堂|后厨|厨房|食材|海鲜|菜品|点心|火锅|蒸笼|茶客|厨师|"
    r"备菜|炒制|摆盘|灶台|茶艺|冲茶|泡茶|沙发|餐桌|工位|车间|诊室|教室|影棚|美容台"
)
# 纯外景/门头素材允许保留的外景画面标签；其余来自 semantic_tags / ocr_texts 的看板品类/标语词一律视作招牌 OCR 噪声
_EXTERIOR_SAFE_TAG_RE = re.compile(
    r"^(?:门店|店面|店招|门头|店铺|外立面|外墙|建筑|建筑外观|大楼|大楼外观|门店外景|外景|街道|商业街|街头|广场|"
    r"路口|门口|入口|航拍|无人机|品牌|路人|客流|近景|中景|远景|全景|特写|空镜|空镜特写|仰拍|俯拍|外部|实景|实拍)$"
)


def describe_clip(item: Dict[str, Any]) -> str:
    """素材侧可匹配文本 = 画面标签 + 描述/备注 + OCR + 中文文件名（统一口径，兼防纯外景招牌 OCR 伪命中）。"""
    desc_parts: List[str] = []
    for key in (
        "description", "vlm_description", "semantic_description",
        "note", "user_note", "caption", "summary",
        "action", "shot_type", "shot_size", "camera_motion", "location",
    ):
        v = str(item.get(key) or "").strip()
        if v:
            desc_parts.append(v[:80] if key == "vlm_description" else v)
    desc_text = " ".join(desc_parts)

    non_ocr_tags = [
        str(t).strip()
        for key in ("scene_tags_zh", "manual_tags", "tags")
        for t in (item.get(key) or [])
        if str(t).strip()
    ]
    safe_sem_tags = [
        str(t).strip()
        for t in (item.get("semantic_tags") or [])
        if str(t).strip() and _EXTERIOR_SAFE_TAG_RE.match(str(t).strip())
    ]
    non_ocr_cue = f"{desc_text} {' '.join(non_ocr_tags)}".strip()
    visual_cue_text = f"{non_ocr_cue} {' '.join(safe_sem_tags)}".strip()
    is_exterior_only = bool(
        visual_cue_text
        and _EXTERIOR_DESC_RE.search(visual_cue_text)
        and not _INTERIOR_CONTENT_DESC_RE.search(non_ocr_cue)
    )

    parts: List[str] = list(desc_parts)
    for key in ("scene_tags_zh", "semantic_tags", "manual_tags", "tags"):
        for t in item.get(key) or []:
            t_s = str(t).strip()
            if not t_s:
                continue
            if is_exterior_only and key == "semantic_tags" and not _EXTERIOR_SAFE_TAG_RE.match(t_s):
                continue
            parts.append(t_s)

    for t in item.get("ocr_texts") or item.get("texts") or []:
        txt = str(t.get("text") if isinstance(t, dict) else t).strip()
        if not txt:
            continue
        if is_exterior_only and not _EXTERIOR_SAFE_TAG_RE.match(txt[:24]):
            continue
        parts.append(txt[:24])

    for ev in (item.get("scene_label_evidence") or [])[:4]:
        lab = str((ev or {}).get("label") or "").strip()
        if lab:
            parts.append(lab)

    for key in ("parent_dir", "folder", "rel_path"):
        v = str(item.get(key) or "").strip()
        if v:
            parts.append(v)

    for src in (item.get("filename"), item.get("source_path"), item.get("normalized_mp4"), item.get("media_path")):
        if src:
            for tok in _CJK_RE.findall(Path(str(src)).stem):
                if len(tok) >= 2:
                    parts.append(tok)

    if item.get("faces"):
        parts.append("真人出镜")

    return " ".join(parts)


def _label_source(item: Dict[str, Any]) -> str:
    src = str(item.get("scene_labels_source") or item.get("label_source") or "").strip()
    if src:
        return src
    # 没写来源但带了画面标签：按非 agent 处理（保守，不给额外加权）
    return "unknown"


def _overlap(sentence_text: str, clip_text: str) -> float:
    """台词的字词有多大比例出现在素材描述里（0~1，景别词不算）。"""
    s_tokens = {t for t in _tokens(sentence_text) if len(t) >= 2 and t not in _STOP_TOKENS}
    if not s_tokens:
        return 0.0
    c_tokens = {t for t in _tokens(clip_text) if len(t) >= 2 and t not in _STOP_TOKENS}
    if not c_tokens:
        return 0.0
    return round(len(s_tokens & c_tokens) / len(s_tokens), 3)


# ---------------------------------------------------------------------------
# 单条打分
# ---------------------------------------------------------------------------
# 食材/主体硬互斥：实体概念错位时禁止以泛场景或通用动作伪凑命中（鸡不配鱼、面不配外景/煎饺）
_CONFLICT_PASTE_FOOD_NOODLE = ("炒面", "牛河", "干炒牛河", "肠粉", "拌面", "拉面", "面条", "河粉")
_CONFLICT_FISH_WORDS = ("鱼块", "蒸鱼", "鱼片", "水产", "海鲜", "水族箱", "活鱼", "鱼池", "带子", "青蟹", "水蟹")
_CONFLICT_CHICKEN_WORDS = ("走地鸡", "蒸鸡", "白切鸡", "烤鸡", "烧鸡", "鸡群", "捉鸡", "抓鸡", "喂鸡", "鸡肉", "活鸡")
_CONFLICT_EXTERIOR_OR_DUMPLING = ("建筑外", "外立面", "外墙", "仰拍", "仰视餐厅", "大楼", "煎饺", "饺子", "蒸饺", "切肉")


def _detect_entity_conflict(sentence_text: str, clip_text: str, keywords: Optional[Sequence[str]] = None) -> Optional[str]:
    """若台词与画面属于明确互斥的物理食材/场景主体，直接阻断伪命中。"""
    s_blob = f"{sentence_text} {' '.join(str(k) for k in (keywords or []))}"
    c_blob = str(clip_text or "")
    # 1. 讲鸡（且未提鱼/海鲜/金针菇海鲜）vs 画面是纯鱼/海鲜菜或鱼池
    if any(w in s_blob for w in _CONFLICT_CHICKEN_WORDS) or ("鸡" in s_blob and "鱼" not in s_blob and "海鲜" not in s_blob):
        if any(w in c_blob for w in _CONFLICT_FISH_WORDS) and "鸡" not in c_blob:
            return "主体互斥：台词讲禽鸡而画面为水产鱼类，禁止错配"
    # 2. 讲炒面/河粉主食（且未提建筑门头/饺子）vs 画面是建筑外墙或饺子/生肉切片
    if any(w in s_blob for w in _CONFLICT_PASTE_FOOD_NOODLE) and not any(w in s_blob for w in ("饺子", "门头", "建筑", "大楼")):
        if any(w in c_blob for w in _CONFLICT_EXTERIOR_OR_DUMPLING) and not any(w in c_blob for w in ("炒面", "面条", "拉面", "牛河", "河粉", "面")):
            return "主体互斥：台词讲面食主菜而画面为建筑外景或非面食，禁止错配"
    return None


_CODE_STOP_TOKENS = _STOP_TOKENS | frozenset({
    "程序", "代码", "场景", "动画", "渲染", "分镜", "卡片", "图示", "示意图", "视觉", "视频",
})


def _score_code_scene_clip(
    sentence_text: str,
    clip: Dict[str, Any],
    keywords: Optional[Sequence[str]] = None,
) -> Tuple[float, str, List[str], str]:
    """程序生成画面（source_is_code_scene=True / role=code_broll）基于显式描述/标签的真实词汇重合度评估。"""
    explicit_desc = " ".join(
        str(clip.get(k) or "").strip()
        for k in ("description", "vlm_description", "summary", "caption", "note")
        if str(clip.get(k) or "").strip()
    )
    explicit_tags = [
        str(t).strip()
        for k in ("scene_tags_zh", "semantic_tags", "manual_tags", "tags")
        for t in (clip.get(k) or [])
        if str(t).strip()
    ]
    semantic_blob = f"{explicit_desc} {' '.join(explicit_tags)}".strip()
    if not semantic_blob:
        return 0.0, TIER_NONE, [], "程序画面缺少可用描述或语义标签（description/scene_tags_zh 为空），不能声称匹配"

    s_query = f"{sentence_text} {' '.join(str(k) for k in (keywords or []) if str(k).strip())}"
    s_toks = {t for t in _tokens(s_query) if len(t) >= 2 and t not in _CODE_STOP_TOKENS}
    c_toks = {t for t in _tokens(semantic_blob) if len(t) >= 2 and t not in _CODE_STOP_TOKENS}

    # 补充 2-gram 提升中文短语切分差异时的召回稳定性，同时排除泛标签噪声
    for src_txt, dst_set in ((s_query, s_toks), (semantic_blob, c_toks)):
        for chunk in _CJK_RE.findall(normalize_text(src_txt)):
            if len(chunk) >= 3:
                for i in range(0, len(chunk) - 1):
                    bg = chunk[i:i + 2]
                    if bg not in _CODE_STOP_TOKENS:
                        dst_set.add(bg)

    if not s_toks:
        return 0.0, TIER_NONE, [], "台词与关键词缺少可校验的实词，无法匹配程序画面"

    c_norm = normalize_text(semantic_blob)
    matched_kws: List[str] = []
    for kw in keywords or []:
        kw_s = str(kw).strip()
        kw_n = normalize_text(kw_s)
        if len(kw_n) >= 2 and kw_n not in _CODE_STOP_TOKENS and kw_n in c_norm:
            if kw_s not in matched_kws:
                matched_kws.append(kw_s)

    overlap_toks = sorted(s_toks & c_toks, key=lambda x: (-len(x), x))
    tok_cov = len(overlap_toks) / float(max(1, min(len(s_toks), 10)))

    # 若既无关键词实词直击，也无实词交集，则严格判 NONE
    if not matched_kws and (len(overlap_toks) < 2 and tok_cov < 0.22):
        return 0.0, TIER_NONE, [], "程序画面语义描述与该句台词及关键词缺少真实词汇重合"

    kw_part = 0.28 * min(2, len(matched_kws))
    tok_part = 0.56 * min(1.0, tok_cov * 1.35)
    density_bonus = 0.14 if len(overlap_toks) >= 3 else (0.06 if len(overlap_toks) >= 2 else 0.0)
    lex_score = round(min(1.0, kw_part + tok_part + density_bonus), 3)
    lex_tier = TIER_HIT if lex_score >= HIT_MIN else (TIER_WEAK if lex_score >= WEAK_MIN else TIER_NONE)
    if lex_tier == TIER_NONE:
        return 0.0, TIER_NONE, [], f"程序画面与台词重合度不足（score={lex_score:.2f} < {WEAK_MIN}）"

    lex_hits: List[str] = [f"关键词「{k}」" for k in matched_kws[:3]]
    lex_hits.extend(f"词项「{t}」" for t in overlap_toks[:4] if f"关键词「{t}」" not in lex_hits)
    why = (
        f"程序画面语义匹配（重合 {len(overlap_toks)} 词项，覆盖 {tok_cov:.0%}）："
        + "、".join((matched_kws[:3] or overlap_toks[:4]))
    )
    return lex_score, lex_tier, lex_hits[:6], why


_CONCRETE_POS = frozenset({"n", "nr", "ns", "nt", "nz", "vn", "an", "eng", "v"})


def _concrete_vocab_tokens(text: str) -> List[str]:
    """抽取 2–4 字中文（或 2+ 字母）具象实词，严格剔除景别词、口水词与虚词。"""
    s = normalize_text(text)
    if not s:
        return []
    out: List[str] = []
    seen: set[str] = set()

    def _keep(tok: str) -> None:
        t = str(tok or "").strip()
        if not (2 <= len(t) <= 6) or t in _OPEN_VOCAB_STOP or t in seen:
            return
        if re.fullmatch(r"[\u4e00-\u9fff]+", t) or re.fullmatch(r"[A-Za-z]{2,}", t):
            seen.add(t)
            out.append(t)

    if _JIEBA_POSSEG is not None:
        try:
            for w, f in _JIEBA_POSSEG.cut(s):
                if any(str(f).startswith(p) for p in ("n", "vn", "an", "eng")) or str(f) == "v":
                    _keep(w)
        except Exception:
            pass
    if not out:
        for t in _tokens(s):
            _keep(t)
    return out


def _score_open_vocab(
    sentence_text: str,
    clip_text: str,
    keywords: Optional[Sequence[str]] = None,
) -> Optional[Tuple[float, str, List[str], str]]:
    """开放域兜底：仅当概念库未命中且无实体冲突时，检验台词与画面描述的具象实词直击交集。"""
    s_query = f"{sentence_text} {' '.join(str(k) for k in (keywords or []) if str(k).strip())}"
    s_toks = _concrete_vocab_tokens(s_query)
    c_toks = set(_concrete_vocab_tokens(clip_text))
    if not s_toks or not c_toks:
        return None
    shared: List[str] = []
    seen: set[str] = set()
    for t in s_toks:
        if t in c_toks and t not in seen:
            seen.add(t)
            shared.append(t)
    if not shared:
        return None
    if len(shared) >= 3:
        sc = 0.76
    elif len(shared) == 2:
        sc = 0.64
    else:
        sc = 0.36
    tier = TIER_HIT if sc >= HIT_MIN else (TIER_WEAK if sc >= WEAK_MIN else TIER_NONE)
    hits = [f"实词「{w}」" for w in shared[:4]]
    why = "开放域实词命中：" + "、".join(f"「{w}」" for w in shared[:4])
    return sc, tier, hits, why


def _exact_tag_hits(
    sentence_text: str,
    clip: Dict[str, Any],
    keywords: Optional[Sequence[str]] = None,
) -> List[str]:
    """抽取素材显式画面标签与台词/关键词的精确具象词重合，无需为新品名写单案硬编码。"""
    s_norm = normalize_text(
        f"{sentence_text} {' '.join(str(k) for k in (keywords or []) if str(k).strip())}"
    )
    if not s_norm:
        return []
    matched: List[str] = []
    seen: set[str] = set()
    for key in ("scene_tags_zh", "manual_tags", "tags"):
        for raw_t in (clip.get(key) or []):
            t = str(raw_t or "").strip()
            tn = normalize_text(t)
            if not (2 <= len(tn) <= 8) or tn in _OPEN_VOCAB_STOP or tn in seen:
                continue
            if tn in s_norm:
                seen.add(tn)
                matched.append(t)
    return matched


def score_clip(
    sentence_text: str,
    clip: Dict[str, Any],
    used_count: int = 0,
    need_sec: Optional[float] = None,
    keywords: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """台词 ↔ 单条素材：返回 score(0~1)/tier/hits/why，外加 rank（含质量/复用/时长裁决）。"""
    s_det = concepts_detail(sentence_text)
    for kw in keywords or []:
        for concept, (term, strength) in concepts_detail(str(kw)).items():
            prev = s_det.get(concept)
            if prev is None or strength > prev[1]:
                s_det[concept] = (term, strength)

    clip_text = describe_clip(clip)
    c_det = concepts_detail(clip_text)

    hits: List[str] = []
    why_parts: List[str] = []
    is_code_scene = bool(clip.get("source_is_code_scene")) or str(clip.get("role") or "") == "code_broll"

    conflict_reason = _detect_entity_conflict(sentence_text, clip_text, keywords=keywords)
    if conflict_reason:
        score = 0.0
        tier = TIER_NONE
        why = conflict_reason
    elif is_code_scene:
        # 程序生成画面分支：优先基于显式描述/标签的真实词项与关键词重合度评估（不依赖餐厅 23 概念硬编码），
        # 若也有概念命中则合并取高；缺描述或无重合仍严格判 NONE。
        lex_score, lex_tier, lex_hits, lex_why = _score_code_scene_clip(sentence_text, clip, keywords=keywords)
        concept_score = 0.0
        concept_hits: List[str] = []
        concept_why = ""
        if s_det and c_det and lex_tier != TIER_NONE:
            common_concepts = sorted(set(s_det) & set(c_det))
            if common_concepts:
                concept_score = round(min(1.0, 0.55 + 0.15 * len(common_concepts)), 3)
                concept_hits = [f"{c}「{s_det[c][0]}」↔「{c_det[c][0]}」" for c in common_concepts[:3]]
                concept_why = "概念命中：" + "、".join(concept_hits)
        score = max(lex_score, concept_score) if lex_tier != TIER_NONE else 0.0
        tier = TIER_HIT if score >= HIT_MIN else (TIER_WEAK if score >= WEAK_MIN else TIER_NONE)
        hits = (concept_hits + [h for h in lex_hits if h not in concept_hits])[:6]
        why = f"{concept_why}；{lex_why}" if (concept_why and lex_tier != TIER_NONE) else lex_why
    elif not clip_text.strip():
        score = 0.0
        tier = TIER_NONE
        why = "素材侧没有可用画面描述（scene_tags_zh/description/备注都是空的），不能声称对得上"
    elif not c_det or not s_det:
        ov_hit = _score_open_vocab(sentence_text, clip_text, keywords=keywords)
        if ov_hit is not None:
            score, tier, hits, why = ov_hit
            if _label_source(clip) == "agent":
                score = min(1.0, round(score + AGENT_SCORE_BONUS, 3))
                tier = TIER_HIT if score >= HIT_MIN else (TIER_WEAK if score >= WEAK_MIN else TIER_NONE)
                why += "；画面标签来自抽帧判读"
        elif not c_det:
            score = 0.0
            tier = TIER_NONE
            why = "素材侧没有可用画面概念或重合实词，不能声称对得上"
        else:
            score = 0.0
            tier = TIER_NONE
            why = "台词里没有可匹配的画面概念（这句是纯语气/纯观点），没有公共概念"
    else:
        # 强命中：两边都用具体词说同一个概念（门头↔门头、虾饺↔饺子）→ 这就是「画面在说这件事」
        # 软命中：概念对上了但有一边只有泛称（台词「门头」↔ 标签「门店」）→ 只算同场景
        strong: List[Tuple[str, str, str, float]] = []  # (concept, 台词字面, 素材字面, kind系数)
        soft: List[Tuple[str, str, str, float]] = []
        for concept in sorted(s_det):
            if concept not in c_det:
                continue
            s_term, s_str = s_det[concept]
            c_term, c_str = c_det[concept]
            row = (concept, s_term, c_term, _kind_factor(concept))
            if min(s_str, c_str) >= 1.0:
                strong.append(row)
            else:
                soft.append(row)
        strong.sort(key=lambda x: (-x[3], x[0]))
        soft.sort(key=lambda x: (-x[3], x[0]))
        covered = {row[0] for row in strong} | {row[0] for row in soft}

        # 沾边：台词概念 A 与素材概念 B 是相邻概念（同域/近义）；已命中的概念不再重复算
        weak: List[Tuple[str, str, str]] = []
        for concept in sorted(s_det):
            if concept in covered:
                continue
            for rel in _related_of(concept):
                if rel in c_det and rel not in s_det:
                    weak.append((concept, s_det[concept][0], c_det[rel][0]))
                    break

        strong_part = 0.0
        for i, (concept, s_w, c_w, kf) in enumerate(strong):
            base = STRONG_WEIGHTS[i] if i < len(STRONG_WEIGHTS) else STRONG_WEIGHTS[-1]
            strong_part += base * kf
            hits.append(f"{concept}「{s_w}」↔「{c_w}」")
        if strong or soft:
            for tag_exact in _exact_tag_hits(sentence_text, clip, keywords=keywords):
                if not any(tag_exact in h for h in hits):
                    hits.append(f"标签「{tag_exact}」")
        soft_part = 0.0
        for i, (concept, s_w, c_w, kf) in enumerate(soft):
            base = SOFT_WEIGHTS[i] if i < len(SOFT_WEIGHTS) else SOFT_WEIGHTS[-1]
            soft_part += base * kf
            hits.append(f"{concept}「{s_w}」≈「{c_w}」(泛称)")
        soft_part = min(SOFT_CAP, soft_part)
        weak_part = min(WEAK_CAP, WEAK_EACH * len(weak))
        for concept, s_w, c_w in weak:
            hits.append(f"{concept}~「{s_w}」≈「{c_w}」(沾边)")
        ov = _overlap(sentence_text, clip_text)
        overlap_part = OVERLAP_WEIGHT * ov if ov >= OVERLAP_MIN else 0.0

        score = min(1.0, strong_part + soft_part + weak_part + overlap_part)
        if score <= 0.0:
            ov_hit = _score_open_vocab(sentence_text, clip_text, keywords=keywords)
            if ov_hit is not None:
                score, tier, hits, why = ov_hit
                if _label_source(clip) == "agent":
                    score = min(1.0, round(score + AGENT_SCORE_BONUS, 3))
                    tier = TIER_HIT if score >= HIT_MIN else (TIER_WEAK if score >= WEAK_MIN else TIER_NONE)
                    why += "；画面标签来自抽帧判读"
            else:
                hits = []
                tier = TIER_NONE
                why = "素材描述与这句台词没有公共概念"
        else:
            if _label_source(clip) == "agent":
                # 标签是抽帧判读出来的（不是文件名猜的），同命中更可信一点
                score = min(1.0, score + AGENT_SCORE_BONUS)
            score = round(score, 3)
            tier = TIER_HIT if score >= HIT_MIN else (TIER_WEAK if score >= WEAK_MIN else TIER_NONE)
            if strong:
                why_parts.append("概念命中：" + "、".join(f"{c}「{s_w}」↔「{c_w}」" for c, s_w, c_w, _kf in strong[:3]))
            if soft:
                why_parts.append("同场景泛称：" + "、".join(f"{c}「{s_w}」≈「{c_w}」" for c, s_w, c_w, _kf in soft[:3]))
            if weak:
                why_parts.append("沾边：" + "、".join(f"{c}~{c_w}" for c, _s, c_w in weak[:3]))
            if overlap_part > 0:
                why_parts.append(f"描述与台词的词重叠 {ov:.0%}")
            if _label_source(clip) == "agent":
                why_parts.append("画面标签来自抽帧判读")
            why = "；".join(why_parts)

    # ── 排序分：语义分是主序（×100），质量/时长只在同分时裁决 ──
    stab = float(clip.get("stability_score") or 0.8)
    sharp = float(clip.get("sharpness_score") or 40.0)
    rank = score * 100.0
    rank += min(QUALITY_SHARP_CAP, max(0.0, sharp) / QUALITY_SHARP_DIV)
    rank += QUALITY_STAB * max(0.0, min(1.0, stab))
    if _label_source(clip) == "agent":
        rank += AGENT_LABEL_RANK_BONUS
    rank -= REUSE_PEN * max(0, int(used_count))
    dur = float(clip.get("duration_sec") or 0.0)
    if need_sec and dur > 0 and dur < float(need_sec):
        rank -= SHORT_PEN
    if dur and dur < TINY_DUR_SEC:
        rank -= SHORT_PEN

    return {
        "score": round(float(score), 3),
        "tier": tier,
        "hits": hits[:6],
        "why": why,
        "rank": round(rank, 2),
        "label_source": _label_source(clip),
        "concepts": {k: v[0] for k, v in c_det.items()},
    }


def rank_pool(
    sentence_text: str,
    pool: Sequence[Dict[str, Any]],
    used_counts: Optional[Dict[str, int]] = None,
    need_sec: Optional[float] = None,
    keywords: Optional[Sequence[str]] = None,
    exclude_ids: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """整池按台词排序：语义分高的在前，同分由质量/时长/复用次数裁决。"""
    used = used_counts or {}
    skip = {str(x) for x in (exclude_ids or ())}
    rows: List[Dict[str, Any]] = []
    for m in pool:
        if str(m.get("id") or "") in skip:
            continue
        m_score = score_clip(sentence_text, m, used_count=used.get(str(m.get("id")), 0),
                             need_sec=need_sec, keywords=keywords)
        rows.append({"clip": m, **m_score})
    rows.sort(key=lambda r: (-r["rank"], str(r["clip"].get("id") or "")))
    return rows


# ---------------------------------------------------------------------------
# Agent 覆盖：流水线里已经有人逐句指定素材时，优先采信人/Agent 的判断
# ---------------------------------------------------------------------------
def load_agent_choices(pipeline_dir: Optional[Path]) -> Dict[str, Any]:
    """读 `04b_broll_choice.json`：支持按 `timeline_in_sec` 或 `sentence_id` 指定，支持 `media_path` 或 `filename`。"""
    if not pipeline_dir:
        return {"items": [], "by_time": {}, "by_sentence_id": {}}
    p = Path(pipeline_dir) / AGENT_CHOICE_FILE
    if not p.is_file():
        return {"items": [], "by_time": {}, "by_sentence_id": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"items": [], "by_time": {}, "by_sentence_id": {}}
    items = [x for x in (data.get("clips") or []) if isinstance(x, dict)]
    by_time: Dict[float, Dict[str, Any]] = {}
    by_sid: Dict[str, Dict[str, Any]] = {}
    for it in items:
        target_m = str(it.get("media_path") or it.get("filename") or "").strip()
        if not target_m:
            continue
        sid = str(it.get("sentence_id") or "").strip()
        if sid:
            by_sid[sid] = it
        if it.get("timeline_in_sec") is not None:
            try:
                t = round(float(it.get("timeline_in_sec")), 3)
                by_time[t] = it
            except Exception:
                pass
    return {"items": items, "by_time": by_time, "by_sentence_id": by_sid}


def agent_choice_for(
    choices: Optional[Dict[str, Any]],
    timeline_in_sec: Optional[float],
    tol: float = 0.12,
    sentence_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """按时间线（含容差）或句子 ID 查找 Agent 亲眼看图核定的素材指定。"""
    if not choices:
        return None
    by_time = choices.get("by_time") or {}
    if timeline_in_sec is not None and by_time:
        best: Optional[Dict[str, Any]] = None
        best_d = tol
        for t, it in by_time.items():
            d = abs(float(t) - float(timeline_in_sec))
            if d <= best_d:
                best_d = d
                best = it
        if best is not None:
            return best
    if sentence_id:
        by_sid = choices.get("by_sentence_id") or {}
        if str(sentence_id) in by_sid:
            return by_sid[str(sentence_id)]
    return None


def _strip_norm_prefix(name: str) -> str:
    return re.sub(r"^norm_\d+_", "", str(name or "").strip())


def _same_media(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        if Path(a).resolve() == Path(b).resolve():
            return True
    except Exception:
        pass
    na, nb = Path(str(a)).name, Path(str(b)).name
    if na == nb:
        return True
    sa, sb = _strip_norm_prefix(Path(str(a)).stem), _strip_norm_prefix(Path(str(b)).stem)
    return bool(sa and sb and sa == sb)


def same_media(a: str, b: str) -> bool:
    """两条路径是不是同一份素材（兼容原文件路径、文件名、与 norm_XX_ 规整前缀）。"""
    return _same_media(a, b)


def same_media_item(clip: Dict[str, Any], target: str) -> bool:
    """判断候选取景字典是否与 `04b_broll_choice.json` 中指定的 `media_path` 或原文件名指代同一素材。"""
    tgt = str(target or "").strip()
    if not tgt or not isinstance(clip, dict):
        return False
    for key in ("normalized_mp4", "media_path", "source_path", "path", "filename"):
        cand = str(clip.get(key) or "").strip()
        if cand and _same_media(cand, tgt):
            return True
    return False


def apply_agent_choice_semantics(
    base_sem: Dict[str, Any],
    clip: Dict[str, Any],
    forced: Optional[Dict[str, Any]],
    sentence_text: str,
    keywords: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """亲眼看图定镜防伪核验与记分：满足无主体冲突+有真实画面描述+有效视觉理由时晋升 hit，保留 rule_score。"""
    out = dict(base_sem or {})
    if not forced:
        return out
    clip_desc = describe_clip(clip).strip()
    why_txt = str(forced.get("why") or "").strip()
    why_zh_chars = re.findall(r"[\u4e00-\u9fff]", why_txt)
    conflict = _detect_entity_conflict(sentence_text, clip_desc, keywords=keywords)
    base_score = float(out.get("score") or 0.0)
    base_tier = str(out.get("tier") or out.get("verdict") or TIER_NONE)
    out.setdefault("rule_score", round(base_score, 3))
    out.setdefault("rule_tier", base_tier)
    out["source"] = "agent"

    if conflict is None and bool(clip_desc) and len(why_zh_chars) >= 4:
        if base_tier != TIER_HIT:
            eff_score = round(max(base_score, 0.72), 3)
            out["score"] = eff_score
            out["tier"] = TIER_HIT
            out["verdict"] = TIER_HIT
            tag_hit = f"人工核定：{why_txt[:28]}"
            prev_hits = [str(h) for h in (out.get("hits") or []) if h]
            merged_hits = [tag_hit, *[h for h in prev_hits if h != tag_hit]][:6]
            out["hits"] = merged_hits
            out["basis"] = list(merged_hits)
            out["why"] = f"看图核定对位：{why_txt}"
    return out


def match_broll(
    sentence_text: str,
    pool: Sequence[Dict[str, Any]],
    used_counts: Optional[Dict[str, int]] = None,
    need_sec: Optional[float] = None,
    keywords: Optional[Sequence[str]] = None,
    exclude_ids: Optional[Iterable[str]] = None,
    agent_choices: Optional[Dict[str, Any]] = None,
    timeline_in_sec: Optional[float] = None,
    sentence_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """给一句台词挑最贴的一条：Agent 覆盖优先，否则按语义分排序取第一条。"""
    if not pool:
        return None
    ranked = rank_pool(sentence_text, pool, used_counts=used_counts, need_sec=need_sec,
                       keywords=keywords, exclude_ids=exclude_ids)

    if agent_choices and (timeline_in_sec is not None or sentence_id):
        forced = agent_choice_for(agent_choices, timeline_in_sec, sentence_id=sentence_id)
        if forced:
            mp = str(forced.get("media_path") or forced.get("filename") or "")
            for r in ranked:
                if same_media_item(r["clip"], mp):
                    sem_promoted = apply_agent_choice_semantics(
                        r, r["clip"], forced, sentence_text, keywords=keywords,
                    )
                    return {**sem_promoted, "clip": r["clip"], "rank": r["rank"],
                            "source": "agent", "agent_why": str(forced.get("why") or "")}

    if not ranked:
        return None
    best = dict(ranked[0])
    best["source"] = "rules"
    return best


# ---------------------------------------------------------------------------
# 汇总 + 门禁
# ---------------------------------------------------------------------------
def summarize_choices(rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """把每条 B-roll 的对位结果汇总成 EDL 里的 `broll_semantic`（含逐条依据）。"""
    rows = [r for r in rows]
    out_rows: List[Dict[str, Any]] = []
    by_role: Dict[str, Dict[str, int]] = {}
    for r in rows:
        tier = str(r.get("tier") or TIER_NONE)
        role = str(r.get("role") or "")
        b = by_role.setdefault(role, {"clips": 0, TIER_HIT: 0, TIER_WEAK: 0, TIER_NONE: 0})
        b["clips"] += 1
        b[tier] = b.get(tier, 0) + 1
        out_rows.append({
            "clip_id": r.get("clip_id"),
            "role": role,
            "timeline_in_sec": r.get("timeline_in_sec"),
            "sentence": str(r.get("sentence") or "")[:80],
            "media": str(r.get("media") or ""),
            "score": float(r.get("score") or 0.0),
            "tier": tier,
            "hits": list(r.get("hits") or []),
            "why": str(r.get("why") or ""),
            "source": str(r.get("source") or "rules"),
        })
    n = len(out_rows)
    if not n:
        return {"clips": 0, "hit": 0, "weak": 0, "none": 0, "hit_ratio": 0.0,
                "aligned_ratio": 0.0, "none_ratio": 0.0, "by_role": {}, "rows": [],
                "agent_sourced": 0}
    hit = sum(1 for r in out_rows if r["tier"] == TIER_HIT)
    weak = sum(1 for r in out_rows if r["tier"] == TIER_WEAK)
    none = n - hit - weak
    return {
        "clips": n,
        "hit": hit,
        "weak": weak,
        "none": none,
        "hit_ratio": round(hit / n, 4),
        "aligned_ratio": round((hit + weak) / n, 4),
        "none_ratio": round(none / n, 4),
        "by_role": by_role,
        "agent_sourced": sum(1 for r in out_rows if r["source"] == "agent"),
        "rows": out_rows,
    }


def check_semantic_gate(
    summary: Dict[str, Any],
    allow: bool = False,
    max_none_ratio: float = MAX_NONE_RATIO,
    min_hit_ratio: float = MIN_HIT_RATIO,
) -> Dict[str, Any]:
    """对位门禁（fail-closed）：命中率不够 / 无依据镜头超阈值 都必须 FAIL。

    allow=True 是显式放行（`--allow-broll-mismatch`）：仍然如实记录不达标项，
    只是不阻断出片——不能说「没达标」变成「达标」。
    """
    clips = int(summary.get("clips") or 0)
    hit_ratio = float(summary.get("hit_ratio") or 0.0)
    none_ratio = float(summary.get("none_ratio") or 0.0)
    fails: List[str] = []
    if clips <= 0:
        return {"pass": True, "raw_pass": True, "waived": False, "fails": [],
                "thresholds": {"min_hit_ratio": min_hit_ratio, "max_none_ratio": max_none_ratio}}
    if hit_ratio < min_hit_ratio:
        fails.append(
            f"语义命中率 {hit_ratio:.0%} 低于下限 {min_hit_ratio:.0%}"
            f"（{clips} 条 B-roll 里只有 {summary.get('hit', 0)} 条有画面依据）"
        )
    if none_ratio > max_none_ratio:
        fails.append(
            f"无依据镜头 {summary.get('none', 0)}/{clips} = {none_ratio:.0%}，超过上限 {max_none_ratio:.0%}"
        )
    return {
        "pass": (not fails) or bool(allow),
        "raw_pass": not fails,
        "waived": bool(fails) and bool(allow),
        "fails": fails,
        "thresholds": {"min_hit_ratio": min_hit_ratio, "max_none_ratio": max_none_ratio},
    }


# ---------------------------------------------------------------------------
# 归并原 broll_semantics 兼容接口（供 broll_semantics.py 薄转发层与历史调用方复用）
# ---------------------------------------------------------------------------
def relate(
    script_text: str,
    clip_item: Dict[str, Any],
    script_keywords: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """句子 ↔ 素材的语义关系（兼容旧 broll_semantics.relate 返回契约）。"""
    res = score_clip(script_text, clip_item, keywords=script_keywords)
    score = float(res.get("score") or 0.0)
    tier = str(res.get("tier") or TIER_NONE)
    hits = list(res.get("hits") or [])
    if score > 0.0:
        reason = "ok"
    elif not describe_clip(clip_item).strip():
        reason = "no_text_signal"
    elif not concepts_of(script_text) and not any(concepts_of(str(k)) for k in (script_keywords or [])):
        reason = "no_script_concept"
    else:
        reason = "no_overlap"
    return {
        "score": round(score, 3),
        "verdict": tier,
        "concepts": {k: round(score, 3) for k in (res.get("concepts") or {})} if score > 0.0 else {},
        "basis": hits[:4],
        "reason": reason,
    }


def legacy_score(
    script_text: str,
    clip_item: Dict[str, Any],
    script_keywords: Optional[Sequence[str]] = None,
) -> int:
    """旧口径（字面 tag 命中数），仅用于对照复现历史匹配行为。"""
    s_txt = str(script_text or "")
    kws = [str(k) for k in (script_keywords or [])]
    tags = [str(t) for t in ((clip_item.get("semantic_tags") or []) + (clip_item.get("manual_tags") or []))]
    return sum(1 for tg in tags if tg and (tg in s_txt or any(tg in k or k in tg for k in kws)))


def summarize(rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """汇总外来画面（真实 B-roll + 代码图卡）的语义对位情况（兼容 broll_semantics.summarize）。"""
    row_list = list(rows)
    if not row_list:
        return {"clips": 0, "hit": 0, "weak": 0, "none": 0, "hit_ratio": 0.0, "by_role": {}}
    by_role: Dict[str, Dict[str, int]] = {}
    for r in row_list:
        role = str(r.get("role") or "")
        verdict = str(r.get("verdict") or r.get("tier") or TIER_NONE)
        b = by_role.setdefault(role, {"clips": 0, "hit": 0, "weak": 0, "none": 0})
        b["clips"] += 1
        b[verdict] = b.get(verdict, 0) + 1
    hit = sum(1 for r in row_list if (r.get("verdict") or r.get("tier")) == TIER_HIT)
    weak = sum(1 for r in row_list if (r.get("verdict") or r.get("tier")) == TIER_WEAK)
    return {
        "clips": len(row_list),
        "hit": hit,
        "weak": weak,
        "none": len(row_list) - hit - weak,
        "hit_ratio": round(hit / len(row_list), 4),
        "aligned_ratio": round((hit + weak) / len(row_list), 4),
        "by_role": by_role,
    }


def evaluate_edl(
    edl: Dict[str, Any],
    sentences_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """逐镜复核已生成的剪辑表：外插画面和它压着的口播句语义是否对位。"""
    rows: List[Dict[str, Any]] = []
    for c in edl.get("clips") or []:
        if str(c.get("track_role")) not in ("b_roll", "code_broll"):
            continue
        sent = (sentences_by_id or {}).get(str(c.get("sentence_id") or "")) or {}
        text = str(c.get("sentence_text") or sent.get("text") or "")
        sem_existing = c.get("sem_match")
        if isinstance(sem_existing, dict) and sem_existing:
            verdict = sem_existing.get("verdict") or sem_existing.get("tier") or TIER_NONE
            score_v = sem_existing.get("score")
            basis_list = sem_existing.get("basis") or sem_existing.get("hits") or []
            reason_s = sem_existing.get("reason") or sem_existing.get("why") or ""
        else:
            rel = relate(text, c, sent.get("keywords"))
            verdict = rel.get("verdict")
            score_v = rel.get("score")
            basis_list = rel.get("basis") or []
            reason_s = rel.get("reason") or ""
        rows.append({
            "clip_id": c.get("clip_id") or c.get("id"),
            "role": c.get("track_role"),
            "sentence": text,
            "media": Path(str(c.get("media_path") or "")).name,
            "verdict": verdict,
            "score": score_v,
            "basis": "；".join(basis_list) or str(reason_s),
        })
    return rows
