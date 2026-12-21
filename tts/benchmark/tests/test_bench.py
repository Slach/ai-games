import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import bench


class ParseEngineTest(unittest.TestCase):
    def test_qwen_speaker_and_voice(self) -> None:
        self.assertEqual(bench.parse_engine("qwen:sohee"), ("qwen-sohee", {"kind": "qwen", "speaker": "sohee"}))
        self.assertEqual(
            bench.parse_engine("narrator=qwen-voice:narrator/ru"),
            ("narrator", {"kind": "qwen-voice", "voice": "narrator/ru"}),
        )

    def test_acpp_options_are_split_on_semicolons_and_first_equals(self) -> None:
        name, settings = bench.parse_engine(
            "omni=acpp:omnivoice:OmniVoice-GGUF/omnivoice-q8_0.gguf,"
            "instruct=female, young adult, moderate pitch;language=ru;seed=7"
        )
        self.assertEqual(name, "omni")
        self.assertEqual(settings["family"], "omnivoice")
        self.assertEqual(settings["package"], "OmniVoice-GGUF/omnivoice-q8_0.gguf")
        self.assertEqual(
            settings["options"],
            {"instruct": "female, young adult, moderate pitch", "language": "ru", "seed": "7"},
        )

    def test_escaped_semicolon_and_equals_inside_a_value(self) -> None:
        _, settings = bench.parse_engine(r"acpp:voxcpm2:VoxCPM2-GGUF/voxcpm2-q8_0.gguf,design=calm\; clear;voice=a\=b")
        self.assertEqual(settings["options"], {"design": "calm; clear", "voice": "a=b"})

    def test_default_name_is_the_family(self) -> None:
        self.assertEqual(bench.parse_engine("acpp:supertonic:Supertonic-3-GGUF/supertonic-3-q8_0.gguf")[0], "acpp-supertonic")


class StressTest(unittest.TestCase):
    def test_mark_after_the_vowel_mark_before_it_and_yo(self) -> None:
        self.assertEqual(bench.stress_index("звони́т"), 1)
        self.assertEqual(bench.stress_index("звон+ит"), 1)
        self.assertEqual(bench.stress_index("свёкла"), 0)
        self.assertIsNone(bench.stress_index("лежат"))

    def test_only_the_words_stressed_in_the_corpus_are_checked(self) -> None:
        sentence = {"stress": "Звони́т команди́р: включи́т ко́нтур и люк."}
        right, total = bench.stress_right(sentence, "звон+ит команд+ир: включ+ит к+онтур +и л+юк.")
        self.assertEqual((right, total), (4, 4))
        right, total = bench.stress_right(sentence, "зво+нит команд+ир: включ+ит к+онтур +и л+юк.")
        self.assertEqual((right, total), (3, 4))

    def test_a_stressed_text_with_another_word_count_counts_as_wrong(self) -> None:
        self.assertEqual(bench.stress_right({"stress": "То́рты, плиты́."}, "т+орты, пл+иты, и мук+а."), (0, 2))


class WordErrorsTest(unittest.TestCase):
    def test_marks_do_not_count_as_words_and_yo_matches_e(self) -> None:
        self.assertEqual(bench.word_errors(bench.words("Свёкла и ща́вель"), bench.words("свекла и щавель")), (0, 3))
        self.assertEqual(bench.word_errors(["звонит", "командир"], ["звонит", "командр", "и"]), (2, 2))


if __name__ == "__main__":
    unittest.main()
