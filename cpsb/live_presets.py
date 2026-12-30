"""Model presets for realtime drawing: one choice instead of a sampler recipe.

Every fast model wants its own sampler, scheduler, step count and CFG, and the
wrong mix fails quietly (a blurry render, or one that is just the drawing
again). ``PhotoshopLiveModel`` turns that into one ``preset`` choice: it loads
the preset's files and hands its name to the two nodes that behave differently
per model:

- ``PhotoshopLiveSampler`` -- a stand-in for ``KSampler`` with the preset's
  recipe built in. Same latent in, latent out, same ``denoise`` input.
- ``PhotoshopLivePrompt`` (:mod:`cpsb.live`) -- its optional ``preset`` input
  words the prompt the way the model needs (:func:`prompt_for`).

Text encoding stays in ComfyUI's own ``CLIPTextEncode`` on purpose. It is
cached there while the prompt is unchanged, so a brush stroke never runs the
text encoder (8 GB for FLUX.2 klein, which would push the image model out of a
16 GB card on every stroke if the sampler node encoded the prompt itself).

**What "creativity" means per model.** The panel's levels always arrive as a
``denoise`` value (:class:`cpsb.live.PhotoshopLiveCreativity`). For the
Stable Diffusion presets that is ``KSampler``'s ordinary denoise. FLUX.2 klein
is an *edit* model: it sees the drawing twice, as a reference (always on) and
as the starting picture. ``denoise`` says how far along the model's own
schedule to start, so 1.0 is exactly ComfyUI's stock klein edit recipe (pure
noise plus the reference) and lower values keep more of the drawing's shapes
and colors. All four steps are used either way.

ComfyUI's modules are imported inside the functions that need them, like
everywhere else in this package, so the module stays importable in tests.
"""

from __future__ import annotations

import importlib
import logging
import math
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("cpsb")

#: ComfyUI socket type of the ``preset`` connection (its value is a preset name).
PRESET_TYPE = "PHOTOSHOP_LIVE_PRESET"

#: ``model_file`` choice meaning "use the file the preset names".
PRESET_FILE = "(the preset's own)"

#: Words in a file name that mark a few-step model, whatever the family.
_FEW_STEP_MARKERS = ("lcm", "lightning", "turbo", "hyper", "dmd", "klein", "schnell", "distill")


@dataclass(frozen=True)
class ModelFile:
    """One file a preset needs: accepted names (best first), folder and download link."""

    names: tuple[str, ...]
    folder: str
    url: str


@dataclass(frozen=True)
class LivePreset:
    """A fast model's files and recipe.

    ``family`` is the name of ComfyUI's config class for the model
    (``comfy.supported_models``), which is how the sampler tells that the
    connected model is the kind it expects.
    ``clip`` and ``vae`` are ``None`` when they come inside the checkpoint.
    """

    family: str
    model: ModelFile
    sampler: str
    scheduler: str
    steps: int
    cfg: float
    clip: ModelFile | None = None
    vae: ModelFile | None = None


KLEIN = "FLUX.2 klein 4B"
SDXL_LIGHTNING = "SDXL Lightning (4-step)"
SD15_LCM = "SD1.5 LCM"

#: Every preset, in menu order. The names are saved in workflows: don't rename them.
PRESETS: dict[str, LivePreset] = {
    KLEIN: LivePreset(
        family="Flux2",
        model=ModelFile(
            ("flux-2-klein-4b-fp8.safetensors", "flux-2-klein-4b.safetensors"),
            "diffusion_models",
            "https://huggingface.co/black-forest-labs/FLUX.2-klein-4b-fp8/resolve/main/"
            "flux-2-klein-4b-fp8.safetensors",
        ),
        clip=ModelFile(
            (
                "qwen_3_4b.safetensors",
                "qwen_3_4b_fp8_mixed.safetensors",
                "qwen_3_4b_fp4_mixed.safetensors",
            ),
            "text_encoders",
            "https://huggingface.co/Comfy-Org/z_image_turbo/resolve/main/split_files/"
            "text_encoders/qwen_3_4b.safetensors",
        ),
        vae=ModelFile(
            ("flux2-vae.safetensors",),
            "vae",
            "https://huggingface.co/Comfy-Org/flux2-dev/resolve/main/split_files/vae/"
            "flux2-vae.safetensors",
        ),
        sampler="euler",
        scheduler="flux2",
        steps=4,
        cfg=1.0,
    ),
    SDXL_LIGHTNING: LivePreset(
        family="SDXL",
        model=ModelFile(
            ("sdxl_lightning_4step.safetensors",),
            "checkpoints",
            "https://huggingface.co/ByteDance/SDXL-Lightning/resolve/main/"
            "sdxl_lightning_4step.safetensors",
        ),
        sampler="euler",
        scheduler="sgm_uniform",
        steps=4,
        cfg=1.0,
    ),
    SD15_LCM: LivePreset(
        family="SD15",
        model=ModelFile(
            ("DreamShaper8_LCM.safetensors",),
            "checkpoints",
            "https://huggingface.co/Lykon/dreamshaper-8-lcm/resolve/main/"
            "DreamShaper8_LCM.safetensors",
        ),
        sampler="lcm",
        scheduler="sgm_uniform",
        steps=4,
        cfg=2.0,
    ),
}


