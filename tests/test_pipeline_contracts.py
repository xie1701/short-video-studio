#!/usr/bin/env python3
"""流水线 TypedDict 契约与结构校验测试。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "short-video-studio" / "scripts"
ASSETS = ROOT / "short-video-studio" / "assets"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import pipeline_contracts as PC  # noqa: E402


class PipelineContractsTests(unittest.TestCase):
    def test_causality_json_passes_contract(self) -> None:
        doc = json.loads((ASSETS / "style_spectrum" / "style_element_causality.json").read_text(encoding="utf-8"))
        self.assertEqual(PC.validate_element_causality_doc(doc), [])

    def test_causality_catches_missing_absent_reason(self) -> None:
        bad = {
            "styles": {
                f"style_{i:02d}": {
                    "elements": {
                        "subtitle": {
                            "present": False,
                            "absent_reason": None if i == 1 else "unused",
                            "why_appears": None,
                            "value_drivers": None,
                            "scope": None,
                            "affects": None,
                            "limits": None,
                            "coupling": None,
                        }
                    }
                }
                for i in range(1, 25)
            }
        }
        errs = PC.validate_element_causality_doc(bad)
        self.assertTrue(any("absent_reason" in e for e in errs))

    def test_stage_artifact_validators_pass_and_catch_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            (pdir / "03_audio_events.json").write_text(
                json.dumps({
                    "locked_duration_sec": 12.5,
                    "sentences": [
                        {"id": "s1", "start_sec": 0.0, "end_sec": 2.0, "text": "第一句"},
                        {"id": "s2", "start_sec": 2.1, "end_sec": 5.0, "text": "第二句"},
                    ],
                }),
                encoding="utf-8",
            )
            (pdir / "04_edl.json").write_text(
                json.dumps({
                    "fps": 30,
                    "clips": [
                        {"timeline_in_frame": 0, "timeline_out_frame": 60, "source_in_sec": 0.0, "source_out_sec": 2.0}
                    ],
                }),
                encoding="utf-8",
            )
            self.assertEqual(PC.validate_pipeline_dir(pdir), {})

        bad_audio_errs = PC.validate_stage_artifact(
            "03_audio_events",
            {
                "locked_duration_sec": 0,
                "sentences": [
                    {"start_sec": 3.0, "end_sec": 4.0},
                    {"start_sec": 1.0, "end_sec": 2.0},
                ],
            },
        )
        self.assertGreaterEqual(len(bad_audio_errs), 2)

        bad_edl_errs = PC.validate_stage_artifact(
            "04_edl",
            {"fps": 30, "clips": [{"timeline_in_frame": 10, "timeline_out_frame": 10, "source_in_sec": 2.0, "source_out_sec": 1.0}]},
        )
        self.assertGreaterEqual(len(bad_edl_errs), 2)


if __name__ == "__main__":
    unittest.main()
