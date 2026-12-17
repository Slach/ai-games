"""
Image Generator - Direct ComfyUI API integration for image generation

Calls ComfyUI /prompt API directly for image generation.

The txt2img model is selected per ``kind`` via :mod:`comfyui_config`
(``resolve_txt2img_model`` → ``_TXT2IMG_BUILDERS``). Registered models:

  z_image_turbo (8-step distilled):
    UNET: z_image_turbo_bf16.safetensors
    CLIP: qwen_3_4b.safetensors (type: lumina2)
    VAE:  ae.safetensors

  Note: both models share the same Qwen3-4B text encoder (qwen_3_4b.safetensors),
  loaded with different CLIPLoader types (lumina2 vs flux2).

  flux2_klein_4b (distilled, 4 steps — global default, fastest + Apache 2.0):
    UNET: flux-2-klein-4b-Q4_K_S.gguf (via ComfyUI-GGUF UnetLoaderGGUF)
    CLIP: qwen_3_4b.safetensors (CLIPLoader, type=flux2)
    VAE:  flux2-vae.safetensors

  llada_image_turbo (masked diffusion, 4 steps, RealRebelAI custom nodes):
    Transformer: LLaDA-Image-Turbo-INT8.safetensors (LLaDAImageLoader)
    Text encoder: LLaDA-Image-Turbo-text_encoder-Q4_K_M.gguf
    VAE:  LLaDa_VAE.safetensors
    img2img goes through the native LLaDAImageEdit node (no latent path).

  qwen_image_2512 (20B GGUF Q4_K_M + Lightning 4-step LoRA):
    UNET: qwen-image-2512-Q4_K_M.gguf (via ComfyUI-GGUF UnetLoaderGGUF)
    CLIP: qwen_2.5_vl_7b_fp8_scaled.safetensors (CLIPLoader, type=qwen_image)
    VAE:  qwen_image_vae.safetensors
    Routed to per-kind via COMFYUI_AVATAR_MODEL (avatar / npc_avatar kinds) —
    the 20B model follows complex alien-physiology prompts that FLUX.2 [klein]
    collapses into a person.

  qwen_image_2_1 (int8_convrot repack + qwen3vl_8b text encoder):
    UNET: qwen_image_2.1_int8_convrot.safetensors (UNETLoader)
    CLIP: qwen3vl_8b_int8_convrot.safetensors (CLIPLoader, type=qwen_image)
    VAE:  qwen_image_2.1_vae_bf16.safetensors
    Uses the TextEncodeQwenImage21 node (no CLIPTextEncode, no shift node)
    and EmptyLatentImage; 25 steps euler/simple at cfg 1 (no Lightning LoRA).
    Needs recent ComfyUI (COMFYUI_COMMIT pin in comfyui/Dockerfile.spark).

  qwen_image_2_1_uncensored_nvfp4 (chatrlabs Uncensored Omni, step 90000):
    UNET: qwen-image-2.1-step90000-NVFP4-comfy.safetensors (UNETLoader)
    CLIP/VAE shared with qwen_image_2_1; QwenImage21Cache before KSampler;
    model-card sampler 35 steps er_sde/simple at true CFG 5.0 (neg " ").
    Not distilled — ~2.5-3x the base model's generation time.

  moss_image_sft_int8 / moss_image_sft_nvfp4 (OpenMOSS 5B DiT, Apache 2.0):
    UNET: moss_image_sft_int8_convrot.safetensors / moss_image_sft_nvfp4.safetensors
    CLIP: qwen3.5_9b_w4a8_gptq.safetensors (CLIPLoader, type=moss_image)
    VAE:  flux2-vae_small.safetensors
    Official t2i template: SLG(single_layers=22, end 0.5) wraps the UNET,
    25 steps cfg 2.5 er_sde/simple (true CFG, negative "nsfw, worst
    quality, ..."), EmptyFlux2LatentImage. int8 is the accuracy pick
    (LPIPS vs bf16 0.094), nvfp4 the speed/VRAM one (0.143, Blackwell).

  ming_image_0_2_int8 (inclusionAI Ming-Image 0.2 Design 6B DiT, MIT):
    UNET: ming_image_0.2_design_int8_convrot.safetensors
    CLIP: ming_image_0.2_ling_mini_2.0_w4a8.safetensors (CLIPLoader, type=qwen_image)
    VAE:  ming_image_vae_bf16.safetensors
    Design-specialized t2i (UI screens, posters, text-heavy layouts), RGBA
    output. Official template: 12 steps euler/simple, no CFG, ModelSamplingFlux
    1.15/0.5, plain EmptyLatentImage. Template's qwen3.8-27B prompt upsampler
    is dropped — our prompts come pre-written from the game LLM.

img2img (``_build_img2img_workflow``) and Qwen-Image-Edit
(``_build_qwen_edit_workflow``) have their own fixed model combinations
and are not routed through ``comfyui_config``.
"""

import asyncio
import json
import logging
import os
import secrets
import uuid
from typing import Any
from urllib.parse import parse_qs, urlparse

import aiohttp

from comfyui_config import (
    EditModelConfig,
    get_edit_model_config,
    get_model_config,
    resolve_edit_model,
    resolve_img2img_model,
    resolve_txt2img_model,
)
from logging_utils import write_comfyui_log

logger = logging.getLogger(__name__)

# ============== Concurrency Control ==============

# Max concurrent ComfyUI image generation requests
# Default: 4 parallel generations at a time
try:
    COMFYUI_IMAGE_CONCURRENCY = int(os.getenv("COMFYUI_IMAGE_CONCURRENCY", "4"))
except (ValueError, TypeError):
    logger.warning("Invalid COMFYUI_IMAGE_CONCURRENCY, using default 4")
    COMFYUI_IMAGE_CONCURRENCY = 4
_image_semaphore = asyncio.Semaphore(COMFYUI_IMAGE_CONCURRENCY)
logger.info(f"ComfyUI image concurrency set to {COMFYUI_IMAGE_CONCURRENCY}")

# Total time (queue wait + generation) a txt2img prompt may take in
# _wait_for_completion. 180s is fine for an idle ComfyUI; under load (several
# jobs queued ahead) the same image legitimately takes longer, and timing out
# then re-queueing a retry only deepens the queue — raise via env instead.
try:
    COMFYUI_WAIT_TIMEOUT = int(os.getenv("COMFYUI_WAIT_TIMEOUT", "180"))
except (ValueError, TypeError):
    logger.warning("Invalid COMFYUI_WAIT_TIMEOUT, using default 180")
    COMFYUI_WAIT_TIMEOUT = 180

# Default fallback splash image URL (user can place a manually generated image in ComfyUI output)
# Place a file named 'splash_default.png' in comfyui/output/ directory
COMFYUI_BASE_URL = os.getenv("COMFYUI_URL", "http://comfyui:8188")
DEFAULT_SPLASH_FALLBACK_URL = os.getenv(
    "DEFAULT_SPLASH_FALLBACK_URL",
    f"{COMFYUI_BASE_URL}/view?filename=splash_default.png&type=output",
)

# Default fallback loading image URL (user can place a manually generated image in ComfyUI output)
# Place a file named 'loading_default.png' in comfyui/output/ directory
DEFAULT_LOADING_FALLBACK_URL = os.getenv(
    "DEFAULT_LOADING_FALLBACK_URL",
    f"{COMFYUI_BASE_URL}/view?filename=loading_default.png&type=output",
)

# ============== ComfyUI Workflow Templates ==============

# ============== Qwen-Image-Edit-2511 model references ==============
# Instruction-editing model: takes a character reference image + optional
# background image, and renders the character into the scene via a text
# instruction prompt. Preserves identity far better than img2img because it
# understands the subject semantically rather than treating the avatar as noise.
# File references (UNET/CLIP/VAE/LoRA) live in comfyui_config.EDIT_MODELS so a
# future edit model (e.g. a FLUX-Kontext variant) can be added there without
# touching this builder.


def _build_qwen_edit_workflow(
    instruction: str,
    character_filename: str,
    background_filename: str | None,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
    cfg: EditModelConfig,
    *,
    species_category: str = "",
    pose_filename: str | None = None,
) -> dict[str, Any]:
    """Build a Qwen-Image-Edit-2511 workflow for placing a character into a scene.

    Uses Qwen-Image-Edit-2511 GGUF (Q4_K_M). For human/humanoid/cybernetic
    characters the Lightning LoRA is applied for 4-step fast generation. For
    non-humanoid / energy / symbiotic species (``species_category``) the LoRA
    is skipped and the sampler runs 20 steps: at strength 1.0 the distilled
    LoRA suppresses the avatar identity in ``image1`` and the model hallucinates a
    humanoid from the text instruction + background, collapsing a crystalline
    or energy being back into a human figure.

    The character avatar is always provided; if a background image is supplied
    it is passed as a second reference so the model composes the character into
    that specific environment.

    Args:
        instruction: Editing instruction referring to "Picture 1" (the
            character) and optionally "Picture 2" (the background), e.g.
            "Place the character from Picture 1 at the engineering console
            shown in Picture 2, red alert lighting."
        character_filename: LoadImage filename for the character avatar.
        background_filename: Optional LoadImage filename for the background.
        width, height: Output dimensions.
        seed: Random seed (0 = randomize).
        filename_prefix: Output filename prefix.
        species_category: Canonical species key (human / humanoid /
            non_humanoid / energy / cybernetic / symbiotic). When it is a
            non-humanoid/energy/symbiotic species the Lightning LoRA is
            disabled and the sampler uses 20 steps to preserve identity.

    Returns:
        ComfyUI API workflow dict.
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)

    # Lightning LoRA at strength 1.0 suppresses the avatar identity in image1
    # for non-humanoid / energy / symbiotic species, collapsing them into a
    # humanoid. Skip the LoRA for those species to preserve identity
    # (experimentally confirmed: LoRA off → crystals preserved, LoRA on →
    # humanoid). Without the LoRA the base model needs the full step budget
    # (Qwen-Image-Edit-2511 official workflows use 20-40 steps; 8 steps at
    # cfg 1.0 produced undercooked, mushy output).
    alien_species = {"non_humanoid", "energy", "symbiotic"}
    use_lightning = species_category not in alien_species
    sampler_steps = 4 if use_lightning else 20

    if background_filename:
        # Two references: image1 = character, image2 = background.
        # The instruction refers to them as "Picture 1" and "Picture 2".
        text_encode_node: dict[str, Any] = {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {
                "clip": ["30", 0],
                "prompt": instruction,
                "vae": ["29", 0],
                "image1": ["41", 0],
                "image2": ["42", 0],
            },
        }
        load_bg_node = {
            "class_type": "LoadImage",
            "inputs": {"image": background_filename},
        }
    else:
        # Single reference: character only.
        text_encode_node = {
            "class_type": "TextEncodeQwenImageEdit",
            "inputs": {
                "clip": ["30", 0],
                "prompt": instruction,
                "vae": ["29", 0],
                "image": ["41", 0],
            },
        }
        load_bg_node = None

    workflow: dict[str, Any] = {
        # Load the GGUF model.
        "10": {
            "class_type": "UnetLoaderGGUF",
            "inputs": {"unet_name": cfg.unet},
        },
        # Qwen2.5-VL text encoder (handles vision tokens + instruction).
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": cfg.clip,
                "type": "qwen_image",
            },
        },
        # Qwen-Image VAE (separate from the Z-Image-Turbo ae.safetensors).
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": cfg.vae},
        },
        # Load character avatar.
        "41": {
            "class_type": "LoadImage",
            "inputs": {"image": character_filename},
        },
        # Lightning LoRA for 4-step sampling (skipped for alien species —
        # see use_lightning above).
        "50": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": ["10", 0],
                "lora_name": cfg.lora,
                "strength_model": 1.0,
            },
        } if use_lightning else None,
        # Qwen-Image-Edit conditioning (references + instruction).
        "70": text_encode_node,
        # Empty negative (Qwen-Image-Edit does not use classifier-free guidance
        # the way SD/Z-Image do; an empty string is the conventional negative).
        "75": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "", "clip": ["30", 0]},
        },
        # layers=0 produces a single 4D latent; VAEDecode then yields one image.
        # Any layers > 0 makes EmptyQwenImageLayeredLatentImage emit a 5D tensor
        # which VAEDecode reshapes into (4*layers+1) separate images — wasting
        # disk and corrupting character identity (the trailing "shards" invent
        # humanoid anatomy that doesn't match the avatar).
        "90": {
            "class_type": "EmptyQwenImageLayeredLatentImage",
            "inputs": {
                "width": width,
                "height": height,
                "layers": 0,
                "batch_size": 1,
            },
        },
        "100": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": sampler_steps,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["50", 0] if use_lightning else ["10", 0],
                "positive": ["70", 0],
                "negative": ["75", 0],
                "latent_image": ["90", 0],
            },
        },
        "110": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["100", 0], "vae": ["29", 0]},
        },
        "120": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["110", 0]},
        },
    }
    if load_bg_node is not None:
        workflow["42"] = load_bg_node
    # Drop placeholder None entries (e.g. node "50" when Lightning is skipped).
    workflow = {k: v for k, v in workflow.items() if v is not None}
    return workflow


def _build_qwen_edit_21_workflow(
    instruction: str,
    character_filename: str,
    background_filename: str | None,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
    cfg: EditModelConfig,
    *,
    species_category: str = "",
    pose_filename: str | None = None,
    participant_filenames: list[str] | None = None,
) -> dict[str, Any]:
    """Build a Qwen-Image-2.1 instruction-edit workflow (unified t2i+edit ckpt).

    Follows the official image-edit template: TextEncodeQwenImage21 takes the
    reference images as ``image_1`` / ``image_2`` slots (the encoder splices
    them into the token sequence AND appends their VAE latents to the
    conditioning), resolution=0 keeps each reference at its own size, and
    QwenImage21Cache tunes the KV-cache device between the UNET and the
    sampler. The latent canvas is EmptyLatentImage at the requested output
    size (the template's custom_size mode) so width/height are honored.

    One sampling path for every species (25 steps, cfg 1, euler/simple) —
    2.1 has no Lightning LoRA and none is needed for identity preservation.

    Args mirror :func:`_build_qwen_edit_workflow`; ``species_category`` is
    accepted for builder-signature parity and unused.
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)

    workflow: dict[str, Any] = {
        # Unified t2i+edit checkpoint (int8_convrot repack, safetensors)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": cfg.unet, "weight_dtype": "default"},
        },
        # Qwen3-VL-8B text encoder (sees image_1/image_2 as vision slots)
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": cfg.clip,
                "type": "qwen_image",
                "device": "default",
            },
        },
        # Qwen-Image-2.1 VAE (encodes references, decodes the result)
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": cfg.vae},
        },
        # Load character avatar
        "41": {
            "class_type": "LoadImage",
            "inputs": {"image": character_filename},
        },
        # KV-cache device/precision tuning between UNET and sampler
        "45": {
            "class_type": "QwenImage21Cache",
            "inputs": {"model": ["10", 0], "device": "auto", "dtype": "default"},
        },
        # Conditioning: instruction + reference images. resolution=0 keeps each
        # reference at its own size (rounded to a multiple of 32). Autogrow
        # inputs are addressed by their dotted API keys ("images.image_1");
        # ComfyUI's build_nested_inputs regroups them into the node's
        # ``images`` dict at execution time.
        "70": {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "clip": ["30", 0],
                "prompt": instruction,
                "negative_prompt": "",
                "resolution": 0,
                "vae": ["29", 0],
                "images.image_1": ["41", 0],
            },
        },
        # Latent canvas at the requested output size (template custom_size mode)
        "90": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        "100": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 25,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["45", 0],
                "positive": ["70", 0],
                "negative": ["70", 1],
                "latent_image": ["90", 0],
            },
        },
        "110": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["100", 0], "vae": ["29", 0]},
        },
        "120": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["110", 0]},
        },
    }
    if background_filename:
        workflow["42"] = {
            "class_type": "LoadImage",
            "inputs": {"image": background_filename},
        }
        workflow["70"]["inputs"]["images.image_2"] = ["42", 0]
    if pose_filename:
        workflow["43"] = {
            "class_type": "LoadImage",
            "inputs": {"image": pose_filename},
        }
        workflow["70"]["inputs"]["images.image_3"] = ["43", 0]
    # Additional action participants as contiguous Pictures right after the
    # fixed trio — same slot/node-id rules as :func:`_build_qwen_edit_21_workflow`
    # (LoadImage ids from 64, below the multiref builders' 200+ range).
    slot = 4 if pose_filename else 3
    for offset, participant in enumerate(participant_filenames or []):
        node_id = str(60 + slot + offset)
        workflow[node_id] = {
            "class_type": "LoadImage",
            "inputs": {"image": participant},
        }
        workflow["70"]["inputs"][f"images.image_{slot + offset}"] = [node_id, 0]
    return workflow


