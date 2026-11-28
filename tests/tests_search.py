"""检索层的相关性闸：罕见词被 arXiv 丢掉时，不能把通用词的垃圾结果当论文。"""
from __future__ import annotations

import unittest

from schema import Paper
from tools.search_papers import _distinctive_tokens, _keep_relevant


def paper(pid: str, title: str, abstract: str = "") -> Paper:
    return Paper(paper_id=pid, title=title, abstract=abstract)


SYNTHESIS_NOISE = [
    paper("1", "Synth-by-Reg (SbR): Contrastive learning for synthesis-based image registration"),
    paper("2", "Text-to-Speech Synthesis Techniques for MIDI-to-Audio Synthesis"),
    paper("3", "FlashSpeech: Efficient Zero-Shot Speech Synthesis"),
    paper("4", "AnomalyPainter: Vision-Language-Diffusion Synergy for Zero-Shot Image Synthesis"),
]
RIGHT_PAPER = paper(
    "5",
    "Stereocontrolled Synthesis of Delgocitinib, a JAK Inhibitor for the Treatment of Atopic Dermatitis",
)


class DistinctiveTokens(unittest.TestCase):
    def test_rare_term_survives_generic_words(self):
        tokens = _distinctive_tokens(["delgocitinib synthesis", "JAK inhibitor delgocitinib"])
        self.assertIn("delgocitinib", tokens)
        self.assertNotIn("synthesis", tokens, "通用词不该当作相关性依据")

    def test_generic_only_query_is_not_filtered(self):
        self.assertEqual(_distinctive_tokens(["synthesis", "learning model"]), [])


class RelevanceGate(unittest.TestCase):
    def test_all_noise_is_dropped_for_rare_topic(self):
        kept, dropped = _keep_relevant(SYNTHESIS_NOISE, ["delgocitinib synthesis", "delgocitinib preparation"])
        self.assertEqual(kept, [])
        self.assertEqual(len(dropped), 4)

    def test_right_paper_is_kept(self):
        kept, dropped = _keep_relevant(SYNTHESIS_NOISE + [RIGHT_PAPER], ["delgocitinib synthesis"])
        self.assertEqual([p.paper_id for p in kept], ["5"])
        self.assertEqual(len(dropped), 4)

    def test_mixed_topic_keeps_matching_subset(self):
        rag = paper("6", "Retrieval Augmented Generation for Long Documents")
        kept, dropped = _keep_relevant([rag] + SYNTHESIS_NOISE,
                                       ["retrieval augmented generation", "retrieval augmented generation survey"])
        self.assertEqual([p.paper_id for p in kept], ["6"])
        self.assertEqual(len(dropped), 4)

    def test_no_usable_tokens_means_no_filtering(self):
        kept, dropped = _keep_relevant(SYNTHESIS_NOISE, ["synthesis"])
        self.assertEqual(len(kept), 4)
        self.assertEqual(dropped, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
