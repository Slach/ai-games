"""Centralized LLM parameters: ``MODEL_NAME -> use case -> params``.

The active model comes from the ``LLM_MODEL`` env var. Each use case (the
``kind`` value logged by ``_call_llm``) resolves its parameters through this
table, so different models can be tuned independently for the same use case.

Resolution order in :func:`resolve_llm_params`:

1. ``MODEL_USE_CASES[model][use_case]`` — a per-model override.
2. ``DEFAULT_USE_CASES[use_case]`` — the baseline shared by all models.
3. ``MODEL_SAMPLING_MODES[model][enable_thinking]`` — vendor-recommended
   sampling overrides applied last (see that table's comment).

A model key need only list the use cases it wants to diverge on; everything
else falls back to :data:`DEFAULT_USE_CASES`. Each use case entry has two
branches — ``vs`` (Verbalized Sampling, larger token budget) and ``non_vs``
(plain single-shot) — selected by the caller's VS flag.

``max_tokens`` is either a literal int or one of the ``MAX_TOKENS_*`` sentinels,
resolved against ``GameServer`` instance attributes at call time
(:func:`resolve_max_tokens`). This keeps the config a plain static table while
still honoring the ``LLM_MAX_TOKENS`` / ``LLM_MAX_AVATAR_TOKENS`` env vars.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class LLMParams:
    temperature: float
    max_tokens: int | str
    enable_thinking: bool = False
    # Optional llama.cpp sampling extensions. None = not sent, server defaults apply.
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    presence_penalty: float | None = None
    repetition_penalty: float | None = None


# Sentinel values for max_tokens that resolve against GameServer instance attrs.
MAX_TOKENS_DEFAULT = "llm_max_tokens"
MAX_TOKENS_AVATAR = "llm_max_avatar_tokens"

# Active model, read once at import. Call sites pass ``self.llm_model`` instead,
# but exposing it here lets config readers / tests reference the resolved value.
DEFAULT_LLM_MODEL = os.getenv("LLM_MODEL", "unsloth/Qwen3.5-27B")


def _use_case(vs: LLMParams, non_vs: LLMParams) -> dict[str, LLMParams]:
    return {"vs": vs, "non_vs": non_vs}


# Baseline use-case parameters shared by every model. ``vs`` is the
# Verbalized-Sampling branch; ``non_vs`` is the single-shot branch. When a use
# case has no VS branch, both entries are identical and only ``non_vs`` is used.
DEFAULT_USE_CASES: dict[str, dict[str, LLMParams]] = {
    "game_title": _use_case(
        LLMParams(temperature=0.9, max_tokens=MAX_TOKENS_DEFAULT),
        LLMParams(temperature=0.9, max_tokens=MAX_TOKENS_DEFAULT),
    ),
    "crew_dialogue": _use_case(
        LLMParams(temperature=0.8, max_tokens=256),
        LLMParams(temperature=0.8, max_tokens=256),
    ),
    "crew_scene_dialogue": _use_case(
        LLMParams(temperature=0.9, max_tokens=1024),
        LLMParams(temperature=0.9, max_tokens=1024),
    ),
    "content_prompts": _use_case(
        LLMParams(temperature=0.7, max_tokens=2048),
        LLMParams(temperature=0.7, max_tokens=2048),
    ),
    "player_message": _use_case(
        LLMParams(temperature=0.7, max_tokens=2048),
        LLMParams(temperature=0.7, max_tokens=1024),
    ),
    "avatar_prompt": _use_case(
        LLMParams(temperature=0.7, max_tokens=MAX_TOKENS_AVATAR),
        LLMParams(temperature=0.7, max_tokens=MAX_TOKENS_AVATAR),
    ),
    "chosen_action_prompt": _use_case(
        LLMParams(temperature=0.7, max_tokens=MAX_TOKENS_AVATAR),
        LLMParams(temperature=0.7, max_tokens=MAX_TOKENS_AVATAR),
    ),
    "role_flavour": _use_case(
        LLMParams(temperature=0.8, max_tokens=2048),
        LLMParams(temperature=0.8, max_tokens=1024),
    ),
    "npc_choice": _use_case(
        LLMParams(temperature=0.8, max_tokens=2048),
        LLMParams(temperature=0.8, max_tokens=512),
    ),
    "player_auto_choice": _use_case(
        LLMParams(temperature=0.8, max_tokens=2048),
        LLMParams(temperature=0.8, max_tokens=512),
    ),
    "global_circumstances": _use_case(
        LLMParams(temperature=0.7, max_tokens=8192),
        LLMParams(temperature=0.7, max_tokens=4096),
    ),
    "player_briefing": _use_case(
        LLMParams(temperature=0.7, max_tokens=4096),
        LLMParams(temperature=0.7, max_tokens=4096),
    ),
    "combined_outcome": _use_case(
        LLMParams(temperature=0.7, max_tokens=262144, enable_thinking=True),
        LLMParams(temperature=0.7, max_tokens=262144, enable_thinking=True),
    ),
    "game_over_outcome": _use_case(
        LLMParams(temperature=0.7, max_tokens=8192, enable_thinking=True),
        LLMParams(temperature=0.7, max_tokens=8192, enable_thinking=True),
    ),
    "mission": _use_case(
        LLMParams(temperature=0.8, max_tokens=8192),
        LLMParams(temperature=0.8, max_tokens=4096),
    ),
    "bridge_image_prompt": _use_case(
        LLMParams(temperature=0.8, max_tokens=8192),
        LLMParams(temperature=0.8, max_tokens=4096),
    ),
    "outcome_image_prompt": _use_case(
        LLMParams(temperature=0.8, max_tokens=8192),
        LLMParams(temperature=0.8, max_tokens=4096),
    ),
    "background_prompts": _use_case(
        LLMParams(temperature=0.8, max_tokens=8192),
        LLMParams(temperature=0.8, max_tokens=8192),
    ),
    "scene_instruction": _use_case(
        LLMParams(temperature=0.7, max_tokens=1024),
        LLMParams(temperature=0.7, max_tokens=1024),
    ),
    "turn_background_prompt": _use_case(
        LLMParams(temperature=0.7, max_tokens=1024),
        LLMParams(temperature=0.7, max_tokens=1024),
    ),
    "death_notice": _use_case(
        LLMParams(temperature=0.8, max_tokens=512),
        LLMParams(temperature=0.8, max_tokens=512),
    ),
    "npc_name": _use_case(
        LLMParams(temperature=0.95, max_tokens=512),
        LLMParams(temperature=0.95, max_tokens=512),
    ),
    "npc_avatar_prompts": _use_case(
        LLMParams(temperature=0.9, max_tokens=8192),
        LLMParams(temperature=0.9, max_tokens=4096),
    ),
    "player_message_text": _use_case(
        LLMParams(temperature=0.7, max_tokens=1024),
        LLMParams(temperature=0.7, max_tokens=1024),
    ),
    "turn_storyboard": _use_case(
        LLMParams(temperature=0.8, max_tokens=4096),
        LLMParams(temperature=0.8, max_tokens=4096),
    ),
}

# 2026-12-19 probe (prod path, json_schema, 64 calls): valid JSON and
# finish_reason=stop on every call at temperature 0.6/0.7/0.8/1.0, so the
# default temperatures stay. Reasoning is always on — chat_template_kwargs
# enable_thinking=False does not turn it off (reasoning_content present
# either way), 65-262 tokens with reasoning-effort=low baked into the
# llama.cpp preset (xhigh default would burn the whole budget). The short
# use cases get +512 over the defaults for that reasoning.
# Bake-off vs bartowski/Altworld_Hemmingway-1, judge LiquidAI/LFM2.5-24B-A2B:
# combined_outcome schema 100 vs 98.3, npc_choice 87.9 vs 87.8, blind
# pairwise prose 2:2 with 2 order flips; narratives shorter (107 vs 164
# words), outcome faster (30.6s vs 36.5s), npc_choice slower (9.0s vs 4.9s).
_MUSE_GLIMMER_1_5: dict[str, dict[str, LLMParams]] = {
    "npc_name": _use_case(
        LLMParams(temperature=0.95, max_tokens=1024),
        LLMParams(temperature=0.95, max_tokens=1024),
    ),
    "crew_dialogue": _use_case(
        LLMParams(temperature=0.8, max_tokens=1024),
        LLMParams(temperature=0.8, max_tokens=1024),
    ),
    "death_notice": _use_case(
        LLMParams(temperature=0.8, max_tokens=1024),
        LLMParams(temperature=0.8, max_tokens=1024),
    ),
    "npc_choice": _use_case(
        LLMParams(temperature=0.8, max_tokens=2048),
        LLMParams(temperature=0.8, max_tokens=1024),
    ),
    "scene_instruction": _use_case(
        LLMParams(temperature=0.7, max_tokens=1536),
        LLMParams(temperature=0.7, max_tokens=1536),
    ),
    "player_message_text": _use_case(
        LLMParams(temperature=0.7, max_tokens=1536),
        LLMParams(temperature=0.7, max_tokens=1536),
    ),
    "role_flavour": _use_case(
        LLMParams(temperature=0.8, max_tokens=3072),
        LLMParams(temperature=0.8, max_tokens=2048),
    ),
}

# Per-model overrides. Keys are model names (matching the LLM_MODEL env value).
# Each value is a use-case table; use cases not listed fall back to
# DEFAULT_USE_CASES. Add a model key here only with the use cases it diverges on.
MODEL_USE_CASES: dict[str, dict[str, dict[str, LLMParams]]] = {
    "unsloth/Qwen3.6-35B-MTP": {
        # Example: this model is more creative — lower temperature for narrative.
        # Add real overrides here as the model is tuned.
    },
    # Altworld Hemmingway's chat template injects reasoning-effort xhigh when
    # thinking is on; at ~20 t/s that burns minutes per call before the JSON
    # even starts. The 2026-09-24 bakeoff ran with thinking off — prose won
    # 4:0 pairwise and schema 96.7 vs 63.3 — so the thinking use cases are
    # pinned to the benchmarked mode.
    "bartowski/Altworld_Hemmingway-1": {
        "combined_outcome": _use_case(
            LLMParams(temperature=0.7, max_tokens=262144, enable_thinking=False),
            LLMParams(temperature=0.7, max_tokens=262144, enable_thinking=False),
        ),
        "game_over_outcome": _use_case(
            LLMParams(temperature=0.7, max_tokens=8192, enable_thinking=False),
            LLMParams(temperature=0.7, max_tokens=8192, enable_thinking=False),
        ),
    },
    # Hemmingway-1.5 shares Hemmingway-1's chat template (reasoning-effort
    # xhigh injected when thinking is on), so the thinking use cases are pinned
    # the same way. Schema discipline is weaker than Hemmingway-1 without
    # enforcement (2026-11-03 bakeoff, dspy path: 80.0 vs 98.3), but on the
    # prod path with response_format=json_schema it scores 12/12 = 1.000 at
    # temperature 0.7. The vendor card recommends temperature 1.0, but at 1.0
    # the prod path drops to 0.975 (personal_outcomes missed for a decider) —
    # contract discipline wins, so 0.7 stays.
    # 2026-12-09: hypothesis "1.5 loses because it runs on Hemmingway-1's
    # baked prompts" was tested and rejected — all 6 optimizer use cases were
    # re-compiled with 1.5 as the student (bootstrap demos; scene_instruction
    # even improved 82.4→87.8), and a narrative bakeoff with 1.5's own demos
    # installed still ended 0:6 with 1.5 narratives SHRINKING to 62 words
    # vs 140 (baseline run: 87 vs 174; judges cite dry summaries, missing
    # atmosphere). The terseness is intrinsic to the model, not prompt
    # drift — keep Hemmingway-1 as the narrative/prod model.
    "bartowski/HemmingwayAI_Hemmingway-1.5": {
        "combined_outcome": _use_case(
            LLMParams(temperature=0.7, max_tokens=262144, enable_thinking=False),
            LLMParams(temperature=0.7, max_tokens=262144, enable_thinking=False),
        ),
        "game_over_outcome": _use_case(
            LLMParams(temperature=0.7, max_tokens=8192, enable_thinking=False),
            LLMParams(temperature=0.7, max_tokens=8192, enable_thinking=False),
        ),
    },
    # Muse-Glimmer emits reasoning (<think>) baked into its jinja chat template,
    # which llama.cpp honors regardless of the server-side --reasoning flag.
    # Reasoning consumes ~500-700 completion tokens before the model starts the
    # actual JSON answer, so short use cases must carry enough headroom for the
    # reasoning AND the structured payload, or they hit finish_reason=length and
    # fall back to a second plain-text request every time.
    "unsloth/Muse-Glimmer-30B": {
        "npc_name": _use_case(
            LLMParams(temperature=0.95, max_tokens=1024),
            LLMParams(temperature=0.95, max_tokens=1024),
        ),
        "crew_dialogue": _use_case(
            LLMParams(temperature=0.8, max_tokens=1024),
            LLMParams(temperature=0.8, max_tokens=1024),
        ),
        "death_notice": _use_case(
            LLMParams(temperature=0.8, max_tokens=1024),
            LLMParams(temperature=0.8, max_tokens=1024),
        ),
        "scene_instruction": _use_case(
            LLMParams(temperature=0.7, max_tokens=1536),
            LLMParams(temperature=0.7, max_tokens=1536),
        ),
        "player_message_text": _use_case(
            LLMParams(temperature=0.7, max_tokens=1536),
            LLMParams(temperature=0.7, max_tokens=1536),
        ),
        "role_flavour": _use_case(
            LLMParams(temperature=0.8, max_tokens=3072),
            LLMParams(temperature=0.8, max_tokens=2048),
        ),
    },
    "unsloth/Muse-Glimmer-1.5-30B": _MUSE_GLIMMER_1_5,
    # The same weights in other quants (unsloth NVFP4, oracomputing Ora 2.5/3.1 bpw).
    "oracomputing/Muse-Glimmer-1.5-30B-Ora-3.1bpw": _MUSE_GLIMMER_1_5,
    "oracomputing/Muse-Glimmer-1.5-30B-Ora-2.5bpw": _MUSE_GLIMMER_1_5,
}

# Vendor-recommended sampling settings keyed by the model's thinking mode
# (the ``enable_thinking`` value the use case resolved to). Applied on top of
# the per-use-case params in :func:`resolve_llm_params`: the matching mode
# entry overrides the sampling fields — temperature included — while
# ``max_tokens`` and ``enable_thinking`` keep their use-case values. Models
# absent here send only temperature and rely on server-side defaults.
# Qwen3.8-27B vendor-recommended sampling. Shared by the MTP and NVFP4
# variants — same base model, different serving format/quantization.
_QWEN3_8_27B_SAMPLING: dict[bool, dict[str, float | int]] = {
    # Thinking mode
    True: {
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.0,
    },
    # Instruct (non-thinking) mode
    False: {
        "temperature": 0.7,
        "top_p": 0.80,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 1.5,
        "repetition_penalty": 1.0,
    },
}

MODEL_SAMPLING_MODES: dict[str, dict[bool, dict[str, float | int]]] = {
    "unsloth/Qwen3.8-27B-MTP": _QWEN3_8_27B_SAMPLING,
    "unsloth/Qwen3.8-27B-NVFP4": _QWEN3_8_27B_SAMPLING,
    # GigaChat4-37B-A4B vendor card sampling (baked into the GGUF per the card,
    # repeated here so the API call matches). Reasoning toggle is the template's
    # ``reasoning`` kwarg — enable_thinking is ignored by it, reasoning stays on.
    "ai-sage/GigaChat4-37B-A4B": {
        True: {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
               "presence_penalty": 0.0, "repetition_penalty": 1.0},
        False: {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
                "presence_penalty": 0.0, "repetition_penalty": 1.0},
    },
}


def resolve_llm_params(model: str, use_case: str, vs_enabled: bool) -> LLMParams:
    """Return the LLMParams for ``model`` + ``use_case``, selecting vs/non_vs.

    Looks up ``MODEL_USE_CASES[model][use_case]`` first, then falls back to
    ``DEFAULT_USE_CASES[use_case]``. Raises KeyError for a use case unknown to
    both — every call site must map to a configured entry. Finally, if the
    model has an entry in :data:`MODEL_SAMPLING_MODES`, the branch matching
    the resolved ``enable_thinking`` overrides the sampling fields.
    """
    table = MODEL_USE_CASES.get(model, {})
    branches = table.get(use_case) or DEFAULT_USE_CASES[use_case]
    params = branches["vs" if vs_enabled else "non_vs"]
    mode_overrides = MODEL_SAMPLING_MODES.get(model, {}).get(params.enable_thinking)
    if mode_overrides:
        params = replace(params, **mode_overrides)
    return params


def resolve_max_tokens(value: int | str, instance: object) -> int:
    """Resolve a max_tokens config value against a GameServer instance.

    Literal ints pass through unchanged. Sentinel strings read the matching
    instance attribute (set from env vars in ``GameServer.__init__``).
    """
    if isinstance(value, int):
        return value
    return int(getattr(instance, value))