def _build_qwen_edit_21_viggle_turbo_workflow(
    instruction: str,
    character_filename: str,
    background_filename: str | None,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
    cfg: EditModelConfig,
    *,
    species_category: str = "",
    pose_filename: str | None = None,
    participant_filenames: list[str] | None = None,
) -> dict[str, Any]:
    """Build a Viggle Turbo instruction-edit workflow (6-step DMD student).

    :func:`_build_qwen_edit_21_workflow` with the turbo sampling chain from
    :func:`_build_qwen_image_21_viggle_turbo_workflow`, matching the edit
    workflow shipped in the model repo's comfyui/ folder: the LoRA from
    ``cfg.lora`` is applied unmerged between the UNET loader and
    QwenImage21Cache, and the 6-step ViggleTurboSigmas schedule with
    BasicGuider (no CFG) replaces the 25-step KSampler.

    The model README warns that complicated edits (multi-reference
    composition, face swaps, several simultaneous constraints) can still fall
    short of the 25-step base model — identity drift is rarer than in v0.1
    but not gone.

    Args mirror :func:`_build_qwen_edit_workflow`; ``species_category`` is
    accepted for builder-signature parity and unused.
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)

    workflow: dict[str, Any] = {
        # Unified t2i+edit checkpoint (int8_convrot repack, safetensors)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": cfg.unet, "weight_dtype": "default"},
        },
        # Qwen3-VL-8B text encoder (sees image_1/image_2 as vision slots)
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": cfg.clip,
                "type": "qwen_image",
                "device": "default",
            },
        },
        # Qwen-Image-2.1 VAE (encodes references, decodes the result)
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": cfg.vae},
        },
        # Load character avatar
        "41": {
            "class_type": "LoadImage",
            "inputs": {"image": character_filename},
        },
        # Turbo LoRA, applied at runtime (unmerged) on top of the base UNET
        "15": {
            "class_type": "ViggleTurboLora",
            "inputs": {
                "model": ["10", 0],
                "lora_name": cfg.lora,
                "strength": 1.0,
            },
        },
        # KV-cache device/precision tuning between LoRA'd UNET and sampler
        "45": {
            "class_type": "QwenImage21Cache",
            "inputs": {"model": ["15", 0], "device": "auto", "dtype": "default"},
        },
        # Conditioning: instruction + reference images. resolution=0 keeps each
        # reference at its own size (rounded to a multiple of 32). Autogrow
        # inputs are addressed by their dotted API keys ("images.image_1");
        # ComfyUI's build_nested_inputs regroups them into the node's
        # ``images`` dict at execution time.
        "70": {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "clip": ["30", 0],
                "prompt": instruction,
                "negative_prompt": "",
                "resolution": 0,
                "vae": ["29", 0],
                "images.image_1": ["41", 0],
            },
        },
        # Latent canvas at the requested output size (template custom_size mode)
        "90": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        # Random noise at the requested seed
        "20": {
            "class_type": "RandomNoise",
            "inputs": {"noise_seed": seed},
        },
        "21": {
            "class_type": "KSamplerSelect",
            "inputs": {"sampler_name": "euler"},
        },
        # The 6-step v0.2.1 schedule, shifted for this latent's resolution
        "22": {
            "class_type": "ViggleTurboSigmas",
            "inputs": {
                "latent": ["90", 0],
                "nodes": "1.0, 0.9375, 0.875, 0.75, 0.5, 0.25",
            },
        },
        # No CFG: the guider samples the positive conditioning as-is
        "19": {
            "class_type": "BasicGuider",
            "inputs": {"model": ["45", 0], "conditioning": ["70", 0]},
        },
        "23": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {
                "noise": ["20", 0],
                "guider": ["19", 0],
                "sampler": ["21", 0],
                "sigmas": ["22", 0],
                "latent_image": ["90", 0],
            },
        },
        "110": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["23", 0], "vae": ["29", 0]},
        },
        "120": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["110", 0]},
        },
    }
    if background_filename:
        workflow["42"] = {
            "class_type": "LoadImage",
            "inputs": {"image": background_filename},
        }
        workflow["70"]["inputs"]["images.image_2"] = ["42", 0]
    if pose_filename:
        workflow["43"] = {
            "class_type": "LoadImage",
            "inputs": {"image": pose_filename},
        }
        workflow["70"]["inputs"]["images.image_3"] = ["43", 0]
    # Additional action participants arrive as contiguous Pictures right after
    # the fixed character/background/pose trio (Picture 3 is skipped when no
    # pose was supplied — the autogrow slots must stay contiguous). LoadImage
    # node ids start at 64: they must not cross the QwenImage21Cache node "45"
    # (a LoadImage range hitting it silently overwrites the cache node) nor
    # the fixed 41/42/43 trio.
    slot = 4 if pose_filename else 3
    for offset, participant in enumerate(participant_filenames or []):
        node_id = str(60 + slot + offset)
        workflow[node_id] = {
            "class_type": "LoadImage",
            "inputs": {"image": participant},
        }
        workflow["70"]["inputs"][f"images.image_{slot + offset}"] = [node_id, 0]
    return workflow


def _build_zimage_turbo_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a Z-Image Turbo text-to-image workflow for ComfyUI API.

    Uses the correct model combination:
      UNET: z_image_turbo_bf16.safetensors (distilled, 8 steps)
      CLIP: qwen_3_4b.safetensors, type=lumina2 (produces 2560-dim embeddings)
      VAE:  ae.safetensors
      ConditioningZeroOut for negative (required by Z-Image Turbo)
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)

    return {
        # Load UNET model
        "28": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": "z_image_turbo_bf16.safetensors",
                "weight_dtype": "default",
            },
        },
        # Load CLIP text encoder - MUST use qwen_3_4b with type lumina2
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen_3_4b.safetensors",
                "type": "lumina2",
            },
        },
        # Load VAE
        "29": {
            "class_type": "VAELoader",
            "inputs": {
                "vae_name": "ae.safetensors",
            },
        },
        # Encode positive prompt
        "27": {
            "class_type": "CLIPTextEncode",
            "inputs": {
                "text": prompt,
                "clip": ["30", 0],
            },
        },
        # Create empty latent image
        "13": {
            "class_type": "EmptySD3LatentImage",
            "inputs": {
                "width": width,
                "height": height,
                "batch_size": 1,
            },
        },
        # Apply AuraFlow sampling (shift=3, required for Z-Image Turbo)
        "11": {
            "class_type": "ModelSamplingAuraFlow",
            "inputs": {
                "model": ["28", 0],
                "shift": 3.0,
            },
        },
        # KSampler - Z-Image Turbo is distilled, 8 steps is optimal
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 8,
                "cfg": 1.0,
                "sampler_name": "res_multistep",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["11", 0],
                "positive": ["27", 0],
                "negative": ["33", 0],
                "latent_image": ["13", 0],
            },
        },
        # ConditioningZeroOut for negative (required by Z-Image Turbo)
        "33": {
            "class_type": "ConditioningZeroOut",
            "inputs": {
                "conditioning": ["27", 0],
            },
        },
        # Decode latent to image
        "8": {
            "class_type": "VAEDecode",
            "inputs": {
                "samples": ["3", 0],
                "vae": ["29", 0],
            },
        },
        # Save image
        "9": {
            "class_type": "SaveImage",
            "inputs": {
                "filename_prefix": filename_prefix,
                "images": ["8", 0],
            },
        },
    }


def _build_flux2_klein_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a FLUX.2 [klein] 4B distilled GGUF Q4_K_S text-to-image workflow.

    FLUX.2 [klein] is a 4B distilled model optimized for 4-step generation.
    Uses 128-channel latents, Qwen3-4B text encoder, and flux2 VAE.
    Apache 2.0 license.

    Model combination:
      UNET: flux-2-klein-4b-Q4_K_S.gguf (~2.5 GB, via ComfyUI-GGUF ``UnetLoaderGGUF``)
      CLIP: qwen_3_4b.safetensors (``CLIPLoader``, type=flux2)
      VAE:  flux2-vae.safetensors
      Sampler: 4 steps, cfg 1.0, euler/simple
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)

    return {
        # Load GGUF UNET (ComfyUI-GGUF custom node)
        "10": {
            "class_type": "UnetLoaderGGUF",
            "inputs": {
                "unet_name": "flux-2-klein-4b-Q4_K_S.gguf",
            },
        },
        # CLIP text encoder: Qwen3-4B, type=flux2
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen_3_4b.safetensors",
                "type": "flux2",
            },
        },
        # Load VAE (flux2-specific)
        "29": {
            "class_type": "VAELoader",
            "inputs": {
                "vae_name": "flux2-vae.safetensors",
            },
        },
        # Encode prompt
        "27": {
            "class_type": "CLIPTextEncode",
            "inputs": {
                "text": prompt,
                "clip": ["30", 0],
            },
        },
        # Empty FLUX2 latent (128 channels, not 16!)
        "13": {
            "class_type": "EmptyFlux2LatentImage",
            "inputs": {
                "width": width,
                "height": height,
                "batch_size": 1,
            },
        },
        # ModelSamplingFlux — shift computed from resolution
        "11": {
            "class_type": "ModelSamplingFlux",
            "inputs": {
                "model": ["10", 0],
                "max_shift": 1.15,
                "base_shift": 0.5,
                "width": width,
                "height": height,
            },
        },
        # KSampler — FLUX.2 klein distilled, 4 steps, cfg 1.0, euler/simple
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 4,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["11", 0],
                "positive": ["27", 0],
                "negative": ["33", 0],
                "latent_image": ["13", 0],
            },
        },
        # ConditioningZeroOut for negative (distilled FLUX uses empty negative)
        "33": {
            "class_type": "ConditioningZeroOut",
            "inputs": {
                "conditioning": ["27", 0],
            },
        },
        # Decode latent to image
        "8": {
            "class_type": "VAEDecode",
            "inputs": {
                "samples": ["3", 0],
                "vae": ["29", 0],
            },
        },
        # Save image
        "9": {
            "class_type": "SaveImage",
            "inputs": {
                "filename_prefix": filename_prefix,
                "images": ["8", 0],
            },
        },
    }


def _build_ideogram_4_6_gguf_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build an Ideogram-4.6-dev GGUF Q4_K_M text-to-image workflow.

    9B DiT (ideogram-ai, non-commercial license). Follows the reference
    graph from Abiray/Ideogram-4.6-dev-GGUF (workflows/Ideogram_4.6_dev_
    GGUF_T2I_Workflow.json): stock core nodes + UnetLoaderGGUF only,
    CFG-free sampling via BasicGuider.

    Model combination:
      UNET: Ideogram-4.6-dev-Q4_K_M.gguf (~6.18 GB, via ComfyUI-GGUF)
      CLIP: qwen3vl_8b_int8_convrot.safetensors (``CLIPLoader``, type=ideogram4)
      VAE:  flux2-vae.safetensors
      Sampler: 12 steps, Ideogram4Scheduler mu=1.25 std=2.25, euler
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)

    return {
        # Load GGUF UNET (ComfyUI-GGUF custom node)
        "1": {
            "class_type": "UnetLoaderGGUF",
            "inputs": {
                "unet_name": "Ideogram-4.6-dev-Q4_K_M.gguf",
            },
        },
        # CLIP text encoder: Qwen3-VL-8B, type=ideogram4
        "2": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen3vl_8b_int8_convrot.safetensors",
                "type": "ideogram4",
            },
        },
        # Load VAE (flux2-family)
        "3": {
            "class_type": "VAELoader",
            "inputs": {
                "vae_name": "flux2-vae.safetensors",
            },
        },
        # Encode prompt
        "4": {
            "class_type": "CLIPTextEncode",
            "inputs": {
                "text": prompt,
                "clip": ["2", 0],
            },
        },
        "5": {
            "class_type": "RandomNoise",
            "inputs": {"noise_seed": seed},
        },
        "6": {
            "class_type": "KSamplerSelect",
            "inputs": {"sampler_name": "euler"},
        },
        # Reference schedule: 12 steps, mu 1.25, std 2.25
        "7": {
            "class_type": "Ideogram4Scheduler",
            "inputs": {
                "steps": 12,
                "width": width,
                "height": height,
                "mu": 1.25,
                "std": 2.25,
            },
        },
        "8": {
            "class_type": "EmptyFlux2LatentImage",
            "inputs": {
                "width": width,
                "height": height,
                "batch_size": 1,
            },
        },
        # CFG-free guiding (distilled model)
        "9": {
            "class_type": "BasicGuider",
            "inputs": {
                "model": ["1", 0],
                "conditioning": ["4", 0],
            },
        },
        "10": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {
                "noise": ["5", 0],
                "guider": ["9", 0],
                "sampler": ["6", 0],
                "sigmas": ["7", 0],
                "latent_image": ["8", 0],
            },
        },
        "11": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["10", 0], "vae": ["3", 0]},
        },
        "12": {
            "class_type": "SaveImage",
            "inputs": {
                "filename_prefix": filename_prefix,
                "images": ["11", 0],
            },
        },
    }


def _build_flux3_klein_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a FLUX.3 [klein] distilled int8 text-to-image workflow.

    Follows the official template (black-forest-labs/flux-3-image-klein-comfy
    workflows/flux3_klein_int8_t2i.json, ComfyUI >= 0.41): 5.6B distilled
    model with native Qwen3-VL-4B prompt understanding.

    Model combination:
      UNET: flux3-image-klein-int8-convrot.safetensors (~5.8 GB)
      CLIP: qwen3vl_4b_int8_convrot.safetensors (``CLIPLoader``, type=flux3)
      VAE:  flux2-vae.safetensors (same VAE as FLUX.2 klein)
      Sampler: 16 steps, cfg 1.0, euler/simple; shift = ln(alpha) = ln(16)
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)

    return {
        # Load UNET (int8 convrot quant, works on pre-FP8 GPUs)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": "flux3-image-klein-int8-convrot.safetensors",
                "weight_dtype": "default",
            },
        },
        # CLIP text encoder: Qwen3-VL-4B, type=flux3
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen3vl_4b_int8_convrot.safetensors",
                "type": "flux3",
            },
        },
        # Load VAE (shared with FLUX.2 klein)
        "29": {
            "class_type": "VAELoader",
            "inputs": {
                "vae_name": "flux2-vae.safetensors",
            },
        },
        # Encode prompt
        "27": {
            "class_type": "CLIPTextEncode",
            "inputs": {
                "text": prompt,
                "clip": ["30", 0],
            },
        },
        # Empty negative — unused at cfg 1.0 (official template does the same)
        "28": {
            "class_type": "CLIPTextEncode",
            "inputs": {
                "text": "",
                "clip": ["30", 0],
            },
        },
        # Empty FLUX2 latent (128 channels)
        "13": {
            "class_type": "EmptyFlux2LatentImage",
            "inputs": {
                "width": width,
                "height": height,
                "batch_size": 1,
            },
        },
        # ModelSamplingFlux — official template: max_shift = base_shift = ln(16)
        "11": {
            "class_type": "ModelSamplingFlux",
            "inputs": {
                "model": ["10", 0],
                "max_shift": 2.7726,
                "base_shift": 2.7726,
                "width": width,
                "height": height,
            },
        },
        # KSampler — distilled checkpoint: 16 steps, cfg 1.0, euler/simple
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 16,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["11", 0],
                "positive": ["27", 0],
                "negative": ["28", 0],
                "latent_image": ["13", 0],
            },
        },
        # Decode latent to image
        "8": {
            "class_type": "VAEDecode",
            "inputs": {
                "samples": ["3", 0],
                "vae": ["29", 0],
            },
        },
        # Save image
        "9": {
            "class_type": "SaveImage",
            "inputs": {
                "filename_prefix": filename_prefix,
                "images": ["8", 0],
            },
        },
    }


def _build_flux3_klein_nvfp4_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build the FLUX.3 [klein] workflow with the NVFP4 UNET quant.

    Same graph and settings as :func:`_build_flux3_klein_workflow`; only the
    UNET file differs (5.3 GB nvfp4 vs 5.8 GB int8-convrot). Blackwell-only
    (GB10 sm_121 is fine); the text encoder stays int8-convrot — no nvfp4
    encoder variant exists.
    """
    wf = _build_flux3_klein_workflow(prompt, width, height, seed, filename_prefix)
    wf["10"]["inputs"]["unet_name"] = "flux3-image-klein-nvfp4.safetensors"
    return wf


