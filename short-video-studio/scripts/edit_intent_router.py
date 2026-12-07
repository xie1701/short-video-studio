#!/usr/bin/env python3
"""
[确定性改片最小重算路由器 · edit_intent_router.py]

替代 `interactive-coach-protocol.md` §四 的人工查表路由，
把 20 类高频口语改片诉求收敛为类型化 `EditRoute` 结构、确定性最小重算动作与大白话说明。
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Tuple


@dataclass(frozen=True)
class EditRoute:
    route_id: str
    scenario_cn: str
    trigger_keywords: Tuple[str, ...]
    minimal_action_cmd: str
    recompute_steps: Tuple[str, ...]
    locked_stages_cn: str
    user_reply_hint_cn: str


EDIT_ROUTES: Tuple[EditRoute, ...] = (
    EditRoute(
        route_id="patch_lines",
        scenario_cn="删改某句词（把某句删掉或改个说法）",
        trigger_keywords=("删改某句词", "删掉", "改句", "改词", "那句话", "改个说法", "重写这句"),
        minimal_action_cmd="python3 scripts/run_pipeline.py --mode patch-lines --pipeline-dir <pipeline>",
        recompute_steps=("step3", "step5", "step6", "step8", "render"),
        locked_stages_cn="未改动的素材盘点、画面索引、选定样式与已确认好镜头全部保留",
        user_reply_hint_cn="只微调你改过的那几句和相关片段，其余已选好的画面与样式全部不动。",
    ),
    EditRoute(
        route_id="swap_storyboard_cell",
        scenario_cn="换第 X 格画面（故事板某格换成指定特写）",
        trigger_keywords=("换第 X 格画面", "故事板第", "那一格", "换一格", "换掉这格"),
        minimal_action_cmd="python3 scripts/storyboard_sheet.py --pipeline-dir <pipeline>",
        recompute_steps=("storyboard_sheet",),
        locked_stages_cn="锁定声音、其余所有分镜格子、台词字幕与配乐一动不动",
        user_reply_hint_cn="只把那一格画面换掉并刷新分镜对比图，声音和其他格子全留着。",
    ),
    EditRoute(
        route_id="swap_shot_at_second",
        scenario_cn="换第 X 秒镜头（某秒晃动或不喜欢的画面换掉）",
        trigger_keywords=("换第 X 秒镜头", "第几秒", "晃的画面", "换镜头", "这段画面换掉"),
        minimal_action_cmd="python3 scripts/workflow_guard.py exclude-shot --pipeline-dir <pipeline> --shot-id <id> && python3 scripts/run_pipeline.py --mode reedit-visuals --pipeline-dir <pipeline>",
        recompute_steps=("step4", "step7", "render"),
        locked_stages_cn="锁定声音、字幕断句、背景音乐与其余未标废镜头全部锁定",
        user_reply_hint_cn="先把那段不想要的镜头标为不用，只重挑这一小段的画面，声音和字幕一动不动。",
    ),
    EditRoute(
        route_id="restylize_keep_shots",
        scenario_cn="只换风格保留镜头（画面顺序不变，换套更清爽/高级的样式）",
        trigger_keywords=("只换风格保留镜头", "换风格", "换样式", "换套样式", "画面顺序挺好"),
        minimal_action_cmd="python3 scripts/apply_style_spectrum.py --apply-full --pipeline-dir <pipeline> --style-id <style_id>",
        recompute_steps=("step5", "step6", "step7", "step9", "render"),
        locked_stages_cn="锁定声音、已挑好的镜头顺序与切点节奏完全保持不动",
        user_reply_hint_cn="保留你确认好的镜头顺序和节奏，只把整片的字幕字样、装饰大字与色调换成新款式。",
    ),
    EditRoute(
        route_id="remove_all_flower_text",
        scenario_cn="去掉全部花字（把装饰大字和弹字全去掉）",
        trigger_keywords=("去掉全部花字", "不要花字", "别加花字", "关掉花字", "全去掉"),
        minimal_action_cmd="python3 scripts/run_pipeline.py --mode reedit-visuals --no-flower-text --pipeline-dir <pipeline>",
        recompute_steps=("step6", "render"),
        locked_stages_cn="锁定声音、镜头排布、底部字幕、调色方案与混音全部不动",
        user_reply_hint_cn="已把全部装饰大字和弹字清干净，并记入你的长期避坑偏好，画面顺序和声音全不变。",
    ),
    EditRoute(
        route_id="reduce_flower_text",
        scenario_cn="减少花字（只保留关键两三处醒目提醒）",
        trigger_keywords=("减少花字", "花字有点多", "吵眼睛", "少一点大字", "少放花字"),
        minimal_action_cmd="python3 scripts/step6_packaging.py --pipeline-dir <pipeline>",
        recompute_steps=("step6", "render"),
        locked_stages_cn="锁定声音、镜头顺序、底部字幕、背景音乐与基础调色全部不动",
        user_reply_hint_cn="压低醒目大字的出场次数，只留最抓重点的两三处，其余镜头和声音全不动。",
    ),
    EditRoute(
        route_id="adjust_subtitle_size_or_color",
        scenario_cn="嫌字太小或换颜色（调整底部字幕字号或重点词高亮色）",
        trigger_keywords=("嫌字太小或换颜色", "字太小", "看不清", "换颜色", "重点词颜色"),
        minimal_action_cmd="python3 scripts/step5_subtitles.py --pipeline-dir <pipeline>",
        recompute_steps=("step5", "render"),
        locked_stages_cn="锁定声音、镜头排布、花字时间点、背景音乐与基础调色全部不动",
        user_reply_hint_cn="只把底部字幕字号调大或改换高亮配色后重新压制画面，声音和镜头不动。",
    ),
    EditRoute(
        route_id="slow_down_pacing",
        scenario_cn="节奏太快想慢点（镜头切太快晃眼，稳一点）",
        trigger_keywords=("节奏太快想慢点", "切太快", "别快切", "慢一点", "稳一点", "晃眼睛"),
        minimal_action_cmd="python3 scripts/run_pipeline.py --mode reedit-visuals --pipeline-dir <pipeline>",
        recompute_steps=("step4", "step6", "render"),
        locked_stages_cn="锁定声音与台词稿完全不变，只拉稳画面节奏与切镜停留",
        user_reply_hint_cn="放长每个画面的停留时间并减少碎切，你的原话声音和顺序保持不变。",
    ),
    EditRoute(
        route_id="speed_up_pacing",
        scenario_cn="节奏太慢想紧凑（前半段拖沓，剪利落一点）",
        trigger_keywords=("节奏太慢想紧凑", "太慢", "拖沓", "紧凑", "利落一点"),
        minimal_action_cmd="python3 scripts/run_pipeline.py --mode relock-voice --pipeline-dir <pipeline> && python3 scripts/run_pipeline.py --mode hook-sample --hook-sample-sec 6.0 --pipeline-dir <pipeline>",
        recompute_steps=("step3", "step4", "step5", "step6", "hook-sample"),
        locked_stages_cn="原素材索引、选定画面样式与沟通单配色基准全部不变",
        user_reply_hint_cn="收紧说话之间的停顿并加快切镜节奏，先出 6 秒试看确认体感再出全片。",
    ),
    EditRoute(
        route_id="adjust_or_swap_bgm",
        scenario_cn="音乐太吵或换曲风（压低配乐或换首轻快的曲子）",
        trigger_keywords=("音乐太吵或换曲风", "音乐太吵", "盖过说话", "换曲风", "换首歌", "背景音乐"),
        minimal_action_cmd="python3 scripts/step8_mix_audio.py --pipeline-dir <pipeline>",
        recompute_steps=("step8", "render"),
        locked_stages_cn="所有画面镜头、字幕、装饰大字、调色与封面完全零重算",
        user_reply_hint_cn="只把背景音乐调轻或换首同氛围曲子重新混音合成，画面和字幕完全不变。",
    ),
    EditRoute(
        route_id="hook_variants_race",
        scenario_cn="开头不够抓人要多版比选（前 3 秒多出几个版本挑挑）",
        trigger_keywords=("开头不够抓人", "前3秒", "前 3 秒", "开头再炸", "多出几个开头"),
        minimal_action_cmd="python3 scripts/run_pipeline.py --mode hook-sample --hook-variants 3 --hook-sample-sec 6.0 --pipeline-dir <pipeline>",
        recompute_steps=("hook-sample",),
        locked_stages_cn="第 6 秒之后的整条正文镜头、配音、字幕与混音全部不动",
        user_reply_hint_cn="保留第 6 秒后面的正文不动，单独做 2 到 3 个不同开头 6 秒样片给你挑最顺眼的。",
    ),
    EditRoute(
        route_id="shorten_duration",
        scenario_cn="觉得太长想砍短（删减冗余过渡句，压缩总时长）",
        trigger_keywords=("觉得太长想砍短", "太长了", "砍短", "压到", "不超过"),
        minimal_action_cmd="python3 scripts/run_pipeline.py --mode patch-lines --pipeline-dir <pipeline>",
        recompute_steps=("step3", "step4", "step5", "step6", "step8", "render"),
        locked_stages_cn="已选画面样式、配色字族、画面素材索引与音乐氛围保持不变",
        user_reply_hint_cn="帮你砍掉多余过渡话并把时长压进目标范围，整体视觉样式与氛围不动。",
    ),
    EditRoute(
        route_id="update_cover_frame_or_text",
        scenario_cn="换封面帧或改封面大字（挑表情更顺眼的帧并改字）",
        trigger_keywords=("换封面", "封面帧", "封面大字", "改封面", "封面字"),
        minimal_action_cmd="python3 scripts/step9_title_cover.py --pipeline-dir <pipeline>",
        recompute_steps=("step9",),
        locked_stages_cn="整条成品视频、声音、字幕、装饰大字与调色完全不重跑",
        user_reply_hint_cn="只重新挑一帧表情自然的画面重做竖版和主页封面，视频正片一秒都不用重渲。",
    ),
    EditRoute(
        route_id="boost_product_broll",
        scenario_cn="多加产品特写（少拍脸，多切店里环境和产品特写）",
        trigger_keywords=("多加产品特写", "多拍实物", "多给特写", "少拍脸", "多切产品"),
        minimal_action_cmd="python3 scripts/run_pipeline.py --mode reedit-visuals --pipeline-dir <pipeline>",
        recompute_steps=("step4", "step7", "render"),
        locked_stages_cn="锁定人声、背景音乐与台词字幕一动不动",
        user_reply_hint_cn="记入“多展示实物少拍脸”，只把画面切换得更偏产品和店里细节，声音不动。",
    ),
    EditRoute(
        route_id="export_editable_draft",
        scenario_cn="导出剪映或达芬奇可改字工程（自己二次微调）",
        trigger_keywords=("剪映或达芬奇", "导出草稿", "剪映草稿", "自己微调", "可改字"),
        minimal_action_cmd="python3 scripts/export_jianying_native.py --pipeline-dir <pipeline> && python3 scripts/export_jianying.py --pipeline-dir <pipeline>",
        recompute_steps=("export",),
        locked_stages_cn="整条视频、声音、字幕与质检结果零重跑，秒级打包导出",
        user_reply_hint_cn="正片和声音都不用重做，直接把能自由改字的工程文件夹打包交付给你。",
    ),
    EditRoute(
        route_id="switch_faceless_visual",
        scenario_cn="不想露脸全换实物或图解画面",
        trigger_keywords=("不想露脸", "全换实物", "别放我的脸", "不露脸"),
        minimal_action_cmd="python3 scripts/run_pipeline.py --mode reedit-visuals --prefer-broll-only --pipeline-dir <pipeline>",
        recompute_steps=("step4", "step5", "step6", "step7", "render"),
        locked_stages_cn="保留你的声音、背景音乐与台词内容不动",
        user_reply_hint_cn="把露脸镜头全换成实物特写和图解画面，你的说话声和配乐都原样留着。",
    ),
    EditRoute(
        route_id="knowledge_animation_mode",
        scenario_cn="零实拍纯想法做知识讲解动画",
        trigger_keywords=("知识动画", "零实拍", "没有素材", "纯想法做动画"),
        minimal_action_cmd="python3 scripts/run_pipeline.py --mode knowledge-animation --pipeline-dir <pipeline>",
        recompute_steps=("code-video",),
        locked_stages_cn="无需任何实拍素材与真人录音，独立生成动画与双比例封面",
        user_reply_hint_cn="不用拍也不用录，直接把你的想法做成带配音、字幕、动效图解和封面的完整科普短片。",
    ),
    EditRoute(
        route_id="switch_physical_material_style",
        scenario_cn="换画风或物理材质（切换宣纸/蓝图/孔版/水彩等画风）",
        trigger_keywords=("换画风或物理材质", "换画风", "物理材质", "宣纸", "蓝图", "水彩"),
        minimal_action_cmd="python3 scripts/apply_style_spectrum.py --opuscar-menu-card <pipeline>/00_opuscar_menu_card.jpg --brief <pipeline>/00_creative_brief.json",
        recompute_steps=("opuscar_menu", "style_frames"),
        locked_stages_cn="已聊好的创作沟通单、台词稿与核心观点完全保持不动",
        user_reply_hint_cn="保留台词和结构不动，先出 4 款纸墨画风对比图给你点选，再先出 3 张定调图确认。",
    ),
    EditRoute(
        route_id="toggle_overlay_card_renderer",
        scenario_cn="微调叠层卡片风格或关掉卡片",
        trigger_keywords=("微调叠层卡片风格或关掉卡片", "叠层卡片", "信息卡片", "关掉卡片"),
        minimal_action_cmd="python3 scripts/run_pipeline.py --mode reedit-visuals --card-renderer opuscar --pipeline-dir <pipeline>",
        recompute_steps=("step6", "render"),
        locked_stages_cn="锁定人声、已定镜头顺序、底部字幕与基础调色全部不动",
        user_reply_hint_cn="只调换画面上信息卡片的材质样式或直接撤掉卡片，声音和镜头顺序不动。",
    ),
    EditRoute(
        route_id="adjust_physical_audio_and_breath",
        scenario_cn="调轻/换物理配乐与留白节奏（配乐再轻点，反转前多留半拍呼吸）",
        trigger_keywords=("调轻/换物理配乐与留白节奏", "物理配乐", "翻纸声", "留白", "多留半拍"),
        minimal_action_cmd="python3 scripts/step8_mix_audio.py --pipeline-dir <pipeline>",
        recompute_steps=("step8", "render"),
        locked_stages_cn="所有已渲染完成的画面镜头、字卡排版、封面与字幕完全零重渲",
        user_reply_hint_cn="只调轻配乐与纸张动作声、拉开反转前那一小段安静留白，画面一帧都不用重画。",
    ),
    EditRoute(
        route_id="fix_ending_closure",
        scenario_cn="补片尾收口或修改结尾提醒",
        trigger_keywords=("片尾", "结尾", "收口", "断尾", "尾卡"),
        minimal_action_cmd="python3 scripts/ending_plan.py --pipeline-dir <pipeline>",
        recompute_steps=("ending", "step6", "render"),
        locked_stages_cn="全片主体口播、前中段镜头与主配乐完全保持不动",
        user_reply_hint_cn="只把最后结尾那句补齐顺滑，前面拍好剪好的全都不动。",
    ),
    EditRoute(
        route_id="fix_asr_glossary",
        scenario_cn="改店名、人名或专有词错别字",
        trigger_keywords=("错别字", "店名", "人名", "名词打错了", "专有词"),
        minimal_action_cmd="python3 scripts/asr_glossary.py --pipeline-dir <pipeline> && python3 scripts/step5_subtitles.py --pipeline-dir <pipeline>",
        recompute_steps=("step5", "step6", "render"),
        locked_stages_cn="锁定声音、全部画面镜头、配乐与调色完全不动",
        user_reply_hint_cn="把你的店名/专有词记进专属词库并自动修正全片文字，画面和声音零改动。",
    ),
)


def route_edit_intent(user_utterance: str) -> EditRoute:
    """根据用户大白话修改诉求匹配最小重算路由；未命中特定关键词时返回安全局部重排兜底路由。"""
    text = str(user_utterance or "").strip()
    if not text:
        return EDIT_ROUTES[0]

    best_route = EDIT_ROUTES[0]
    best_score = -1
    for route in EDIT_ROUTES:
        score = 0
        if route.scenario_cn and route.scenario_cn in text:
            score += 100
        for kw in route.trigger_keywords:
            if kw in text:
                score += len(kw) * 2 + 5
        if score > best_score:
            best_score = score
            best_route = route
    if best_score <= 0:
        # 兜底：只改画面局部重排，不洗声音
        for route in EDIT_ROUTES:
            if route.route_id == "boost_product_broll":
                return route
    return best_route


def list_routes() -> List[Dict[str, Any]]:
    return [asdict(r) for r in EDIT_ROUTES]


def main() -> int:
    parser = argparse.ArgumentParser(description="将口语改片需求确定性路由到最小重算动作")
    parser.add_argument("--query", help="用户输入的大白话改片诉求")
    parser.add_argument("--list-json", action="store_true", help="输出全量路由 JSON")
    args = parser.parse_args()

    if args.list_json:
        print(json.dumps(list_routes(), ensure_ascii=False, indent=2))
        return 0
    route = route_edit_intent(args.query or "")
    print(json.dumps(asdict(route), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
