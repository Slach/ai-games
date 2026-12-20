"""
Game Server - Direct OpenAI API for game orchestration

Uses openai client with json_schema response_format for all LLM calls.
Compatible with llama.cpp / vLLM / any OpenAI-compatible endpoint.
"""

import json
import logging
import os
import random
import re
from typing import Any, cast

from database import SHIP_ROLE_KEYS
from game_rules import (
    HULL_MAX,
    SHIELDS_MAX,
    compute_risk_factor,
    normalize_mission,
    option_badness,
    reweight_probabilities,
    select_mission_seeds,
)
from llm_config import LLMParams, resolve_llm_params, resolve_max_tokens
from language import (
    LANGUAGE_EN,
    LANGUAGE_RU,
    get_game_strings,
)
from openai import AsyncOpenAI
import pose_library
from prompts import (
    BRIDGE_IMAGE_PROMPT_SYSTEM,
    BRIDGE_IMAGE_VIEWPOINT_RULE,
    COMBINED_OUTCOME_SCHEMA,
    GAME_OVER_SCHEMA,
    DELAY_ACTION_TEXT_EN,
    DELAY_ACTION_TEXT_RU,
    DELAY_KIND_RULE_EN,
    DELAY_KIND_RULE_RU,
    NPC_AVATAR_PROMPT_SYSTEM,
    NPC_AVATAR_SPECIES_RULES,
    OUTCOME_IMAGE_PROMPT_SYSTEM,
    build_avatar_prompt_system,
    build_auto_choice_prompts,
    build_character_flavour_prompts,
    build_combined_outcome_prompts,
    build_content_prompt_note,
    build_crew_dialogue_prompts,
    build_death_notice_prompts,
    build_game_over_prompts,
    build_game_title_prompts,
    build_global_circumstances_prompts,
    format_threat_status,
    build_mission_prompts,
    build_npc_decision_prompts,
    build_npc_dialogue_lang_note,
    build_npc_name_system,
    build_npc_name_user,
    build_personal_briefing_system,
    build_player_message_prompts,
    build_role_flavour_prompts,
    build_scene_instruction_system,
    build_scene_instruction_user,
    build_turn_background_prompts,
    build_turn_storyboard_prompts,
)
from openai.types.chat import (
    ChatCompletionSystemMessageParam,
    ChatCompletionUserMessageParam,
)
from openai.types.shared_params.response_format_json_schema import (
    ResponseFormatJSONSchema,
)
from pydantic import BaseModel


def _parse_llm_json(content: str) -> Any:
    """Parse an LLM response as JSON, tolerating trailing junk after the object.

    The model occasionally appends prose or a stray fragment after the JSON
    ("Extra data"); raw json.loads then fails even past repair_json, and the
    caller's own fallback chain collapses — a whole game turn once ran on the
    'Unknown space region' default because of this (ixisyr turn 11,
    2026-11-11). Decode the FIRST complete JSON value starting at the first
    '{' and ignore whatever follows.
    """
    text = content.strip()
    start = text.find("{")
    if start == -1:
        raise ValueError(f"No JSON object in LLM output: {text[:120]!r}")
    obj, _end = json.JSONDecoder().raw_decode(text[start:])
    return obj

from verbalize_sampling import DIVERSITY_HINTS, repair_json, select_response, verbalize_prompt, vs_response_schema
from vs_config import resolve_vs_k
from decision_model import choose_action

logger = logging.getLogger(__name__)


def _safe_int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (ValueError, TypeError):
        logger.warning("Invalid %s, using default %d", name, default)
        return default


# Optional llama.cpp sampling fields on LLMParams, sent via extra_body.
_SAMPLING_FIELDS = ("top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty")


def _llm_extra_body(params: LLMParams) -> dict[str, Any]:
    """llama.cpp request extras: thinking toggle plus set sampling fields."""
    body: dict[str, Any] = {"chat_template_kwargs": {"enable_thinking": params.enable_thinking}}
    for field in _SAMPLING_FIELDS:
        value = getattr(params, field)
        if value is not None:
            body[field] = value
    return body


def _sampling_desc(params: LLMParams) -> str:
    """Compact one-liner of the set sampling fields, for logs."""
    return " ".join(f"{f}={getattr(params, f)}" for f in _SAMPLING_FIELDS if getattr(params, f) is not None)


# ============== Pydantic Models ==============


class GameStory(BaseModel):
    """Generated story for a game turn"""

    turn: int
    setting: str
    conflict: str
    narrative: str
    decision_points: list[dict[str, Any]]


class NPCDialogue(BaseModel):
    """NPC reaction to game events"""

    npc_name: str
    npc_role: str
    dialogue: str
    emotion: str


class ContentPrompts(BaseModel):
    """Prompts for content generation"""

    image_prompt: str
    video_prompt: str
    scene_3d_prompt: str
    comic_prompt: str


# ============== NPC Role Templates ==============

NPC_TEMPLATES = {
    "captain": {
        "role": "Captain",
        "personality": "Decisive, caring, responsible for crew safety. Makes tough calls under pressure.",
        "speech_style": "Direct, authoritative but supportive",
        "default_name": "Captain Eva Rodriguez",
    },
    "pilot": {
        "role": "Pilot",
        "personality": "Adventurous, skilled navigator, loves flying through dangerous zones. Quick reflexes and instinctive decisions.",
        "speech_style": "Energetic, uses flying metaphors, confident",
        "default_name": "Pilot Alex 'Ace' Turner",
    },
    "engineer": {
        "role": "Chief Engineer",
        "personality": "Brilliant, pragmatic, fascinated by alien technology. Loves solving technical puzzles.",
        "speech_style": "Technical but accessible, enthusiastic about discoveries",
        "default_name": "Chief Engineer Marcus Chen",
    },
    "communications": {
        "role": "Communications Officer",
        "personality": "Diplomatic, attentive listener, bridge between crew and outsiders. Skilled at de-escalation.",
        "speech_style": "Calm, measured, always considers tone and implication",
        "default_name": "Comm Officer Sarah Williams",
    },
    "scientist": {
        "role": "Science Officer",
        "personality": "Curious, methodical, driven to understand the unknown. Values knowledge above all.",
        "speech_style": "Analytical, thoughtful, asks probing questions",
        "default_name": "Dr. Aisha Patel",
    },
    "security": {
        "role": "Security Chief",
        "personality": "Vigilant, protective, skeptical of unknown threats. Prioritizes crew safety.",
        "speech_style": "Cautious, practical, focused on risks",
        "default_name": "Security Chief Jake Morrison",
    },
}


NPC_DIALOGUE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "crew_dialogue",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "dialogue": {
                    "type": "string",
                    "description": "NPC reaction in character, 1-2 sentences",
                },
                "emotion": {
                    "type": "string",
                    "description": "Emotional tone: neutral, concerned, excited, worried, determined",
                },
            },
            "required": ["dialogue", "emotion"],
            "additionalProperties": False,
        },
    },
}

CREW_DIALOGUE_SCENE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "crew_dialogue_scene",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "speaker": {
                                "type": "string",
                                "description": "Exact speaker name",
                            },
                            "dialogue": {
                                "type": "string",
                                "description": "In-character line reacting to the conversation, 1-2 sentences",
                            },
                        },
                        "required": ["speaker", "dialogue"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["lines"],
            "additionalProperties": False,
        },
    },
}

# Shots of the outcome video. The framing enum repeats the vocabulary of
# SCENE_INSTRUCTION_SCHEMA so one word means one framing across the pipeline.
TURN_STORYBOARD_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "turn_storyboard",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "shots": {
                    "type": "array",
                    "description": "Shots in playback order, 6-14 items",
                    "items": {
                        "type": "object",
                        "properties": {
                            "image": {
                                "type": "string",
                                "description": "Exact key of a picture from the available shots list",
                            },
                            "framing": {
                                "type": "string",
                                "enum": ["wide", "medium", "close_up"],
                                "description": (
                                    "Camera framing: wide = whole scene (outcome and scene "
                                    "only); medium = character from the waist up; "
                                    "close_up = character's face"
                                ),
                            },
                            "caption": {
                                "type": "string",
                                "description": (
                                    "Action or event of this shot in third person, up to 140 "
                                    "characters; shown as a subtitle and never voiced. Empty "
                                    "string when no caption is needed"
                                ),
                            },
                            "lines": {
                                "type": "array",
                                "description": "Spoken lines of this shot in speaking order, 0-3 items",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "speaker": {
                                            "type": "string",
                                            "description": "Exact name of a character from the character list",
                                        },
                                        "text": {
                                            "type": "string",
                                            "description": (
                                                "What is said: first person, 1-2 sentences, in "
                                                "character, plain spoken text without stage directions"
                                            ),
                                        },
                                    },
                                    "required": ["speaker", "text"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "required": ["image", "framing", "caption", "lines"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["shots"],
            "additionalProperties": False,
        },
    },
}

CONTENT_PROMPTS_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "content_prompts",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "image_prompt": {"type": "string"},
                "video_prompt": {"type": "string"},
                "scene_3d_prompt": {"type": "string"},
                "comic_prompt": {"type": "string"},
            },
            "required": [
                "image_prompt",
                "video_prompt",
                "scene_3d_prompt",
                "comic_prompt",
            ],
            "additionalProperties": False,
        },
    },
}

PLAYER_MESSAGE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "gm_response",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "response": {
                    "type": "string",
                    "description": "Game Master response to the player message",
                }
            },
            "required": ["response"],
            "additionalProperties": False,
        },
    },
}

AVATAR_PROMPT_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "avatar_prompt",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "avatar_prompt": {
                    "type": "string",
                    "description": "Detailed image generation prompt for the player's character avatar",
                }
            },
            "required": ["avatar_prompt"],
            "additionalProperties": False,
        },
    },
}

CHOSEN_ACTION_PROMPT_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "chosen_action_prompt",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "chosen_action_prompt": {
                    "type": "string",
                    "description": (
                        "Detailed image generation prompt showing the character performing "
                        "their chosen action. Must describe: character appearance (from avatar "
                        "description), the specific action being performed, setting/environment, "
                        "cinematic composition and lighting, sci-fi space opera aesthetic, 4K quality."
                    ),
                }
            },
            "required": ["chosen_action_prompt"],
            "additionalProperties": False,
        },
    },
}

CHARACTER_FLAVOUR_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "character_flavour",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "role_description": {
                    "type": "string",
                    "description": "2-4 sentence second-person description of who this specific character is in their crew role, how they relate to it, and why they are here",
                },
                "avatar_description": {
                    "type": "string",
                    "description": "1-2 sentence visual description for avatar generation: appearance, clothing/uniform, surroundings, pose, mood. No character name.",
                },
                "species_description": {
                    "type": "string",
                    "description": "3-5 sentence narrative of how the character looks and feels: physiology, texture, glow; how their gender/form manifests in their culture; a unified image of the personality",
                },
                "personality_traits": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exactly 3 contrasting adjectives capturing the character's nature",
                },
            },
            "required": ["role_description", "avatar_description", "species_description", "personality_traits"],
            "additionalProperties": False,
        },
    },
}

ROLE_FLAVOUR_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "role_flavour",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "role_description": {
                    "type": "string",
                    "description": "2-4 sentence second-person description of who this specific character is in their crew role, how they relate to it, and why they are here",
                },
                "avatar_description": {
                    "type": "string",
                    "description": "1-2 sentence visual description for avatar generation: appearance, clothing/uniform, surroundings, pose, mood. No character name.",
                },
                "personality_traits": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exactly 3 contrasting adjectives capturing the character's nature",
                },
            },
            "required": ["role_description", "avatar_description", "personality_traits"],
            "additionalProperties": False,
        },
    },
}

GAME_TITLE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "game_title",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "A creative game title (ship name + mission tagline)",
                },
                "welcome_text": {
                    "type": "string",
                    "description": "An atmospheric welcome message in the starship setting",
                },
                "splash_scene": {
                    "type": "string",
                    "description": (
                        "Short English visual description of the game's splash scene "
                        "(ship, environment, lighting) — mentions no text or lettering"
                    ),
                },
            },
            "required": ["title", "welcome_text", "splash_scene"],
            "additionalProperties": False,
        },
    },
}

NPC_CHOICE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "npc_choice",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "action_id": {
                    "type": "string",
                    "description": "The ID of the selected action/choice",
                },
            },
            "required": ["action_id"],
            "additionalProperties": False,
        },
    },
}

# Species categories whose anatomy must never drift toward a humanoid.
NON_HUMANOID_SPECIES_CATEGORIES = ("non_humanoid", "energy", "symbiotic")

# Shared shape of a story location (global circumstances + per-action scene
# instructions): the backdrop image is cached per location id.
LOCATION_SCHEMA_OBJECT = {
    "type": "object",
    "description": "The scene's location. Keep the SAME id while the crew stays in the same place — the shared backdrop image is cached per location id. Move the crew to a NEW id when the story advances to another area.",
    "properties": {
        "id": {
            "type": "string",
            "description": "Stable snake_case identifier, e.g. 'witness_cargo_bay', 'targus_iv_deep_atmosphere'",
        },
        "name": {
            "type": "string",
            "description": "Short display name of the location",
        },
        "description": {
            "type": "string",
            "description": "1-2 sentences about the environment (used for backdrop generation)",
        },
        "aboard_ship": {
            "type": "boolean",
            "description": "True ONLY when this exact place is an interior room of their own vessel (bridge, medbay, cargo hold...). Ancient ruins, shafts, planet surfaces, open ground and exteriors are False — even when the ship is parked right there. A wrong True renders ship walls inside a ruin (GM feedback 2026-11-14: 'корабль в шахту')",
        },
    },
    "required": ["id", "name", "description", "aboard_ship"],
    "additionalProperties": False,
}

GLOBAL_CIRCUMSTANCES_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "global_circumstances",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "setting": {
                    "type": "string",
                    "description": "Description of the current space location, station or planet",
                },
                "conflict": {
                    "type": "string",
                    "description": "The central problem or mystery",
                },
                "narrative": {
                    "type": "string",
                    "description": "The shared story description for the turn from the GM's perspective. Include [avatar: role_key] markers when describing crew members (e.g. '[avatar: captain] stands at the helm, [avatar: chief_engineer] works in engineering')",
                },
                "key_events": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "3-5 key events happening in the background that all characters can perceive",
                },
                "location": LOCATION_SCHEMA_OBJECT,
                "crew_positions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role_key": {"type": "string"},
                            "position": {
                                "type": "string",
                                "description": "Where this crew member is and what they are doing",
                            },
                            "avatar_ref": {
                                "type": "string",
                                "description": "Marker like [avatar: role_key] that will be replaced with actual avatar URL",
                            },
                        },
                        "required": ["role_key", "position"],
                        "additionalProperties": False,
                    },
                    "description": "Positions of each crew member in the scene for avatar reference",
                },
            },
            "required": [
                "setting",
                "conflict",
                "narrative",
                "key_events",
                "location",
                "crew_positions",
            ],
            "additionalProperties": False,
        },
    },
}

MISSION_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "mission",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Mission name (e.g. 'First Contact at Proxima')",
                },
                "description": {
                    "type": "string",
                    "description": "Crew briefing before departure: what to do and why, 2-3 paragraphs, clear to the player. No spoilers — plot twists must stay hidden.",
                },
                "short_description": {
                    "type": "string",
                    "description": "Condensed 1-2 sentence summary, no more than 500 characters — used for image captions with length limits. No spoilers.",
                },
                "objectives": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "stage": {"type": "integer", "description": "Stage number"},
                            "name": {"type": "string", "description": "Stage name"},
                            "description": {
                                "type": "string",
                                "description": "What needs to be accomplished",
                            },
                            "success_threshold": {
                                "type": "integer",
                                "description": "How many progress points needed (1-10)",
                            },
                        },
                        "required": [
                            "stage",
                            "name",
                            "description",
                            "success_threshold",
                        ],
                        "additionalProperties": False,
                    },
                    "description": "Mission stages/objectives (2-4 stages)",
                },
            },
            "required": ["name", "description", "short_description", "objectives"],
            "additionalProperties": False,
        },
    },
}


BRIDGE_IMAGE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "bridge_image_prompt",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "bridge_prompt": {
                    "type": "string",
                    "description": "A detailed English image prompt for the starship bridge scene with the full crew at their stations",
                },
                "bridge_stage_prompt": {
                    "type": "string",
                    "description": (
                        "The SAME bridge environment as bridge_prompt but COMPLETELY VACANT — "
                        "identical architecture, consoles, viewport and lighting, with no people "
                        "anywhere and every station unattended. Used as the compositing stage for "
                        "aboard-ship turn backdrops"
                    ),
                },
                "ship_style": {
                    "type": "string",
                    "description": (
                        "One-paragraph ENGLISH design language of THIS vessel — hull materials, "
                        "colour palette, lighting character, console and architecture style — "
                        "shared by every room of the ship. Backdrops of other compartments are "
                        "generated from it, so they must read as the same vessel (GM feedback "
                        "2026-11-14: 'консистентно с остальными задниками')"
                    ),
                },
                "crew_descriptions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {"type": "string"},
                            "position_description": {
                                "type": "string",
                                "description": "Where this crew member is on the bridge and what they are doing",
                            },
                        },
                        "required": ["role", "position_description"],
                        "additionalProperties": False,
                    },
                    "description": "Descriptions of where each crew member is positioned on the bridge",
                },
            },
            "required": ["bridge_prompt", "bridge_stage_prompt", "ship_style", "crew_descriptions"],
            "additionalProperties": False,
        },
    },
}