def _build_qwen_image_2512_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a Qwen-Image-2512 GGUF Q4_K_M text-to-image workflow.

    Full-size Qwen-Image model (20B) for complex prompts (exotic non-humanoid
    aliens, unusual compositions) that the 4B FLUX.2 [klein] default collapses
    into a person. Lightning 4-step LoRA keeps generation speed comparable.

    Follows the official ComfyUI template for Qwen-Image-2512: euler/simple,
    ModelSamplingAuraFlow shift=3.1, SD3 16-channel latents, and the
    lightx2v Lightning-4steps LoRA (steps=4, cfg=1).

    Model combination:
      UNET: qwen-image-2512-Q4_K_M.gguf (~13 GB, via ComfyUI-GGUF ``UnetLoaderGGUF``)
      CLIP: qwen_2.5_vl_7b_fp8_scaled.safetensors (``CLIPLoader``, type=qwen_image)
      VAE:  qwen_image_vae.safetensors
      LoRA: Qwen-Image-2512-Lightning-4steps-V1.0-fp32.safetensors
      Sampler: 4 steps, cfg 1.0, euler/simple
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)

    # Negative from the official template (translated): low quality, deformed
    # limbs/fingers, oversaturated, waxy, AI look, messy composition, blur.
    negative = (
        "low resolution, low quality, deformed limbs, deformed fingers, "
        "oversaturated, waxy skin, face without detail, overly smooth, "
        "AI artifacts, messy composition, blurry, distorted text"
    )

    return {
        # Load GGUF UNET (ComfyUI-GGUF custom node)
        "10": {
            "class_type": "UnetLoaderGGUF",
            "inputs": {"unet_name": "qwen-image-2512-Q4_K_M.gguf"},
        },
        # Lightning 4-step LoRA (steps=4, cfg=1 with it attached)
        "11": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": ["10", 0],
                "lora_name": "Qwen-Image-2512-Lightning-4steps-V1.0-fp32.safetensors",
                "strength_model": 1.0,
            },
        },
        # AuraFlow-style sigma shift — required by the official 2512 template
        "12": {
            "class_type": "ModelSamplingAuraFlow",
            "inputs": {"model": ["11", 0], "shift": 3.1},
        },
        # Qwen2.5-VL text encoder (same file as the edit model, type=qwen_image)
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen_2.5_vl_7b_fp8_scaled.safetensors",
                "type": "qwen_image",
            },
        },
        # Qwen-Image VAE
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "qwen_image_vae.safetensors"},
        },
        # Encode prompts
        "27": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["30", 0]},
        },
        "28": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": negative, "clip": ["30", 0]},
        },
        # Empty SD3 latent (Qwen-Image uses 16-channel SD3-style latents)
        "13": {
            "class_type": "EmptySD3LatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        # KSampler — Lightning-distilled: 4 steps, cfg 1.0, euler/simple
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 4,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["12", 0],
                "positive": ["27", 0],
                "negative": ["28", 0],
                "latent_image": ["13", 0],
            },
        },
        # Decode latent to image
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["29", 0]},
        },
        # Save image
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["8", 0]},
        },
    }


def _build_qwen_image_21_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a Qwen-Image-2.1 text-to-image workflow (int8_convrot repack).

    Follows the official ComfyUI template. Differences from the 2512
    workflow above: TextEncodeQwenImage21 replaces CLIPTextEncode (its
    ``resolution`` param only sizes reference images — plain txt2img sends
    none) and replaces the ModelSamplingAuraFlow shift; EmptyLatentImage
    replaces EmptySD3LatentImage (sampling auto-fixes the 4ch /8 latent to
    the model's 64ch /16 format); no Lightning LoRA exists for 2.1 yet, so
    euler/simple runs 25 steps at cfg 1.

    Model combination:
      UNET: qwen_image_2.1_int8_convrot.safetensors (``UNETLoader``)
      CLIP: qwen3vl_8b_int8_convrot.safetensors (``CLIPLoader``, type=qwen_image)
      VAE:  qwen_image_2.1_vae_bf16.safetensors
      Sampler: 25 steps, cfg 1.0, euler/simple
    """
    if seed == 0:
        seed = secrets.randbelow(2**63)

    return {
        # int8_convrot UNET (GB10-optimized repack, safetensors — not GGUF)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": "qwen_image_2.1_int8_convrot.safetensors",
                "weight_dtype": "default",
            },
        },
        # Qwen3-VL-8B text encoder (CLIPLoader type stays qwen_image)
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen3vl_8b_int8_convrot.safetensors",
                "type": "qwen_image",
                "device": "default",
            },
        },
        # Qwen-Image-2.1 VAE
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "qwen_image_2.1_vae_bf16.safetensors"},
        },
        # Encode prompts (cfg 1 makes the empty negative free at sampling)
        "27": {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "prompt": prompt,
                "negative_prompt": "",
                "resolution": 1024,
                "clip": ["30", 0],
            },
        },
        # Empty latent — sampling resizes it to the model's own format
        "13": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        # KSampler — official template: 25 steps, cfg 1, euler/simple
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 25,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["10", 0],
                "positive": ["27", 0],
                "negative": ["27", 1],
                "latent_image": ["13", 0],
            },
        },
        # Decode latent to image
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["29", 0]},
        },
        # Save image
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["8", 0]},
        },
    }


def _build_qwen_image_21_uncensored_nvfp4_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a txt2img workflow for the chatrlabs Qwen-Image-2.1 Uncensored
    Omni finetune (NVFP4 quant, step 90000).

    Same graph shape as the 2.1 workflow above, but mirrors the model card's
    tested configuration (workflow_example.json of
    chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized):

    * UNET is the NVFP4-comfy repack of the rank-128 Omni adapter merged at
      strength 1.0 — same UNETLoader, weight_dtype stays default.
    * QwenImage21Cache sits between UNETLoader and KSampler (model-card KV
      cache; offsets the cost of true CFG below).
    * NOT distilled: 35 steps, er_sde/simple, cfg 5.0 (true CFG) instead of
      the base template's 25 steps / cfg 1 / euler. True CFG needs a
      non-empty negative prompt — a single space, per the model card; an
      empty one silently disables it even at cfg > 1.

    Encoder/VAE are shared with the base 2.1 model. cfg 5.0 runs two
    transformer passes per step, so expect ~2.5-3x the base model's time.
    """
    if seed == 0:
        seed = secrets.randbelow(2**63)

    return {
        # NVFP4 UNET (Blackwell-only native quant of the uncensored finetune)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": "qwen-image-2.1-step90000-NVFP4-comfy.safetensors",
                "weight_dtype": "default",
            },
        },
        # Model-card KV cache (auto = spare VRAM, then RAM)
        "31": {
            "class_type": "QwenImage21Cache",
            "inputs": {"model": ["10", 0], "device": "auto", "dtype": "default"},
        },
        # Qwen3-VL-8B text encoder (same as base 2.1)
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen3vl_8b_int8_convrot.safetensors",
                "type": "qwen_image",
                "device": "default",
            },
        },
        # Qwen-Image-2.1 VAE (shared with base)
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "qwen_image_2.1_vae_bf16.safetensors"},
        },
        # Encode prompts — negative " " keeps true CFG active at cfg 5.0
        "27": {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "prompt": prompt,
                "negative_prompt": " ",
                "resolution": 1024,
                "clip": ["30", 0],
            },
        },
        # Empty latent — sampling resizes it to the model's own format
        "13": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        # KSampler — model card: 35 steps, cfg 5.0, er_sde/simple
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 35,
                "cfg": 5.0,
                "sampler_name": "er_sde",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["31", 0],
                "positive": ["27", 0],
                "negative": ["27", 1],
                "latent_image": ["13", 0],
            },
        },
        # Decode latent to image
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["29", 0]},
        },
        # Save image
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["8", 0]},
        },
    }


def _build_qwen_image_21_viggle_turbo_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a Qwen-Image-2.1 Viggle Turbo text-to-image workflow.

    Viggle's DMD-distilled student of Qwen-Image-2.1 (v0.2.1 LoRA): same base
    files as :func:`_build_qwen_image_21_workflow`, but 6 transformer passes
    instead of 25 and no CFG. Follows the t2i workflow shipped in the model
    repo's comfyui/ folder:

    * ``ViggleTurboLora`` applies the LoRA unmerged (``y = Wx + BAx``) — the
      stock LoRA loader merges it into the weights, which is lossy on this
      adapter (bf16 keeps ~70% of the update, int8 adds requant noise).
    * ``ViggleTurboSigmas`` replaces the KSampler scheduler: the raw 6-step
      schedule ``[1, 0.9375, 0.875, 0.75, 0.5, 0.25]`` with the pipeline's
      resolution-dependent shift and no terminal shift. Uniform linspace
      schedules make every image visibly softer (model README).
    * ``BasicGuider`` + ``SamplerCustomAdvanced`` sample without CFG, so each
      step is a single model call (no negative prompt is encoded).

    Model combination:
      UNET: qwen_image_2.1_int8_convrot.safetensors (``UNETLoader``)
      CLIP: qwen3vl_8b_int8_convrot.safetensors (``CLIPLoader``, type=qwen_image)
      VAE:  qwen_image_2.1_vae_bf16.safetensors
      LoRA: Qwen-Image-2.1-viggle-turbo-v0.2.1-6step-lora-r128.safetensors
    """
    if seed == 0:
        seed = secrets.randbelow(2**63)

    return {
        # int8_convrot UNET (GB10-optimized repack, safetensors — not GGUF)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": "qwen_image_2.1_int8_convrot.safetensors",
                "weight_dtype": "default",
            },
        },
        # Qwen3-VL-8B text encoder (CLIPLoader type stays qwen_image)
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen3vl_8b_int8_convrot.safetensors",
                "type": "qwen_image",
                "device": "default",
            },
        },
        # Qwen-Image-2.1 VAE
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "qwen_image_2.1_vae_bf16.safetensors"},
        },
        # Turbo LoRA, applied at runtime (unmerged) on top of the base UNET
        "15": {
            "class_type": "ViggleTurboLora",
            "inputs": {
                "model": ["10", 0],
                "lora_name": "Qwen-Image-2.1-viggle-turbo-v0.2.1-6step-lora-r128.safetensors",
                "strength": 1.0,
            },
        },
        # Encode prompt (cfg is off — the empty negative is never sampled)
        "27": {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "prompt": prompt,
                "negative_prompt": "",
                "resolution": 1024,
                "clip": ["30", 0],
                "vae": ["29", 0],
            },
        },
        # Empty latent — sampling resizes it to the model's own format
        "13": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        # Random noise at the requested seed
        "20": {
            "class_type": "RandomNoise",
            "inputs": {"noise_seed": seed},
        },
        "21": {
            "class_type": "KSamplerSelect",
            "inputs": {"sampler_name": "euler"},
        },
        # The 6-step v0.2.1 schedule, shifted for this latent's resolution
        "22": {
            "class_type": "ViggleTurboSigmas",
            "inputs": {
                "latent": ["13", 0],
                "nodes": "1.0, 0.9375, 0.875, 0.75, 0.5, 0.25",
            },
        },
        # No CFG: the guider samples the positive conditioning as-is
        "19": {
            "class_type": "BasicGuider",
            "inputs": {"model": ["15", 0], "conditioning": ["27", 0]},
        },
        "23": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {
                "noise": ["20", 0],
                "guider": ["19", 0],
                "sampler": ["21", 0],
                "sigmas": ["22", 0],
                "latent_image": ["13", 0],
            },
        },
        # Decode latent to image
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["23", 0], "vae": ["29", 0]},
        },
        # Save image
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["8", 0]},
        },
    }


def _build_qwen_image_21_multiref_workflow(
    prompt: str,
    reference_filenames: list[str],
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a Qwen-Image-2.1 multi-reference workflow (up to 10 pictures).

    One generation call composes a scene from the crew's avatar references:
    TextEncodeQwenImage21 receives each avatar as an ``images.image_N`` slot
    (the text encoder sees them as "Picture N" vision tokens AND the VAE
    latents are appended to the conditioning), so the model renders each crew
    member with their canonical look instead of hallucinating generic humans.
    Mirrors :func:`_build_qwen_edit_21_workflow` (same unified t2i+edit
    checkpoint and node set), but with N reference slots and the output latent
    at the requested size. RGBA references are supported natively: the VAE
    keeps all four channels.

    Args:
        prompt: Generation instruction referring to the references as
            "Picture 1" .. "Picture N" (which picture is which crew member).
        reference_filenames: LoadImage filenames (``subfolder/file.png``) of
            the avatars, in Picture order. Hard-capped at 10 — the model was
            trained with up to 10 reference images.
        width, height: Output dimensions.
        seed: Random seed (0 = randomize).
        filename_prefix: Output filename prefix.

    Returns:
        ComfyUI API workflow dict.
    """
    if seed == 0:
        seed = secrets.randbelow(2**63)

    refs = reference_filenames[:10]
    workflow: dict[str, Any] = {
        # Unified t2i+edit checkpoint (int8_convrot repack, safetensors)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": "qwen_image_2.1_int8_convrot.safetensors", "weight_dtype": "default"},
        },
        # Qwen3-VL-8B text encoder (sees image_1..image_N as vision slots)
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen3vl_8b_int8_convrot.safetensors",
                "type": "qwen_image",
                "device": "default",
            },
        },
        # Qwen-Image-2.1 VAE (encodes references, decodes the result)
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "qwen_image_2.1_vae_bf16.safetensors"},
        },
        # KV-cache device/precision tuning between UNET and sampler
        "45": {
            "class_type": "QwenImage21Cache",
            "inputs": {"model": ["10", 0], "device": "auto", "dtype": "default"},
        },
        # Conditioning: instruction + reference avatars. resolution=0 keeps each
        # reference at its own size (rounded to a multiple of 32).
        "70": {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "clip": ["30", 0],
                "prompt": prompt,
                "negative_prompt": "",
                "resolution": 0,
                "vae": ["29", 0],
            },
        },
        # Latent canvas at the requested output size
        "90": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        "100": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 25,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["45", 0],
                "positive": ["70", 0],
                "negative": ["70", 1],
                "latent_image": ["90", 0],
            },
        },
        "110": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["100", 0], "vae": ["29", 0]},
        },
        "120": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["110", 0]},
        },
    }
    for i, ref in enumerate(refs, start=1):
        # 200..209: must not collide with the fixed node IDs above (the
        # QwenImage21Cache node is "45" — a LoadImage range crossing it
        # silently overwrites the cache node and breaks validation).
        node_id = str(200 + i)
        workflow[node_id] = {
            "class_type": "LoadImage",
            "inputs": {"image": ref},
        }
        workflow["70"]["inputs"][f"images.image_{i}"] = [node_id, 0]
    return workflow


