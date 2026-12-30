"""Model presets for realtime drawing (``cpsb/live_presets.py``, PROTOCOL.md §6f).

torch and ComfyUI are not installed here, so ComfyUI's modules are replaced by
small fakes that record what the nodes ask of them.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import cpsb.live as live_module
import cpsb.live_presets as presets
from cpsb.live_presets import KLEIN, PRESET_FILE, PRESETS, SD15_LCM, SDXL_LIGHTNING

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"

KLEIN_FILES = {
    "diffusion_models": ["flux-2-klein-4b-fp8.safetensors"],
    "text_encoders": ["qwen_3_4b.safetensors"],
    "vae": ["flux2-vae.safetensors"],
}


@pytest.fixture
def comfy(monkeypatch):
    """Fake ``folder_paths`` and ``nodes``; ``files`` is what is on disk, ``calls`` what ran."""
    fake = SimpleNamespace(files={}, calls=[])

    def record(name, result):
        def call(self, *args):
            fake.calls.append((name, *args))
            return result

        return call

    folder_paths = ModuleType("folder_paths")
    folder_paths.get_filename_list = lambda folder: fake.files.get(folder, [])
    comfy_nodes = ModuleType("nodes")
    comfy_nodes.NODE_CLASS_MAPPINGS = {
        "UNETLoader": type("U", (), {"load_unet": record("unet", ("model",))}),
        "CLIPLoader": type("C", (), {"load_clip": record("clip", ("clip",))}),
        "VAELoader": type("V", (), {"load_vae": record("vae", ("vae",))}),
        "CheckpointLoaderSimple": type(
            "K", (), {"load_checkpoint": record("checkpoint", ("model", "clip", "vae"))}
        ),
    }

    def common_ksampler(*args, **kwargs):
        fake.calls.append(("ksampler", args, kwargs))
        return ({"samples": "rendered"},)

    comfy_nodes.common_ksampler = common_ksampler
    monkeypatch.setitem(sys.modules, "folder_paths", folder_paths)
    monkeypatch.setitem(sys.modules, "nodes", comfy_nodes)
    return fake


def fake_model(*config_names: str) -> SimpleNamespace:
    """A ComfyUI model whose config class is the last name, derived from the earlier ones."""
    cls: type = object
    for name in config_names:
        cls = type(name, (cls,), {})
    return SimpleNamespace(model=SimpleNamespace(model_config=cls()))


class TestPromptWording:
    def test_klein_gets_an_instruction(self):
        assert presets.prompt_for(KLEIN, " a red fox. ") == (
            "Turn this rough drawing into a finished, detailed image: a red fox. "
            "Keep the composition, shapes and colors of the drawing."
        )

    def test_klein_with_an_empty_prompt(self):
        assert presets.prompt_for(KLEIN, "  ").startswith(
            "Turn this rough drawing into a finished, detailed image. Keep"
        )

    @pytest.mark.parametrize("preset", [None, SDXL_LIGHTNING, SD15_LCM])
    def test_others_are_unchanged(self, preset):
        assert presets.prompt_for(preset, "a red fox. ") == "a red fox. "


class TestFlux2Sigmas:
    @pytest.mark.parametrize(
        ("steps", "size", "expected"),
        [
            # Printed by ComfyUI 0.50.0's own Flux2Scheduler.
            (4, (768, 512), [1.0, 0.9598, 0.8884, 0.7262, 0.0]),
        ],
    )
    def test_full_denoise_is_comfyui_s_schedule(self, steps, size, expected):
        assert presets.flux2_sigmas(steps, 1.0, *size) == pytest.approx(expected, abs=1e-4)

    def test_lower_denoise_starts_later_with_the_same_steps(self):
        low, high = (presets.flux2_sigmas(4, d, 768, 512) for d in (0.4, 0.85))
        assert len(low) == len(high) == 5
        assert low[0] < high[0] < 1.0
        assert low == sorted(low, reverse=True)
        assert low[-1] == 0.0


class TestLiveModel:
    def test_klein_loads_its_three_files_from_subfolders(self, comfy):
        comfy.files = {k: [f"flux2\\{v[0]}"] for k, v in KLEIN_FILES.items()}
        result = presets.PhotoshopLiveModel().execute(KLEIN, PRESET_FILE)
        assert result == ("model", "clip", "vae", KLEIN)
        assert comfy.calls == [
            ("unet", "flux2\\flux-2-klein-4b-fp8.safetensors", "default"),
            ("clip", "flux2\\qwen_3_4b.safetensors", "flux2"),
            ("vae", "flux2\\flux2-vae.safetensors"),
        ]

    def test_missing_files_are_all_named_at_once(self, comfy):
        comfy.files = {"vae": KLEIN_FILES["vae"]}
        with pytest.raises(ValueError) as error:
            presets.PhotoshopLiveModel().execute(KLEIN, PRESET_FILE)
        text = str(error.value)
        assert "flux-2-klein-4b-fp8.safetensors in models/diffusion_models: https://" in text
        assert "qwen_3_4b.safetensors in models/text_encoders: https://" in text
        assert "flux2-vae" not in text
        assert comfy.calls == []

    def test_own_checkpoint_replaces_the_preset_s(self, comfy, caplog):
        comfy.files = {"checkpoints": ["Juggernaut_Lightning.safetensors"]}
        presets.PhotoshopLiveModel().execute(SDXL_LIGHTNING, "Juggernaut_Lightning.safetensors")
        assert comfy.calls == [("checkpoint", "Juggernaut_Lightning.safetensors")]
        assert "few-step" not in caplog.text

    def test_own_ordinary_checkpoint_warns(self, comfy, caplog):
        comfy.files = {"checkpoints": ["sd_xl_base_1.0.safetensors"]}
        presets.PhotoshopLiveModel().execute(SDXL_LIGHTNING, "sd_xl_base_1.0.safetensors")
        assert "doesn't look like a few-step model" in caplog.text

    def test_own_file_from_the_other_folder_is_refused(self, comfy):
        comfy.files = {**KLEIN_FILES, "checkpoints": ["x_lcm.safetensors"]}
        with pytest.raises(ValueError, match="not in that folder"):
            presets.PhotoshopLiveModel().execute(KLEIN, "x_lcm.safetensors")

    def test_menu_lists_files_of_both_folders(self, comfy):
        comfy.files = {"checkpoints": ["a"], "diffusion_models": ["b"]}
        required = presets.PhotoshopLiveModel.INPUT_TYPES()["required"]
        assert required["model_file"][0] == [PRESET_FILE, "a", "b"]
        assert required["preset"][0] == list(PRESETS)


class TestLiveSampler:
    def run(self, model, preset, **overrides):
        values = {
            "positive": "pos",
            "negative": "neg",
            "latent_image": {"samples": "drawing"},
            "denoise": 0.6,
            "steps": 0,
            "seed": 7,
            **overrides,
        }
        return presets.PhotoshopLiveSampler().execute(model, preset, **values)

    # SSD1B stands for the ComfyUI configs that subclass SDXL.
    @pytest.mark.parametrize(
        ("config", "preset", "recipe"),
        [
            (("SDXL", "SSD1B"), SDXL_LIGHTNING, (4, 1.0, "euler", "sgm_uniform")),
            (("SD15",), SD15_LCM, (4, 2.0, "lcm", "sgm_uniform")),
        ],
    )
    def test_checkpoint_presets_run_ksampler_with_their_recipe(self, comfy, config, preset, recipe):
        model = fake_model(*config)
        assert self.run(model, preset) == ({"samples": "rendered"},)
        drawing = {"samples": "drawing"}
        assert comfy.calls == [
            ("ksampler", (model, 7, *recipe, "pos", "neg", drawing), {"denoise": 0.6})
        ]

    def test_steps_override(self, comfy):
        self.run(fake_model("SD15"), SD15_LCM, steps=8)
        assert comfy.calls[0][1][2] == 8

    @pytest.mark.parametrize("config", ["SDXL", "Flux3"])
    def test_wrong_family_is_refused(self, comfy, config):
        with pytest.raises(ValueError, match=f"reports it as {config}, the preset needs Flux2"):
            self.run(fake_model(config), KLEIN)

    def test_klein_starts_from_the_drawing_and_references_it(self, monkeypatch):
        sampled = {}
        drawing = SimpleNamespace(shape=(1, 128, 32, 48))

        def sample_custom(model, noise, cfg, sampler, sigmas, positive, negative, latent, **kw):
            sampled.update(
                cfg=cfg, sampler=sampler, sigmas=sigmas, positive=positive, latent=latent, **kw
            )
            return "rendered"

        fakes = {
            "comfy": {},
            "comfy.sample": {
                "sample_custom": sample_custom,
                "prepare_noise": lambda latent, seed, batch: ("noise", seed),
            },
            "comfy.samplers": {"sampler_object": lambda name: name},
            "comfy.utils": {"PROGRESS_BAR_ENABLED": True},
            "latent_preview": {"prepare_callback": lambda model, steps: None},
            "node_helpers": {
                "conditioning_set_values": lambda cond, values, append: (cond, values, append)
            },
            "torch": {"tensor": list},
        }
        for name, members in fakes.items():
            module = ModuleType(name)
            for key, value in members.items():
                setattr(module, key, value)
            monkeypatch.setitem(sys.modules, name, module)
            if name.startswith("comfy."):
                setattr(sys.modules["comfy"], name.split(".")[1], module)

        latent = {"samples": drawing, "batch_index": [0]}
        (result,) = self.run(fake_model("Flux2"), KLEIN, latent_image=latent, denoise=0.5)

        assert result == {"samples": "rendered", "batch_index": [0]}
        assert (sampled["cfg"], sampled["sampler"], sampled["seed"]) == (1.0, "euler", 7)
        assert sampled["latent"] is drawing
        assert sampled["positive"] == ("pos", {"reference_latents": [drawing]}, True)
        assert sampled["sigmas"] == presets.flux2_sigmas(4, 0.5, 768, 512)


class TestExampleWorkflows:
    @pytest.mark.parametrize("name", ["live_drawing_klein.json", "live_drawing_lcm.json"])
    def test_links_agree_with_the_nodes_and_refine_is_fully_muted(self, name):
        workflow = json.loads((EXAMPLES / name).read_text(encoding="utf-8"))
        by_id = {node["id"]: node for node in workflow["nodes"]}
        for link, source, out_slot, target, in_slot, _type in workflow["links"]:
            assert link in by_id[source]["outputs"][out_slot]["links"]
            assert by_id[target]["inputs"][in_slot]["link"] == link
        branch = {n["id"] for n in workflow["nodes"] if n["type"] == "PhotoshopRefineSource"}
        for _ in workflow["nodes"]:
            branch |= {link[3] for link in workflow["links"] if link[1] in branch}
        muted = {n["id"] for n in workflow["nodes"] if n["mode"] == 2}
        assert len(branch) > 1
        assert muted == branch

    def test_klein_example_uses_a_real_preset(self):
        workflow = json.loads((EXAMPLES / "live_drawing_klein.json").read_text(encoding="utf-8"))
        loader = next(n for n in workflow["nodes"] if n["type"] == "PhotoshopLiveModel")
        assert loader["widgets_values"] == [KLEIN, PRESET_FILE]


def test_live_prompt_takes_the_preset(monkeypatch):
    monkeypatch.setattr(live_module.nodes, "_require_state", lambda: SimpleNamespace(app=None))
    monkeypatch.setattr(live_module.routes, "get_live_prompt", lambda app: None)
    node = live_module.PhotoshopLivePrompt()
    assert node.execute("a fox") == ("a fox",)
    assert node.execute("a fox", KLEIN)[0].startswith("Turn this rough drawing")
    # ComfyUI passes a connected input to IS_CHANGED too.
    assert node.IS_CHANGED("a fox", preset=None) == "no-live-prompt"