OUTCOME_IMAGE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "outcome_image_prompt",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "image_prompt": {
                    "type": "string",
                    "description": "A detailed English image prompt for the key moment of the turn outcome, staging the involved crew members",
                },
            },
            "required": ["image_prompt"],
            "additionalProperties": False,
        },
    },
}

TURN_BACKGROUND_PROMPT_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "turn_background_prompt",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "background_prompt": {
                    "type": "string",
                    "description": (
                        "Detailed English txt2img prompt for this turn's shared empty "
                        "scene (environment, objects, lighting; strictly no characters)"
                    ),
                },
            },
            "required": ["background_prompt"],
            "additionalProperties": False,
        },
    },
}


def scene_instruction_schema(valid_pose_ids: list[str] | None = None):
    """Build the scene-instruction response schema.

    pose_id is a strict enum of the offered pose ids (plus 'none') so the
    model cannot hallucinate a random id — an unvalidated id would leave the
    instruction mandating a "Picture 3" that never gets wired into the edit.
    """
    if valid_pose_ids:
        pose_field: dict[str, Any] = {
            "type": "string",
            "enum": [*valid_pose_ids, "none"],
            "description": "The pose_id from the listed pose catalogue that best matches the action; 'none' when no pose fits",
        }
    else:
        pose_field = {
            "type": "string",
            "enum": ["none"],
            "description": "No pose catalogue was offered; always 'none'",
        }
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "scene_instruction",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "instruction": {
                        "type": "string",
                        "description": "English instruction for Qwen-Image-Edit, starting with 'Place the character from Picture 1...'",
                    },
                    "pose_id": pose_field,
                    "shot": {
                        "type": "string",
                        "enum": ["close_up", "medium", "wide"],
                        "description": (
                            "Framing by the action's meaning: close_up = manipulation / reading "
                            "or searching screens / precise handwork (the operated screen large "
                            "and readable next to the character); medium = full-body action next "
                            "to the scene's equipment (default); wide = moving across the scene, "
                            "the location's scale visible"
                        ),
                    },
                    "location": {
                        **LOCATION_SCHEMA_OBJECT,
                        "description": (
                            "Where THIS action actually takes place, derived from the action "
                            "text. Same place as the crew's current location → reuse EXACTLY "
                            "that location id; a different compartment/area → a new stable "
                            "snake_case id. The action's backdrop image is picked by this id"
                        ),
                    },
                    "participants": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Names or roles of OTHER crew members who take part in this action "
                            "(empty array when the character acts alone). Each of them is "
                            "delivered to the edit model as an additional reference picture "
                            "after the character and scene references, and the instruction must "
                            "place every one of them in the scene doing their part"
                        ),
                    },
                },
                "required": ["instruction", "pose_id", "shot", "location", "participants"],
                "additionalProperties": False,
            },
        },
    }


# Kept for backward imports (tests, tools); equivalent to an empty catalogue.
SCENE_INSTRUCTION_SCHEMA = scene_instruction_schema()


DEATH_NOTICE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "death_notice",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Short dramatic title (3-7 words), no asterisks or quotes.",
                },
                "narrative": {
                    "type": "string",
                    "description": "1-3 sentence dramatic description of how the character died, second person.",
                },
            },
            "required": ["title", "narrative"],
            "additionalProperties": False,
        },
    },
}


NPC_AVATAR_PROMPT_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "npc_avatar_prompts",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "prompts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role_key": {"type": "string"},
                            "prompt": {
                                "type": "string",
                                "description": "Detailed English image prompt for this NPC's avatar, randomized for variety",
                            },
                        },
                        "required": ["role_key", "prompt"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["prompts"],
            "additionalProperties": False,
        },
    },
}


NPC_NAME_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "npc_name",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Full name for this NPC character. Must match their species, gender, and role. Creative and unique — not generic.",
                },
                "explanation": {
                    "type": "string",
                    "description": "Brief explanation of the name choice (1 sentence)",
                },
            },
            "required": ["name", "explanation"],
            "additionalProperties": False,
        },
    },
}


# ============== Game Server ==============