def _build_qwen_image_21_viggle_turbo_multiref_workflow(
    prompt: str,
    reference_filenames: list[str],
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a Viggle Turbo multi-reference workflow (up to 10 pictures).

    :func:`_build_qwen_image_21_multiref_workflow` with the turbo sampling
    chain from :func:`_build_qwen_image_21_viggle_turbo_workflow`: the
    ViggleTurboLora node sits between the UNET loader and QwenImage21Cache
    (matching the edit workflow shipped in the model repo), and the 6-step
    ViggleTurboSigmas schedule with BasicGuider replaces the 25-step KSampler.
    """
    if seed == 0:
        seed = secrets.randbelow(2**63)

    refs = reference_filenames[:10]
    workflow: dict[str, Any] = {
        # Unified t2i+edit checkpoint (int8_convrot repack, safetensors)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": "qwen_image_2.1_int8_convrot.safetensors", "weight_dtype": "default"},
        },
        # Qwen3-VL-8B text encoder (sees image_1..image_N as vision slots)
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen3vl_8b_int8_convrot.safetensors",
                "type": "qwen_image",
                "device": "default",
            },
        },
        # Qwen-Image-2.1 VAE (encodes references, decodes the result)
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "qwen_image_2.1_vae_bf16.safetensors"},
        },
        # Turbo LoRA, applied at runtime (unmerged) on top of the base UNET
        "15": {
            "class_type": "ViggleTurboLora",
            "inputs": {
                "model": ["10", 0],
                "lora_name": "Qwen-Image-2.1-viggle-turbo-v0.2.1-6step-lora-r128.safetensors",
                "strength": 1.0,
            },
        },
        # KV-cache device/precision tuning between LoRA'd UNET and sampler
        "45": {
            "class_type": "QwenImage21Cache",
            "inputs": {"model": ["15", 0], "device": "auto", "dtype": "default"},
        },
        # Conditioning: instruction + reference avatars. resolution=0 keeps each
        # reference at its own size (rounded to a multiple of 32).
        "70": {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "clip": ["30", 0],
                "prompt": prompt,
                "negative_prompt": "",
                "resolution": 0,
                "vae": ["29", 0],
            },
        },
        # Latent canvas at the requested output size
        "90": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        # Random noise at the requested seed
        "20": {
            "class_type": "RandomNoise",
            "inputs": {"noise_seed": seed},
        },
        "21": {
            "class_type": "KSamplerSelect",
            "inputs": {"sampler_name": "euler"},
        },
        # The 6-step v0.2.1 schedule, shifted for this latent's resolution
        "22": {
            "class_type": "ViggleTurboSigmas",
            "inputs": {
                "latent": ["90", 0],
                "nodes": "1.0, 0.9375, 0.875, 0.75, 0.5, 0.25",
            },
        },
        # No CFG: the guider samples the positive conditioning as-is
        "19": {
            "class_type": "BasicGuider",
            "inputs": {"model": ["45", 0], "conditioning": ["70", 0]},
        },
        "23": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {
                "noise": ["20", 0],
                "guider": ["19", 0],
                "sampler": ["21", 0],
                "sigmas": ["22", 0],
                "latent_image": ["90", 0],
            },
        },
        "110": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["23", 0], "vae": ["29", 0]},
        },
        "120": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["110", 0]},
        },
    }
    for i, ref in enumerate(refs, start=1):
        # 200..209: must not collide with the fixed node IDs above.
        node_id = str(200 + i)
        workflow[node_id] = {
            "class_type": "LoadImage",
            "inputs": {"image": ref},
        }
        workflow["70"]["inputs"][f"images.image_{i}"] = [node_id, 0]
    return workflow


def _build_llada_turbo_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a LLaDA-Image-Turbo text-to-image workflow for the ComfyUI API.

    Uses the RealRebelAI LLaDa-Image custom nodes: a monolithic pipeline
    loader (LLaDAImageLoader) followed by LLaDAImageTextToImage. There is
    no KSampler/VAE graph — the node runs the full masked-diffusion
    pipeline internally.

    Model combination (RealRebelAI quantized port):
      Transformer: LLaDA-Image-Turbo-INT8.safetensors (6.6 GB, native int8)
      Text encoder: LLaDA-Image-Turbo-text_encoder-Q4_K_M.gguf (9.2 GB)
      VAE: LLaDa_VAE.safetensors
    Turbo settings: 4 steps, guidance 1.0.
    """
    if seed == 0:
        seed = secrets.randbelow(2**63)

    return {
        # Monolithic pipeline loader (scans diffusion_models / text_encoders / vae)
        "1": {
            "class_type": "LLaDAImageLoader",
            "inputs": {
                "diffusion_model": "LLaDA-Image-Turbo-INT8.safetensors",
                "text_encoder": "LLaDA-Image-Turbo-text_encoder-Q4_K_M.gguf",
                "vae": "LLaDa_VAE.safetensors",
                "dtype": "bfloat16",
                "offload": "cuda",
                "vae_tiling": "On",
            },
        },
        # Text-to-image generation (Turbo: 4 steps, guidance 1.0)
        "3": {
            "class_type": "LLaDAImageTextToImage",
            "inputs": {
                "pipeline": ["1", 0],
                "prompt": prompt,
                "width": width,
                "height": height,
                "steps": 4,
                "guidance_scale": 1.0,
                "seed": seed,
                "negative_prompt": "",
            },
        },
        # Save image
        "9": {
            "class_type": "SaveImage",
            "inputs": {
                "filename_prefix": filename_prefix,
                "images": ["3", 0],
            },
        },
    }


# Official P-H3-Image 8-step sigma grid (from the PrunaAI workflows).
_PH3_SIGMAS = "1.0, 0.984753, 0.967905, 0.951688, 0.925372, 0.881923, 0.810083, 0.528718, 0.0"


def _build_p_h3_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a P-H3-Image (MiniMax-H3 33B) text-to-image workflow.

    Follows the official PrunaAI template: 8-step ManualSigmas grid, euler,
    no CFG / negative prompt, ModelSamplingMiniMaxH3 at 1.0/1.0. The latent
    comes from PH3ImageConditioning (second output) instead of an
    EmptyLatent node. Needs ComfyUI >= 0.44.

    Model combination:
      UNET: p-h3-image_w4a8.safetensors (13.4 GB, comfy-kitchen kernels)
      CLIP: p-h3-image_text_encoder_int8_convrot.safetensors (type=minimax)
      VAE:  p-h3-image_vae_int8_convrot.safetensors
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)
    # PH3ImageConditioning requires canvas multiples of 32.
    width -= width % 32
    height -= height % 32

    return {
        "10": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": "p-h3-image_w4a8.safetensors", "weight_dtype": "default"},
        },
        # Video/audio flow shifts at 1.0/1.0 (the image model's fixed point).
        "11": {
            "class_type": "MiniMaxH3SigmaShift",
            "inputs": {"model": ["10", 0], "shift_video": 1.0, "shift_audio": 1.0},
        },
        # Qwen3-VL-4B text connector (CLIPLoader type=minimax).
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "p-h3-image_text_encoder_int8_convrot.safetensors",
                "type": "minimax",
                "device": "default",
            },
        },
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "p-h3-image_vae_int8_convrot.safetensors"},
        },
        # Prompt + image latent in one node (defaults to 2912x2912 without
        # width/height; game sizes are passed explicitly).
        "5": {
            "class_type": "PH3ImageConditioning",
            "inputs": {"clip": ["30", 0], "prompt": prompt, "width": width, "height": height},
        },
        # Official 8-step sigma grid.
        "6": {
            "class_type": "ManualSigmas",
            "inputs": {"sigmas": _PH3_SIGMAS},
        },
        # No CFG: the negative conditioning input stays unconnected.
        "7": {
            "class_type": "BasicGuider",
            "inputs": {"model": ["11", 0], "conditioning": ["5", 0]},
        },
        "8": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "9": {
            "class_type": "RandomNoise",
            "inputs": {"noise_seed": seed, "control": "fixed"},
        },
        "20": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {
                "noise": ["9", 0],
                "guider": ["7", 0],
                "sampler": ["8", 0],
                "sigmas": ["6", 0],
                "latent_image": ["5", 1],
            },
        },
        "110": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["20", 0], "vae": ["29", 0]},
        },
        "120": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["110", 0]},
        },
    }


def _build_p_h3_w4a8_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """P-H3-Image with the native ComfyUI w4a8 quant (comfy-kitchen kernels)."""
    return _build_p_h3_workflow(prompt, width, height, seed, filename_prefix)


def _build_minimax_h3_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
    unet: str,
) -> dict[str, Any]:
    """Build a MiniMax-H3-Image (official pruned 33B) text-to-image workflow.

    Unlike the PrunaAI P-H3 quants above, the official checkpoint carries the
    6-step PDD sigma grid in its ``config`` metadata, and ComfyUI >= 0.45
    installs it on the model automatically (MiniMaxH3ImageModelSampling) —
    no ManualSigmas / MiniMaxH3SigmaShift nodes. Stock euler/simple at 6
    steps lands exactly on the grid; no CFG (cfg 1.0, no negative prompt).

    Model combination (shared by both UNET quants):
      UNET: minimax_h3_image_pruned_{w4a8,nvfp4}.safetensors
      CLIP: qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors (type=minimax)
      VAE:  minimax_h3_image_vae_fp16.safetensors
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)
    # MiniMaxH3ImageConditioning requires canvas multiples of 32.
    width -= width % 32
    height -= height % 32

    return {
        "10": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": unet, "weight_dtype": "default"},
        },
        # 32B Qwen3-VL text encoder (CLIPLoader type=minimax).
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
                "type": "minimax",
                "device": "default",
            },
        },
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "minimax_h3_image_vae_fp16.safetensors"},
        },
        # Prompt + image latent in one node (defaults to 2048x2048 without
        # width/height; game sizes are passed explicitly).
        "5": {
            "class_type": "MiniMaxH3ImageConditioning",
            "inputs": {"clip": ["30", 0], "prompt": prompt, "width": width, "height": height},
        },
        # 6-step PDD schedule from checkpoint metadata; no CFG (negative left
        # as the same conditioning, ignored at cfg 1.0).
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["10", 0],
                "positive": ["5", 0],
                "negative": ["5", 0],
                "latent_image": ["5", 1],
                "seed": seed,
                "steps": 6,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
            },
        },
        "110": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["29", 0]},
        },
        "120": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["110", 0]},
        },
    }


def _build_minimax_h3_w4a8_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """MiniMax-H3-Image with the official Comfy-Org w4a8 quant."""
    return _build_minimax_h3_workflow(
        prompt, width, height, seed, filename_prefix, "minimax_h3_image_pruned_w4a8.safetensors"
    )


def _build_minimax_h3_nvfp4_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """MiniMax-H3-Image with the LSDJesus NVFP4 quant (Blackwell-only)."""
    return _build_minimax_h3_workflow(
        prompt, width, height, seed, filename_prefix, "minimax_h3_image_pruned_nvfp4.safetensors"
    )


def _build_moss_image_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a MOSS-Image SFT text-to-image workflow (int8_convrot repack).

    Follows the official ComfyUI template (image_moss_image_t2i): the UNET is
    wrapped in SkipLayerGuidanceDiTSimple (single_blocks="22", first half of
    the schedule — MOSS is a single-stream DiT, so only single_layers applies),
    the template's negative prompt is used with true CFG, and latents are
    Flux2-style (EmptyFlux2LatentImage, size rounded to the node's /16 grid).
    The template's TextGenerate prompt upsampler is dropped — our prompts are
    already detailed English captions.

    Model combination:
      UNET: moss_image_sft_int8_convrot.safetensors (``UNETLoader``)
      CLIP: qwen3.5_9b_w4a8_gptq.safetensors (``CLIPLoader``, type=moss_image)
      VAE:  flux2-vae_small.safetensors
      Sampler: 25 steps, cfg 2.5 (true CFG = 2 passes/step), er_sde/simple
    """
    if seed == 0:
        seed = secrets.randbelow(2**63)

    # Negative from the official template
    negative = "nsfw, worst quality, bad anatomy, watermark, jpeg artifact"
    # EmptyFlux2LatentImage requires width/height on a /16 grid
    latent_w = max(16, round(width / 16) * 16)
    latent_h = max(16, round(height / 16) * 16)

    return {
        # int8_convrot UNET (Comfy-Org repack, safetensors)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": "moss_image_sft_int8_convrot.safetensors",
                "weight_dtype": "default",
            },
        },
        # SLG on the uncond pass — official template: layer 22, steps 0-0.5
        "11": {
            "class_type": "SkipLayerGuidanceDiTSimple",
            "inputs": {
                "model": ["10", 0],
                "double_layers": "",
                "single_layers": "22",
                "start_percent": 0.0,
                "end_percent": 0.5,
            },
        },
        # Qwen3.5-9B text encoder (w4a8 GPTQ — template default)
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "qwen3.5_9b_w4a8_gptq.safetensors",
                "type": "moss_image",
                "device": "default",
            },
        },
        # FLUX.2 small VAE
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "flux2-vae_small.safetensors"},
        },
        # Encode prompts (cfg 2.5 = true CFG, so the negative is sampled)
        "27": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["30", 0]},
        },
        "28": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": negative, "clip": ["30", 0]},
        },
        # Flux2-style empty latent on a /16 grid
        "13": {
            "class_type": "EmptyFlux2LatentImage",
            "inputs": {"width": latent_w, "height": latent_h, "batch_size": 1},
        },
        # KSampler — official template: 25 steps, cfg 2.5, er_sde/simple
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 25,
                "cfg": 2.5,
                "sampler_name": "er_sde",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["11", 0],
                "positive": ["27", 0],
                "negative": ["28", 0],
                "latent_image": ["13", 0],
            },
        },
        # Decode latent to image
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["29", 0]},
        },
        # Save image
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["8", 0]},
        },
    }


def _build_moss_image_nvfp4_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build the MOSS-Image workflow with the BennyDaBall NVFP4 quant.

    Same graph and settings as :func:`_build_moss_image_workflow`; only the
    UNET file differs (4.49 GB nvfp4 GPTQ vs 5.41 GB int8-convrot,
    LPIPS vs bf16 0.143 vs 0.094 — the accuracy/speed tradeoff).
    Blackwell-only (GB10 sm_121 is fine); the model card recommends the
    identical 25-step template.
    """
    wf = _build_moss_image_workflow(prompt, width, height, seed, filename_prefix)
    wf["10"]["inputs"]["unet_name"] = "moss_image_sft_nvfp4.safetensors"
    return wf


def _build_ming_image_workflow(
    prompt: str,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
) -> dict[str, Any]:
    """Build a Ming-Image 0.2 Design text-to-image workflow (int8_convrot).

    Follows the official ComfyUI template (image_ming_image_01_design_t2i,
    which defaults to the 0.2 Design model): 6B DiT tuned for design work
    (UI screens, infographics, posters, text-heavy layouts), RGBA output.
    The template's qwen3.8-27B TextGenerate prompt upsampler is dropped —
    our prompts are already detailed English captions.

    Model combination:
      UNET: ming_image_0.2_design_int8_convrot.safetensors (``UNETLoader``)
      CLIP: ming_image_0.2_ling_mini_2.0_w4a8.safetensors
            (``CLIPLoader``, type=qwen_image)
      VAE:  ming_image_vae_bf16.safetensors
      Sampler: 12 steps, cfg 1.0, euler/simple; ModelSamplingFlux 1.15/0.5
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)

    return {
        # int8_convrot UNET (Comfy-Org repack, safetensors)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": "ming_image_0.2_design_int8_convrot.safetensors",
                "weight_dtype": "default",
            },
        },
        # Ling-Mini 2.0 text encoder (w4a8) — loads via the qwen_image type
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": "ming_image_0.2_ling_mini_2.0_w4a8.safetensors",
                "type": "qwen_image",
            },
        },
        # Ming VAE (RGBA output)
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": "ming_image_vae_bf16.safetensors"},
        },
        # Encode prompt — cfg 1.0, so no negative pass
        "27": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["30", 0]},
        },
        # Plain empty latent — official template (EmptyLatentImage, not Flux2/Qwen)
        "13": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        # ModelSamplingFlux — official template: max_shift 1.15, base_shift 0.5
        "11": {
            "class_type": "ModelSamplingFlux",
            "inputs": {
                "model": ["10", 0],
                "max_shift": 1.15,
                "base_shift": 0.5,
                "width": width,
                "height": height,
            },
        },
        # KSampler — official template: 12 steps, no CFG, euler/simple
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 12,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["11", 0],
                "positive": ["27", 0],
                "negative": ["27", 0],
                "latent_image": ["13", 0],
            },
        },
        # Decode latent to image
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["29", 0]},
        },
        # Save image
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["8", 0]},
        },
    }


