"""Test package: makes the service importable without torch / qwen-tts.

The host .venv (used to run the tests) has neither torch nor qwen_tts
installed — they only exist in the tts Docker image. Stub both before
``main`` is imported; the tests drive the endpoints with fake models.
"""

import importlib.util
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _stub(module_name: str, **attrs) -> None:
    if importlib.util.find_spec(module_name.split(".")[0]) is None:
        sys.modules[module_name] = types.ModuleType(module_name)
        for key, value in attrs.items():
            setattr(sys.modules[module_name], key, value)


class _VoiceClonePromptItem:
    def __init__(self, ref_text: str) -> None:
        self.ref_text = ref_text


_stub("torch")
_stub("soundfile")
_stub("qwen_tts", Qwen3TTSModel=object, VoiceClonePromptItem=_VoiceClonePromptItem)