def prompt_for(preset: str | None, prompt: str) -> str:
    """Word *prompt* the way *preset*'s model needs it.

    An edit model follows instructions: given only "a red fox" and a rough
    drawing, nothing asks it to finish the drawing. Other models, and no
    preset at all, get the prompt unchanged.
    """
    if preset is None or PRESETS[preset].scheduler != "flux2":
        return prompt
    subject = prompt.strip().rstrip(".")
    opening = "Turn this rough drawing into a finished, detailed image"
    opening = f"{opening}: {subject}." if subject else f"{opening}."
    return f"{opening} Keep the composition, shapes and colors of the drawing."


def flux2_sigmas(steps: int, denoise: float, width: int, height: int) -> list[float]:
    """FLUX.2's noise levels for *steps* steps, starting *denoise* of the way in.

    The same schedule as ComfyUI's ``Flux2Scheduler`` (identical at
    ``denoise=1``), which shifts its steps by image size; that node just has no
    way to start part-way. ``width``/``height`` are the image's, in pixels.
    """
    tokens = width * height / (16 * 16)
    mu_200 = 0.00016927 * tokens + 0.45666666
    if tokens > 4300:
        mu = mu_200
    else:
        mu_10 = 8.73809524e-05 * tokens + 1.89833333
        slope = (mu_200 - mu_10) / 190.0
        mu = slope * steps + mu_200 - 200.0 * slope
    start = max(0.0, min(1.0, denoise))
    levels = []
    for step in range(steps + 1):
        t = start * (1 - step / steps)
        levels.append(math.exp(mu) / (math.exp(mu) + 1 / t - 1) if t > 0 else 0.0)
    return levels


def _find_file(wanted: ModelFile, available: list[str]) -> str | None:
    """The listed name (subfolders included) of the best of *wanted*'s files, if any."""
    by_name: dict[str, str] = {}
    for listed in available:
        by_name.setdefault(listed.replace("\\", "/").rsplit("/", 1)[-1].lower(), listed)
    for name in wanted.names:
        if name.lower() in by_name:
            return by_name[name.lower()]
    return None


def _model_files(folder: str) -> list[str]:
    """ComfyUI's list of model files in *folder*; empty outside ComfyUI."""
    try:
        import folder_paths
    except ImportError:
        return []
    return list(folder_paths.get_filename_list(folder))


def _comfy_loader(class_id: str) -> Any:
    """An instance of one of ComfyUI's own loader nodes."""
    # By full name: ``cpsb.nodes`` is this package's module of the same name.
    return importlib.import_module("nodes").NODE_CLASS_MAPPINGS[class_id]()