# Registry mapping comfyui_config.ModelConfig.builder -> workflow builder fn.
# Each builder has the signature (prompt, width, height, seed, filename_prefix)
# and returns a ComfyUI API workflow dict.
_TXT2IMG_BUILDERS = {
    "z_image_turbo": _build_zimage_turbo_workflow,
    "flux2_klein_4b": _build_flux2_klein_workflow,
    "ideogram_4_6_q4_km": _build_ideogram_4_6_gguf_workflow,
    "flux3_klein": _build_flux3_klein_workflow,
    "flux3_klein_nvfp4": _build_flux3_klein_nvfp4_workflow,
    "llada_image_turbo": _build_llada_turbo_workflow,
    "qwen_image_2512": _build_qwen_image_2512_workflow,
    "qwen_image_2_1": _build_qwen_image_21_workflow,
    "qwen_image_2_1_uncensored_nvfp4": _build_qwen_image_21_uncensored_nvfp4_workflow,
    "qwen_image_2_1_viggle_turbo": _build_qwen_image_21_viggle_turbo_workflow,
    "p_h3_w4a8": _build_p_h3_w4a8_workflow,
    "minimax_h3_w4a8": _build_minimax_h3_w4a8_workflow,
    "minimax_h3_nvfp4": _build_minimax_h3_nvfp4_workflow,
    "moss_image": _build_moss_image_workflow,
    "moss_image_nvfp4": _build_moss_image_nvfp4_workflow,
    "ming_image_0_2": _build_ming_image_workflow,
}

def _build_p_h3_edit_workflow(
    instruction: str,
    character_filename: str,
    background_filename: str | None,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
    cfg: EditModelConfig,
    *,
    species_category: str = "",
    pose_filename: str | None = None,
) -> dict[str, Any]:
    """Build a P-H3-Image instruction-edit workflow (character in scene).

    Same contract as :func:`_build_qwen_edit_workflow` on the MiniMax-H3
    33B backbone: 8-step sigma grid, euler, no CFG. PH3ImageConditioning
    edits image_1 and treats later images as references, so the background
    (the canvas the character is composed into) is image_1 and the avatar
    is image_2. Runtime instructions follow the Qwen-Image-Edit convention
    ("Picture 1" = character, "Picture 2" = background), so the picture
    numbers are swapped here; the node prefixes "Edit <Picture 1>. "
    itself. Without a background the avatar alone is image_1 and the
    numbers already line up.

    ``species_category`` is accepted for builder-signature parity and unused.
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)
    # PH3ImageConditioning requires canvas multiples of 32; with width/height
    # set, the latent is exactly that size (refs are scaled to fit).
    width -= width % 32
    height -= height % 32

    if background_filename:
        # character "Picture 1" -> <Picture 2>, background "Picture 2" -> <Picture 1>
        prompt = (
            instruction.replace("Picture 2", "\x00P2\x00")
            .replace("Picture 1", "<Picture 2>")
            .replace("\x00P2\x00", "<Picture 1>")
        )
        cond_images = {"images.image_1": ["41", 0], "images.image_2": ["42", 0]}
    else:
        prompt = instruction.replace("Picture 1", "<Picture 1>")
        cond_images = {"images.image_1": ["42", 0]}

    workflow: dict[str, Any] = {
        "10": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": cfg.unet, "weight_dtype": "default"},
        },
        "11": {
            "class_type": "MiniMaxH3SigmaShift",
            "inputs": {"model": ["10", 0], "shift_video": 1.0, "shift_audio": 1.0},
        },
        # Qwen3-VL-4B text connector (sees the refs through vision slots).
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": cfg.clip, "type": "minimax", "device": "default"},
        },
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": cfg.vae},
        },
        # Background: the image being edited (absent without a background).
        "41": {
            "class_type": "LoadImage",
            "inputs": {"image": background_filename},
        },
        # Character avatar: identity reference.
        "42": {
            "class_type": "LoadImage",
            "inputs": {"image": character_filename},
        },
        "5": {
            "class_type": "PH3ImageConditioning",
            "inputs": {
                "clip": ["30", 0],
                "vae": ["29", 0],
                "prompt": prompt,
                "width": width,
                "height": height,
                **cond_images,
            },
        },
        "6": {"class_type": "ManualSigmas", "inputs": {"sigmas": _PH3_SIGMAS}},
        "7": {
            "class_type": "BasicGuider",
            "inputs": {"model": ["11", 0], "conditioning": ["5", 0]},
        },
        "8": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "9": {
            "class_type": "RandomNoise",
            "inputs": {"noise_seed": seed, "control": "fixed"},
        },
        "20": {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {
                "noise": ["9", 0],
                "guider": ["7", 0],
                "sampler": ["8", 0],
                "sigmas": ["6", 0],
                "latent_image": ["5", 1],
            },
        },
        "110": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["20", 0], "vae": ["29", 0]},
        },
        "120": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["110", 0]},
        },
    }
    if not background_filename:
        del workflow["41"]
    return workflow


def _build_minimax_h3_edit_workflow(
    instruction: str,
    character_filename: str,
    background_filename: str | None,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
    cfg: EditModelConfig,
    *,
    species_category: str = "",
    pose_filename: str | None = None,
) -> dict[str, Any]:
    """Build a MiniMax-H3-Image instruction-edit workflow (character in scene).

    Same contract as :func:`_build_p_h3_edit_workflow` on the official pruned
    MiniMax-H3-Image backbone: 6-step PDD schedule from checkpoint metadata
    (KSampler, euler/simple, no ManualSigmas), no CFG. MiniMaxH3ImageConditioning
    edits image_1 and treats later images as references, so the background
    (the canvas the character is composed into) is image_1 and the avatar is
    image_2. Runtime instructions follow the Qwen-Image-Edit convention
    ("Picture 1" = character, "Picture 2" = background), so the picture
    numbers are swapped here and an explicit "Edit <Picture 1>. " prefix is
    added — unlike PH3ImageConditioning the node does not prepend it itself.

    ``species_category`` is accepted for builder-signature parity and unused.
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)
    # MiniMaxH3ImageConditioning requires canvas multiples of 32.
    width -= width % 32
    height -= height % 32

    if background_filename:
        # character "Picture 1" -> <Picture 2>, background "Picture 2" -> <Picture 1>
        prompt = (
            "Edit <Picture 1>. "
            + instruction.replace("Picture 2", "\x00P2\x00")
            .replace("Picture 1", "<Picture 2>")
            .replace("\x00P2\x00", "<Picture 1>")
        )
        cond_images = {"images.image_1": ["41", 0], "images.image_2": ["42", 0]}
    else:
        prompt = "Edit <Picture 1>. " + instruction.replace("Picture 1", "<Picture 1>")
        cond_images = {"images.image_1": ["42", 0]}

    workflow: dict[str, Any] = {
        "10": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": cfg.unet, "weight_dtype": "default"},
        },
        # 32B Qwen3-VL text encoder (sees the refs through vision slots).
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": cfg.clip, "type": "minimax", "device": "default"},
        },
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": cfg.vae},
        },
        # Background: the image being edited (absent without a background).
        "41": {
            "class_type": "LoadImage",
            "inputs": {"image": background_filename},
        },
        # Character avatar: identity reference.
        "42": {
            "class_type": "LoadImage",
            "inputs": {"image": character_filename},
        },
        "5": {
            "class_type": "MiniMaxH3ImageConditioning",
            "inputs": {
                "clip": ["30", 0],
                "vae": ["29", 0],
                "prompt": prompt,
                "width": width,
                "height": height,
                **cond_images,
            },
        },
        # 6-step PDD schedule from checkpoint metadata; no CFG.
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["10", 0],
                "positive": ["5", 0],
                "negative": ["5", 0],
                "latent_image": ["5", 1],
                "seed": seed,
                "steps": 6,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
            },
        },
        "110": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["29", 0]},
        },
        "120": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["110", 0]},
        },
    }
    if not background_filename:
        del workflow["41"]
    return workflow


def _build_moss_edit_workflow(
    instruction: str,
    character_filename: str,
    background_filename: str | None,
    width: int,
    height: int,
    seed: int,
    filename_prefix: str,
    cfg: EditModelConfig,
    *,
    species_category: str = "",
    pose_filename: str | None = None,
) -> dict[str, Any]:
    """Build a MOSS-Image instruction-edit workflow (character in scene).

    Follows the official image_moss_image_edit template: the int8 SFT UNET
    carries the rank-64 edit LoRA (LoraLoaderModelOnly, strength 1.0) wrapped
    in SLG over the whole schedule; both the positive and the negative prompt
    go through TextEncodeMOSSImageEdit with the same references (the node
    appends "Picture N:" markers and, with the VAE connected, the reference
    latents — the negative must mirror that structure). The node's autogrow
    slots are 0-based (images.image_0), unlike Qwen-Image-2.1's image_1 —
    character is image_0 = "Picture 1", background image_1 = "Picture 2",
    matching the runtime instruction convention (no rewording needed).

    References are scaled to 1 MP on a /16 grid as in the template; the
    latent canvas is the requested output size. KSampler: 30 steps, cfg 4,
    euler/normal.

    ``species_category`` is accepted for builder-signature parity and unused.
    """
    if seed == 0:
        seed = secrets.randbelow(2**63 + 1)
    # EmptyFlux2LatentImage requires width/height on a /16 grid
    width -= width % 16
    height -= height % 16
    negative = "nsfw, worst quality, bad anatomy, watermark, jpeg artifact"

    workflow: dict[str, Any] = {
        # int8 SFT UNET (edit LoRA untested on the NVFP4 file — int8 only)
        "10": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": cfg.unet, "weight_dtype": "default"},
        },
        # Rank-64 edit LoRA at trained strength
        "31": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": ["10", 0],
                "lora_name": cfg.lora,
                "strength_model": 1.0,
            },
        },
        # SLG on the uncond pass — official edit template: layer 22, full schedule
        "32": {
            "class_type": "SkipLayerGuidanceDiTSimple",
            "inputs": {
                "model": ["31", 0],
                "double_layers": "",
                "single_layers": "22",
                "start_percent": 0.0,
                "end_percent": 1.0,
            },
        },
        # Qwen3.5-9B text encoder (sees the refs through vision slots)
        "30": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": cfg.clip, "type": "moss_image", "device": "default"},
        },
        "29": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": cfg.vae},
        },
        # Character avatar: scaled to 1 MP like the template's reference
        # (resolution_steps=16 rounds the result onto a /16 grid)
        "41": {
            "class_type": "LoadImage",
            "inputs": {"image": character_filename},
        },
        "51": {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {
                "upscale_method": "lanczos",
                "megapixels": 1,
                "resolution_steps": 16,
                "image": ["41", 0],
            },
        },
        # Conditioning: instruction / negative + references (both encoded the
        # same way so the negative mirrors the reference latents).
        "39": {
            "class_type": "TextEncodeMOSSImageEdit",
            "inputs": {
                "clip": ["30", 0],
                "prompt": instruction,
                "vae": ["29", 0],
                "edit_format": "Moss-Image-Edit",
                "images.image_0": ["51", 0],
                "image_strength": 1.0,
            },
        },
        "36": {
            "class_type": "TextEncodeMOSSImageEdit",
            "inputs": {
                "clip": ["30", 0],
                "prompt": negative,
                "vae": ["29", 0],
                "edit_format": "Moss-Image-Edit",
                "images.image_0": ["51", 0],
                "image_strength": 1.0,
            },
        },
        # Latent canvas at the requested output size
        "28": {
            "class_type": "EmptyFlux2LatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        # KSampler — official edit template: 30 steps, cfg 4, euler/normal
        "37": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": 30,
                "cfg": 4.0,
                "sampler_name": "euler",
                "scheduler": "normal",
                "denoise": 1.0,
                "model": ["32", 0],
                "positive": ["39", 0],
                "negative": ["36", 0],
                "latent_image": ["28", 0],
            },
        },
        "110": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["37", 0], "vae": ["29", 0]},
        },
        "120": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": filename_prefix, "images": ["110", 0]},
        },
    }
    if background_filename:
        workflow["42"] = {
            "class_type": "LoadImage",
            "inputs": {"image": background_filename},
        }
        workflow["52"] = {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {
                "upscale_method": "lanczos",
                "megapixels": 1,
                "resolution_steps": 16,
                "image": ["42", 0],
            },
        }
        workflow["39"]["inputs"]["images.image_1"] = ["52", 0]
        workflow["36"]["inputs"]["images.image_1"] = ["52", 0]
    return workflow


# Registry mapping comfyui_config.EditModelConfig.builder -> edit workflow
# builder fn. Each builder takes (instruction, character_filename,
# background_filename, width, height, seed, filename_prefix, cfg, *,
# species_category) where cfg is the EditModelConfig carrying the file refs.
_EDIT_BUILDERS = {
    "qwen_image_edit": _build_qwen_edit_workflow,
    "qwen_image_edit_21": _build_qwen_edit_21_workflow,
    "qwen_image_edit_21_viggle_turbo": _build_qwen_edit_21_viggle_turbo_workflow,
    "p_h3_edit": _build_p_h3_edit_workflow,
    "minimax_h3_edit": _build_minimax_h3_edit_workflow,
    "moss_edit": _build_moss_edit_workflow,
}

# Builders that stage additional action participants (Pictures 4..N+3 via the
# TextEncodeQwenImage21 autogrow slots). Other edit builders have no slot
# contract for them, so generate_character_in_scene drops the extras there.
_PARTICIPANT_EDIT_BUILDERS = frozenset({
    _build_qwen_edit_21_workflow,
    _build_qwen_edit_21_viggle_turbo_workflow,
})

# Multi-reference (crew-bridge/outcome) scenes are Qwen-Image-2.1-family only
# (TextEncodeQwenImage21 reference slots); the txt2img kind resolves to one of
# these keys when that family is selected, any other key falls back to the
# 25-step base 2.1 workflow.
_MULTIREF_BUILDERS = {
    "qwen_image_2_1": _build_qwen_image_21_multiref_workflow,
    "qwen_image_2_1_viggle_turbo": _build_qwen_image_21_viggle_turbo_multiref_workflow,
}

# img2img builders are instance methods (they live on ImageGenerator because
# they share VAE/CLIP nodes with the txt2img path). Dispatch is done by
# builder-key -> method name in _IMG2IMG_BUILDER_METHODS below.
_IMG2IMG_BUILDER_METHODS = {
    "z_image_turbo": "_build_img2img_workflow",
    "flux2_klein_4b": "_build_flux2_klein_img2img_workflow",
    "flux3_klein": "_build_flux3_klein_img2img_workflow",
    "flux3_klein_nvfp4": "_build_flux3_klein_nvfp4_img2img_workflow",
    "llada_image_turbo": "_build_llada_img2img_workflow",
}