class GameServer:
    """
    Game Server agent using direct OpenAI API calls with json_schema
    structured outputs for all LLM interactions.
    """

    def __init__(self, language: str):
        self.llm_base_url = os.getenv("LLM_URL", "http://llama.cpp:8090/v1")
        self.llm_api_key = os.getenv("LLM_API_KEY", "placeholder-key-for-llama-cpp")
        self.llm_model = os.getenv("LLM_MODEL", "unsloth/Qwen3.5-27B")
        self.decision_url = self.llm_base_url.rstrip("/") + "/systemone"
        self.decision_model = os.getenv("LLM_DECISION_MODEL", "LiquidAI/d1-2B")
        self.llm_max_tokens = _safe_int_env("LLM_MAX_TOKENS", 32768)
        self.llm_max_avatar_tokens = _safe_int_env("LLM_MAX_AVATAR_TOKENS", 4096)
        self.turn_progress_actions = _safe_int_env("GAME_TURN_PROGRESS_ACTIONS", 2)
        self.turn_injury_actions = _safe_int_env("GAME_TURN_INJURY_ACTIONS", 2)
        self.turn_fatal_actions = _safe_int_env("GAME_TURN_FATAL_ACTIONS", 1)
        self.crew_dialogue_speakers = max(2, _safe_int_env("GAME_CREW_DIALOGUE_SPEAKERS", 3))
        self.language = language
        self.npcs: dict[str, dict[str, Any]] = {}

        # Verbalized Sampling config
        self.vs_enabled = os.getenv("VS_ENABLED", "1") == "1"
        self.vs_k = _safe_int_env("VS_K", 5)
        self.vs_mode = os.getenv("VS_MODE", "full")

        self.client = AsyncOpenAI(
            api_key=self.llm_api_key,
            base_url=self.llm_base_url,
        )

        self._init_default_npcs()
        logger.info(f"GameServer initialized: model={self.llm_model}, language={language}, max_tokens={self.llm_max_tokens}")

    def _get_player_briefing_schema(self) -> dict[str, object]:
        """Build the player briefing JSON schema with dynamic maxItems."""
        total_actions = self.turn_progress_actions + self.turn_injury_actions + self.turn_fatal_actions
        return {
            "type": "json_schema",
            "json_schema": {
                "name": "player_briefing",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "personal_title": {
                            "type": "string",
                            "description": "A unique, atmospheric title for this player's personal turn introduction. Format: '{name} — {role} — {personal_greeting}'. The greeting MUST include the player's name and role.",
                        },
                        "image_prompt": {
                            "type": "string",
                            "description": "Visual-only scene description for image generation: pose, action, lighting, species appearance. NEVER include the character's name or role/title (e.g. 'officer', 'captain') — those bias the image model toward a human and break non-humanoid characters. Focus on what is visible.",
                        },
                        "briefing": {
                            "type": "string",
                            "description": "Personal narrative for this specific player — what they see, hear, and feel from their unique perspective",
                        },
                        "choices": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {
                                        "type": "string",
                                        "description": "Short unique identifier for this action, e.g. 'action_1', 'scan_hull', 'retreat'",
                                    },
                                    "text": {
                                        "type": "string",
                                        "description": "Action description visible to the player",
                                    },
                                    "consequence": {
                                        "type": "string",
                                        "description": "Hidden consequence result — NOT visible to the player when making the choice",
                                    },
                                    "consequence_kind": {
                                        "type": "string",
                                        "enum": ["progress", "injury", "fatal", "delay"],
                                        "description": "Classification of this action: progress (success advances the mission, opens opportunities), injury (leads to a wound, no death), fatal (death of a crew member). Must match the requested count for each type. 'delay' is a system-generated hesitation fallback — NEVER emit it yourself.",
                                    },
                                },
                                "required": ["id", "text", "consequence", "consequence_kind"],
                                "additionalProperties": False,
                            },
                            "minItems": max(1, total_actions),
                            "maxItems": total_actions,
                            "description": "Action choices with hidden consequences for the player to pick from",
                        },
                    },
                    "required": ["personal_title", "image_prompt", "briefing", "choices"],
                    "additionalProperties": False,
                },
            },
        }

    def _init_default_npcs(self):
        """Initialize default NPCs with distinct personalities"""
        self.npcs = {
            "captain": NPC_TEMPLATES["captain"].copy(),
            "pilot": NPC_TEMPLATES["pilot"].copy(),
            "engineer": NPC_TEMPLATES["engineer"].copy(),
            "communications": NPC_TEMPLATES["communications"].copy(),
        }

    def generate_team_npcs(self, player_role: str) -> dict[str, dict[str, Any]]:
        """Generate NPC team based on player's role"""
        team_npcs = {"captain": NPC_TEMPLATES["captain"].copy()}

        role_complements = {
            "Chief Engineer": ["pilot", "communications"],
            "XO (First Officer)": ["engineer", "security"],
            "Science Officer": ["engineer", "pilot"],
            "Security Chief": ["captain", "scientist"],
            "Pilot": ["engineer", "scientist"],
        }

        complementary = role_complements.get(player_role, ["engineer", "scientist"])
        for role_key in complementary:
            if role_key in NPC_TEMPLATES:
                team_npcs[role_key] = NPC_TEMPLATES[role_key].copy()

        return team_npcs

    async def _call_llm(
        self,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        use_case: str,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> dict[str, Any]:
        """Call LLM with json_schema structured output.

        Falls back to plain text + JSON extraction if the endpoint
        does not support response_format (e.g. older llama.cpp).

        LLM parameters (temperature, max_tokens, enable_thinking) are resolved
        from :mod:`llm_config` via ``use_case`` and the instance's VS flag.

        When ``kind`` is provided, writes full request/response to a
        dedicated log file under logs/ (named from game_id/player_id/turn/kind)
        and logs only a compact one-line summary. Otherwise falls back to
        legacy verbose inline logging. All four context parameters are
        passed explicitly by the caller — there are no instance attributes.

        Args:
            use_case: Key into :data:`llm_config.USE_CASES`; selects the
                vs/non_vs parameter branch based on ``self.vs_enabled``.
            game_id, player_id, turn, kind: Logging context. ``kind=None``
                disables the dedicated log file (legacy verbose logging).
        """
        from logging_utils import write_llm_log

        params = resolve_llm_params(self.llm_model, use_case, self.vs_enabled)
        temperature = params.temperature
        max_tokens = resolve_max_tokens(params.max_tokens, self)
        enable_thinking = params.enable_thinking
        sampling_desc = _sampling_desc(params)

        messages: list[ChatCompletionSystemMessageParam | ChatCompletionUserMessageParam] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        ctx_game = game_id or "none"
        ctx_player = str(player_id) if player_id else ""
        ctx_turn = str(turn) if turn is not None else "0"

        if kind is not None:
            sampling_line = f"Sampling: {sampling_desc}\n" if sampling_desc else ""
            request_log = (
                f"Model: {self.llm_model}\n"
                f"Temperature: {temperature}\n"
                f"Max tokens: {max_tokens}\n"
                f"Enable thinking: {enable_thinking}\n"
                f"{sampling_line}"
                f"Response schema: {json.dumps(response_schema, indent=2, ensure_ascii=False)}\n\n"
                f"--- SYSTEM PROMPT ---\n{system_prompt}\n\n"
                f"--- USER PROMPT ---\n{user_prompt}"
            )
            write_llm_log(
                game_id=ctx_game,
                player_id=ctx_player,
                turn=ctx_turn,
                kind=kind,
                log_type="request",
                content=request_log,
            )
            prompt_len = len(system_prompt) + len(user_prompt)
            logger.info(
                "LLM [%s] game=%s player=%s turn=%s | model=%s temp=%.2f max_tok=%d thinking=%s prompt_len=%d%s",
                kind,
                ctx_game,
                ctx_player,
                ctx_turn,
                self.llm_model,
                temperature,
                max_tokens,
                enable_thinking,
                prompt_len,
                f" {sampling_desc}" if sampling_desc else "",
            )
        else:
            logger.info("=== LLM REQUEST (structured) ===")
            logger.info(f"Model: {self.llm_model}")
            logger.info(f"Temperature: {temperature}")
            logger.info(f"Max tokens: {max_tokens}")
            logger.info(f"Enable thinking: {enable_thinking}")
            logger.info(f"Response schema: {json.dumps(response_schema, indent=2, ensure_ascii=False)}")
            logger.info("--- SYSTEM PROMPT ---")
            for line in system_prompt.split("\n"):
                logger.info(line)
            logger.info("--- USER PROMPT ---")
            for line in user_prompt.split("\n"):
                logger.info(line)
            logger.info("=== END LLM REQUEST ===")

        extra_body = _llm_extra_body(params)
        response = None
        try:
            # Try structured output first
            response = await self.client.chat.completions.create(
                model=self.llm_model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=cast(ResponseFormatJSONSchema, response_schema),
                extra_body=extra_body,
            )
            content = response.choices[0].message.content
            finish_reason = response.choices[0].finish_reason
            _u = response.usage

            if kind is not None:
                response_log = f"Finish reason: {finish_reason}\nUsage: {_u.prompt_tokens if _u else 0}p/{_u.completion_tokens if _u else 0}c/{_u.total_tokens if _u else 0}t\n\n--- RESPONSE CONTENT ---\n{content or ''}"
                write_llm_log(
                    game_id=ctx_game,
                    player_id=ctx_player,
                    turn=ctx_turn,
                    kind=kind,
                    log_type="response",
                    content=response_log,
                )
                logger.info(
                    "LLM [%s] OK game=%s player=%s turn=%s | finish=%s prompt_tok=%d compl_tok=%d total_tok=%d",
                    kind,
                    ctx_game,
                    ctx_player,
                    ctx_turn,
                    finish_reason,
                    _u.prompt_tokens if _u else 0,
                    _u.completion_tokens if _u else 0,
                    _u.total_tokens if _u else 0,
                )
            else:
                logger.info("=== LLM RESPONSE (structured) ===")
                logger.info(f"Finish reason: {finish_reason}")
                if response.usage:
                    logger.info(f"Usage: prompt_tokens={response.usage.prompt_tokens}, completion_tokens={response.usage.completion_tokens}, total_tokens={response.usage.total_tokens}")
                logger.info("--- RESPONSE CONTENT ---")
                for line in (content or "").split("\n"):
                    logger.info(line)
                logger.info("=== END LLM RESPONSE ===")

            if content is None:
                raise ValueError(f"LLM returned content=None. Finish reason: {finish_reason}. Usage: {_u}")
            return _parse_llm_json(content)

        # pi-lens-ignore: no-boolean-in-except
        except Exception as e:
            logger.warning(f"Structured output failed ({e}), falling back to plain JSON extraction")

            json_instruction = "\n\nIMPORTANT: Return ONLY valid JSON. No markdown, no code blocks, no explanation. Pure JSON only."

            if kind is not None:
                logger.info(
                    "LLM [%s] FALLBACK game=%s player=%s turn=%s | structured output failed: %s",
                    kind,
                    ctx_game,
                    ctx_player,
                    ctx_turn,
                    e,
                )

            messages[1]["content"] = user_prompt + json_instruction

            response = await self.client.chat.completions.create(
                model=self.llm_model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                extra_body=extra_body,
            )
            content = response.choices[0].message.content
            finish_reason = response.choices[0].finish_reason
            _u = response.usage

            if kind is not None:
                response_log = f"=== FALLBACK ===\nFinish reason: {finish_reason}\nUsage: {_u.prompt_tokens if _u else 0}p/{_u.completion_tokens if _u else 0}c/{_u.total_tokens if _u else 0}t\n\n--- RESPONSE CONTENT ---\n{content or ''}"
                write_llm_log(
                    game_id=ctx_game,
                    player_id=ctx_player,
                    turn=ctx_turn,
                    kind=kind,
                    log_type="response",
                    content=response_log,
                )
                logger.info(
                    "LLM [%s] FALLBACK OK game=%s player=%s turn=%s | finish=%s prompt_tok=%d compl_tok=%d",
                    kind,
                    ctx_game,
                    ctx_player,
                    ctx_turn,
                    finish_reason,
                    _u.prompt_tokens if _u else 0,
                    _u.completion_tokens if _u else 0,
                )
            else:
                logger.info("=== LLM RESPONSE (fallback text) ===")
                logger.info(f"Finish reason: {finish_reason}")
                logger.info("--- RESPONSE CONTENT ---")
                for line in (content or "").split("\n"):
                    logger.info(line)
                logger.info("=== END LLM RESPONSE (fallback) ===")

            if content is None:
                raise ValueError(f"LLM returned empty content on fallback. Finish reason: {finish_reason}. Raw response:\n{str(response)}") from e
            if content.strip() == "":
                raise ValueError(f"LLM returned empty content on fallback. Finish reason: {finish_reason}. Raw response:\n{str(response)}") from e

            content = content.strip()
            content = self._strip_json_block(content)
            try:
                return _parse_llm_json(content)
            except json.JSONDecodeError as parse_err:
                repaired = repair_json(content)
                if repaired != content:
                    logger.info("Attempting JSON repair on fallback response...")
                if repaired != content:
                    try:
                        return json.loads(repaired)
                    except json.JSONDecodeError as _json_err:
                        pass
                if repaired != content:
                    logger.warning("JSON repair did not help, still unparsable")
                logger.error(f"Fallback JSON parse failed: {parse_err}\nRaw content:\n{content}\nFinish reason: {finish_reason}", exc_info=True)
                raise

    _JSON_BLOCK_PATTERNS = (
        re.compile(r"\{.*\}", re.DOTALL),
        re.compile(r"\[.*\]", re.DOTALL),
    )

    @staticmethod
    def _strip_json_block(text: str) -> str:
        """Remove markdown code blocks and extract JSON."""
        # Remove markdown code blocks
        cleaned = re.sub(r"```(?:json)?\s*", "", text)
        cleaned = re.sub(r"\s*```", "", cleaned)

        # Try to find JSON object or array
        for pat in GameServer._JSON_BLOCK_PATTERNS:
            match = pat.search(cleaned)
            if match:
                return match.group()

        return cleaned.strip()

    # ============== Onboarding ==============

    async def generate_game_title(
        self,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
        mission_context: dict | None = None,
    ) -> dict[str, str]:
        """Generate a creative game title and welcome message.

        When ``mission_context`` (a mission dict) is given, the title tagline
        and welcome are tied to that mission so the game name stays consistent
        with its mission.
        """
        logger.info(f"[TITLE] Generating game title, language: {self.language}")

        system, user = build_game_title_prompts(
            self.language,
            mission_context,
            use_vs=self.vs_enabled,
            vs_k=resolve_vs_k("game_title", self.vs_k),
        )

        if self.vs_enabled:
            vs_result = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=vs_response_schema(GAME_TITLE_SCHEMA),
                use_case='game_title',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            chosen = select_response(vs_result["responses"], self.vs_mode)
            logger.info("[VS-TITLE] Selected p=%.3f", chosen["probability"])
            result = chosen["text"]
        else:
            result = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=GAME_TITLE_SCHEMA,
                use_case='game_title',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )

        logger.info(f"[TITLE] Generated: {result.get('title', '')}")
        return result

    # ============== NPC Dialogues ==============

    async def generate_crew_dialogues(
        self,
        story: GameStory,
        player_role: str,
        crew_members: list[dict[str, Any]] | None,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> list[NPCDialogue]:
        """Generate NPC dialogues for the turn.

        Args:
            story: The current turn's story context
            player_role: Role of the player receiving the dialogues
            crew_members: Optional list of actual crew profiles from the database.
                Each dict should have 'name' (display name) and 'role'.
                When provided, replaces the default NPC_TEMPLATES system.
        """
        logger.info(f"[NPC] Starting NPC dialogue generation, language: {self.language}")

        lang_note, player_role_display = build_npc_dialogue_lang_note(self.language, player_role)

        if crew_members:
            # Use real crew profiles from the database
            dialogue_targets = []
            for m in crew_members:
                name = m.get("name") or m.get("npc_name") or m.get("player_name") or m.get("role", "Crew")
                role = m.get("role", "Crew Member")
                species = m.get("species", "") or ""
                traits = m.get("personality_traits", []) or []
                if isinstance(traits, str):
                    traits = []
                traits_str = ", ".join(traits) if traits else "professional"
                species_str = f" ({species})" if species else ""
                dialogue_targets.append(
                    {
                        "key": name,
                        "name": name,
                        "role": role,
                        "personality": traits_str,
                        "species": species_str,
                    }
                )
        else:
            # Fallback: use default NPC templates
            team_npcs = self.generate_team_npcs(player_role)
            dialogue_targets = []
            for npc_key, npc in team_npcs.items():
                npc_name = npc.get("name", npc.get("default_name", "Unknown"))
                dialogue_targets.append(
                    {
                        "key": npc_key,
                        "name": npc_name,
                        "role": npc["role"],
                        "personality": npc["personality"],
                        "speech_style": npc.get("speech_style", "direct"),
                    }
                )

        dialogues = []
        for target in dialogue_targets:
            try:
                npc_name = target["name"]
                npc_role = target["role"]
                logger.info(f"[NPC] Generating dialogue for {npc_name} ({npc_role})")

                if "speech_style" in target:
                    personality_block = f"Personality: {target['personality']}\nSpeech style: {target['speech_style']}\n"
                else:
                    personality_block = f"Personality: {target['personality']}\nSpecies: {target.get('species', '')}\n"

                system = f"You are {npc_name}, {npc_role}.\n{personality_block}{lang_note}"
                user = f"Game context: {story.narrative}\nPlayer role: {player_role_display}\n\nGenerate a short in-character reaction (1-2 sentences)."

                parsed = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=NPC_DIALOGUE_SCHEMA,
                    use_case='crew_dialogue',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )

                dialogues.append(
                    NPCDialogue(
                        npc_name=npc_name,
                        npc_role=npc_role,
                        dialogue=parsed.get("dialogue", ""),
                        emotion=parsed.get("emotion", "neutral"),
                    )
                )
            except Exception as e:
                err_name = target.get("name", target.get("key", "?"))
                logger.error(f"[NPC] Dialogue generation failed for {err_name}: {e}", exc_info=True)
                raise

        logger.info(f"[NPC] Generated {len(dialogues)} NPC dialogues")
        return dialogues

    async def generate_crew_scene_dialogue(
        self,
        narrative: str,
        crew_members: list[dict[str, Any]],
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> tuple[list[dict[str, str]], dict[str, list[str]]]:
        """Generate a single cohesive crew dialogue scene for a turn.

        Selects a random subset of speakers (live players weighted 2x over NPCs),
        then makes one LLM call that produces an ordered, connected conversation.

        Args:
            narrative: The turn's shared narrative text.
            crew_members: Roster entries with at least 'name', 'role', optional
                'personality_traits'/'species', and 'type' ('player'|'npc') plus
                'player_id' or 'npc_key' for keying the lines map.

        Returns:
            (dialogues, lines_by_key) where:
              - dialogues: list of {"npc": "Name (Role)", "dialogue": "..."} in
                spoken order, compatible with the existing crew_dialogues UI format.
              - lines_by_key: {"player:<id>": [...]} / {"npc:<key>": [...]} mapping
                each participant to their spoken lines, for briefing influence.
            Both are empty ([], {}) if fewer than 2 members are available.
        """
        # Filter out members lacking a name (defensive).
        pool = [m for m in crew_members if m.get("name") or m.get("player_name") or m.get("npc_name")]
        if len(pool) < 2:
            logger.info(f"[CREW_DIALOG] Skipped: only {len(pool)} members available")
            return [], {}

        n = min(self.crew_dialogue_speakers, len(pool))
        weights = [2 if m.get("type") == "player" else 1 for m in pool]
        # Weighted sample without replacement. random.sample doesn't support
        # weights, so use cumulative-selection (population is small: a crew).
        chosen: list[dict[str, Any]] = []
        candidates = list(range(len(pool)))
        candidate_weights = list(weights)
        for _ in range(n):
            sel = random.choices(candidates, weights=candidate_weights, k=1)[0]
            chosen.append(pool[sel])
            # remove selected index from candidates and weights
            idx = candidates.index(sel)
            candidates.pop(idx)
            candidate_weights.pop(idx)

        speaker_names = {self._crew_member_name(m) for m in chosen}
        logger.info(f"[CREW_DIALOG] Selected {len(chosen)} speakers: {speaker_names}")

        speakers_for_prompt = []
        for m in chosen:
            traits = m.get("personality_traits", []) or []
            if isinstance(traits, str):
                traits = []
            speakers_for_prompt.append({
                "name": self._crew_member_name(m),
                "role": m.get("role", "Crew Member"),
                "personality": ", ".join(traits) if traits else "professional",
                "species": m.get("species", "") or "",
            })

        rounds = 2
        system, user = build_crew_dialogue_prompts(
            self.language, narrative, speakers_for_prompt, rounds
        )

        try:
            parsed = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=CREW_DIALOGUE_SCENE_SCHEMA,
                use_case='crew_scene_dialogue',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
        except Exception:
            logger.error("[CREW_DIALOG] LLM call failed", exc_info=True)
            return [], {}

        raw_lines = parsed.get("lines", []) if isinstance(parsed, dict) else []
        if not raw_lines:
            logger.warning("[CREW_DIALOG] Empty dialogue returned")
            return [], {}

        # Build name -> member lookup (by display name) to recover the key.
        name_to_member: dict[str, dict[str, Any]] = {
            self._crew_member_name(m): m for m in pool
        }
        lines_by_key: dict[str, list[str]] = {}
        dialogues: list[dict[str, str]] = []
        for line in raw_lines:
            speaker = line.get("speaker", "").strip()
            text = line.get("dialogue", "").strip()
            if not speaker or not text:
                continue
            member = name_to_member.get(speaker)
            role = member.get("role", "") if member else ""
            display = f"{speaker} ({role})" if role else speaker
            dialogues.append({"npc": display, "dialogue": text})
            if member is not None:
                key = self._crew_member_key(member)
                lines_by_key.setdefault(key, []).append(text)

        logger.info(f"[CREW_DIALOG] Generated {len(dialogues)} dialogue lines for {len(lines_by_key)} speakers")
        return dialogues, lines_by_key

    async def generate_turn_storyboard(
        self,
        outcome: dict[str, Any],
        shots_catalog: list[dict[str, str]],
        cast: list[dict[str, str]],
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
        errors: list[str] | None = None,
    ) -> dict[str, Any]:
        """Turn the outcome of a turn into shots for the outcome video.

        Args:
            outcome: The turn's combined outcome dict.
            shots_catalog: Available shots as ``{"key", "subject", "desc"}``.
            cast: Allowed speakers as ``{"name", "role", "personality"}``.
            errors: Validation errors of the previous answer, replayed into the
                prompt for the retry.

        Returns:
            ``{"shots": [{image, framing, caption, lines}]}`` exactly as the LLM
            produced it. The caller validates keys and speaker names.
        """
        system, user = build_turn_storyboard_prompts(
            self.language, outcome, shots_catalog, cast, errors=errors,
        )
        return await self._call_llm(
            system_prompt=system,
            user_prompt=user,
            response_schema=TURN_STORYBOARD_SCHEMA,
            use_case="turn_storyboard",
            game_id=game_id,
            player_id=player_id,
            turn=turn,
            kind=kind,
        )

    @staticmethod
    def _crew_member_name(m: dict[str, Any]) -> str:
        return m.get("name") or m.get("npc_name") or m.get("player_name") or m.get("role", "Crew")

    @staticmethod
    def _crew_member_key(m: dict[str, Any]) -> str:
        if m.get("type") == "player" and m.get("player_id"):
            return f"player:{m['player_id']}"
        if m.get("npc_key"):
            return f"npc:{m['npc_key']}"
        return GameServer._crew_member_name(m)

    # ============== Content Prompts ==============

    async def generate_content_prompts(
        self,
        story: GameStory,
        dialogues: list[NPCDialogue],
        player_role: str,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> ContentPrompts:
        """Generate prompts for content generation (image, video, comic)."""
        logger.info(f"[CONTENT] Starting content prompt generation, language: {self.language}")

        lang_note = build_content_prompt_note(self.language)

        system = "You are an AI art prompt engineer. Generate detailed, high-quality prompts for image/video generation."
        user = f"Story: {story.narrative}\nPlayer role: {player_role}\n\nGenerate content prompts for image, video, 3D scene, and comic strip.\n{lang_note}"

        parsed = await self._call_llm(
            system_prompt=system,
            user_prompt=user,
            response_schema=CONTENT_PROMPTS_SCHEMA,
            use_case='content_prompts',
            game_id=game_id,
            player_id=player_id,
            turn=turn,
            kind=kind,
        )

        prompts = ContentPrompts(
            image_prompt=parsed.get("image_prompt", ""),
            video_prompt=parsed.get("video_prompt", ""),
            scene_3d_prompt=parsed.get("scene_3d_prompt", ""),
            comic_prompt=parsed.get("comic_prompt", ""),
        )
        logger.info("[CONTENT] Content prompts generated")
        return prompts

    # ============== Player Message ==============

    async def _call_llm_text(self, system_prompt: str, user_prompt: str) -> str:
        """Simple text completion without structured output — last-resort fallback."""

        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        try:
            params = resolve_llm_params(self.llm_model, "player_message_text", self.vs_enabled)
            response = await self.client.chat.completions.create(
                model=self.llm_model,
                messages=messages,  # type: ignore[arg-type]
                temperature=params.temperature,
                max_tokens=resolve_max_tokens(params.max_tokens, self),
                extra_body=_llm_extra_body(params),
            )
            content = response.choices[0].message.content
            return content or "Game Master received your message."
        except Exception as e:
            logger.error(f"_call_llm_text failed: {e}", exc_info=True)
            return "Game Master received your message."

    async def process_player_message(
        self,
        player_id: int,
        message: str,
        player_profile: dict[str, Any],
        game_context: dict[str, Any] | None,
        *,
        game_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> str:
        """Process a player message and generate Game Master response.

        Args:
            player_id: Telegram user ID
            message: Player's text message
            player_profile: Dict with role, personality_traits, etc.
            game_context: Optional dict with game_title, mission_name,
                mission_description, mission_objectives, turn,
                previous_turn_summary, global_circumstances_setting,
                global_circumstances_conflict, global_circumstances_narrative,
                crew_context.
        """
        ctx = game_context or {}

        system, user = build_player_message_prompts(
            language=self.language,
            player_name=player_profile.get("player_name", ""),
            player_role=player_profile.get("role", "Crew Member"),
            player_traits=player_profile.get("personality_traits", []),
            message=message,
            game_title=ctx.get("game_title", ""),
            mission_name=ctx.get("mission_name", ""),
            mission_description=ctx.get("mission_description", ""),
            mission_objectives=ctx.get("mission_objectives", ""),
            turn=ctx.get("turn", 1),
            previous_turn_summary=ctx.get("previous_turn_summary", ""),
            global_circumstances_setting=ctx.get("global_circumstances_setting", ""),
            global_circumstances_conflict=ctx.get("global_circumstances_conflict", ""),
            global_circumstances_narrative=ctx.get("global_circumstances_narrative", ""),
            crew_context=ctx.get("crew_context", ""),
            use_vs=self.vs_enabled,
            vs_k=resolve_vs_k("player_message", self.vs_k),
        )

        try:
            if self.vs_enabled:
                vs_result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=vs_response_schema(PLAYER_MESSAGE_SCHEMA),
                    use_case='player_message',
                    game_id=game_id,
                    player_id=str(player_id),
                    turn=turn,
                    kind=kind,
                )
                chosen = select_response(vs_result["responses"], self.vs_mode)
                logger.info("[VS-PLAYERMSG] Selected p=%.3f", chosen["probability"])
                parsed = chosen["text"]
                return parsed.get("response", "")
            else:
                parsed = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=PLAYER_MESSAGE_SCHEMA,
                    use_case='player_message',
                    game_id=game_id,
                    player_id=str(player_id),
                    turn=turn,
                    kind=kind,
                )
                return parsed.get("response", "Game Master received your message.")
        except Exception as e:
            logger.error(f"Message processing failed: {e}", exc_info=True)
            return await self._call_llm_text(system, user)

    # ============== Avatar Prompt ==============

    def _species_prompt_instructions(self, category: str) -> dict:
        """Return (focus_instructions, framing) for a given species category.

        ``genre`` controls the stylistic frame handed to the LLM: human and
        humanoid keep the Star Trek uniformed-portrait look, while non-humanoid,
        energy, and symbiotic beings are framed as alien concept art instead —
        the Trek/uniform framing is a strong humanoid prior that collapses
        alien anatomy back into "two arms, two legs, a head".
        """
        prompts = {
            "human": {
                "intro": "character avatar",
                "appearance": "- Character appearance (face, expression, uniform details)",
                "framing": "- Full body view, isolated character cutout",
                "genre": "Star Trek space opera",
            },
            "humanoid": {
                "intro": "humanoid alien character avatar",
                "appearance": "- Character appearance: humanoid anatomy with subtle alien features (unusual skin/hair/eye color, distinct ears/ridges, etc.)",
                "framing": "- Full body view, isolated character cutout",
                "genre": "Star Trek space opera",
            },
            "non_humanoid": {
                "intro": "non-humanoid alien creature",
                "appearance": (
                    "- The creature's ACTUAL physical form from the description — alien anatomy "
                    "(tentacles, carapace, exoskeleton, crystalline structure, gas sac, hive cluster, etc.)\n"
                    "- The creature must NOT resemble a human: NO two arms ending in hands, "
                    "NO two legs, NO human face or hair, NOT a bipedal humanoid silhouette\n"
                    "- Limbs, sensory organs, and body shape must match the described alien biology\n"
                    "- The creature does not wear a uniform"
                ),
                "framing": "- Full body or 3/4 view showing the alien physiology",
                "genre": "alien creature concept art, NOT a Star Trek uniformed officer",
            },
            "energy": {
                "intro": "energy being",
                "appearance": (
                    "- The being's form as energy, plasma, or light — NO solid physical body\n"
                    "- Describe the visual signature: glow, frequency patterns, luminosity, spatial presence\n"
                    "- Must NOT resemble a human: NO solid body, NO face, NO limbs, NO two arms/two legs\n"
                    "- The being does not wear a uniform or clothing"
                ),
                "framing": "- Full body view showing the energy form, isolated cutout",
                "genre": "abstract energy-being concept art, NOT a Star Trek uniformed officer",
            },
            "cybernetic": {
                "intro": "cybernetic / synthetic character",
                "appearance": (
                    "- The character's mechanical/cybernetic body — metal, circuits, synthetic components, digital displays\n- If part-organic, highlight the blend of biological and mechanical\n- Describe the technological aesthetic of their form"
                ),
                "framing": "- Full body or 3/4 view showing the mechanical/cybernetic anatomy",
                "genre": "cyberpunk sci-fi concept art",
            },
            "symbiotic": {
                "intro": "symbiotic / composite creature",
                "appearance": (
                    "- The creature as a composite of multiple organisms or entities — "
                    "describe how the different parts coexist in one form\n"
                    "- Highlight the hybrid nature: textures, connections, shared biology\n"
                    "- Must NOT default to a single humanoid body, NO two arms/two legs/human face\n"
                    "- The creature does not wear a uniform"
                ),
                "framing": "- Full body view showing the composite/symbiotic nature",
                "genre": "alien creature concept art, NOT a Star Trek uniformed officer",
            },
        }
        return prompts.get(category, prompts["human"])

    async def generate_avatar_prompt(
        self,
        role: str,
        traits: list[str],
        avatar_description: str,
        species_category: str,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> str:
        """Generate an image prompt for player avatar using LLM with json_schema.

        Args:
            role: Player's role on the ship
            traits: Personality traits
            avatar_description: Full avatar visual description
            species_category: Species category from onboarding (human, humanoid,
                              non_humanoid, energy, cybernetic, symbiotic).
                              Empty string = fallback to 'human'.
        """
        logger.info(f"[AVATAR] Generating avatar prompt for role: {role}")

        species_cat = species_category or "human"
        logger.info(f"[AVATAR] Using species category: {species_cat}")
        instr = self._species_prompt_instructions(species_cat)

        is_human_like = species_cat in ("human", "humanoid")
        if is_human_like:
            species_line = "MANDATORY SPECIES: HUMAN/HUMANOID (do not contradict this under any circumstance)"
        else:
            species_line = f"MANDATORY SPECIES: {species_cat.upper()} (alien/non-human)"

        system = build_avatar_prompt_system(species_cat)

        user = (
            f"Generate an image prompt for a {instr['genre']} {instr['intro']}.\n"
            f"{species_line}\n"
            f"Role: {role}\n"
            f"Personality traits: {', '.join(traits)}\n"
            f"Character description (flavour ONLY; subject to the anatomy contract above): {avatar_description}\n\n"
            "The prompt should describe:\n"
            f"{instr['appearance']}\n"
            "- A character cutout isolated on a fully transparent background: NO environment, "
            "NO scenery, NO backdrop, NO floor — the character and nothing else\n"
            "- Cinematic lighting and composition appropriate to the character\n"
            f"- {instr['genre']} aesthetic\n"
            "- High quality, 4K, detailed\n"
            f"{instr['framing']}\n"
            "Write the prompt in English."
        )

        if self.vs_enabled:
            if is_human_like:
                # Keep all 5 options human — the default avatar hint forces
                # "at least 3 of 5 MUST be non-humanoid", which would violate
                # the anatomy contract for a Human species.
                avatar_hint = (
                    "Vary across these axes:\n"
                    "- Age and build (young/lean, middle-aged/sturdy, older/weathered)\n"
                    "- Expression (calm, intense, weary, cheerful)\n"
                    "- Camera angle (3/4, full body, dynamic pose)\n"
                    "- Pose and props (at attention, mid-motion, holding a tool)\n"
                    "CRITICAL: ALL options MUST be human/humanoid (two arms, two legs, a human face). "
                    "No non-humanoid forms, no alien body plans."
                )
            else:
                avatar_hint = DIVERSITY_HINTS["avatar"]
            vs_system, vs_user = verbalize_prompt(system, user, avatar_hint, k=resolve_vs_k("avatar", self.vs_k))
            parsed = await self._call_llm(
                system_prompt=vs_system,
                user_prompt=vs_user,
                response_schema=vs_response_schema(AVATAR_PROMPT_SCHEMA),
                use_case='avatar_prompt',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            chosen = select_response(parsed["responses"], self.vs_mode)
            inner = chosen["text"]
            avatar_prompt = inner.get("avatar_prompt", "")
            logger.info("[VS-AVATAR] Selected p=%.3f", chosen["probability"])
        else:
            parsed = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=AVATAR_PROMPT_SCHEMA,
                use_case='avatar_prompt',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            avatar_prompt = parsed.get("avatar_prompt", "")
        logger.info(f"[AVATAR] Avatar prompt generated ({species_cat}): {avatar_prompt}...")
        return avatar_prompt

    async def generate_chosen_action_prompt(
        self,
        role: str,
        traits: list[str],
        avatar_description: str,
        action_text: str,
        setting: str,
        species_desc: str,
        species_type: str,
        species_category: str,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> str:
        """Generate an image prompt for the chosen action scene using LLM.

        Produces a prompt in the same cinematic style as avatar prompts,
        showing the character performing the selected action.

        Args:
            role: Player's role on the ship
            traits: Personality traits
            avatar_description: Full avatar visual description
            action_text: The action the player chose to perform
            setting: Story setting / environment
            species_desc: Extra species appearance details
            species_type: Species type label
            species_category: Species category from onboarding (human, humanoid,
                              non_humanoid, energy, cybernetic, symbiotic).
                              Empty string = fallback to 'human'.

        Returns:
            LLM-generated image prompt string
        """
        logger.info(f"[ACTION_PROMPT] Generating chosen action prompt for {role}")

        species_cat = species_category or "human"
        instr = self._species_prompt_instructions(species_cat)

        # Combine avatar context for character appearance
        avatar_context = avatar_description or ""
        if species_type and species_type not in ("Unknown", "Неизвестно"):
            avatar_context += f"\nSpecies type: {species_type}"
        if species_desc:
            avatar_context += f"\nAppearance details: {species_desc}"

        system = (
            "You are an expert AI art prompt engineer specializing in sci-fi character portraits "
            "and action scenes. Generate detailed, cinematic-quality image prompts that show "
            "a character ACTIVELY PERFORMING an action (not just posing).\n\n"
            "CRITICAL RULE: The character description below is the DEFINITIVE source for the "
            "character's appearance. If it describes an alien, non-humanoid, energy, cybernetic, "
            "or symbiotic being — describe their ACTUAL form, NOT human anatomy.\n"
            'Never default to "face, hair, eyes, upper body" for non-human characters.\n\n'
            "The prompt must match the visual style of the character's existing avatar — "
            "use the SAME aesthetic, NOT a comic book or cartoon style."
        )

        user = (
            f"Generate an image prompt showing a Star Trek-style {instr['intro']} "
            f"PERFORMING a specific action.\n\n"
            f"Role: {role}\n"
            f"Personality traits: {', '.join(traits)}\n"
            f"Character appearance (definitive source): {avatar_context}\n\n"
            f"ACTION TO PERFORM: {action_text}\n\n"
            f"Setting: {setting}\n\n"
            "The prompt should describe:\n"
            f"{instr['appearance']}\n"
            f"- The character ACTIVELY PERFORMING the action described above\n"
            "- Environment matching the setting (ship interior, planet surface, etc.)\n"
            "- Dynamic composition showing the action in progress\n"
            "- Cinematic lighting and camera angle appropriate to the scene\n"
            "- Sci-fi/space opera aesthetic (NOT comic book style)\n"
            "- High quality, 4K, detailed\n"
            f"{instr['framing']}\n\n"
            "IMPORTANT: This is an action SCENE image, NOT a comic panel. "
            "Use the same cinematic photorealistic style as the character's avatar. "
            "Do NOT add comic book effects, panel borders, speech bubbles, or halftone dots."
        )

        if self.vs_enabled:
            vs_system, vs_user = verbalize_prompt(system, user, DIVERSITY_HINTS["action_prompt"], k=resolve_vs_k("action_prompt", self.vs_k))
            parsed = await self._call_llm(
                system_prompt=vs_system,
                user_prompt=vs_user,
                response_schema=vs_response_schema(CHOSEN_ACTION_PROMPT_SCHEMA),
                use_case='chosen_action_prompt',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            chosen = select_response(parsed["responses"], self.vs_mode)
            inner = chosen["text"]
            prompt = inner.get("chosen_action_prompt", "")
            logger.info("[VS-ACTION] Selected p=%.3f", chosen["probability"])
        else:
            parsed = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=CHOSEN_ACTION_PROMPT_SCHEMA,
                use_case='chosen_action_prompt',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            prompt = parsed.get("chosen_action_prompt", "")
        logger.info(f"[ACTION_PROMPT] Generated for {role}: {prompt[:120]}...")
        return prompt

    async def generate_role_flavour(
        self,
        role_key: str,
        role_name: str,
        species_display: str,
        gender_display: str,
        traits: list[str],
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str = "role_flavour",
    ) -> dict[str, Any]:
        """Generate per-character role flavour via LLM with verbalize sampling.

        Produces role_description, avatar_description, and personality_traits
        tailored to this specific crew member (role + species + gender +
        onboarding-derived traits). Replaces the old static SHIP_ROLES_I18N
        flavour.

        Returns dict with keys role_description, avatar_description,
        personality_traits. On LLM failure, falls back to empty descriptions
        and the provided traits verbatim — never raises.
        """
        logger.info(f"[ROLE_FLAVOUR] Generating flavour for role={role_key} ({role_name}), player={player_id}")

        system, user = build_role_flavour_prompts(
            self.language,
            role_key,
            role_name,
            species_display,
            gender_display,
            traits,
            use_vs=self.vs_enabled,
            vs_k=resolve_vs_k("role_flavour", self.vs_k),
        )

        try:
            if self.vs_enabled:
                vs_result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=vs_response_schema(ROLE_FLAVOUR_SCHEMA),
                    use_case='role_flavour',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
                chosen = select_response(vs_result["responses"], self.vs_mode)
                parsed = chosen["text"]
            else:
                parsed = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=ROLE_FLAVOUR_SCHEMA,
                    use_case='role_flavour',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
            generated_traits = parsed.get("personality_traits") or []
            if not isinstance(generated_traits, list) or not generated_traits:
                generated_traits = list(traits)
            # Merge: keep onboarding-derived traits, append any new ones from LLM
            merged_traits = list(traits)
            for t in generated_traits:
                if t not in merged_traits:
                    merged_traits.append(t)
            result = {
                "role_description": parsed.get("role_description", "") or "",
                "avatar_description": parsed.get("avatar_description", "") or "",
                "personality_traits": merged_traits[:6],
            }
            logger.info(f"[ROLE_FLAVOUR] Flavour generated for {role_key}: desc={result['role_description'][:60]}...")
            return result
        except Exception as e:
            logger.warning(f"[ROLE_FLAVOUR] LLM flavour failed for role={role_key}, using fallback: {e}", exc_info=True)
            return {
                "role_description": "",
                "avatar_description": "",
                "personality_traits": list(traits),
            }

    async def generate_character_flavour(
        self,
        role_key: str,
        role_name: str,
        species_display: str,
        species_secondary: str | None,
        species_hybrid: bool,
        gender_display: str,
        gender_secondary: str | None,
        gender_hybrid: bool,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str = "character_flavour",
    ) -> dict[str, Any]:
        """Generate the full flavour for a random character proposal in ONE LLM call.

        Produces role_description, avatar_description, species_description and
        personality_traits for the rolled role/species/gender combination. On
        LLM failure, falls back to empty descriptions — never raises.
        """
        logger.info(f"[CHAR_FLAVOUR] Generating flavour for role={role_key} ({role_name}), player={player_id}")

        system, user = build_character_flavour_prompts(
            self.language,
            role_key,
            role_name,
            species_display,
            species_secondary,
            species_hybrid,
            gender_display,
            gender_secondary,
            gender_hybrid,
            use_vs=self.vs_enabled,
            vs_k=resolve_vs_k("role_flavour", self.vs_k),
        )

        try:
            if self.vs_enabled:
                vs_result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=vs_response_schema(CHARACTER_FLAVOUR_SCHEMA),
                    use_case='role_flavour',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
                chosen = select_response(vs_result["responses"], self.vs_mode)
                parsed = chosen["text"]
            else:
                parsed = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=CHARACTER_FLAVOUR_SCHEMA,
                    use_case='role_flavour',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
            generated_traits = parsed.get("personality_traits") or []
            if not isinstance(generated_traits, list) or not generated_traits:
                generated_traits = []
            result = {
                "role_description": parsed.get("role_description", "") or "",
                "avatar_description": parsed.get("avatar_description", "") or "",
                "species_description": parsed.get("species_description", "") or "",
                "personality_traits": generated_traits[:3],
            }
            logger.info(f"[CHAR_FLAVOUR] Flavour generated for {role_key}: desc={result['role_description'][:60]}...")
            return result
        except Exception as e:
            logger.warning(f"[CHAR_FLAVOUR] LLM flavour failed for role={role_key}: {e}", exc_info=True)
            return {
                "role_description": "",
                "avatar_description": "",
                "species_description": "",
                "personality_traits": [],
            }

    # ============== NPC Decision Making (LLM-based, no consequences visible) ==============

    def _delay_decision(self, name: str) -> dict[str, Any]:
        """Synthetic hesitation decision for when an LLM auto-choice fails.

        Formerly the fallback picked choices[0], which the briefing schema
        orders progress→injury→fatal — a hidden progress subsidy. The delay
        action is lost time instead: it does not advance the mission.
        Callers must append decision["choice"] to the briefing's choices so
        downstream consumers (turn outcome, action images, notifications)
        resolve it by the usual selected_action_id lookup.
        """
        template = DELAY_ACTION_TEXT_RU if self.language == LANGUAGE_RU else DELAY_ACTION_TEXT_EN
        text = template.format(name=name)
        return {
            "action_id": "delay",
            "choice": {"id": "delay", "text": text, "consequence_kind": "delay"},
        }

    async def generate_npc_choice(
        self,
        choices: list[dict[str, Any]],
        npc_profile: dict[str, Any],
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
        crew_dialogue_context: str | None = None,
        loyalty: int = 70,
    ) -> dict[str, Any]:
        """NPC makes a choice without seeing the consequences.

        Primary path: the decision model (/v1/systemone) returns calibrated
        probabilities per action in a single forward pass; the action is
        sampled from that distribution. Loyalty (code-owned state, 0-100)
        steers the choice through the persona block of the decision state.

        Fallback: the generative LLM with the NPC decision prompt, used when
        the decision model is unavailable or returns unusable probabilities.
        Neither path sees the hidden consequences of the actions.
        """
        logger.info(f"[NPC] Generating choice for NPC {npc_profile.get('npc_name', 'Unknown')} (loyalty={loyalty})")

        npc_name = npc_profile.get("npc_name", "Unknown")
        npc_role = npc_profile.get("role", "Crew Member")
        traits = npc_profile.get("personality_traits", [])

        # Strip consequences from choices before passing to NPC
        clean_choices = []
        for c in choices:
            clean_choices.append(
                {
                    "id": c.get("id", ""),
                    "text": c.get("text", ""),
                }
            )

        traits_str = ", ".join(traits) if isinstance(traits, list) else traits

        decision_id = await choose_action(
            url=self.decision_url,
            model=self.decision_model,
            npc_name=npc_name,
            npc_role=npc_role,
            traits_str=traits_str,
            loyalty=loyalty,
            choices=clean_choices,
            dialogue_context=crew_dialogue_context,
            game_id=game_id,
            player_id=player_id,
            turn=turn,
            kind=f"{kind}_systemone" if kind else "npc_choice_systemone",
        )
        valid_ids = [c.get("id") for c in choices]
        if decision_id in valid_ids:
            return {"action_id": decision_id}
        if decision_id is not None:
            logger.warning(
                f"[NPC] decision model returned unknown action '{decision_id}' "
                f"for {npc_name}, falling back to generative LLM"
            )

        # Build the choice text for the NPC
        choices_text = "\n".join([f"  [{c['id']}] {c['text']}" for c in clean_choices])

        system, user = build_npc_decision_prompts(self.language, npc_name, npc_role, traits, choices_text, loyalty=loyalty, use_vs=self.vs_enabled, vs_k=resolve_vs_k("npc_decision", self.vs_k))
        if crew_dialogue_context:
            user = user + "\n" + crew_dialogue_context

        try:
            if self.vs_enabled:
                vs_result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=vs_response_schema(NPC_CHOICE_SCHEMA),
                    use_case='npc_choice',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
                chosen = select_response(vs_result["responses"], self.vs_mode)
                parsed = chosen["text"]
            else:
                parsed = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=NPC_CHOICE_SCHEMA,
                    use_case='npc_choice',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
            action_id = parsed.get("action_id", "")

            # Validate the choice is among available options
            if action_id not in valid_ids:
                logger.warning(f"[NPC] LLM returned invalid choice '{action_id}' for {npc_name}, falling back to delay action")
                return self._delay_decision(npc_name)

            logger.info(f"[NPC] {npc_name} chose '{action_id}'")
            return {"action_id": action_id}

        except Exception as e:
            logger.error(f"[NPC] LLM choice failed for {npc_name}: {e}", exc_info=True)
            # Fallback: synthetic hesitation — never subsidize progress via choices[0]
            return self._delay_decision(npc_name)

    async def generate_player_auto_choice(
        self,
        choices: list[dict[str, Any]],
        player_profile: dict[str, Any],
        personal_briefing: str,
        global_circumstances: dict[str, Any] | None,
        player_name: str,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> dict[str, Any]:
        """Generate an LLM-based auto-choice for a player who didn't choose in time.

        Unlike NPC choice generation, this has more context:
        - The player's personal briefing text
        - The global circumstances (setting, conflict, narrative)
        - The player's full profile (traits, role, species)

        Args:
            choices: List of action dicts with id, text (consequences stripped)
            player_profile: Dict with role, personality_traits, species, etc.
            personal_briefing: The player's personal briefing text for this turn
            global_circumstances: Dict with setting, conflict, narrative, key_events
            player_name: Optional player name for personalized prompt

        Returns:
            Dict with action_id.
        """
        role = player_profile.get("role", "Crew Member")
        traits = player_profile.get("personality_traits", [])
        species = player_profile.get("species", "")
        display_name = player_name or role

        # Strip consequences
        clean_choices = []
        for c in choices:
            clean_choices.append(
                {
                    "id": c.get("id", ""),
                    "text": c.get("text", c.get("description", "")),
                }
            )
        choices_text = "\n".join([f"  [{c['id']}] {c['text']}" for c in clean_choices])

        # Build global context snippet
        gc_settings = ""
        if global_circumstances:
            setting = global_circumstances.get("setting", "")
            conflict = global_circumstances.get("conflict", "")
            narrative = global_circumstances.get("narrative", "")
            gc_settings = f"\n\nLocation: {setting}\nConflict: {conflict}\nSituation: {narrative}"

        species_line = f"\nSpecies: {species}" if species else ""

        system, user = build_auto_choice_prompts(
            self.language,
            display_name,
            role,
            traits,
            species_line,
            personal_briefing,
            gc_settings,
            choices_text,
            use_vs=self.vs_enabled,
            vs_k=resolve_vs_k("npc_decision", self.vs_k),
        )

        try:
            if self.vs_enabled:
                vs_result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=vs_response_schema(NPC_CHOICE_SCHEMA),
                    use_case='player_auto_choice',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
                chosen = select_response(vs_result["responses"], self.vs_mode)
                parsed = chosen["text"]
            else:
                parsed = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=NPC_CHOICE_SCHEMA,
                    use_case='player_auto_choice',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
            action_id = parsed.get("action_id", "")

            valid_ids = [c.get("id") for c in choices]
            if action_id not in valid_ids:
                logger.warning(f"[AUTO_CHOICE] LLM returned invalid choice '{action_id}' for {display_name}, falling back to delay action")
                return self._delay_decision(display_name)

            logger.info(f"[AUTO_CHOICE] Player {display_name} auto-chose '{action_id}'")
            return {"action_id": action_id}

        except Exception as e:
            logger.error(f"[AUTO_CHOICE] LLM failed for {display_name}: {e}", exc_info=True)
            # Fallback: synthetic hesitation — never subsidize progress via choices[0]
            return self._delay_decision(display_name)

    # ============== Restructured Game Turn Generation ==============

    async def generate_global_circumstances(
        self,
        turn: int,
        previous_summary: str,
        player_profiles: list[dict[str, Any]] | None,
        mission_context: dict[str, Any] | None,
        *,
        game_id: str | None,
        player_id: str | None,
        kind: str | None,
        threat_level: int | None = None,
        previous_location: str = "",
    ) -> dict[str, Any]:
        """Generate the shared global circumstances for a game turn.

        This is the first step — creates the setting, conflict, and key events
        that all players and NPCs will experience from their own perspectives.

        Args:
            turn: current game turn number
            previous_summary: Summary of previous events
            player_profiles: List of player/npc profiles
            mission_context: Optional mission data to ensure story consistency
            threat_level: Current doom-clock level (0-100); shown to the LLM
                so rising threat is reflected in the narrative.
            previous_location: "id — name — description" of the previous
                turn's location; the LLM is told to reuse the same location.id
                while the crew stays put so the backdrop stays consistent.
        """
        logger.info(f"[TURN] Generating global circumstances for Turn {turn}")

        player_descriptions = ""
        if player_profiles:
            player_lines = []
            for p in player_profiles:
                role = p.get("role", "Crew Member")
                name = p.get("player_name") or p.get("npc_name", "") or role
                species = p.get("species", "")
                avatar_desc = p.get("avatar_description", "")
                species_desc = p.get("species_description", "")
                # Build appearance description
                appearance_parts = []
                if species and species not in ("Unknown", "Неизвестно", ""):
                    appearance_parts.append(f"Вид: {species}")
                if species_desc:
                    appearance_parts.append(species_desc)
                if avatar_desc:
                    appearance_parts.append(avatar_desc)
                appearance_str = f" ({'; '.join(appearance_parts)})" if appearance_parts else ""
                player_lines.append(f"  - {name} ({role}){appearance_str}")
            player_descriptions = "\n".join(player_lines)

        # Build mission context string if available
        mission_str = ""
        if mission_context:
            mission_name = mission_context.get("name", "")
            mission_desc = mission_context.get("description", "")
            objectives = mission_context.get("objectives", [])

            gs = get_game_strings(self.language)
            ml = gs["gm_fallback"]["mission_labels"]
            stage_label = ml["stage_label"]
            mission_header = ml["mission_header"]
            mission_sub = ml["mission_sub"]
            name_label = ml["name_label"]
            desc_label = ml["desc_label"]
            stages_header = ml["stages_header"]
            importance_text = ml["importance_text"]

            stages_str = "\n".join([f"  - {stage_label} {o.get('stage', '?')}: {o.get('name', '')} — {o.get('description', '')}" for o in objectives])
            mission_str = f"\n{mission_header} ({mission_sub}):\n{name_label}: {mission_name}\n{desc_label}: {mission_desc}\n{stages_header}:\n{stages_str}\n{importance_text}\n"

        system, user = build_global_circumstances_prompts(
            self.language,
            turn,
            previous_summary,
            player_descriptions,
            mission_str,
            use_vs=self.vs_enabled,
            vs_k=resolve_vs_k("global_circumstances", self.vs_k),
            threat_status=format_threat_status(self.language, threat_level) if threat_level is not None else "",
            previous_location=previous_location,
        )

        try:
            if self.vs_enabled:
                vs_result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=vs_response_schema(GLOBAL_CIRCUMSTANCES_SCHEMA),
                    use_case='global_circumstances',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
                chosen = select_response(vs_result["responses"], self.vs_mode)
                logger.info("[VS-CIRCUMSTANCES] Selected %d/%d p=%.3f", vs_result["responses"].index(chosen) + 1, len(vs_result["responses"]), chosen["probability"])
                parsed = chosen["text"]
            else:
                parsed = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=GLOBAL_CIRCUMSTANCES_SCHEMA,
                    use_case='global_circumstances',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
            logger.info(f"[TURN] Global circumstances generated: setting='{str(parsed.get('setting', ''))}...'")
            return parsed
        except Exception as e:
            logger.error(f"[TURN] Global circumstances generation failed: {e}", exc_info=True)
            return {
                "setting": "Unknown space region",
                "conflict": "Routine operations",
                "narrative": "The ship continues its mission.",
                "key_events": ["Normal operations underway"],
            }

    async def generate_player_briefing_and_choices(
        self,
        global_circumstances: dict[str, Any],
        player_profile: dict[str, Any],
        player_name: str,
        turn: int | None,
        *,
        game_id: str | None,
        kind: str | None,
        player_id: str,
        crew_dialogue_context: str | None = None,
        threat_level: int | None = None,
        ship_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Generate a personal briefing and unique choices for a specific player
        based on the shared global circumstances.

        Each player gets:
        - A personal_title with name + role + greeting
        - A personal briefing (their unique perspective on the situation)
        - Action choices with visible descriptions and hidden consequences

        threat_level is the current doom-clock level (0-100); it is shown in
        the prompt so the briefing reflects how little time is left.
        ship_status carries the persistent hull/shields so the briefing can
        telegraph the ship's condition (see build_personal_briefing_system).
        """
        player_role = player_profile.get("role", "Crew Member")
        traits = player_profile.get("personality_traits", [])
        species = player_profile.get("species", "") or ""
        species_desc = player_profile.get("species_description", "") or ""
        logger.info(f"[TURN] Generating briefing for {player_id} ({player_role})")

        # Use player_name if provided, otherwise fall back to role
        display_name = player_name or player_role

        setting = global_circumstances.get("setting", "")
        conflict = global_circumstances.get("conflict", "")
        narrative = global_circumstances.get("narrative", "")
        key_events = global_circumstances.get("key_events", [])

        key_events_text = "\n".join([f"  - {e}" for e in key_events])

        # All crew members — healthy and wounded alike — get the same action
        # quota. Wounds no longer trim the choice set; they are telegraphed in
        # the briefing text (see build_personal_briefing_system).
        wound_severity = player_profile.get("wound_severity") or None
        total_actions = self.turn_progress_actions + self.turn_injury_actions + self.turn_fatal_actions
        n_progress = self.turn_progress_actions
        n_injury = self.turn_injury_actions
        n_fatal = self.turn_fatal_actions

        system = build_personal_briefing_system(self.language)
        threat_line = format_threat_status(self.language, threat_level) + "\n" if threat_level is not None else ""
        if ship_status:
            hull = ship_status.get("hull_integrity", HULL_MAX)
            shields = ship_status.get("shields", SHIELDS_MAX)
            ship_line = (
                f"Статус корабля: Корпус: {hull}/{HULL_MAX}, Щиты: {shields}/{SHIELDS_MAX}\n"
                if self.language == LANGUAGE_RU
                else f"Ship status: Hull: {hull}/{HULL_MAX}, Shields: {shields}/{SHIELDS_MAX}\n"
            )
        else:
            ship_line = ""
        user = "Global circumstances:\n" if self.language == LANGUAGE_EN else "Общие обстоятельства дня:\n"
        # Build user prompt based on language inline (complex formatting with instance state)
        if self.language == LANGUAGE_RU:
            wound_label_ru = (
                {
                    "critical": "тяжёлое ранение",
                    "moderate": "среднее ранение",
                    "minor": "лёгкое ранение",
                }.get(wound_severity, "здоров")
                if wound_severity
                else "здоров"
            )
            user = (
                f"Общие обстоятельства дня:\n"
                f"Локация: {setting}\n"
                f"Конфликт: {conflict}\n"
                f"Общий нарратив: {narrative}\n\n"
                f"Ключевые события:\n{key_events_text}\n\n"
                f"{threat_line}"
                f"{ship_line}"
                f"Персонаж:\n"
                f"  Имя: {display_name}\n"
                f"  Роль: {player_role}\n"
                f"  Состояние: {wound_label_ru}\n"
                f"  Характер: {', '.join(traits) if isinstance(traits, list) else str(traits)}\n"
                + (f"  Вид: {species}\n" if species else "")
                + (f"  Внешний вид: {species_desc}\n" if species_desc else "")
                + "\nСоздай:\n"
                "1. personal_title — уникальный, атмосферный заголовок для ПЕРСОНАЛЬНОЙ вводной этого игрока. "
                f"Формат: '{display_name} — {{{player_role}}} — {{персональное приветствие}}'. "
                f"Приветствие должно включать имя персонажа ({display_name}) и его роль ({player_role}), "
                "отражать его характер и текущую ситуацию. "
                "Пример: 'Маркус — Инженер — твои руки помнят гул реактора лучше любого сканера'.\n"
                "2. image_prompt — описание сцены ДЛЯ ГЕНЕРАЦИИ КАРТИНКИ (на русском, 1-2 предложения): "
                "поза, действие, освещение, атмосфера. Опиши ВИД персонажа (форма тела, материалы — "
                "кристаллы/плазма/хитин и т.п.), но НИКОГДА не упоминай имя и роль/должность "
                "('офицер', 'капитан', 'научный' и т.п.) — они ломают генерацию не-гуманоидных персонажей.\n"
                "3. briefing — персональная вводная — что этот конкретный персонаж видит, слышит, чувствует. "
                "Как его роль и характер влияют на восприятие ситуации. (2-3 предложения)\n"
                f"4. Ровно {total_actions} вариантов действий с последствиями: "
                f"{n_progress} продвигающих миссию (progress), {n_injury} с ранением (injury), "
                f"{n_fatal} смертельное (fatal).\n"
                f"Каждый вариант ДОЛЖЕН содержать поле consequence_kind соответственно его группе: "
                f"ровно {n_progress} со значением 'progress', {n_injury} со значением 'injury', "
                f"{n_fatal} со значением 'fatal'.\n\n"
                "КРИТИЧЕСКИЕ ТРЕБОВАНИЯ К ВАРИАНТАМ ДЕЙСТВИЙ:\n"
                "- 'progress' — действие, успех которого ПРОДВИГАЕТ миссию (новые открытия, продвижение "
                "к цели, открытые возможности). Это осмысленный риск ради награды.\n"
                "- 'injury' — действие, ведущее к РАНЕНИЮ персонажа (без гибели): "
                "травма, ущерб здоровью, временная нетрудоспособность.\n"
                "- 'fatal' — СМЕРТЕЛЬНОЕ действие: его провал (или иной исход) ведёт к гибели "
                "члена экипажа (самого персонажа или другого).\n"
                + DELAY_KIND_RULE_RU
                + "- Последствия НЕ ДОЛЖНЫ быть очевидны из текста действия! Игрок ВЫБИРАЕТ вслепую — "
                "текст действия не должен выдавать его consequence_kind.\n"
                "- Разные варианты должны давать РАЗНЫЕ уровни риска и награды.\n"
                "- Варианты должны соответствовать РОЛИ персонажа.\n"
                + (
                    "- Персонаж РАНЕН — варианты должны учитывать его ограниченные физические возможности: "
                    "меньше агрессивных/физических действий, более осторожные формулировки.\n"
                    if wound_severity in ("critical", "moderate", "minor")
                    else ""
                )
                + (crew_dialogue_context if crew_dialogue_context else "")
                + "\nВсё на русском языке."
            )
        else:
            wound_label_en = (
                {
                    "critical": "critically wounded",
                    "moderate": "moderately wounded",
                    "minor": "lightly wounded",
                }.get(wound_severity, "healthy")
                if wound_severity
                else "healthy"
            )
            user = (
                f"Global circumstances:\n"
                f"Setting: {setting}\n"
                f"Conflict: {conflict}\n"
                f"Narrative: {narrative}\n\n"
                f"Key events:\n{key_events_text}\n\n"
                f"{threat_line}"
                f"{ship_line}"
                f"Character:\n"
                f"  Name: {display_name}\n"
                f"  Role: {player_role}\n"
                f"  Status: {wound_label_en}\n"
                f"  Traits: {', '.join(traits) if isinstance(traits, list) else str(traits)}\n"
                + (f"  Species: {species}\n" if species else "")
                + (f"  Appearance: {species_desc}\n" if species_desc else "")
                + "\nCreate:\n"
                f"1. personal_title — atmospheric title, format '{display_name} — {{{player_role}}} — {{greeting}}'. "
                f"The greeting should include the character's name ({display_name}) and role ({player_role}), "
                f"reflecting their personality and the current situation. "
                f"Example: 'Marcus — Engineer — your hands remember the reactor's hum better than any scanner'.\n"
                "2. image_prompt — visual-only scene description FOR IMAGE GENERATION (1-2 sentences): "
                "pose, action, lighting, atmosphere. Describe the character's SPECIES appearance "
                "(body form, materials — crystals/plasma/chitin etc.), but NEVER mention the name or "
                "role/title ('officer', 'captain', 'science') — those bias the image model toward a human "
                "and break non-humanoid characters.\n"
                f"3. Exactly {total_actions} action choices: "
                f"{n_progress} progress, {n_injury} injury, {n_fatal} fatal.\n"
                f"Each choice MUST include a consequence_kind matching its group: exactly "
                f"{n_progress} with 'progress', {n_injury} with 'injury', {n_fatal} with 'fatal'.\n"
                "- 'progress' — an action whose success ADVANCES the mission (discoveries, progress "
                "toward the goal, new opportunities). A meaningful risk for a reward.\n"
                "- 'injury' — an action that leads to a WOUND (no death): trauma, health damage, "
                "temporary incapacitation.\n"
                "- 'fatal' — a DEADLY action: its failure (or other outcome) leads to the death of "
                "a crew member (the character themselves or another).\n"
                + DELAY_KIND_RULE_EN
                + "- The consequence MUST NOT be obvious from the action text! The player chooses BLIND — "
                "the text must not reveal its consequence_kind.\n"
                + ("- The character is WOUNDED — fewer aggressive/physical actions, more cautious phrasing.\n" if wound_severity in ("critical", "moderate", "minor") else "")
                + (crew_dialogue_context if crew_dialogue_context else "")
            )

        try:
            parsed = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=self._get_player_briefing_schema(),
                use_case='player_briefing',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            logger.info(f"[TURN] Briefing generated for {player_id}")

            # Override action IDs with guaranteed non-empty values —
            # LLM sometimes returns empty/missing IDs which breaks NPC choice logic.
            choices = parsed.get("choices", [])
            for idx, choice in enumerate(choices, start=1):
                choice["id"] = f"action_{idx}"
            parsed["choices"] = choices

            return parsed
        except Exception as e:
            role_label = player_role
            gs = get_game_strings(self.language)
            gm = gs["gm_fallback"]
            fallback_title = gm["fallback_title"].format(display_name=display_name, role_label=role_label)
            fallback_briefing = gm["fallback_briefing"].format(display_name=display_name, role_label=role_label)
            logger.error(f"[TURN] Briefing generation failed for {player_id}: {e}", exc_info=True)
            return {
                "personal_title": fallback_title,
                "image_prompt": "",
                "briefing": fallback_briefing,
                "choices": [
                    {
                        "id": "a1",
                        "text": "Proceed with standard protocol",
                        "consequence": "No significant change",
                    },
                    {
                        "id": "a2",
                        "text": "Consult with colleagues",
                        "consequence": "Gather more information",
                    },
                    {
                        "id": "a3",
                        "text": "Wait and observe",
                        "consequence": "Situation develops without your input",
                    },
                ],
            }

    async def analyze_combined_outcome(
        self,
        global_circumstances: dict[str, Any],
        all_decisions: list[dict[str, Any]],
        previous_summary: str,
        mission_context: dict[str, Any] | None,
        crew_roster: list[dict[str, Any]] | None,
        *,
        ship_status: dict[str, Any],
        threat_level: int | None = None,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> dict[str, Any]:
        """Analyze all player and NPC choices together with their hidden consequences
        to produce a coherent combined outcome narrative.

        Player decisions are weighted MORE than NPC decisions.
        Mission progress is tracked and non-linear.
        Crew death is possible.

        Args:
            global_circumstances: Shared circumstances for the turn
            all_decisions: All player and NPC decisions with consequences;
                each carries a stable "entity_id" ("p<player_id>" / "n<npc_key>")
            previous_summary: Summary of previous turn for continuity
            mission_context: Current mission state for progress tracking
            crew_roster: Full roster of all crew members (name, role, entity_id)
                to prevent the LLM from inventing non-existent crew members and
                to address casualties by stable id instead of name/role.
            ship_status: Persistent ship status (hull_integrity, shields,
                systems_offline) from game_state. Shown to the LLM as the
                current values it must emit deltas against.
            threat_level: Current doom-clock level (0-100) from game_state;
                feeds the VS risk factor (a cornered ship lives dangerously).

        Returns:
            Dict with outcome_narrative, ship_status_change, crew_morale_change,
            next_turn_hook, mission_progress, dead_crew_members
        """
        logger.info(f"[TURN] Analyzing combined outcome from {len(all_decisions)} decisions")

        # Weight is indicated in the decision text passed to LLM
        decisions_text = ""
        for i, d in enumerate(all_decisions, 1):
            name = d.get("name", d.get("player_id", d.get("npc_key", f"Character {i}")))
            role = d.get("role", "")
            entity_id = d.get("entity_id", "")
            action = d.get("action_id", "")
            action_text = d.get("action_text", "")
            consequence = d.get("consequence", "")
            consequence_kind = d.get("consequence_kind", "")
            is_player = bool(d.get("player_id"))
            weight = "HIGH (PLAYER)" if is_player else "NORMAL (NPC)"
            id_suffix = f" [{entity_id}]" if entity_id else ""
            decisions_text += f"\n--- Decision {i} (Weight: {weight}) ---\nCharacter: {name} ({role}){id_suffix}\nChose: {action_text} ({action})\nHIDDEN CONSEQUENCE: [{consequence_kind}] {consequence}\n"

        # Full crew roster — prevents the LLM from inventing non-existent crew members.
        # Each line carries the stable entity_id ([p<player_id>] / [n<npc_key>]) the
        # LLM must use to address victims in dead_crew_members / crew_injured /
        # crew_healed — names get declined and roles repeat, entity_ids do not.
        roster_text = ""
        if crew_roster:
            roster_lines = []
            for r in crew_roster:
                cname = r.get("name", "?")
                crole = r.get("role", "?")
                entity_id = r.get("entity_id", "")
                is_dead = r.get("is_dead", False)
                wound = r.get("wound_severity")
                status = "DEAD" if is_dead else "ALIVE"
                if not is_dead and wound:
                    status += f" (WOUNDED: {wound})"
                id_suffix = f" [{entity_id}]" if entity_id else ""
                roster_lines.append(f"  - {cname} ({crole}){id_suffix} — {status}")
            roster_text = (
                "\nFull crew roster (ONLY these characters exist on the ship; "
                "the [entity_id] is the stable id you MUST use to address characters "
                "in dead_crew_members / crew_injured / crew_healed):\n" + "\n".join(roster_lines) + "\n"
            )

        # Mission context for progress tracking
        mission_text = ""
        if mission_context:
            objectives = mission_context.get("objectives", [])
            stage_progress = mission_context.get("stage_progress", {})
            current_stage = mission_context.get("current_stage", 0)
            mission_text = "\nMission context:\n"
            for obj in objectives:
                stage = obj.get("stage", 0)
                name = obj.get("name", "")
                desc = obj.get("description", "")
                threshold = obj.get("success_threshold", 5)
                progress = stage_progress.get(str(stage), 0)
                status = "COMPLETED" if stage < current_stage else ("CURRENT" if stage == current_stage else "UPCOMING")
                display_progress = min(progress, threshold) if status == "COMPLETED" else progress
                progress_note = " (capped at threshold — stage already completed)" if status == "COMPLETED" else ""
                mission_text += f"  Stage {stage}: {name} - {desc}\n    Progress: {display_progress}/{threshold}{progress_note}\n    Status: {status}\n"

        setting = global_circumstances.get("setting", "")
        conflict = global_circumstances.get("conflict", "")
        narrative = global_circumstances.get("narrative", "")

        # Persistent ship status — the LLM only proposes per-turn deltas
        # against these current values; the code owns the absolutes.
        offline = ship_status.get("systems_offline", [])
        ship_status_text = (
            f"Hull integrity: {ship_status.get('hull_integrity', 100)}/100\n"
            f"Shields: {ship_status.get('shields', 100)}/100\n"
            f"Systems offline: {', '.join(offline) if offline else 'none'}"
        )

        system, user = build_combined_outcome_prompts(
            language=self.language,
            setting=setting,
            conflict=conflict,
            narrative=narrative,
            previous_summary=previous_summary,
            mission_text=mission_text,
            ship_status_text=ship_status_text,
            decisions_text=decisions_text,
            roster_text=roster_text,
            use_vs=self.vs_enabled,
            vs_k=resolve_vs_k("combined_outcome", self.vs_k),
        )

        # VS risk factor: outcome risk must depend on STATE (damaged hull,
        # doom clock, reckless decisions), not on the LLM's own probability
        # taste — otherwise catastrophic options stay buried at p=0.05 forever.
        reckless_count = sum(1 for d in all_decisions if d.get("consequence_kind") in ("injury", "fatal"))
        reckless_ratio = reckless_count / len(all_decisions) if all_decisions else 0.0
        try:
            hull_ratio = max(0.0, min(1.0, float(ship_status.get("hull_integrity", HULL_MAX)) / HULL_MAX))
        except (TypeError, ValueError):
            hull_ratio = 1.0
        risk_factor = compute_risk_factor(
            hull_ratio=hull_ratio,
            threat_level=threat_level,
            reckless_ratio=reckless_ratio,
        )

        try:
            if self.vs_enabled:
                vs_result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=vs_response_schema(COMBINED_OUTCOME_SCHEMA),
                    use_case='combined_outcome',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
                # Reweight the LLM-assigned probabilities by structural
                # badness * state risk before sampling.
                responses = vs_result["responses"]
                probs_before = [r.get("probability", 0.0) for r in responses]
                badness = [option_badness(r.get("text") if isinstance(r.get("text"), dict) else {}) for r in responses]
                probs_after = reweight_probabilities(probs_before, badness, risk_factor)
                for resp, prob in zip(responses, probs_after):
                    resp["probability"] = prob
                logger.info(
                    "[VS] risk=%.2f probs %s -> %s",
                    risk_factor,
                    ",".join(f"{p:.2f}" for p in probs_before),
                    ",".join(f"{p:.2f}" for p in probs_after),
                )
                chosen = select_response(responses, self.vs_mode)
                logger.info("[VS-OUTCOME] Selected %d/%d p=%.3f", vs_result["responses"].index(chosen) + 1, len(vs_result["responses"]), chosen["probability"])
                parsed = chosen["text"]
            else:
                parsed = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=COMBINED_OUTCOME_SCHEMA,
                    use_case='combined_outcome',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
            logger.info(f"[TURN] Combined outcome generated: {str(parsed.get('outcome_narrative', ''))}...")
            return parsed
        except Exception as e:
            logger.error(f"[TURN] Combined outcome analysis failed: {e}", exc_info=True)
            return {
                "outcome_narrative": narrative if narrative else "The turn passed without major incident.",
                "ship_status_change": "No significant change.",
                "crew_morale_change": "Stable.",
                "next_turn_hook": "Tomorrow brings new challenges.",
                "mission_progress": [],
                "dead_crew_members": [],
                "ship_hull_change": 0,
                "ship_shields_change": 0,
                "systems_taken_offline": [],
                "systems_restored": [],
                "crew_injured": [],
                "crew_healed": [],
                "personal_outcomes": [],
            }

    # ============== Game Over Generation ==============

    async def generate_game_over_outcome(
        self,
        outcome_type: str,
        outcome_narrative: str,
        mission_summary: str,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
        outcome_label: str,
        end_reason: str,
        hull: int,
        shields: int,
        threat: int,
        dead_crew_count: int,
        alive_crew_count: int,
        turns_played: int,
    ) -> dict[str, str]:
        """Generate a dramatic finale narrative and image prompt for game end.

        Args:
            outcome_type: machine verdict token ("triumph"/"victory"/"pyrrhic"/
                "stalemate"/"defeat") computed by game_rules.compute_outcome_type —
                selects the fallback and the required tone
            outcome_label: human-readable header for the rules-verdict line
            outcome_narrative: The last turn's outcome narrative for context
            mission_summary: Dry facts — mission stages with completion status
            end_reason: localized line naming WHY the game ended (status →
                mission accomplished / ship destroyed / crew lost / threat
                peak / crew mutiny)
            hull/shields/threat: final ship status for the facts block
            dead_crew_count/alive_crew_count: final crew toll for the facts block
            turns_played: number of turns played for the facts block

        Returns:
            Dict with finale_narrative and finale_image_prompt
        """
        logger.info(f"[GAME_OVER] Generating {outcome_type} finale, language={self.language}")

        system, user = build_game_over_prompts(
            language=self.language,
            outcome_type=outcome_type,
            outcome_label=outcome_label,
            outcome_narrative=outcome_narrative,
            mission_summary=mission_summary,
            end_reason=end_reason,
            hull=hull,
            shields=shields,
            threat=threat,
            dead_crew_count=dead_crew_count,
            alive_crew_count=alive_crew_count,
            turns_played=turns_played,
            use_vs=self.vs_enabled,
            vs_k=resolve_vs_k("combined_outcome", self.vs_k),
        )

        try:
            if self.vs_enabled:
                vs_result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=vs_response_schema(GAME_OVER_SCHEMA),
                    use_case='game_over_outcome',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
                chosen = select_response(vs_result["responses"], self.vs_mode)
                logger.info("[VS-GAMEOVER] Selected p=%.3f", chosen["probability"])
                parsed = chosen["text"]
            else:
                parsed = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=GAME_OVER_SCHEMA,
                    use_case='game_over_outcome',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
            logger.info(f"[GAME_OVER] Finale generated: {str(parsed.get('finale_narrative', ''))[:100]}...")
            return parsed
        except Exception as e:
            logger.error(f"[GAME_OVER] Finale generation failed: {e}", exc_info=True)
            gs = get_game_strings(self.language)
            fallback_key = f"fallback_{outcome_type}"
            fallback = gs["game_over"].get(fallback_key, gs["game_over"]["fallback_defeat"])
            return fallback

    # ============== Mission Generation ==============

    async def generate_mission(
        self,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> dict[str, Any]:
        """Generate a mission with stages/objectives for the game.

        The mission is plot-driven (archetype + seeds) and does not depend on
        the crew composition. Objectives are normalized (1-based, thresholds
        3-5) and the mission carries current_stage=1 /
        total_stages=len(objectives) so it is completable from the start
        (spec defect A fix).
        """
        logger.info("[MISSION] Generating mission (archetype + seeds)")

        mission_seeds = select_mission_seeds(self.language, None)
        system, user = build_mission_prompts(
            self.language,
            archetype=mission_seeds["archetype"],
            seeds=mission_seeds["seeds"],
            use_vs=self.vs_enabled,
            vs_k=resolve_vs_k("mission", self.vs_k),
        )

        try:
            if self.vs_enabled:
                vs_result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=vs_response_schema(MISSION_SCHEMA),
                    use_case='mission',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
                chosen = select_response(vs_result["responses"], self.vs_mode)
                logger.info(
                    "[VS-MISSION] Selected %d/%d p=%.3f",
                    vs_result["responses"].index(chosen) + 1,
                    len(vs_result["responses"]),
                    chosen["probability"],
                )
                result = chosen["text"]
            else:
                result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=MISSION_SCHEMA,
                    use_case='mission',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
        except Exception as e:
            logger.error(f"[MISSION] Generation failed: {e}", exc_info=True)
            gs = get_game_strings(self.language)
            mf = gs["gm_fallback"]["mission_fallback"]
            result = {
                "name": mf["name"],
                "description": mf["description"],
                "short_description": mf["short_description"],
                "objectives": [{"stage": i + 1, "name": s["name"], "description": s["description"], "success_threshold": [3, 5, 7][i]} for i, s in enumerate(mf["stages"])],
            }

        # normalize: 1-based stages, thresholds 3-5, derive current/total/completed
        result["archetype"] = mission_seeds["archetype"]
        result["seeds"] = mission_seeds["seeds"]
        result = normalize_mission(result)
        logger.info(f"[MISSION] Generated: {result.get('name', '')} ({result['total_stages']} stages)")
        return result

    # ============== Bridge Image Prompt Generation ==============

    async def generate_bridge_image_prompt(
        self,
        mission: dict[str, Any],
        all_participants: list[dict[str, Any]],
        *,
        crew_refs: list[dict[str, Any]] | None = None,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> dict[str, Any]:
        """Generate a detailed prompt for the bridge scene image and crew positioning.

        With ``crew_refs`` (crew members that have avatar images) the bridge
        is rendered from avatar references: the LLM writes the prompt against
        pre-assigned "Picture N" slots so the image model composes each member
        with their canonical avatar look. Without references the crew is
        described textually from species/traits only.
        """
        logger.info(f"[BRIDGE] Generating bridge image prompt for {len(all_participants)} crew")

        mission_name = mission.get("name", "Unknown mission")
        mission_desc = mission.get("description", "")

        if crew_refs:
            picture_lines = "\n".join(
                f"Picture {i} — {r.get('name', '?')} ({r.get('role', '?')}): {r.get('appearance', '')}" for i, r in enumerate(crew_refs, start=1)
            )
            crew_section = (
                "The image model will receive the crew's avatar reference pictures:\n"
                f"{picture_lines}\n\n"
                "The bridge_prompt MUST be a composition instruction for these references:\n"
                "- Refer to every crew member as \"the character from Picture N\" using the exact\n"
                "  pre-assigned numbers above — every picture must appear in the scene exactly once.\n"
                "- The scene must contain EXACTLY these N characters and NO ONE else: no extra\n"
                "  people, no background crew, no duplicate of any character.\n"
                "- Every character must be clearly visible (foreground or midground) —\n"
                "  never a tiny background speck.\n"
                "- For EACH member repeat their key visual traits right after the Picture reference,\n"
                "  in the form \"render this character EXACTLY as in Picture N: same <2-4 distinctive\n"
                "  traits from the description above>\" — without this reinforcement the model quietly\n"
                "  substitutes generic humans for some references.\n"
                "- Describe pose, station, action, position on the bridge, and the bridge\n"
                "  environment, lighting and atmosphere yourself.\n"
            )
        else:
            crew_desc = "\n".join([f"  - {p.get('role', '?')} ({p.get('type', '?')}): species={p.get('species') or '?'}, traits={', '.join(p.get('personality_traits', []))}" for p in all_participants])
            crew_section = (
                "Crew on the bridge (describe them visually in the prompt — no reference\n"
                "pictures are available, so invent a consistent look for each from species/traits):\n"
                f"{crew_desc}\n"
            )

        system = BRIDGE_IMAGE_PROMPT_SYSTEM
        user = (
            f"Mission: {mission_name}\n"
            f"Mission description: {mission_desc}\n\n"
            f"{crew_section}\n"
            "Create:\n"
            "1. A detailed English image prompt for the bridge scene — a cinematic, "
            "eye-level or low-angle hero shot of the crew at their stations, Star Trek "
            "style. Show the crew members' faces, bodies, and poses clearly as they "
            "operate their consoles. Include holographic displays, stars visible "
            "through the viewport, dramatic lighting, 4K. " + BRIDGE_IMAGE_VIEWPOINT_RULE + "\n"
            "2. bridge_stage_prompt — the SAME bridge environment (identical architecture, "
            "consoles, viewport and lighting) but COMPLETELY VACANT: no people anywhere, "
            "every station unattended. A detailed standalone English txt2img prompt that "
            "must NOT refer to any crew member or Picture.\n"
            "3. ship_style — one English paragraph locking THIS vessel's design language "
            "(hull materials, colour palette, lighting character, console/architecture "
            "style). Backdrops of the ship's other compartments are generated from it, so "
            "make it specific enough to recognize the ship (not a generic starship).\n"
            "4. Position descriptions for each crew member — where they are "
            "on the bridge and what they are doing at their station.\n\n"
            "Write the prompt and descriptions in English."
        )

        try:
            if self.vs_enabled:
                vs_system, vs_user = verbalize_prompt(system, user, DIVERSITY_HINTS["bridge_image"], k=resolve_vs_k("bridge_image", self.vs_k))
                vs_result = await self._call_llm(
                    system_prompt=vs_system,
                    user_prompt=vs_user,
                    response_schema=vs_response_schema(BRIDGE_IMAGE_SCHEMA),
                    use_case='bridge_image_prompt',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
                chosen = select_response(vs_result["responses"], self.vs_mode)
                logger.info("[VS-BRIDGE] Selected p=%.3f", chosen["probability"])
                result = chosen["text"]
            else:
                result = await self._call_llm(
                    system_prompt=system,
                    user_prompt=user,
                    response_schema=BRIDGE_IMAGE_SCHEMA,
                    use_case='bridge_image_prompt',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
            logger.info(f"[BRIDGE] Prompt generated: {str(result.get('bridge_prompt', ''))[:100]}...")
            return result
        except Exception as e:
            logger.error(f"[BRIDGE] Generation failed: {e}", exc_info=True)
            return {
                "bridge_prompt": ("Star Trek starship bridge interior, full crew at their stations, holographic displays glowing, viewport showing starfield and nebula, cinematic lighting, dramatic composition, 4K quality, space opera aesthetic."),
                "bridge_stage_prompt": ("Star Trek starship bridge interior, completely empty — no people, every station unattended, holographic displays glowing, viewport showing starfield and nebula, cinematic lighting, dramatic composition, 4K quality, space opera aesthetic."),
                "brief_description": "Мостик корабля в готовности к выполнению миссии.",
                "crew_descriptions": [
                    {
                        "role": p.get("role", "?"),
                        "position_description": "At their station on the bridge",
                    }
                    for p in all_participants
                ],
            }

    async def generate_outcome_image_prompt(
        self,
        outcome_narrative: str,
        ship_status: str,
        crew_morale: str,
        crew_refs: list[dict[str, Any]] | None,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
        scene_description: str = "",
        max_characters: int = 0,
        crew_positions: list[dict[str, Any]] | None = None,
        backdrops: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Generate an English image prompt for the turn-outcome scene.

        With ``crew_refs`` (crew members that have avatar images) the outcome
        scene is rendered from avatar references: the LLM writes the prompt
        against pre-assigned "Picture N" slots so the image model stages the
        involved characters with their canonical avatar looks. Without
        references the prompt is a standalone scene description (plain txt2img).

        With ``scene_description`` (the turn's shared location backdrop) the
        backdrop arrives as Picture 1 and the crew as Pictures 2..N+1: the
        outcome must unfold inside that exact environment — previously the
        outcome invented its own backdrop and read as a different place than
        every action image of the turn (GM feedback 2026-11-12).

        The image itself is a COMIC PAGE. With ``crew_positions`` (the turn's
        global-circumstances placement), characters sharing a location share
        ONE wide panel — staged together, each on their own part of the
        outcome — and one panel exists per location group (GM feedback
        2026-11-14 v3). Without positions the page falls back to one panel
        per living crew member (GM feedback 2026-11-13: the group photo
        dropped the medic and had everyone facing the camera).

        ``max_characters`` fixes the living-crew count stated to the LLM
        (0 = derive from ``crew_refs``).
        """
        logger.info("[OUTCOME_IMAGE] Generating outcome image prompt")

        mission_name = ""
        backdrops = backdrops or []
        first_picture = 1 + len(backdrops) if backdrops else (2 if scene_description else 1)
        if max_characters <= 0:
            max_characters = len(crew_refs or [])
        background_section = ""
        if backdrops:
            # One backdrop picture per location the crew occupies (GM feedback
            # 2026-11-14: the security chief was already OUTSIDE the ship while
            # every panel kept the ship-interior backdrop).
            backdrop_lines = "\n".join(
                f"Picture {b['picture']} — LOCATION BACKDROP «{b['name']}»: {b['description']}"
                for b in backdrops
            )
            background_section = (
                "LOCATION BACKDROPS (empty room pictures, one per location the crew occupies):\n"
                f"{backdrop_lines}\n"
                "- Each panel unfolds inside the environment of ITS group's backdrop picture\n"
                "  (match panel ↔ backdrop by the location name). Use only that picture's\n"
                "  objects, geometry and lighting; do NOT blend environments between panels\n"
                "  and do NOT invent a different environment.\n"
                "- Characters at consistent human scale relative to their backdrop's objects\n"
                "  (roughly one third to one half of their panel's height — never giants).\n"
            )
        elif scene_description:
            background_section = (
                "Picture 1 — the SCENE BACKGROUND (the location's shared backdrop every action\n"
                f"image of this turn used): {scene_description}\n"
                "- EVERY panel unfolds inside the environment of Picture 1: use only its\n"
                "  objects, geometry and lighting. Do NOT invent a different environment.\n"
                "- Characters at consistent human scale relative to Picture 1's objects\n"
                "  (roughly one third to one half of their panel's height — never giants).\n"
            )
        if crew_refs:
            dead_refs = [r for r in crew_refs if r.get("died_this_turn")]
            n_living = len(crew_refs) - len(dead_refs)
            picture_lines = "\n".join(
                f"Picture {i} — {r.get('name', '?')} ({r.get('role', '?')}): {r.get('appearance', '')}"
                + (" — **DIED THIS TURN**" + (f" ({r.get('dead_cause')})" if r.get("dead_cause") else "") if r.get("died_this_turn") else "")
                for i, r in enumerate(crew_refs, start=first_picture)
            )
            anatomy_locks = "\n".join(
                f"- ANATOMY LOCK, the panel with Picture {i} ({r.get('name', '?')}): this character is NOT\n"
                f"  humanoid — it is: {r.get('species_description') or r.get('appearance', '')}. Render its\n"
                f"  anatomy and silhouette EXACTLY as in Picture {i}: NO human face, NO human hands\n"
                "  or limbs, NO uniform, NO upright standing pose. IT HAS NO FACE AT ALL — do not\n"
                "  render eyes, a mouth, a nose or any facial features on it (GM feedback\n"
                "  2026-11-14: even a tolerable pose is ruined by a face on the being). It performs\n"
                "  its part of the outcome through its OWN body plan (tentacles, fields, tendrils,\n"
                "  plasma flow), interacting with a concrete object of the scene."
                for i, r in enumerate(crew_refs, start=first_picture)
                if r.get("species_category") in NON_HUMANOID_SPECIES_CATEGORIES
            )
            n = len(crew_refs)
            grouped = bool(crew_positions)
            if grouped:
                pos_lines = "\n".join(
                    f"- {p.get('role_key', '?')}: {p.get('position', '')}" for p in crew_positions
                )
                positions_block = (
                    "\nWhere each crew member is during this outcome (role_key → position):\n"
                    f"{pos_lines}\n"
                    "GROUPING RULE: characters whose positions place them in the SAME location\n"
                    "share ONE wide panel — staged together in that place, each of them mid-action\n"
                    "on their own part of the outcome. Characters in different locations get\n"
                    "separate panels. The page has ONE panel per location group, wide panels for\n"
                    "bigger groups (GM feedback 2026-11-14: co-located crew must not be repeated\n"
                    "panel after panel in the same room).\n"
                    + ("- Each group's panel uses that group's LOCATION BACKDROP picture as its\n"
                       "  environment (match by the location named in the positions above).\n" if backdrops else "")
                    + (f"- FAREWELL PANELS: {len(dead_refs)} character(s) DIED THIS TURN — each gets\n"
                       "  their OWN farewell panel showing their final moment (the cause of death\n"
                       "  from their DIED THIS TURN mark, or the crew standing over their body).\n"
                       "  They must NOT appear alive in any other panel.\n" if dead_refs else "")
                    + "\n"
                )
                page_rule = (
                    f"The image_prompt MUST describe a COMIC PAGE — one panel per location group\n"
                    "(GROUPING RULE above)"
                    + (
                        f" PLUS one farewell panel per dead character ({len(dead_refs)} farewell\n"
                        "panel(s) — see FAREWELL PANELS above)"
                        if dead_refs else ""
                    )
                    + ". The living crew at this moment numbers exactly "
                    + str(n_living)
                    + " —\n"
                    "EVERY one of them appears EXACTLY once across the panels. Same uniform art\n"
                    "style; panels separated by thin white gutters.\n"
                    "COMPOSITION RULES:\n"
                    "- Each panel is one location group. Identify each panel by the Picture numbers\n"
                    f"  it contains (\"Panel with the characters from Picture N and Picture M\").\n"
                    "- Each Picture appears in EXACTLY ONE panel — never duplicated across panels\n"
                    "  (duplicates ruin the image).\n"
                    "- In a shared panel the co-located characters are staged side by side, each\n"
                    "  clearly visible (foreground or midground), each mid-action on THEIR part of\n"
                    "  the outcome narrative, seen from the side or three-quarter, face in profile,\n"
                    "  gaze on their task. NOBODY looks at the camera. Each character appears ONCE\n"
                    "  per panel — never the same person rendered twice in different poses within\n"
                    "  one panel (GM feedback 2026-11-15: a medbay panel showed two identical\n"
                    "  medics).\n"
                )
            else:
                positions_block = ""
                if n <= 3:
                    layout = f"a single row of {n} panels"
                elif n == 4:
                    layout = "a 2x2 grid (2 columns, 2 rows)"
                else:
                    layout = "a 2-column grid with one row per pair of crew members"
                page_rule = (
                    f"The image_prompt MUST describe a COMIC PAGE of exactly {n} panels — {layout}.\n"
                    "The living crew at this moment numbers exactly " + str(n_living) + ". Same uniform art\n"
                    "style and location environment across all panels; panels separated by thin\n"
                    "white gutters.\n"
                    "COMPOSITION RULES:\n"
                    "- One panel per Picture, in the order the narrative introduces their actions.\n"
                    "  Identify each panel by its Picture number (\"Panel with the character from\n"
                    f"  Picture N\"). Cover EVERY Picture {first_picture}..{first_picture + n - 1} —\n"
                    "  NO character may be skipped: a missing panel means that crew member vanishes\n"
                    "  from the turn's memory (GM feedback 2026-11-13: the medic was dropped).\n"
                    + (f"- FAREWELL PANELS: {len(dead_refs)} character(s) are marked DIED THIS TURN — their\n"
                       "  panel shows their final moment (the cause from the mark, or the crew standing\n"
                       "  over their body). They must NOT appear alive in any other panel.\n" if dead_refs else "")
                    + "- Each Picture is used EXACTLY ONCE. Never render the same reference twice,\n"
                    "  never stage two characters from one Picture (duplicates ruin the image).\n"
                    "- Each panel: that character mid-action performing THEIR part of the outcome\n"
                    "  narrative (one concrete doing — working the console, walking to the compartment,\n"
                    "  treating the wounded), seen from the side or three-quarter, face visible in\n"
                    "  profile, gaze on their task. NOBODY looks at the camera and NOBODY is a bare\n"
                    "  back filling the panel.\n"
                )
            crew_section = (
                "The image model will receive the following reference pictures:\n"
                f"{background_section}"
                f"The crew's avatar reference pictures:\n"
                f"{picture_lines}\n\n"
                f"{positions_block}"
                f"{page_rule}"
                "- For each character repeat their key visual traits right after the Picture\n"
                "  reference: \"render this character EXACTLY as in Picture N: same <2-4\n"
                "  distinctive traits>\". Those traits MUST be copied from THAT Picture's own\n"
                "  reference description above — NEVER invent facial features, scars, hair or\n"
                "  clothing that its description does not mention (GM feedback 2026-11-14: a\n"
                "  lava-sphere crew member was given a human mustache).\n"
                "- ENERGY/PLASMA beings: staged interacting with a concrete object (hovering\n"
                "  over a console pad, woven into a panel), never floating aimlessly.\n"
                + (f"{anatomy_locks}\n" if anatomy_locks else "")
                + "- CREW ONLY: the page contains ONLY the characters from the reference\n"
                "  pictures above. NO other people anywhere — no hostages, patients, wounded\n"
                "  bystanders, enemies or any person not in the picture list, even if the\n"
                "  narrative mentions them (GM feedback 2026-11-14: a hostage the crew has not\n"
                "  even met yet was staged into a medbay panel).\n"
                "- No text, captions or speech bubbles.\n"
            )
        else:
            crew_section = (
                "No reference pictures are available: describe the involved characters visually\n"
                "in the prompt yourself, consistently from their narrative roles. Compose the\n"
                "scene as ONE dramatic moment with every involved character clearly visible,\n"
                "seen from the side, each doing their own action — nobody facing the camera.\n"
            )

        system = OUTCOME_IMAGE_PROMPT_SYSTEM
        user = (
            f"Outcome narrative (may be in Russian):\n{outcome_narrative}\n\n"
            f"Ship status: {ship_status}\n\n"
            f"Crew morale: {crew_morale}\n\n"
            f"{crew_section}\n"
            "Write the image_prompt in English."
        )

        try:
            result = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=OUTCOME_IMAGE_SCHEMA,
                use_case='outcome_image_prompt',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            logger.info(f"[OUTCOME_IMAGE] Prompt generated: {str(result.get('image_prompt', ''))[:100]}...")
            return result
        except Exception as e:
            logger.error(f"[OUTCOME_IMAGE] Generation failed: {e}", exc_info=True)
            return {}

    # ============== Background Library Prompts ==============

    async def generate_turn_background_prompt(
        self,
        language: str,
        setting: str,
        conflict: str,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
        location_name: str = "",
        location_description: str = "",
        edit_reference: bool = False,
        compartment: bool = False,
        ship_style: str = "",
    ) -> str:
        """Generate an English prompt for the shared background.

        One empty stage scene (no characters) derived from the turn's global
        circumstances (setting + conflict, plus the location's name/description
        when known). Every action image is composed onto this same background,
        so the crew's actions share a coherent environment with standable
        surfaces instead of each floating in its own abstract void.

        With ``edit_reference`` the prompt becomes an EDIT instruction that
        redraws the ship's own bridge image (Picture 1) into its current state
        — the crew is aboard, and fresh txt2img kept inventing "another ship's"
        bridge (GM feedback 2026-11-13).

        With ``compartment`` (and no ``edit_reference``) the prompt describes a
        DIFFERENT compartment of the same ship, anchored to its design language
        (``ship_style``, when known) so the room reads as the same vessel
        (GM feedback 2026-11-14).

        Returns the prompt string, or "" on failure (the caller falls back to
        a prompt built from the raw setting text).
        """
        system, user = build_turn_background_prompts(
            language, setting, conflict, location_name, location_description,
            edit_reference=edit_reference, compartment=compartment, ship_style=ship_style,
        )
        try:
            result = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=TURN_BACKGROUND_PROMPT_SCHEMA,
                use_case='turn_background_prompt',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            prompt = result.get("background_prompt", "").strip()
            if prompt:
                logger.info("[TURN_BACKGROUND] Prompt generated (%d chars)", len(prompt))
            return prompt
        except Exception:
            logger.warning("[TURN_BACKGROUND] Prompt generation failed", exc_info=True)
            return ""

    # ============== Scene Instruction (Qwen-Image-Edit) ==============

    async def generate_scene_instruction(
        self,
        action_text: str,
        species_desc: str,
        language: str,
        scene_description: str,
        scene_context: str,
        species_category: str = "",
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
        pose_catalogue: str = "",
        turn_location: dict | None = None,
    ) -> dict[str, Any]:
        """Generate a Qwen-Image-Edit instruction for placing a character in a scene.

        The returned instruction refers to "Picture 1" (the character) and
        stages the action inside the turn's SHARED scene (Picture 2), using
        only the objects present in ``scene_description`` so all action images
        of the turn stay logically consistent. When ``pose_catalogue`` is
        given (humanoid characters), the LLM also picks the best-fitting
        ``pose_id`` whose OpenPose skeleton is supplied to the edit model as
        Picture 3.

        Args:
            action_text: What the character is doing (player action or scene setup).
            species_desc: Short species description (informs pose/environment fit).
            language: Game content language (instruction is always English).
            scene_description: English description of the turn's shared background
                (Picture 2). Empty when no shared background exists.
            scene_context: Current turn setting + conflict (from global_circumstances).
            species_category: Canonical species key (human / humanoid / non_humanoid
                / energy / cybernetic / symbiotic). For non_humanoid / energy /
                symbiotic an anatomy guard is added to the prompt forbidding
                human-body terms ("arms/hands/face/expression") that collapse
                Qwen-Image-Edit back into a humanoid.
            pose_catalogue: Pose library listing ("pose_id: description" lines).
                Empty = no pose reference.
            turn_location: The crew's current location from global_circumstances
                ({id, name, description, aboard_ship}). The LLM derives the
                action's ACTUAL location from it + the action text (same place →
                same id; another compartment → new id), so the backdrop is
                picked/generated per location.

        Returns:
            {"instruction": str, "pose_id": str, "location": dict,
            "participants": list[str]} — the instruction is never empty (falls
            back to a generic staging instruction built from the action text);
            pose_id is "" when no pose was chosen/available; location falls
            back to ``turn_location``; the chosen framing ("shot") is appended
            to the instruction as an explicit COMPOSITION sentence.
        """
        system = build_scene_instruction_system(language)
        user = build_scene_instruction_user(
            language, action_text, species_desc, scene_description, scene_context,
            species_category, pose_catalogue, turn_location=turn_location,
        )

        fallback = f"Place the character from Picture 1 in the scene of Picture 2 performing this action: {action_text}. Cinematic lighting, photorealistic, 4K."
        offered_pose_ids = list(pose_library.pose_ids()) if pose_catalogue else None
        try:
            result = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=scene_instruction_schema(offered_pose_ids),
                use_case='scene_instruction',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            instruction = result.get("instruction", "").strip()
            pose_id = result.get("pose_id", "").strip()
            location = result.get("location") if isinstance(result.get("location"), dict) else None
            participants = result.get("participants")
            if instruction:
                instruction = f"{instruction.rstrip('.')} {self._shot_composition(result.get('shot', ''))}"
                return {
                    "instruction": instruction,
                    "pose_id": pose_id if pose_catalogue and pose_id != "none" else "",
                    "location": location or (turn_location or {}),
                    "participants": participants if isinstance(participants, list) else [],
                }
            logger.warning("[SCENE_INSTRUCTION] Empty instruction, using fallback")
        except Exception:
            logger.warning("[SCENE_INSTRUCTION] failed, using fallback", exc_info=True)
        return {
            "instruction": fallback,
            "pose_id": "",
            "location": turn_location or {},
            "participants": [],
        }

    @staticmethod
    def _shot_composition(shot: str) -> str:
        """Composition sentence appended to a scene instruction per shot type.

        The scene-instruction LLM picks the framing (``shot``); the sentence
        makes it explicit for the edit model — side/three-quarter camera and
        the character's frame share come from the GM feedback 2026-11-13
        ("персонаж большой", "предпочел бы вид сбоку и крупный план экранов").
        """
        sentences = {
            "close_up": (
                "COMPOSITION: medium close-up from the side — the character's upper body on one "
                "side of the frame, the operated screen/controls large and clearly readable "
                "right next to them, hands visibly working on the controls."
            ),
            "wide": (
                "COMPOSITION: wide shot — the character spans roughly one quarter of the frame "
                "height, seen from the side, with the location's scale and anchor objects "
                "visible around them."
            ),
        }
        return sentences.get(
            shot,
            (
                "COMPOSITION: full-body medium shot from the side or three-quarter — the "
                "character spans roughly one third to one half of the frame height, face "
                "visible in profile, anchor objects of the scene clearly visible around them."
            ),
        )

    async def generate_death_notice(
        self,
        language: str,
        character_name: str,
        role: str,
        death_narrative: str,
        outcome_narrative: str,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> dict[str, str]:
        """Generate a dramatic per-character death notice (title + narrative).

        Replaces the canned "You died in the line of duty!" header with a short
        evocative title and a second-person rendering of how the character died.

        Returns:
            Dict with "title" and "narrative" strings. Falls back to the raw
            death_narrative (and a generic title) if the LLM call fails.
        """
        system, user = build_death_notice_prompts(
            language, character_name, role, death_narrative, outcome_narrative
        )
        try:
            result = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=DEATH_NOTICE_SCHEMA,
                use_case='death_notice',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            title = (result.get("title") or "").strip()
            narrative = (result.get("narrative") or "").strip()
            if not narrative:
                narrative = death_narrative
            return {"title": title, "narrative": narrative}
        except Exception:
            logger.warning("[DEATH_NOTICE] failed, using fallback", exc_info=True)
            return {"title": "", "narrative": death_narrative}

    # ============== NPC Name Generation (creative, species/gender-aware) ==============

    async def generate_npc_name(
        self,
        role_key: str,
        role_name: str,
        species: str,
        gender: str,
        avatar_description: str,
        personality_traits: list[str],
        avoid_names: set[str] | None,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> str:
        """Generate a creative name for an NPC using LLM.

        The name is generated with high temperature for creativity and
        matches the species, gender, role, and visual description.

        Args:
            role_key: Ship role key (e.g. 'navigator', 'medical_officer')
            role_name: Localized role name (e.g. 'Штурман', 'Медицинский офицер')
            species: Species type (e.g. 'human', 'humanoid', 'non_humanoid', etc.)
            gender: Gender type (e.g. 'male', 'female', 'neutral', etc.)
            avatar_description: Visual description of the character
            personality_traits: Personality traits for this role
            avoid_names: Set of names already used — the generated name must not be in this set

        Returns:
            Generated name string, or fallback format "Роль Имя" on failure.
        """
        logger.info(f"[NPC_NAME] Generating name for {role_key} ({role_name})")

        system = build_npc_name_system(self.language)
        user = build_npc_name_user(
            self.language,
            role_name,
            role_key,
            species,
            gender,
            avatar_description,
            personality_traits,
            avoid_names or set(),
        )

        try:
            parsed = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=NPC_NAME_SCHEMA,
                use_case='npc_name',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            name = parsed.get("name", "").strip()
            explanation = parsed.get("explanation", "")

            if name:
                logger.info(f"[NPC_NAME] {role_name} → '{name}' ({explanation})")
                return name

            logger.warning(f"[NPC_NAME] LLM returned empty name for {role_key}")
        except Exception as e:
            logger.warning(f"[NPC_NAME] LLM failed for {role_key}: {e}")

        # Fallback: build a simple name from role
        gs = get_game_strings(self.language)
        gm = gs["gm_fallback"]
        fn = gm["fallback_npc_names"]
        default = gm["fallback_npc_default"].format(role_name=role_name)
        return fn.get(role_key, default)

    # ============== NPC Avatar Prompts (simplified, random) ==============

    async def generate_npc_avatar_prompts(
        self,
        npc_roles: list[dict[str, Any]],
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | str | None,
        kind: str | None,
    ) -> list[dict[str, str]]:
        """Generate simplified avatar prompts for NPCs at game start.

        Unlike human players who accept a proposed character at onboarding,
        NPCs get randomized prompts for variety.
        """
        logger.info(f"[NPC_AVATAR] Generating avatar prompts for {len(npc_roles)} NPCs")

        # For non-humanoid, energy, and symbiotic beings a human gender label
        # (e.g. "Male"/"Female") is a strong humanoid prior that collapses the
        # alien form back into a person. Tell the LLM to invent a fitting
        # non-human biological identity for those species instead of passing the
        # human gender through.
        alien_species = {"non_humanoid", "energy", "symbiotic"}

        # Human-readable gender is stored as a localized display label (RU/EN).
        # Map it to explicit English appearance phrasing so the LLM can carry it
        # into the final image prompt instead of dropping it (which silently
        # defaults the diffusion model to a male). Keys are lowercased; unknown
        # labels pass through verbatim.
        gender_prompt = {
            "женский": "a woman, feminine facial features",
            "женщина": "a woman, feminine facial features",
            "female": "a woman, feminine facial features",
            "мужской": "a man, masculine facial features",
            "мужчина": "a man, masculine facial features",
            "male": "a man, masculine facial features",
            "нейтральный": "an androgynous person, gender-ambiguous features",
            "neutral": "an androgynous person, gender-ambiguous features",
            "сменяемый": "an androgynous person with fluid, gender-ambiguous features",
            "fluid": "an androgynous person with fluid, gender-ambiguous features",
            "синтетический": "a genderless synthetic humanoid, smooth androgynous features",
            "synthetic": "a genderless synthetic humanoid, smooth androgynous features",
        }

        def _role_line(r: dict[str, Any]) -> str:
            sp = r.get("species", "random")
            if sp in alien_species:
                gender = "invent a non-human biological identity fitting the species"
            else:
                gender = gender_prompt.get(
                    str(r.get("gender", "")).strip().lower(),
                    r.get("gender", "random"),
                )
            return f"  - {r.get('role_key', '?')}: {r.get('role_name', '?')} | species={sp} gender={gender} | traits: {', '.join(r.get('personality_traits', []))}"

        system = NPC_AVATAR_PROMPT_SYSTEM

        # Species-specific instructions mirroring _species_prompt_instructions
        species_rules = NPC_AVATAR_SPECIES_RULES

        def _build_user(roles: list[dict[str, Any]]) -> str:
            roles_text = "\n".join(_role_line(r) for r in roles)
            prompt = (
                f"NPC roles needing avatar prompts:\n{roles_text}\n\n"
                "For EACH role, generate a unique, detailed English image prompt for a character portrait.\n\n"
                "CRITICAL: RESPECT the species specified for each role. Use that exact value — do not randomize it.\n"
                "CRITICAL: RESPECT the gender specified for each role. For human, humanoid, and cybernetic "
                "characters, the gender in the role line MUST be carried into the prompt verbatim and the "
                "face/hair/build must match it. Do NOT default an unspecified or female character to a man.\n\n"
                "Species-specific rules (FOLLOW THEM EXACTLY):\n"
            )
            for sp_key in ["human", "humanoid", "non_humanoid", "cybernetic", "energy", "symbiotic"]:
                if sp_key in species_rules:
                    prompt += f"  - {sp_key}: {species_rules[sp_key]}\n"
            prompt += (
                "\nCRITICAL: Every avatar is a character cutout isolated on a fully transparent background (PNG alpha):\n"
                "no environment, no scenery, no backdrop, no floor — the character and nothing else.\n"
                f'\n~50 words per prompt. Cinematic lighting. 4K quality. Output as JSON array: [{{"role_key": ..., "prompt": ...}}]\n\n'
                f"CRITICAL COVERAGE RULE: You MUST output a prompt for EVERY ONE of the {len(roles)} roles listed above. "
                "Each response/option MUST contain exactly that many entries — one per role_key, none missing, none duplicated. "
                "Do NOT split the roles across options, do NOT drop roles, do NOT merge them. Every option is an independent, "
                "complete answer covering the full roster."
            )
            return prompt

        async def _call(roles: list[dict[str, Any]]) -> list[dict[str, str]]:
            user = _build_user(roles)
            if self.vs_enabled:
                vs_system, vs_user = verbalize_prompt(system, user, DIVERSITY_HINTS["npc_avatars"], k=resolve_vs_k("npc_avatars", self.vs_k))
                vs_result = await self._call_llm(
                    system_prompt=vs_system,
                    user_prompt=vs_user,
                    response_schema=vs_response_schema(NPC_AVATAR_PROMPT_SCHEMA),
                    use_case='npc_avatar_prompts',
                    game_id=game_id,
                    player_id=player_id,
                    turn=turn,
                    kind=kind,
                )
                chosen = select_response(vs_result["responses"], self.vs_mode)
                logger.info("[VS-NPCAVATAR] Selected p=%.3f", chosen["probability"])
                return chosen["text"].get("prompts", [])
            result = await self._call_llm(
                system_prompt=system,
                user_prompt=user,
                response_schema=NPC_AVATAR_PROMPT_SCHEMA,
                use_case='npc_avatar_prompts',
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )
            return result.get("prompts", [])

        try:
            prompts_list = await _call(npc_roles)
            logger.info(f"[NPC_AVATAR] Generated {len(prompts_list)} prompts")

            # Retry for roles the LLM dropped. The coverage rule asks for all
            # roles per option, but models sometimes still omit some — re-request
            # just the missing ones instead of falling back to canned prompts.
            max_retries = 3
            covered = {p.get("role_key") for p in prompts_list}
            for attempt in range(1, max_retries + 1):
                missing = [r for r in npc_roles if r.get("role_key") not in covered]
                if not missing:
                    break
                logger.warning(
                    f"[NPC_AVATAR] Missing {len(missing)} role(s) {[r.get('role_key') for r in missing]} "
                    f"after attempt {attempt}/{max_retries}, retrying"
                )
                retry_prompts = await _call(missing)
                prompts_list.extend(retry_prompts)
                covered = {p.get("role_key") for p in prompts_list}

            return prompts_list
        except Exception as e:
            logger.error(f"[NPC_AVATAR] Generation failed: {e}", exc_info=True)
            # Fallback: simple role-based prompts
            fallback = []

            fallback_framing = {
                "human": ("human, portrait style, upper body, uniform", "Star Trek character portrait of"),
                "humanoid": ("humanoid alien with subtle alien features, portrait style, upper body, uniform", "Star Trek character portrait of"),
                "non_humanoid": ("non-humanoid alien creature, alien anatomy, NOT a human or humanoid, NO two arms and two legs, NO human face, NO uniform, NO clothing, full body or 3/4 view showing alien physiology", "Alien creature concept art of a"),
                "cybernetic": ("cybernetic/synthetic being with mechanical body, full body or 3/4 view", "Sci-fi concept art of a"),
                "energy": ("energy being composed of plasma or light, NO solid body, NO face, NO limbs, NOT a human or humanoid, full body view", "Abstract energy-being concept art of an"),
                "symbiotic": ("symbiotic composite creature, hybrid of multiple organisms, NOT a single humanoid body, NO human face, full body view", "Alien creature concept art of a"),
            }

            for r in npc_roles:
                sp = r.get("species", "human").lower()
                if sp not in fallback_framing:
                    sp = "human"
                framing, lead = fallback_framing[sp]
                fallback.append(
                    {
                        "role_key": r.get("role_key", "?"),
                        "prompt": (f"{lead} {r.get('role_name', '?')}, {framing}. Cinematic lighting, 4K quality, highly detailed. Unique appearance."),
                    }
                )
            return fallback

    def generate_default_action(self, story: GameStory, player_profile: dict[str, Any]) -> dict[str, Any]:
        """Generate a default action when player doesn't choose"""
        traits = player_profile.get("personality_traits", [])
        actions = story.decision_points

        if "логичный" in traits or "аналитический" in traits or "logical" in traits or "analytical" in traits:
            return actions[0] if actions else {}
        elif "смелый" in traits or "решительный" in traits or "bold" in traits or "decisive" in traits:
            return actions[1] if len(actions) > 1 else (actions[0] if actions else {})
        else:
            return actions[2] if len(actions) > 2 else (actions[0] if actions else {})


# ============== Factory Function ==============


def create_game_server(language: str) -> GameServer:
    """Create and initialize Game Server agent.

    Args:
        language: Language for content generation ("en" or "ru")
    """
    return GameServer(language=language)