class PhotoshopLiveModel:
    """Loads a fast model by preset (module docstring).

    Fails with the exact file, folder and link when something is missing, all
    missing files at once, rather than sending the user round once per file.
    """

    CATEGORY = "Photoshop Bridge/Live Rendering (requires Photoshop)"
    RETURN_TYPES = ("MODEL", "CLIP", "VAE", PRESET_TYPE)
    RETURN_NAMES = ("model", "clip", "vae", "preset")
    OUTPUT_TOOLTIPS = (
        "The image model.",
        "The text encoder -- wire it into a CLIP Text Encode node.",
        "Wire this into VAE Encode and VAE Decode.",
        "Which preset is loaded -- wire it into Photoshop Live Sampler and "
        "Photoshop Live Prompt, so they match the model.",
    )
    FUNCTION = "execute"
    DESCRIPTION = (
        "Loads a model that is fast enough for realtime drawing. Pick a preset and wire "
        "its preset output into Photoshop Live Sampler and Photoshop Live Prompt: the "
        "sampler, steps, CFG and prompt wording then follow the model, so switching "
        "models is one choice. If a file is missing, the error names it, its folder and "
        "where to download it. To use your own fast checkpoint, pick the preset of the "
        "same family and choose your file in model_file."
    )

    @classmethod
    def INPUT_TYPES(cls) -> dict[str, Any]:
        own_files = [*_model_files("checkpoints"), *_model_files("diffusion_models")]
        return {
            "required": {
                "preset": (
                    list(PRESETS),
                    {
                        "default": KLEIN,
                        "tooltip": (
                            "FLUX.2 klein 4B: the newest, needs about 13 GB of VRAM. "
                            "SDXL Lightning: about 8 GB, set Capture Size to 1024. "
                            "SD1.5 LCM: the lightest and fastest, set Capture Size to 512."
                        ),
                    },
                ),
                "model_file": (
                    [PRESET_FILE, *dict.fromkeys(own_files)],
                    {
                        "default": PRESET_FILE,
                        "tooltip": (
                            "Leave this alone to use the preset's own model. Or pick "
                            "another few-step model of the same family, such as a "
                            "different SDXL Lightning checkpoint."
                        ),
                    },
                ),
            },
        }

    def execute(self, preset: str, model_file: str) -> tuple[Any, Any, Any, str]:
        recipe = PRESETS[preset]
        found: dict[str, str] = {}
        missing: list[str] = []
        for role in ("model", "clip", "vae"):
            wanted: ModelFile | None = getattr(recipe, role)
            if wanted is None:
                continue
            if role == "model" and model_file != PRESET_FILE:
                found[role] = model_file
                continue
            match = _find_file(wanted, _model_files(wanted.folder))
            if match is None:
                missing.append(f"- {wanted.names[0]} in models/{wanted.folder}: {wanted.url}")
            else:
                found[role] = match
        if missing:
            raise ValueError(
                f"The {preset} preset needs {'a file' if len(missing) == 1 else 'files'} "
                "that ComfyUI can't find. Download, then press R in ComfyUI:\n" + "\n".join(missing)
            )
        if model_file != PRESET_FILE:
            self._check_own_file(preset, recipe, model_file)

        logger.info("cpsb live: loading preset %s (%s)", preset, ", ".join(found.values()))
        if recipe.model.folder == "checkpoints":
            model, clip, vae = _comfy_loader("CheckpointLoaderSimple").load_checkpoint(
                found["model"]
            )
        else:
            (model,) = _comfy_loader("UNETLoader").load_unet(found["model"], "default")
            (clip,) = _comfy_loader("CLIPLoader").load_clip(found["clip"], "flux2")
            (vae,) = _comfy_loader("VAELoader").load_vae(found["vae"])
        return (model, clip, vae, preset)

    @staticmethod
    def _check_own_file(preset: str, recipe: LivePreset, model_file: str) -> None:
        """Catch the two own-file mistakes that can be seen before loading."""
        if model_file not in _model_files(recipe.model.folder):
            raise ValueError(
                f"The {preset} preset loads its model from models/{recipe.model.folder}, but "
                f"{model_file} is not in that folder. Pick the preset that matches your model."
            )
        if not any(marker in model_file.lower() for marker in _FEW_STEP_MARKERS):
            logger.warning(
                "cpsb live: %s doesn't look like a few-step model (no LCM, Lightning, Turbo or "
                "Hyper in its name). At %d steps an ordinary model mostly gives your drawing "
                "back.",
                model_file,
                recipe.steps,
            )