class ImageGenerator:
    """
    Generates images using ComfyUI API directly via Z-Image Turbo model.
    """

    def __init__(self):
        self.comfyui_url = os.getenv("COMFYUI_URL", "http://comfyui:8188")
        self.client_id = str(uuid.uuid4())

    async def _queue_prompt(
        self,
        workflow: dict[str, Any],
        *,
        kind: str | None,
        ctx_game: str,
        ctx_player: str,
        ctx_turn: str,
    ) -> str:
        """Submit a workflow to ComfyUI /prompt endpoint and return the prompt_id."""
        payload = {
            "prompt": workflow,
            "client_id": self.client_id,
        }

        # Detailed workflow JSON is written to a dedicated log file by the
        # caller (generate_image).  Only emit a compact one-liner here.

        # Retry logic for transient failures (DNS, connection refused, etc.)
        max_retries = 3
        last_error = None
        for attempt in range(max_retries):
            try:
                async with (
                    aiohttp.ClientSession() as session,
                    session.post(
                        f"{self.comfyui_url}/prompt",
                        json=payload,
                        timeout=aiohttp.ClientTimeout(total=30),
                    ) as resp,
                ):
                    if resp.status != 200:
                        error_text = await resp.text()
                        raise Exception(f"ComfyUI /prompt error {resp.status}: {error_text}")
                    response_text = await resp.text()
                    if not response_text or not response_text.strip():
                        raise Exception(f"ComfyUI /prompt returned empty response (status {resp.status})")
                    try:
                        result = await resp.json()
                    except (aiohttp.ContentTypeError, json.JSONDecodeError) as e:
                        raise Exception(f"ComfyUI /prompt returned non-JSON response: {response_text}") from e
                    prompt_id = result.get("prompt_id")
                    if not prompt_id:
                        raise Exception(f"ComfyUI /prompt response missing prompt_id: {result}")
                    logger.info(f"ComfyUI prompt queued: {prompt_id}")
                    return prompt_id
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                last_error = e
                if attempt < max_retries - 1:
                    wait_time = 2**attempt  # 1s, 2s, 4s backoff
                    logger.warning(f"ComfyUI connection failed (attempt {attempt + 1}/{max_retries}): {e}. Retrying in {wait_time}s...")
                    await asyncio.sleep(wait_time)
                else:
                    logger.error(f"ComfyUI connection failed after {max_retries} attempts: {last_error}", exc_info=True)

        raise Exception(f"Failed to connect to ComfyUI after {max_retries} attempts: {last_error}")

    async def _wait_for_completion(self, prompt_id: str, timeout: int) -> dict[str, Any]:
        """Wait for ComfyUI to finish processing a prompt via /history endpoint."""
        start = asyncio.get_event_loop().time()
        while (asyncio.get_event_loop().time() - start) < timeout:
            async with (
                aiohttp.ClientSession() as session,
                session.get(
                    f"{self.comfyui_url}/history/{prompt_id}",
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp,
            ):
                if resp.status == 200:
                    response_text = await resp.text()
                    if not response_text or not response_text.strip():
                        await asyncio.sleep(2)
                        continue
                    try:
                        history = await resp.json()
                    except (aiohttp.ContentTypeError, json.JSONDecodeError):
                        await asyncio.sleep(2)
                        continue
                    if prompt_id in history:
                        status = history[prompt_id].get("status", {})
                        if status.get("completed", False) or status.get("status_str") == "success":
                            elapsed = asyncio.get_event_loop().time() - start
                            outputs = history[prompt_id].get("outputs", {})
                            logger.info(f"ComfyUI prompt {prompt_id} completed in {elapsed:.1f}s")
                            return outputs
                        elif status.get("status_str") == "error":
                            raise Exception(f"ComfyUI execution error: {status}")
            await asyncio.sleep(2)

        raise TimeoutError(f"ComfyUI prompt {prompt_id} timed out after {timeout}s")

    def _extract_image_url(self, outputs: dict[str, Any]) -> str | None:
        """Extract image URL from ComfyUI outputs."""
        for _node_id, node_output in outputs.items():
            images = node_output.get("images", [])
            if images:
                img = images[0]
                filename = img.get("filename", "")
                subfolder = img.get("subfolder", "")
                img_type = img.get("type", "output")
                return f"{self.comfyui_url}/view?filename={filename}&subfolder={subfolder}&type={img_type}"
        return None

    async def generate_image(
        self,
        prompt: str,
        filename_prefix: str,
        width: int,
        height: int,
        *,
        max_retries: int,
        game_id: str | None,
        player_id: str | None,
        turn: int | None,
        kind: str | None,
    ) -> str | None:
        """Generate an image via ComfyUI using Z-Image Turbo with retry.

        On each retry the seed is randomized, so a transient failure or
        bad output will produce a different image on the next attempt.

        Args:
            prompt: Detailed image generation prompt (English)
            filename_prefix: Prefix for output filename
            width: Image width (multiple of 16)
            height: Image height (multiple of 16)
            max_retries: Number of generation attempts before giving up.
            game_id: Game identifier for log file naming.
            player_id: Player identifier for log file naming.
            turn: Turn number for log file naming.
            kind: Call type descriptor for log file naming.

        Returns:
            URL of the generated image, or None on failure
        """
        ctx_game = game_id or "none"
        ctx_player = str(player_id) if player_id else ""
        ctx_turn = str(turn) if turn is not None else "0"

        model_key = resolve_txt2img_model(kind)
        model_cfg = get_model_config(model_key)
        build_workflow = _TXT2IMG_BUILDERS[model_cfg.builder]

        logger.info(
            "ComfyUI [%s] game=%s player=%s turn=%s | model=%s | size=%dx%d prefix=%s retries=%d",
            kind or "unspecified",
            ctx_game,
            ctx_player,
            ctx_turn,
            model_cfg.label,
            width,
            height,
            filename_prefix,
            max_retries,
        )

        logger.info(f"[IMAGE] Generating image via {model_cfg.label}")
        logger.info(f"[IMAGE] Size: {width}x{height}, max_retries={max_retries}")
        logger.info(f"[IMAGE] Acquiring ComfyUI semaphore ({_image_semaphore._value}/{COMFYUI_IMAGE_CONCURRENCY} slots available)...")

        async with _image_semaphore:
            logger.info("[IMAGE] Semaphore acquired, starting generation")
            for attempt in range(1, max_retries + 1):
                try:
                    workflow = build_workflow(
                        prompt=prompt,
                        width=width,
                        height=height,
                        seed=0,
                        filename_prefix=filename_prefix,
                    )

                    comfyui_req = (
                        f"Model: {model_cfg.label}\n"
                        f"Size: {width}x{height}\n"
                        f"Filename prefix: {filename_prefix}\n"
                        f"Attempt: {attempt}/{max_retries}\n\n"
                        f"--- PROMPT ---\n{prompt}\n\n"
                        f"--- WORKFLOW JSON ---\n{json.dumps(workflow, indent=2, ensure_ascii=False)}"
                    )
                    write_comfyui_log(
                        game_id=ctx_game,
                        player_id=ctx_player,
                        turn=ctx_turn,
                        kind=kind or "unspecified",
                        log_type="request",
                        content=comfyui_req,
                    )

                    prompt_id = await self._queue_prompt(workflow, kind=kind, ctx_game=ctx_game, ctx_player=ctx_player, ctx_turn=ctx_turn)
                    outputs = await self._wait_for_completion(prompt_id, timeout=COMFYUI_WAIT_TIMEOUT)
                    image_url = self._extract_image_url(outputs)

                    if image_url:
                        write_comfyui_log(
                            game_id=ctx_game,
                            player_id=ctx_player,
                            turn=ctx_turn,
                            kind=kind or "unspecified",
                            log_type="response",
                            content=f"URL: {image_url}\nPrompt ID: {prompt_id}",
                        )
                        logger.info(
                            "ComfyUI [%s] OK game=%s player=%s turn=%s | attempt=%d | url=%s",
                            kind or "unspecified",
                            ctx_game,
                            ctx_player,
                            ctx_turn,
                            attempt,
                            image_url,
                        )
                        return image_url
                    elif attempt < max_retries:
                        logger.warning(f"[IMAGE] No image in ComfyUI output (attempt {attempt}/{max_retries}), retrying...")
                    else:
                        logger.warning(f"[IMAGE] No image in ComfyUI output after {max_retries} attempts, giving up")

                except Exception as e:
                    logger.error(f"[IMAGE] Generation attempt {attempt}/{max_retries} failed: {e}", exc_info=True)
                    if attempt < max_retries:
                        wait = 2**attempt  # 2s, 4s, 8s backoff
                        logger.info(f"[IMAGE] Retrying in {wait}s...")
                        await asyncio.sleep(wait)
                    else:
                        logger.error(f"[IMAGE] All {max_retries} attempts exhausted, giving up", exc_info=True)
        return None

    async def generate_avatar_image(
        self,
        prompt: str,
        filename_prefix: str,
        width: int,
        height: int,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | None,
        kind: str | None,
    ) -> str | None:
        """Generate a character avatar as an RGBA cutout on a transparent background.

        Qwen-Image-2.1 only activates its native alpha channel when the prompt
        follows the official transparent-image template, so the template is
        wrapped around the character description here (deterministically —
        the LLM-authored part describes the character only). Avatars are then
        clean reference cutouts for multi-reference scene composition, with no
        baked-in environment.
        """
        wrapped_prompt = (
            "This is an RGBA image with transparency.\n"
            f"{prompt}\n"
            "The image has alpha channel."
        )
        return await self.generate_image(
            prompt=wrapped_prompt,
            filename_prefix=filename_prefix,
            width=width,
            height=height,
            max_retries=3,
            game_id=game_id,
            player_id=player_id,
            turn=turn,
            kind=kind,
        )

    async def generate_scene_image(
        self,
        prompt: str,
        filename_prefix: str,
        width: int,
        height: int,
        *,
        game_id: str | None,
        player_id: str | None,
        turn: int | None,
        kind: str | None,
    ) -> str | None:
        """Generate a scene image via ComfyUI."""
        return await self.generate_image(
            prompt=prompt,
            filename_prefix=filename_prefix,
            width=width,
            height=height,
            max_retries=3,
            game_id=game_id,
            player_id=player_id,
            turn=turn,
            kind=kind,
        )

    @staticmethod
    def _extract_filename_from_url(url: str) -> str | None:
        """Extract the filename from a ComfyUI /view URL.

        Since input/ and output/ are now the same directory on disk,
        we can reference avatar files directly by their output filename.
        Also handles subfolder paths for game-scoped images.

        Args:
            url: ComfyUI view URL like
                 http://comfyui:8188/view?filename=avatar_281412419_00001_.png&subfolder=default_game&type=output

        Returns:
            A path like ``default_game/avatar_281412419_00001_.png`` for LoadImage,
            or None on failure.
        """
        try:
            parsed = urlparse(url)
            params = parse_qs(parsed.query)
            filenames = params.get("filename")
            subfolders = params.get("subfolder")
            if filenames and filenames[0]:
                fn = filenames[0]
                if subfolders and subfolders[0]:
                    return f"{subfolders[0]}/{fn}"
                return fn
        except Exception:
            logger.warning("Failed to extract filename from ComfyUI output", exc_info=True)
        return None

    def _build_img2img_workflow(
        self,
        prompt: str,
        reference_filename: str,
        denoise: float,
        width: int,
        height: int,
        seed: int,
        filename_prefix: str,
    ) -> dict[str, Any]:
        """Build a Z-Image Turbo img2img workflow using reference image as latent.

        Encodes the reference image into VAE latent space, then uses that
        as the starting latent for partial denoising (denoise=0.75 by default).
        This allows the CLIP conditioning to substantially change the scene/action
        while still retaining some character appearance from the reference.

        Args:
            prompt: Text prompt for the scene
            reference_filename: Uploaded filename in ComfyUI input folder
            width, height: Output dimensions
            seed: Random seed (0 = randomize)
            denoise: How much to denoise (0.0=no change, 1.0=completely new)
            filename_prefix: Output filename prefix

        Returns:
            ComfyUI workflow dict ready for /prompt API
        """
        if seed == 0:
            seed = secrets.randbelow(2**63 + 1)

        return {
            # Load reference image (uploaded to ComfyUI input folder)
            "40": {
                "class_type": "LoadImage",
                "inputs": {
                    "image": reference_filename,
                },
            },
            # VAE Encode reference image to latent space
            "41": {
                "class_type": "VAEEncode",
                "inputs": {
                    "pixels": ["40", 0],
                    "vae": ["29", 0],
                },
            },
            # Load UNET model (Z-Image Turbo)
            "28": {
                "class_type": "UNETLoader",
                "inputs": {
                    "unet_name": "z_image_turbo_bf16.safetensors",
                    "weight_dtype": "default",
                },
            },
            # Load CLIP text encoder - Qwen for Z-Image Turbo
            "30": {
                "class_type": "CLIPLoader",
                "inputs": {
                    "clip_name": "qwen_3_4b.safetensors",
                    "type": "lumina2",
                },
            },
            # Load VAE
            "29": {
                "class_type": "VAELoader",
                "inputs": {
                    "vae_name": "ae.safetensors",
                },
            },
            # Encode positive prompt
            "27": {
                "class_type": "CLIPTextEncode",
                "inputs": {
                    "text": prompt,
                    "clip": ["30", 0],
                },
            },
            # Apply AuraFlow sampling (required for Z-Image Turbo)
            "11": {
                "class_type": "ModelSamplingAuraFlow",
                "inputs": {
                    "model": ["28", 0],
                    "shift": 3.0,
                },
            },
            # KSampler — img2img with partial denoising
            # Latent comes from VAEEncode of reference image (node 41).
            # denoise=0.75 adds ~75% noise: CLIP prompt has ~6 effective steps
            # to reshape the image into the new scene/action while still
            # retaining some character structure from the reference.
            "3": {
                "class_type": "KSampler",
                "inputs": {
                    "seed": seed,
                    "steps": 8,
                    "cfg": 1.0,
                    "sampler_name": "res_multistep",
                    "scheduler": "simple",
                    "denoise": denoise,
                    "model": ["11", 0],
                    "positive": ["27", 0],
                    "negative": ["33", 0],
                    "latent_image": ["41", 0],
                },
            },
            # ConditioningZeroOut for negative (required by Z-Image Turbo)
            "33": {
                "class_type": "ConditioningZeroOut",
                "inputs": {
                    "conditioning": ["27", 0],
                },
            },
            # Decode latent to image
            "8": {
                "class_type": "VAEDecode",
                "inputs": {
                    "samples": ["3", 0],
                    "vae": ["29", 0],
                },
            },
            # Save image
            "9": {
                "class_type": "SaveImage",
                "inputs": {
                    "filename_prefix": filename_prefix,
                    "images": ["8", 0],
                },
            },
        }

    def _build_flux2_klein_img2img_workflow(
        self,
        prompt: str,
        reference_filename: str,
        denoise: float,
        width: int,
        height: int,
        seed: int,
        filename_prefix: str,
    ) -> dict[str, Any]:
        """Build a FLUX.2 [klein] 4B distilled GGUF img2img workflow.

        Mirrors :meth:`_build_flux2_klein_workflow` but starts from a
        VAE-encoded reference latent (the avatar) instead of an empty latent,
        so the action prompt reshapes the scene while retaining character
        structure.

        Uses the same FLUX.2 node set: Qwen3-4B CLIP (type=flux2),
        flux2-vae, EmptyFlux2LatentImage node type for 128-channel latents,
        ModelSamplingFlux, 4-step distilled sampling.
        """
        if seed == 0:
            seed = secrets.randbelow(2**63 + 1)

        return {
            # Load reference image (uploaded to ComfyUI input folder)
            "40": {
                "class_type": "LoadImage",
                "inputs": {"image": reference_filename},
            },
            # VAE Encode reference image to latent space
            "41": {
                "class_type": "VAEEncode",
                "inputs": {"pixels": ["40", 0], "vae": ["29", 0]},
            },
            # Load GGUF UNET (ComfyUI-GGUF custom node)
            "10": {
                "class_type": "UnetLoaderGGUF",
                "inputs": {"unet_name": "flux-2-klein-4b-Q4_K_S.gguf"},
            },
            # CLIP text encoder: Qwen3-4B, type=flux2
            "30": {
                "class_type": "CLIPLoader",
                "inputs": {
                    "clip_name": "qwen_3_4b.safetensors",
                    "type": "flux2",
                },
            },
            # Load VAE (flux2-specific)
            "29": {
                "class_type": "VAELoader",
                "inputs": {"vae_name": "flux2-vae.safetensors"},
            },
            # Encode positive prompt
            "27": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": prompt, "clip": ["30", 0]},
            },
            # ModelSamplingFlux — shift computed from resolution
            "11": {
                "class_type": "ModelSamplingFlux",
                "inputs": {
                    "model": ["10", 0],
                    "max_shift": 1.15,
                    "base_shift": 0.5,
                    "width": width,
                    "height": height,
                },
            },
            # KSampler — img2img with partial denoising.
            # Latent comes from VAEEncode of reference image (node 41).
            "3": {
                "class_type": "KSampler",
                "inputs": {
                    "seed": seed,
                    "steps": 4,
                    "cfg": 1.0,
                    "sampler_name": "euler",
                    "scheduler": "simple",
                    "denoise": denoise,
                    "model": ["11", 0],
                    "positive": ["27", 0],
                    "negative": ["33", 0],
                    "latent_image": ["41", 0],
                },
            },
            # ConditioningZeroOut for negative (distilled FLUX uses empty negative)
            "33": {
                "class_type": "ConditioningZeroOut",
                "inputs": {"conditioning": ["27", 0]},
            },
            # Decode latent to image
            "8": {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["3", 0], "vae": ["29", 0]},
            },
            # Save image
            "9": {
                "class_type": "SaveImage",
                "inputs": {
                    "filename_prefix": filename_prefix,
                    "images": ["8", 0],
                },
            },
        }

    def _build_flux3_klein_img2img_workflow(
        self,
        prompt: str,
        reference_filename: str,
        denoise: float,
        width: int,
        height: int,
        seed: int,
        filename_prefix: str,
    ) -> dict[str, Any]:
        """Build a FLUX.3 [klein] distilled int8 img2img workflow.

        Mirrors :meth:`_build_flux3_klein_workflow` but starts from a
        VAE-encoded reference latent (the avatar) instead of an empty latent,
        so the action prompt reshapes the scene while retaining character
        structure.
        """
        if seed == 0:
            seed = secrets.randbelow(2**63 + 1)

        return {
            # Load reference image (uploaded to ComfyUI input folder)
            "40": {
                "class_type": "LoadImage",
                "inputs": {"image": reference_filename},
            },
            # VAE Encode reference image to latent space
            "41": {
                "class_type": "VAEEncode",
                "inputs": {"pixels": ["40", 0], "vae": ["29", 0]},
            },
            # Load UNET (int8 convrot quant)
            "10": {
                "class_type": "UNETLoader",
                "inputs": {
                    "unet_name": "flux3-image-klein-int8-convrot.safetensors",
                    "weight_dtype": "default",
                },
            },
            # CLIP text encoder: Qwen3-VL-4B, type=flux3
            "30": {
                "class_type": "CLIPLoader",
                "inputs": {
                    "clip_name": "qwen3vl_4b_int8_convrot.safetensors",
                    "type": "flux3",
                },
            },
            # Load VAE (shared with FLUX.2 klein)
            "29": {
                "class_type": "VAELoader",
                "inputs": {"vae_name": "flux2-vae.safetensors"},
            },
            # Encode prompt
            "27": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": prompt, "clip": ["30", 0]},
            },
            # Empty negative — unused at cfg 1.0
            "28": {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": "", "clip": ["30", 0]},
            },
            # ModelSamplingFlux — official template: max_shift = base_shift = ln(16)
            "11": {
                "class_type": "ModelSamplingFlux",
                "inputs": {
                    "model": ["10", 0],
                    "max_shift": 2.7726,
                    "base_shift": 2.7726,
                    "width": width,
                    "height": height,
                },
            },
            # KSampler — img2img with partial denoising.
            # Latent comes from VAEEncode of reference image (node 41).
            "3": {
                "class_type": "KSampler",
                "inputs": {
                    "seed": seed,
                    "steps": 16,
                    "cfg": 1.0,
                    "sampler_name": "euler",
                    "scheduler": "simple",
                    "denoise": denoise,
                    "model": ["11", 0],
                    "positive": ["27", 0],
                    "negative": ["28", 0],
                    "latent_image": ["41", 0],
                },
            },
            # Decode latent to image
            "8": {
                "class_type": "VAEDecode",
                "inputs": {"samples": ["3", 0], "vae": ["29", 0]},
            },
            # Save image
            "9": {
                "class_type": "SaveImage",
                "inputs": {
                    "filename_prefix": filename_prefix,
                    "images": ["8", 0],
                },
            },
        }

    def _build_flux3_klein_nvfp4_img2img_workflow(
        self,
        prompt: str,
        reference_filename: str,
        denoise: float,
        width: int,
        height: int,
        seed: int,
        filename_prefix: str,
    ) -> dict[str, Any]:
        """FLUX.3 [klein] img2img with the NVFP4 UNET quant.

        Same graph as :meth:`_build_flux3_klein_img2img_workflow`; only the
        UNET file differs (see :func:`_build_flux3_klein_nvfp4_workflow`).
        """
        wf = self._build_flux3_klein_img2img_workflow(
            prompt, reference_filename, denoise, width, height, seed, filename_prefix,
        )
        wf["10"]["inputs"]["unet_name"] = "flux3-image-klein-nvfp4.safetensors"
        return wf

    def _build_llada_img2img_workflow(
        self,
        prompt: str,
        reference_filename: str,
        denoise: float,
        width: int,
        height: int,
        seed: int,
        filename_prefix: str,
    ) -> dict[str, Any]:
        """Build a LLaDA-Image-Turbo img2img workflow via native editing.

        LLaDA has no KSampler/latent pipeline to partially denoise, so the
        classic VAEEncode + partial-denoise img2img path does not apply.
        Instead the reference image (the avatar) goes through the model's
        native ``generation_mode="editing"`` path (SigVQ image conditioning),
        reshaped by the prompt — closer to instruction editing than to
        denoise-strength img2img, so ``denoise`` is ignored.

        The editing path requires width/height divisible by 32 (all game
        image sizes — 768/1024/576 — satisfy this).
        """
        if seed == 0:
            seed = secrets.randbelow(2**63)

        return {
            # Monolithic pipeline loader (same files as the txt2img builder)
            "1": {
                "class_type": "LLaDAImageLoader",
                "inputs": {
                    "diffusion_model": "LLaDA-Image-Turbo-INT8.safetensors",
                    "text_encoder": "LLaDA-Image-Turbo-text_encoder-Q4_K_M.gguf",
                    "vae": "LLaDa_VAE.safetensors",
                    "dtype": "bfloat16",
                    "offload": "cuda",
                },
            },
            # Load reference image (uploaded to ComfyUI input folder)
            "40": {
                "class_type": "LoadImage",
                "inputs": {"image": reference_filename},
            },
            # Native editing (Turbo: 4 steps, guidance 1.0)
            "3": {
                "class_type": "LLaDAImageEdit",
                "inputs": {
                    "pipeline": ["1", 0],
                    "image": ["40", 0],
                    "prompt": prompt,
                    "width": width,
                    "height": height,
                    "steps": 4,
                    "guidance_scale": 1.0,
                    "seed": seed,
                    "negative_prompt": "",
                },
            },
            # Save image
            "9": {
                "class_type": "SaveImage",
                "inputs": {
                    "filename_prefix": filename_prefix,
                    "images": ["3", 0],
                },
            },
        }

    async def generate_action_image_with_reference(
        self,
        prompt: str,
        reference_image_url: str | None,
        character_description: str,
        filename_prefix: str,
        width: int,
        height: int,
        *,
        denoise: float,
        game_id: str | None,
        player_id: str | None,
        turn: int | None,
        kind: str | None,
    ) -> str:
        """Generate an action scene image using avatar as visual reference.

        Tries img2img workflow first — encodes the avatar into VAE latent
        space, then partially denoises with the action prompt (denoise=0.75)
        to substantially change the scene while retaining some character features.

        Falls back to text-to-image with character description in prompt
        if no reference image is available or if img2img fails.

        Args:
            prompt: Main action prompt for the scene
            reference_image_url: URL of the avatar image to use as reference
            character_description: Text description of the character (fallback)
            filename_prefix: Output filename prefix
            width, height: Output dimensions
            denoise: Denoising strength for img2img (0.0=no change, 1.0=completely new)

        Returns:
            URL of the generated image, or placeholder on failure
        """
        # Try img2img workflow first (if reference image available)
        if reference_image_url:
            try:
                ref_filename = self._extract_filename_from_url(reference_image_url)
                if ref_filename:
                    model_key = resolve_img2img_model(kind)
                    model_cfg = get_model_config(model_key)
                    builder_method = _IMG2IMG_BUILDER_METHODS.get(model_cfg.builder)
                    if builder_method is None:
                        # Qwen/Viggle families edit via reference-image
                        # conditioning instead of a latent img2img denoise;
                        # fall through to the text-to-image path below.
                        logger.info(
                            "[ACTION_IMAGE] %s has no img2img builder, using text-to-image",
                            model_cfg.label,
                        )
                    else:
                        workflow = getattr(self, builder_method)(
                            prompt=prompt,
                            reference_filename=ref_filename,
                            width=width,
                            height=height,
                            seed=0,
                            denoise=denoise,
                            filename_prefix=filename_prefix,
                        )

                        ctx_game = game_id or "none"
                        ctx_player = str(player_id) if player_id else ""
                        ctx_turn = str(turn) if turn is not None else "0"
                        log_kind = kind or "img2img"
                        comfyui_req = (
                            f"Model: {model_cfg.label} (img2img, denoise={denoise})\n"
                            f"Size: {width}x{height}\n"
                            f"Filename prefix: {filename_prefix}\n\n"
                            f"--- PROMPT ---\n{prompt}\n\n"
                            f"--- REFERENCE IMAGE ---\n{ref_filename}\n\n"
                            f"--- WORKFLOW JSON ---\n{json.dumps(workflow, indent=2, ensure_ascii=False)}"
                        )
                        write_comfyui_log(
                            game_id=ctx_game,
                            player_id=ctx_player,
                            turn=ctx_turn,
                            kind=log_kind,
                            log_type="request",
                            content=comfyui_req,
                        )
                        async with _image_semaphore:
                            prompt_id = await self._queue_prompt(workflow, kind=kind, ctx_game=ctx_game, ctx_player=ctx_player, ctx_turn=ctx_turn)
                            outputs = await self._wait_for_completion(prompt_id, timeout=300)
                            image_url = self._extract_image_url(outputs)

                        if image_url:
                            write_comfyui_log(
                                game_id=ctx_game,
                                player_id=ctx_player,
                                turn=ctx_turn,
                                kind=log_kind,
                                log_type="response",
                                content=f"URL: {image_url}\nPrompt ID: {prompt_id}",
                            )
                            logger.info(f"[ACTION_IMAGE] Generated via img2img: {image_url}")
                            return image_url
                        else:
                            logger.warning("[ACTION_IMAGE] img2img produced no output, falling back to text-to-image")
                else:
                    logger.warning(f"[ACTION_IMAGE] Could not parse filename from reference URL {reference_image_url}, falling back to text-to-image")
            except Exception as e:
                logger.warning(f"[ACTION_IMAGE] img2img failed: {e}, falling back to text-to-image")

        # Fallback: text-to-image with character description in prompt
        fallback_prompt = prompt if prompt else ""
        if character_description:
            fallback_prompt += f" Character reference: {character_description}."

        image_url = await self.generate_scene_image(
            prompt=fallback_prompt,
            filename_prefix=filename_prefix,
            width=width,
            height=height,
            game_id=game_id,
            player_id=player_id,
            turn=turn,
            kind=kind,
        )

        if image_url:
            logger.info(f"[ACTION_IMAGE] Generated (fallback text-to-image): {image_url}")
            return image_url

        logger.warning("[ACTION_IMAGE] Generation failed completely, using placeholder")
        return f"/content/comics/{filename_prefix}_placeholder.webp"

    async def generate_character_in_scene(
        self,
        instruction_prompt: str,
        character_avatar_url: str | None,
        background_url: str | None,
        *,
        character_description: str,
        filename_prefix: str,
        width: int,
        height: int,
        game_id: str | None,
        player_id: str | None,
        turn: int | None,
        kind: str | None,
        species_category: str = "",
        pose_filename: str | None = None,
        participant_urls: list[str | None] | None = None,
    ) -> str | None:
        """Place a character into a scene via Qwen-Image-Edit-2511.

        Uses the character avatar as a semantic reference (not img2img noise):
        Qwen-Image-Edit preserves the character's identity while following the
        instruction prompt. When a background image is supplied it is passed as
        a second reference so the character is composed into that environment.

        ``participant_urls`` (other crew members taking part in the action)
        arrive as additional reference pictures 4..N+3 — after the fixed
        character/background/pose trio, so the instruction's numbering
        contract stays stable regardless of participant count. Staged only by
        builders that support the extra slots (Qwen-Image-2.1 family).

        Falls back to img2img (:meth:`generate_action_image_with_reference`)
        when Qwen-Image-Edit is unavailable or fails — e.g. no avatar, or the
        GGUF model/custom node is missing from the ComfyUI instance.

        Args:
            instruction_prompt: Instruction referring to "Picture 1" (the
                character) and optionally "Picture 2" (the background).
            character_avatar_url: URL of the avatar to place into the scene.
            background_url: Optional URL of a pre-generated empty background.
            character_description: Short text for the img2img fallback.
            filename_prefix: Output filename prefix.
            width, height: Output dimensions.
            game_id, player_id, turn, kind: Logging context.
            participant_urls: Avatar URLs of other action participants, in
                picture order. None/unparseable entries are skipped.

        Returns:
            URL of the generated image, or None on failure.
        """
        if not character_avatar_url:
            logger.warning("[QWEN_EDIT] No character avatar, falling back to img2img")
            return await self.generate_action_image_with_reference(
                prompt=instruction_prompt,
                reference_image_url=None,
                character_description=character_description,
                filename_prefix=filename_prefix,
                width=width,
                height=height,
                denoise=0.75,
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )

        char_filename = self._extract_filename_from_url(character_avatar_url)
        bg_filename = (
            self._extract_filename_from_url(background_url) if background_url else None
        )
        if not char_filename:
            logger.warning(
                "[QWEN_EDIT] Could not parse avatar filename from %s, falling back",
                character_avatar_url,
            )
            return await self.generate_action_image_with_reference(
                prompt=instruction_prompt,
                reference_image_url=character_avatar_url,
                character_description=character_description,
                filename_prefix=filename_prefix,
                width=width,
                height=height,
                denoise=0.75,
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )

        participant_filenames = [
            filename
            for filename in (
                self._extract_filename_from_url(url) if url else None
                for url in (participant_urls or [])
            )
            if filename
        ]

        edit_model_key = resolve_edit_model(kind)
        edit_cfg = get_edit_model_config(edit_model_key)
        edit_builder = _EDIT_BUILDERS[edit_cfg.builder]
        builder_kwargs: dict[str, Any] = {}
        if participant_filenames:
            if edit_builder in _PARTICIPANT_EDIT_BUILDERS:
                builder_kwargs["participant_filenames"] = participant_filenames
            else:
                logger.warning(
                    "[QWEN_EDIT] Edit model %s cannot stage action participants; "
                    "generating the actor alone",
                    edit_model_key,
                )
        workflow = edit_builder(
            instruction=instruction_prompt,
            character_filename=char_filename,
            background_filename=bg_filename,
            width=width,
            height=height,
            seed=0,
            filename_prefix=filename_prefix,
            cfg=edit_cfg,
            species_category=species_category,
            pose_filename=pose_filename,
            **builder_kwargs,
        )

        ctx_game = game_id or "none"
        ctx_player = str(player_id) if player_id else ""
        ctx_turn = str(turn) if turn is not None else "0"
        log_kind = kind or "qwen_edit"
        participants_log = "\n".join(participant_filenames) if participant_filenames else "(none)"

        # The edit path is identity-preserving. It can time out under GPU
        # contention (the ComfyUI queue backs up); before degrading to img2img
        # (which loses the character's identity at denoise=0.75), retry once so
        # the prompt re-enters the queue after contention clears.
        max_edit_attempts = 2
        for attempt in range(1, max_edit_attempts + 1):
            try:
                comfyui_req = (
                    f"Model: {edit_cfg.label}\n"
                    f"Size: {width}x{height}\n"
                    f"Filename prefix: {filename_prefix}\n"
                    f"Attempt: {attempt}/{max_edit_attempts}\n\n"
                    f"--- INSTRUCTION ---\n{instruction_prompt}\n\n"
                    f"--- CHARACTER AVATAR ---\n{char_filename}\n\n"
                    f"--- PARTICIPANT AVATARS ---\n{participants_log}\n\n"
                    f"--- BACKGROUND ---\n{bg_filename or '(none)'}\n\n"
                    f"--- POSE REFERENCE ---\n{pose_filename or '(none)'}\n\n"
                    f"--- WORKFLOW JSON ---\n{json.dumps(workflow, indent=2, ensure_ascii=False)}"
                )
                write_comfyui_log(
                    game_id=ctx_game,
                    player_id=ctx_player,
                    turn=ctx_turn,
                    kind=log_kind,
                    log_type="request",
                    content=comfyui_req,
                )
                async with _image_semaphore:
                    prompt_id = await self._queue_prompt(
                        workflow, kind=kind, ctx_game=ctx_game, ctx_player=ctx_player, ctx_turn=ctx_turn
                    )
                    outputs = await self._wait_for_completion(prompt_id, timeout=600)
                    image_url = self._extract_image_url(outputs)
                if image_url:
                    write_comfyui_log(
                        game_id=ctx_game,
                        player_id=ctx_player,
                        turn=ctx_turn,
                        kind=log_kind,
                        log_type="response",
                        content=f"URL: {image_url}\nPrompt ID: {prompt_id}",
                    )
                    logger.info("[QWEN_EDIT] Generated: %s", image_url)
                    return image_url
                logger.warning(
                    "[QWEN_EDIT] No output (attempt %d/%d)", attempt, max_edit_attempts
                )
            except Exception:
                if attempt < max_edit_attempts:
                    logger.warning(
                        "[QWEN_EDIT] attempt %d/%d failed, retrying before img2img fallback",
                        attempt,
                        max_edit_attempts,
                        exc_info=True,
                    )
                    await asyncio.sleep(5)
                    continue
                logger.warning("[QWEN_EDIT] failed after %d attempts, falling back to img2img", attempt, exc_info=True)

        return await self.generate_action_image_with_reference(
            prompt=instruction_prompt,
            reference_image_url=character_avatar_url,
            character_description=character_description,
            filename_prefix=filename_prefix,
            width=width,
            height=height,
            denoise=0.75,
            game_id=game_id,
            player_id=player_id,
            turn=turn,
            kind=kind,
        )

    # ============== Batch Image Generation ==============

    LOADING_IMAGE_PROMPTS = (
        "Starship bridge main computer console glowing with holographic star charts, 'SYSTEM BOOT' text display, blue neon lights, Star Trek style, cinematic shot from captain's chair perspective, 4K",
        "Starship computer core room with towering data pillars, energy conduits pulsing with blue light, holographic displays flickering to life, 'LOADING...' floating text, sci-fi interior",
        "Captain's chair on starship bridge viewed from behind, panoramic viewscreen showing starfield, consoles powering up, amber and blue indicator lights, 'LOADING SYSTEMS' hologram",
        "Starship engineering room warp core pulsing with blue energy, LCARS displays booting up, holographic status readouts, 'POWERING UP' text on screens, cinematic lighting",
        "Starship navigation console with interactive star map hologram, tactical display panels activating, 'CALIBRATING SENSORS' overlay, sci-fi UI elements, glowing buttons",
        "View from starship observation deck windows showing nebula, holographic data streams reflecting on glass, ambient blue lighting, 'WELCOME ABOARD' floating interface prompt",
        "Starship AI core chamber with crystalline data storage, floating light particles, neural interface glowing patterns, 'NEURAL LINK ESTABLISHED' text, ethereal blue-white lighting",
        "Helm station on starship bridge, holographic flight path projections, warp engine status displays, 'NAVIGATION SYSTEMS ONLINE' readout, amber alert glow",
        "Starship medical bay with biobeds, holographic patient scans, 'MEDICAL SYSTEMS LOADING' display, clean white-blue lighting, futuristic medical equipment",
        "Starship armory or security station with weapon lockers, tactical holographic map, 'SECURITY SYSTEMS ARMED' display, red-blue alert lighting, sci-fi interior",
    )

    async def generate_loading_images(
        self,
        count: int,
        start_index: int,
        filename_prefix: str,
        *,
        game_id: str,
        width: int,
        height: int,
    ) -> list[str]:
        """Generate N loading screen images for /start display.

        Args:
            count: Number of images to generate
            start_index: Starting index in LOADING_IMAGE_PROMPTS (for resuming)
            filename_prefix: Prefix for output files
            game_id: Game ID to scope generated filenames
            width: Image width
            height: Image height

        Returns:
            List of generated image URLs.
        """
        logger.info(f"[IMAGE] Generating {count} loading images (start={start_index})")
        urls = []

        for offset in range(count):
            i = start_index + offset
            prompt = self.LOADING_IMAGE_PROMPTS[i % len(self.LOADING_IMAGE_PROMPTS)]
            try:
                url = await self.generate_image(
                    prompt=prompt,
                    filename_prefix=f"{game_id}/{filename_prefix}_{i + 1}",
                    width=width,
                    height=height,
                    max_retries=2,
                    game_id=game_id,
                    player_id=None,
                    turn=None,
                    kind="loading",
                )
                if url:
                    urls.append(url)
                    logger.info(f"[IMAGE] Loading image #{i + 1} generated: {url}...")
                else:
                    logger.warning(f"[IMAGE] Loading image #{i + 1} failed to generate")
            except Exception as e:
                logger.error(f"[IMAGE] Loading image #{i + 1} error: {e}", exc_info=True)

        logger.info(f"[IMAGE] Generated {len(urls)}/{count} loading images")
        return urls

    async def generate_multi_reference_image(
        self,
        prompt: str,
        avatar_urls: list[str | None] | None,
        filename_prefix: str,
        *,
        game_id: str,
        kind: str,
        width: int,
        height: int,
        player_id: str | None = None,
        turn: int | None = None,
        background_url: str | None = None,
        backdrop_urls: list[str | None] | None = None,
    ) -> str | None:
        """Generate a scene composed from crew avatar references in ONE call.

        Qwen-Image-2.1 composes the scene from up to 10 avatar reference
        images (``images.image_1..N`` on TextEncodeQwenImage21): the prompt
        refers to each crew member as "the character from Picture N", so their
        looks match the avatars the players already know. No sequential
        Qwen-Image-Edit compositing — the unified 2.1 checkpoint handles
        multi-reference generation natively.

        With ``background_url`` (the turn's shared location backdrop) the
        background becomes Picture 1 and the avatars shift to Pictures 2..N+1,
        so the composed scene lives in the exact environment every action
        image of the turn used instead of inventing a new one.

        Falls back to plain txt2img (:meth:`generate_scene_image`) with the
        same ``kind`` when no usable references exist or the multi-reference
        generation fails.

        Args:
            prompt: Scene prompt from the LLM, referring to the references as
                "Picture N".
            avatar_urls: Avatar image URLs in Picture order.
                Entries may be None/unparseable and are skipped.
            filename_prefix: Prefix for output file.
            game_id: Game to scope the image to.
            kind: Call type descriptor for log file naming and model routing.
            width: Image width.
            height: Image height.
            background_url: Optional shared backdrop URL — prepended as
                Picture 1 (avatars then start at Picture 2).
            backdrop_urls: Optional list of location backdrop URLs (Pictures
                1..K) — takes precedence over ``background_url``. The comic
                prompt maps each panel to its own location's backdrop picture;
                avatars start at Picture K+1.

        Returns:
            URL of the generated image, or None on failure
        """
        ref_filenames = []
        bg_filename = None
        backdrop_filenames: list[str] = []
        if backdrop_urls:
            # Several location backdrops (Pictures 1..K): the comic prompt maps
            # each panel to ITS location's backdrop picture (GM feedback
            # 2026-11-14: co-located crew per location, each with its own room).
            for url in backdrop_urls:
                fn = self._extract_filename_from_url(url) if url else None
                if fn:
                    backdrop_filenames.append(fn)
                else:
                    logger.warning("[%s] Could not parse backdrop filename from %s, skipping", kind, url)
            ref_filenames.extend(backdrop_filenames)
        elif background_url:
            bg_filename = self._extract_filename_from_url(background_url)
            if bg_filename:
                ref_filenames.append(bg_filename)
            else:
                logger.warning("[%s] Could not parse background filename from %s, skipping", kind, background_url)
        for url in avatar_urls or []:
            if not url:
                continue
            filename = self._extract_filename_from_url(url)
            if filename:
                ref_filenames.append(filename)
            else:
                logger.warning("[%s] Could not parse avatar filename from %s, skipping reference", kind, url)

        if not ref_filenames:
            logger.info("[%s] No avatar references, generating prompt-only txt2img", kind)
            return await self.generate_scene_image(
                prompt=prompt,
                filename_prefix=filename_prefix,
                width=width,
                height=height,
                game_id=game_id,
                player_id=player_id,
                turn=turn,
                kind=kind,
            )

        model_key = resolve_txt2img_model(kind)
        multiref_builder = _MULTIREF_BUILDERS.get(model_key, _build_qwen_image_21_multiref_workflow)
        ctx_player = str(player_id) if player_id else ""
        ctx_turn = str(turn) if turn is not None else "0"
        workflow = multiref_builder(
            prompt=prompt,
            reference_filenames=ref_filenames,
            width=width,
            height=height,
            seed=0,
            filename_prefix=filename_prefix,
        )

        # Multi-reference conditioning is heavier than plain txt2img (10 vision
        # slots + reference latents); allow the queue to drain before retrying.
        max_attempts = 2
        for attempt in range(1, max_attempts + 1):
            try:
                ref_roles = (
                    ["(location backdrop)"] * len(backdrop_filenames)
                    + (["(scene background)"] if bg_filename else [])
                    + ["(avatar)"] * (len(ref_filenames) - len(backdrop_filenames) - (1 if bg_filename else 0))
                )
                refs_log = "\n".join(
                    f"Picture {i}: {role} {fn}"
                    for i, (role, fn) in enumerate(zip(ref_roles, ref_filenames), start=1)
                )
                comfyui_req = (
                    f"Model: Qwen-Image-2.1 multi-reference ({len(ref_filenames)} pictures)\n"
                    f"Size: {width}x{height}\n"
                    f"Filename prefix: {filename_prefix}\n"
                    f"Attempt: {attempt}/{max_attempts}\n\n"
                    f"--- PROMPT ---\n{prompt}\n\n"
                    f"--- REFERENCE IMAGES ---\n{refs_log}\n\n"
                    f"--- WORKFLOW JSON ---\n{json.dumps(workflow, indent=2, ensure_ascii=False)}"
                )
                write_comfyui_log(
                    game_id=game_id,
                    player_id=ctx_player,
                    turn=ctx_turn,
                    kind=kind,
                    log_type="request",
                    content=comfyui_req,
                )
                async with _image_semaphore:
                    prompt_id = await self._queue_prompt(
                        workflow, kind=kind, ctx_game=game_id, ctx_player=ctx_player, ctx_turn=ctx_turn
                    )
                    outputs = await self._wait_for_completion(prompt_id, timeout=600)
                    image_url = self._extract_image_url(outputs)
                if image_url:
                    write_comfyui_log(
                        game_id=game_id,
                        player_id=ctx_player,
                        turn=ctx_turn,
                        kind=kind,
                        log_type="response",
                        content=f"URL: {image_url}\nPrompt ID: {prompt_id}",
                    )
                    logger.info("[%s] Generated with %d references: %s", kind, len(ref_filenames), image_url)
                    return image_url
                logger.warning("[%s] No output (attempt %d/%d)", kind, attempt, max_attempts)
            except Exception:
                if attempt < max_attempts:
                    logger.warning(
                        "[%s] multi-reference attempt %d/%d failed, retrying before txt2img fallback",
                        kind,
                        attempt,
                        max_attempts,
                        exc_info=True,
                    )
                    await asyncio.sleep(5)
                    continue
                logger.warning("[%s] multi-reference generation failed, falling back to txt2img", kind, exc_info=True)

        return await self.generate_scene_image(
            prompt=prompt,
            filename_prefix=filename_prefix,
            width=width,
            height=height,
            game_id=game_id,
            player_id=None,
            turn=None,
            kind=kind,
        )

    async def generate_bridge_image(
        self,
        prompt: str,
        crew_descriptions: list[dict[str, str]],
        avatar_urls: list[str | None] | None,
        filename_prefix: str,
        *,
        game_id: str,
        width: int,
        height: int,
    ) -> str | None:
        """Generate a bridge scene image with the crew, avatar-consistent.

        Delegates to :meth:`generate_multi_reference_image`. Crew positions
        are appended to the prompt ONLY on the prompt-only txt2img fallback:
        with avatar references the bridge_prompt already stages every
        character, and re-describing them in an unbound trailing block makes
        the model render extra/duplicated figures (the enrichment text has
        no Picture binding, so the model reuses the last-reinforced
        reference for it — e.g. the science officer twice).

        Args:
            prompt: Bridge scene prompt from the LLM, referring to the
                references as "Picture N".
            crew_descriptions: Where each crew member is positioned; appended
                to the prompt as conditioning detail on the fallback path.
            avatar_urls: Avatar image URLs in Picture order (Picture 1 first).
                Entries may be None/unparseable and are skipped.
            filename_prefix: Prefix for output file.
            game_id: Game to scope the image to.
            width: Image width.
            height: Image height.

        Returns:
            URL of the generated image, or None on failure
        """
        logger.info("[BRIDGE] Generating bridge scene image")
        if crew_descriptions:
            positions = "; ".join([f"{d.get('role', '?')}: {d.get('position_description', '')}" for d in crew_descriptions])
            # Pre-built fallback prompt: only used when no references resolve.
            fallback_prompt = f"{prompt}. Crew positions: {positions}"
            ref_count = len([u for u in (avatar_urls or []) if u])
            if ref_count == 0:
                prompt = fallback_prompt

        return await self.generate_multi_reference_image(
            prompt=prompt,
            avatar_urls=avatar_urls,
            filename_prefix=filename_prefix,
            game_id=game_id,
            kind="bridge",
            width=width,
            height=height,
        )

    async def generate_splash_images(
        self,
        scene_description: str,
        count: int,
        filename_prefix: str,
        *,
        game_id: str,
        width: int,
        height: int,
    ) -> list[str]:
        """Generate N splash images from the game's visual scene description.

        Args:
            scene_description: Short English visual description (ship,
                environment, lighting) — no literal titles or prose, so image
                models have nothing to render as text
            count: Number of splash images to generate
            filename_prefix: Prefix for output files
            game_id: Game ID to scope generated filenames

        Returns:
            List of generated image URLs.
        """
        scene_description = (scene_description or "").strip()
        if not scene_description:
            scene_description = "A starship in the depths of deep space, nebula backdrop, cinematic lighting."
        logger.info(f"[IMAGE] Generating {count} splash images for game {game_id}...")

        prompts = [
            f"Epic establishing shot. {scene_description} Wide-angle view of starship exterior, nebula background, Star Trek style, cinematic lighting, 4K quality, space opera aesthetic.",
            f"Starship bridge interior scene. {scene_description} Crew at stations, holographic displays, warm interior light through viewport showing stars, cinematic composition.",
            f"Dramatic space scene. {scene_description} Starship flying through cosmic phenomenon, lens flare, starfield, deep space colors, epic sci-fi art style, 4K.",
        ]

        urls = []
        for i in range(count):
            prompt = prompts[i] if i < len(prompts) else prompts[0]
            try:
                url = await self.generate_image(
                    prompt=prompt,
                    filename_prefix=f"{game_id}/{filename_prefix}_{i + 1}",
                    width=width,
                    height=height,
                    max_retries=2,
                    game_id=game_id,
                    player_id=None,
                    turn=None,
                    kind="splash",
                )
                if url:
                    urls.append(url)
                    logger.info(f"[IMAGE] Splash image {i + 1}/{count} generated: {url}...")
                else:
                    logger.warning(f"[IMAGE] Splash image {i + 1}/{count} failed")
            except Exception as e:
                logger.error(f"[IMAGE] Splash image {i + 1}/{count} error: {e}", exc_info=True)

        logger.info(f"[IMAGE] Generated {len(urls)}/{count} splash images")
        return urls


# ============== Factory Function ==============


def create_image_generator() -> ImageGenerator:
    """Create and configure ImageGenerator instance"""
    return ImageGenerator()
