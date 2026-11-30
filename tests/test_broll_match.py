"""B-roll 选片必须按「这句口播讲了什么画面」排序，而不是按池子轮转。

用户实测：第 2 句讲「卡座、中空、灯笼、岭南元素」，配的 10 条全是 DJI 航拍；第 7 句讲
「桑拿鸡从山上捉回来」，配了一栋大楼外观。根因是选片根本没看画面描述（抽帧判读结果
落在 00_inventory/00_visual_index，manifest 里没有）。
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "short-video-studio" / "scripts"))

from common import maybe_reexec_in_venv, write_json

maybe_reexec_in_venv()

import broll_match as BM


def _clip(cid, description="", tags=(), dur=10.0, sharp=60.0, stab=0.9, source="agent"):
    """一条候选素材（字段口径与 01_manifest/00_inventory 一致）。"""
    return {
        "id": cid,
        "normalized_mp4": f"/tmp/svs_fixture/{cid}.mp4",
        "role": "b_roll",
        "duration_sec": dur,
        "sharpness_score": sharp,
        "stability_score": stab,
        "description": description,
        "scene_tags_zh": list(tags),
        "scene_labels_source": source if (description or tags) else "",
        "best_in_sec": 0.3,
    }


class BrollMatchScoreTests(unittest.TestCase):
    """单句打分的五个硬要求：选对的、粤语能读、没有就诚实说没有、Agent 覆盖优先、门禁能 FAIL。"""

    def test_same_line_prefers_semantically_relevant_clip(self):
        line = "中间上边摆好多卡座，一个中空，跟住有啲灯笼、有啲造型、岭南元素嘅"
        pool = [
            _clip("drone", "无人机航拍施工工地全景", ["航拍", "工地"], sharp=900.0, stab=1.0),
            _clip("booth", "餐厅大堂里成排卡座，中间圆形挑空中庭", ["卡座", "大堂"], sharp=60.0, stab=0.6),
        ]
        best = BM.match_broll(line, pool)
        self.assertEqual(best["clip"]["id"], "booth", "画面越相关的越该先上，质量分只做同分裁决")
        self.assertEqual(best["tier"], "hit")
        self.assertTrue(any("卡座" in h for h in best["hits"]), best["hits"])
        self.assertEqual(best["source"], "rules")
        # 无关的那条不许硬凑成 hit
        bad = BM.score_clip(line, pool[0])
        self.assertNotEqual(bad["tier"], "hit", bad)

    def test_cantonese_line_matches_mandarin_description(self):
        cases = [
            ("我哋桑拿鸡个鸡，就系从山上捉翻嚟嘅", "博主在养殖场抓着一只走地鸡查看", "桑拿鸡"),
            ("𠮶边就系我哋嘅鱼池，到时就有好多新鲜嘅海鲜", "圆形水池里成群的活鱼游动", "鱼池"),
            ("中间有啲灯笼、有啲造型", "墙上挂着成排的中式灯笼装饰", "灯笼"),
        ]
        for line, desc, tag in cases:
            with self.subTest(line=line):
                r = BM.score_clip(line, _clip("x", desc, [tag]))
                self.assertEqual(r["tier"], "hit", (line, desc, r))
                self.assertTrue(r["hits"])
                self.assertIn(tag, "".join(r["hits"]))

    def test_no_relevant_material_is_reported_as_none(self):
        line = "我哋嘅四大天王：虾饺、排骨、凤爪同埋叉烧包"
        pool = [_clip("drone", "无人机航拍大楼外观商务街区", ["航拍", "大楼"]), _clip("bare", "")]
        for m in pool:
            r = BM.score_clip(line, m)
            self.assertEqual(r["tier"], "none", r)
            self.assertEqual(r["hits"], [], "没有依据就不许编依据")
        ranked = BM.rank_pool(line, pool)  # 全废池也不许崩
        self.assertEqual(len(ranked), 2)
        self.assertTrue(all(r["tier"] == "none" for r in ranked))
        self.assertIsNone(BM.match_broll(line, []))

    def test_blank_clip_text_says_so_instead_of_guessing(self):
        r = BM.score_clip("厨房两百平，纯手工现点现做", _clip("bare", ""))
        self.assertEqual(r["tier"], "none")
        self.assertIn("没有可用画面描述", r["why"])

    def test_reuse_and_short_duration_rank_lower(self):
        line = "我哋嘅鱼池，好多新鲜嘅海鲜"
        clip = _clip("fish", "圆形水池里成群的活鱼游动", ["鱼池"], dur=4.0)
        fresh = BM.score_clip(line, clip, used_count=0, need_sec=2.0)
        used = BM.score_clip(line, clip, used_count=3, need_sec=2.0)
        short = BM.score_clip(line, clip, used_count=0, need_sec=8.0)
        self.assertEqual(fresh["score"], used["score"], "复用只影响排序，不许把语义分也改掉")
        self.assertGreater(fresh["rank"], used["rank"])
        self.assertGreater(fresh["rank"], short["rank"], "时长不够的后排")

    def test_agent_override_file_wins(self):
        with tempfile.TemporaryDirectory() as td:
            pipe = Path(td)
            write_json(pipe / BM.AGENT_CHOICE_FILE, {
                "clips": [{"timeline_in_sec": 10.833, "media_path": "/tmp/svs_fixture/agent.mp4",
                           "why": "Agent 看过原片，这一刀必须是空镜"}]
            })
            choices = BM.load_agent_choices(pipe)
            self.assertEqual(len(choices["items"]), 1)
            pool = [_clip("relevant", "餐厅大堂成排卡座", ["卡座"], sharp=90.0),
                    _clip("agent", "", dur=9.0)]
            picked = BM.match_broll("中间摆好多卡座", pool, agent_choices=choices, timeline_in_sec=10.83)
            self.assertEqual(picked["clip"]["id"], "agent", "Agent 覆盖要优先采信")
            self.assertEqual(picked["source"], "agent")
            # 没有覆盖文件（或不在这一刀）时回到语义排序
            rules = BM.match_broll("中间摆好多卡座", pool, agent_choices=choices, timeline_in_sec=50.0)
            self.assertEqual(rules["source"], "rules")
            self.assertEqual(rules["clip"]["id"], "relevant")
            self.assertEqual(BM.load_agent_choices(None)["items"], [])

    def test_gate_fails_closed_on_none_ratio_and_hit_ratio(self):
        bad = {"clips": 10, "hit": 3, "weak": 2, "none": 5, "hit_ratio": 0.3, "none_ratio": 0.5}
        gate = BM.check_semantic_gate(bad)
        self.assertFalse(gate["pass"], "不达标必须 FAIL（fail-closed）")
        self.assertFalse(gate["raw_pass"])
        self.assertEqual(len(gate["fails"]), 2, gate)
        waived = BM.check_semantic_gate(bad, allow=True)
        self.assertTrue(waived["pass"], "显式放行才允许继续")
        self.assertTrue(waived["waived"])
        self.assertFalse(waived["raw_pass"], "放行不许把账改成达标")
        self.assertEqual(waived["fails"], gate["fails"])
        good = BM.check_semantic_gate({"clips": 10, "hit": 8, "weak": 1, "none": 1,
                                       "hit_ratio": 0.8, "none_ratio": 0.1})
        self.assertTrue(good["pass"])
        self.assertTrue(BM.check_semantic_gate({"clips": 0})["pass"], "没有外来画面就不用审")


class Step4SemanticSelectionTests(unittest.TestCase):
    """整条 step4 链路：选片按台词排序、账本写清依据、门禁真能停下流水线。"""

    SENTS = [
        "中间上边摆好多卡座，一个中空，跟住有啲灯笼、有啲造型、岭南元素嘅",
        "我哋嘅四大天王：虾饺、排骨、凤爪同埋叉烧包",
        "最后俾大家睇下我哋依家装修嘅进度如何",
        "所以食嘅就系鸡𠮶种原汁原味",
    ]

    def _pipeline(self, root, broll_specs):
        ar = root / "aroll.mp4"
        ar.write_bytes(b"fixture-mp4")
        items = [{"id": "ar1", "filename": "aroll.mp4", "role": "a_roll", "video_grade": "usable",
                  "normalized_mp4": str(ar), "duration_sec": 12.0,
                  "sharpness_score": 45.0, "stability_score": 0.9}]
        for spec in broll_specs:
            p = root / f"{spec['id']}.mp4"
            p.write_bytes(b"fixture-mp4")
            items.append({
                "id": spec["id"], "filename": p.name, "role": "b_roll", "video_grade": "usable",
                "normalized_mp4": str(p), "source_path": str(p), "duration_sec": 8.0,
                "best_in_sec": 0.4, "sharpness_score": 48.0, "stability_score": 0.9,
                "semantic_tags": [],
                "description": spec.get("description", ""),
                "scene_tags_zh": spec.get("tags", []),
                "scene_labels_source": "agent" if spec.get("description") else "",
            })
        sents, evts, t = [], [], 0.0
        for i, text in enumerate(self.SENTS, start=1):
            sents.append({"id": f"s{i}", "text": text, "keywords": [], "start_sec": round(t, 2),
                          "end_sec": round(t + 2.0, 2), "source_media": str(ar),
                          "source_in_sec": round(t, 2), "source_out_sec": round(t + 2.0, 2)})
            evts.append({"id": f"e{i}", "type": "sentence_start", "sentence_id": f"s{i}",
                         "time_sec": round(t, 2), "frame": int(round(t * 30))})
            t += 2.0
        pipe = root / "p"
        pipe.mkdir()
        write_json(pipe / "01_manifest.json", {"items": items})
        write_json(pipe / "03_audio_events.json", {
            "locked_duration_sec": round(t, 2), "locked_duration_frames": int(round(t * 30)),
            "sentences": sents, "events": evts,
        })
        return pipe

    def test_step4_picks_matching_broll_and_records_why(self):
        from step4_build_edl import run_step4

        specs = [
            {"id": "b_booth", "description": "餐厅大堂里成排卡座，中间圆形挑空中庭", "tags": ["卡座", "大堂"]},
            {"id": "b_dimsum", "description": "多层蒸笼蒸汽腾腾，笼内饺子近景", "tags": ["蒸笼", "饺子"]},
            {"id": "b_reno", "description": "两名施工人员在装修现场观察空旷毛坯环境", "tags": ["装修", "毛坯"]},
            {"id": "b_chicken", "description": "博主在养殖场抓着一只走地鸡查看", "tags": ["养殖场", "活鸡"]},
        ]
        with tempfile.TemporaryDirectory() as td:
            pipe = self._pipeline(Path(td).resolve(), specs)
            edl = run_step4(pipe, track="store", style_id="style_21", edit_profile="documentary")

            brolls = [c for c in edl["clips"] if c["track_role"] in ("b_roll", "code_broll")]
            self.assertTrue(brolls)
            by_sent = {}
            for c in brolls:
                by_sent.setdefault(c["sentence_id"], []).append(c)
            expect = {"s1": "b_booth", "s2": "b_dimsum", "s3": "b_reno", "s4": "b_chicken"}
            # 分镜号不是每句都必然有（刀法由风格真值定，这里不许为了测试去改镜数），
            # 但「哪句配了哪条素材」必须对得上：配错就说明选片又回到按池子轮转
            covered = 0
            for sid, want in expect.items():
                pics = by_sent.get(sid) or []
                if pics:
                    covered += 1
                got = [Path(str(c["media_path"])).stem for c in pics]
                self.assertTrue(all(want in g for g in got),
                                f"{sid} 应配 {want}（台词语义），实际 {got}")
            self.assertGreaterEqual(covered, 3, f"至少三句要落下外来画面：{ {k: len(v) for k, v in by_sent.items()} }")

            # 账本：每条都要有 score/tier/hits/why，且不许编依据
            for c in brolls:
                sm = c["sem_match"]
                for key in ("score", "tier", "hits", "why", "source"):
                    self.assertIn(key, sm, c)
                self.assertIn(sm["tier"], ("hit", "weak", "none"))
                if sm["tier"] == "none":
                    self.assertEqual(sm["hits"], [], "无依据的镜头不许编依据")
                else:
                    self.assertTrue(sm["hits"], "有依据的镜头必须写清凭什么")
            stat = edl["broll_semantic"]
            self.assertEqual(stat["clips"], len(brolls))
            self.assertEqual(len(stat["rows"]), len(brolls))
            self.assertIn("hit_ratio", stat)
            self.assertIn("none_ratio", stat)
            self.assertTrue(stat["gate"]["pass"], stat["gate"])

    def test_step4_gate_fails_closed_when_nothing_matches(self):
        from step4_build_edl import BrollSemanticGateError, run_step4

        specs = [{"id": f"b_blank{i}", "description": "", "tags": []} for i in range(1, 5)]
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve() / "bad"
            base.mkdir()
            pipe = self._pipeline(base, specs)
            with self.assertRaises(BrollSemanticGateError):
                run_step4(pipe, track="store", style_id="style_21",
                          edit_profile="documentary", enforce_broll_gate=True)
            # 显式放行：不抛，但账本照实记「不达标」
            edl = run_step4(pipe, track="store", style_id="style_21", edit_profile="documentary",
                            allow_broll_mismatch=True, enforce_broll_gate=True)
            self.assertFalse(edl["broll_semantic"]["gate"]["raw_pass"])
            self.assertTrue(edl["broll_semantic"]["gate"]["waived"])
            # 剪辑表照写：出事也要留下可审计的账
            self.assertTrue((pipe / "04_edl.json").is_file())

    def test_step4_cli_exits_nonzero_without_waiver(self):
        specs = [{"id": f"b_blank{i}", "description": "", "tags": []} for i in range(1, 5)]
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            (base / "bad").mkdir()
            pipe = self._pipeline(base / "bad", specs)
            cmd = [sys.executable, str(ROOT / "short-video-studio" / "scripts" / "step4_build_edl.py"),
                   "--pipeline-dir", str(pipe), "--track", "store", "--style-id", "style_21",
                   "--edit-profile", "documentary"]
            r = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, r.stdout[-800:] + r.stderr[-800:])
            self.assertIn("B-roll", r.stdout)
            r2 = subprocess.run(cmd + ["--allow-broll-mismatch"], capture_output=True, text=True)
            self.assertEqual(r2.returncode, 0, r2.stdout[-800:] + r2.stderr[-800:])
            self.assertIn("放行", r2.stdout)

    def test_exterior_signboard_ocr_suppressed_even_without_description(self):
        import broll_semantics as BS

        ext_no_desc = {
            "id": "norm_ext_sign",
            "normalized_mp4": "/tmp/svs_fixture/norm_ext.mp4",
            "role": "b_roll",
            "duration_sec": 12.0,
            "sharpness_score": 80.0,
            "stability_score": 0.9,
            "description": None,
            "semantic_tags": ["店面", "店招", "街道", "品牌", "门店外景", "空镜特写", "DIANZAN", "【茶華楼", "饮早茶", "蒸汽石锅粥", "蒸上"],
            "best_in_sec": 0.4,
        }
        r_match = BM.score_clip("朝早做纯手工嘅早茶", ext_no_desc)
        self.assertNotIn("饮早茶", BM.describe_clip(ext_no_desc))
        self.assertEqual(r_match["tier"], "none", r_match)
        self.assertNotIn("饮早茶", BS.describe_clip(ext_no_desc))

    def test_12_offline_store_industries_match_cleanly(self):
        """全部 12 类高频线下实体门店行业（含家居展厅沙发红毯与美业汽修等）均能语义直击 hit。"""
        cases = [
            ("catering", "清晨市场带回的新鲜羊排，炭火现烤", "后厨烤架炉火旺，炭火烤鲜羊排滋滋冒油", ["羊排", "炭火"]),
            ("coffee_bakery", "店里每杯手冲拿铁都是现磨现萃，配刚出炉牛角包", "吧台咖啡师给拿铁拉花，旁边烤炉面包出炉", ["咖啡", "拉花", "烘焙"]),
            ("home_furnishing_welcome", "红毯从门口铺进来，横幅挂了一整排", "展厅入口铺设长红毯，上方悬挂欢迎横幅迎宾", ["红毯", "横幅", "展厅"]),
            ("home_furnishing_sofa", "一张沙发一张沙发地坐，一块面料一块面料地摸，问脏了怎么擦", "顾客在展厅真皮沙发旁伸手触摸面料并擦拭实测耐脏", ["沙发", "面料", "体验"]),
            ("home_furnishing_visit", "本地企业商会的企业家专门来到展厅参观", "企业商会一行企业家在家居馆门前交流考察", ["企业商会", "企业家", "展厅"]),
            ("auto_repair", "车升上举升机，机油滤芯和新旧刹车片当面核对", "汽修车间举升机升起车辆，技师拆检刹车片与滤芯", ["举升机", "刹车片", "维修"]),
            ("beauty_salon", "不推销办卡，用温和手法清洁补水做肩颈理疗", "美容师佩戴一次手套做面部补水护理与肩颈按摩", ["护理", "补水", "按摩"]),
            ("retail_apparel", "这件羊绒大衣上身版型很挺，黄金首饰柜台当面称重", "顾客在试衣镜前试穿外套，旁边珠宝柜台称重手镯", ["大衣", "试穿", "手镯"]),
            ("fitness_sports", "练哑铃卧推和瑜伽拉伸，私教一对一盯着动作", "健身房力量区私教指导会员做哑铃卧推与瑜伽拉伸", ["哑铃", "拉伸", "私教"]),
            ("pet_service", "小猫小狗进店先洗吹吹毛，修毛台全程透明看得到", "美容台上宠物师轻柔为小狗洗澡吹毛并修毛", ["小狗", "洗澡", "吹毛"]),
            ("medical_clinic", "牙科诊室里洗牙和正畸方案都先拿模型讲透，中医把脉抓药", "口腔诊室牙椅旁医生讲解正畸牙套，药柜抓中药", ["洗牙", "正畸", "中药"]),
            ("education_art", "少儿书法练字和钢琴教室里老师手把手教运笔弹琴", "画室与钢琴教室内老师示范毛笔练字并辅导钢琴指法", ["书法", "练字", "钢琴"]),
            ("local_lifestyle", "清晨现包玫瑰花束，影棚拍照修图，推窗见景的民宿茶室", "花店花艺师修剪玫瑰包花束，旁为民宿茶室窗景", ["花束", "花艺", "民宿"]),
        ]
        for ind, line, desc, tags in cases:
            with self.subTest(industry=ind):
                res = BM.score_clip(line, _clip(f"c_{ind}", desc, tags))
                self.assertEqual(res["tier"], "hit", (ind, line, desc, res))
                self.assertTrue(res["hits"], res)

    def test_open_vocab_fallback_and_strict_zero_fabrication(self):
        """冷门行业靠具象实词交集命中；空白/纯口水词依然严格判 none，绝不编依据。"""
        r_hit = BM.score_clip(
            "吉他琴颈弯了，师傅用六角扳手调弦距做维修",
            _clip("guitar", "修琴工作台技师用扳手调节吉他琴颈并检查弦距", ["乐器调音"]),
        )
        self.assertEqual(r_hit["tier"], "hit", r_hit)
        self.assertTrue(any("吉他" in h or "琴颈" in h for h in r_hit["hits"]), r_hit)

        r_none_fluff = BM.score_clip(
            "今天大家觉得这个事情其实挺不容易的，真的谢谢你们",
            _clip("scene_fluff", "明亮门店里工作人员站立走动准备忙碌", ["现场"]),
        )
        self.assertEqual(r_none_fluff["tier"], "none", r_none_fluff)
        self.assertEqual(r_none_fluff["hits"], [])

    def test_agent_choice_04b_filename_sentence_id_and_anti_cheat(self):
        """04b_broll_choice 支持原文件名与 sentence_id，并执行三项防伪检查才晋升 hit。"""
        with tempfile.TemporaryDirectory() as td:
            pipe = Path(td)
            write_json(pipe / BM.AGENT_CHOICE_FILE, {
                "clips": [
                    {
                        "sentence_id": "s1",
                        "filename": "IMG_9001.MOV",
                        "why": "亲眼看过画面，红衣师傅在桌前专注整理工具箱",
                    },
                    {
                        "sentence_id": "s2",
                        "filename": "IMG_9002.MOV",
                        "why": "太短",  # 不满4个有效汉字 -> 不可晋升 hit
                    },
                ]
            })
            choices = BM.load_agent_choices(pipe)
            pool = [
                {
                    "id": "m1",
                    "filename": "IMG_9001.MOV",
                    "normalized_mp4": "/tmp/norm_01_IMG_9001.mp4",
                    "role": "b_roll",
                    "duration_sec": 8.0,
                    "description": "工坊木桌前老师傅整理工具箱细节",
                    "scene_tags_zh": ["工坊", "整理"],
                    "scene_labels_source": "agent",
                },
                {
                    "id": "m2",
                    "filename": "IMG_9002.MOV",
                    "normalized_mp4": "/tmp/norm_02_IMG_9002.mp4",
                    "role": "b_roll",
                    "duration_sec": 8.0,
                    "description": "空旷走廊静态画面",
                    "scene_tags_zh": ["走廊"],
                    "scene_labels_source": "agent",
                },
            ]
            # 1. sentence_id + 原文件名精确命中，且带 >=4 汉字视觉理由 -> 晋升 hit 并保留 rule_score
            m1 = BM.match_broll(
                "我做这一行十九年了",
                pool,
                agent_choices=choices,
                sentence_id="s1",
            )
            self.assertEqual(m1["clip"]["id"], "m1")
            self.assertEqual(m1["source"], "agent")
            self.assertEqual(m1["tier"], "hit", m1)
            self.assertIn("rule_score", m1)
            self.assertEqual(m1["rule_tier"], "none")
            self.assertIn("看图核定对位", m1["why"])

            # 2. 理由不足 4 字 -> 选到它但绝不伪造 hit
            m2 = BM.match_broll(
                "我心里很踏实",
                pool,
                agent_choices=choices,
                sentence_id="s2",
            )
            self.assertEqual(m2["clip"]["id"], "m2")
            self.assertEqual(m2["source"], "agent")
            self.assertEqual(m2["tier"], "none", m2)


if __name__ == "__main__":
    unittest.main()