class PhotoshopLiveSampler:
    """``KSampler`` with the preset's recipe built in (module docstring).

    ``seed`` has no "control after generate" companion: with a fixed seed only
    the drawing and the prompt change the picture, which is what makes a live
    loop feel steerable.
    """

    CATEGORY = "Photoshop Bridge/Live Rendering (requires Photoshop)"
    RETURN_TYPES = ("LATENT",)
    OUTPUT_TOOLTIPS = ("The result -- wire it into VAE Decode.",)
    FUNCTION = "execute"
    DESCRIPTION = (
        "Renders the drawing with the right sampler, scheduler, steps and CFG for the "
        "model chosen in Photoshop Live Model. Use it in place of a KSampler. Wire "
        "Photoshop Live Creativity into denoise to drive it from the Photoshop panel. "
        "With FLUX.2 klein the drawing is also passed to the model as a reference, so "
        "even high creativity keeps to your drawing."
    )

    @classmethod
    def INPUT_TYPES(cls) -> dict[str, Any]:
        return {
            "required": {
                "model": ("MODEL",),
                "preset": (
                    PRESET_TYPE,
                    {"tooltip": "Wire this from Photoshop Live Model's preset output."},
                ),
                "positive": ("CONDITIONING", {"tooltip": "What you want to see."}),
                "negative": (
                    "CONDITIONING",
                    {
                        "tooltip": (
                            "What you don't want. Only the SD1.5 LCM preset uses it: the "
                            "others run at CFG 1, which ignores the negative prompt."
                        )
                    },
                ),
                "latent_image": (
                    "LATENT",
                    {"tooltip": "The drawing, from VAE Encode."},
                ),
                "denoise": (
                    "FLOAT",
                    {
                        "default": 0.65,
                        "min": 0.05,
                        "max": 1.0,
                        "step": 0.01,
                        "tooltip": (
                            "How freely the model may depart from the drawing. Wire "
                            "Photoshop Live Creativity in here to set it from the "
                            "Photoshop panel."
                        ),
                    },
                ),
                "steps": (
                    "INT",
                    {
                        "default": 0,
                        "min": 0,
                        "max": 50,
                        "tooltip": "0 uses the preset's own step count. More is slower.",
                    },
                ),
                "seed": (
                    "INT",
                    {
                        "default": 0,
                        "min": 0,
                        "max": 0xFFFFFFFFFFFFFFFF,
                        "control_after_generate": False,
                        "tooltip": (
                            "Stays put on purpose, so only your drawing and prompt change "
                            "the picture. Change it to get a different take."
                        ),
                    },
                ),
            },
        }

    def execute(
        self,
        model: Any,
        preset: str,
        positive: Any,
        negative: Any,
        latent_image: dict[str, Any],
        denoise: float,
        steps: int,
        seed: int,
    ) -> tuple[dict[str, Any]]:
        recipe = PRESETS[preset]
        config = type(model.model.model_config)
        # Base classes too: SDXL variants such as SSD-1B subclass SDXL.
        if recipe.family not in [cls.__name__ for cls in config.__mro__]:
            raise ValueError(
                f"The connected model doesn't match the {preset} preset (ComfyUI reports it as "
                f"{config.__name__}, the preset needs {recipe.family}). In Photoshop Live Model, "
                "pick the preset that matches your model, or set model_file back to "
                f'"{PRESET_FILE}".'
            )
        steps = steps or recipe.steps
        if recipe.scheduler != "flux2":
            return importlib.import_module("nodes").common_ksampler(
                model,
                seed,
                steps,
                recipe.cfg,
                recipe.sampler,
                recipe.scheduler,
                positive,
                negative,
                latent_image,
                denoise=denoise,
            )
        return (
            self._sample_flux2(
                model, recipe, positive, negative, latent_image, denoise, steps, seed
            ),
        )

    @staticmethod
    def _sample_flux2(
        model: Any,
        recipe: LivePreset,
        positive: Any,
        negative: Any,
        latent_image: dict[str, Any],
        denoise: float,
        steps: int,
        seed: int,
    ) -> dict[str, Any]:
        import comfy.sample
        import comfy.samplers
        import comfy.utils
        import latent_preview
        import node_helpers
        import torch

        drawing = latent_image["samples"]
        # One latent cell is 16x16 pixels for FLUX.2.
        sigmas = flux2_sigmas(steps, denoise, drawing.shape[-1] * 16, drawing.shape[-2] * 16)
        samples = comfy.sample.sample_custom(
            model,
            comfy.sample.prepare_noise(drawing, seed, latent_image.get("batch_index")),
            recipe.cfg,
            comfy.samplers.sampler_object(recipe.sampler),
            torch.tensor(sigmas),
            node_helpers.conditioning_set_values(
                positive, {"reference_latents": [drawing]}, append=True
            ),
            negative,
            drawing,
            noise_mask=latent_image.get("noise_mask"),
            callback=latent_preview.prepare_callback(model, steps),
            disable_pbar=not comfy.utils.PROGRESS_BAR_ENABLED,
            seed=seed,
        )
        return {**latent_image, "samples": samples}
