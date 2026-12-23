"""PhotoshopComposePSD node (PROTOCOL.md §6c): torch-free import, contract
shape, group-write structure/round-trip, centering math, flatten/mask
outputs, IS_CHANGED sensitivity, the consume path, filename collision
safety, and the three ``mode`` behaviors -- "Don't open (composite only)"
(old always-flat), "Re-run on every save" (non-blocking open + passthrough),
and "Wait for first save" (blocking open-then-wait) -- with their
``bridge_node`` handoff creation. Also covers the "append to existing
document" feature, driven purely by ``existing_psd_path`` (v0.5.28 removed
the earlier ``append_to_existing`` BOOLEAN and ``existing_psd`` COMBO --
see ``cpsb/compose_psd.py``'s class docstring "WIDGET-POSITION BREAKING
CHANGE" note): EMPTY means the old fresh-auto-numbered-file behavior,
byte-identical; NON-EMPTY means target resolution, run-numbered grouping
across successive appends, the missing-target/non-RGB/canvas-mismatch
guards, the atomic-write crash guarantee, and the duplicate-append caching
semantics (including switching between empty and a path superseding an
active handoff).
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from aiohttp import web
from PIL import Image
from psd_tools import PSDImage

import cpsb.compose_psd as compose_module
import cpsb.nodes as nodes_module
import cpsb.routes as routes_module
from cpsb.context import CpsbContext
from cpsb.handoff import HandoffManager, SourceRef
from cpsb.launcher import LaunchResult

ComposePSD = compose_module.PhotoshopComposePSD

#: The three ``mode`` COMBO strings, named once here (the first two reuse
#: ``BridgeMode``'s constants verbatim, the third is compose-specific).
WAIT = nodes_module.BridgeMode.WAIT_FIRST_SAVE
RERUN = nodes_module.BridgeMode.RERUN_EVERY_SAVE
DONT_OPEN = compose_module.MODE_DONT_OPEN

#: A short bound for the blocking-wait tests: they either deliver an
#: edit/cancel from a background thread well before this elapses, or
#: deliberately let it expire to exercise the TIMEOUT outcome -- keeping it
#: small keeps the suite fast.
_SHORT_TIMEOUT = 1


def make_tensor(color: tuple[int, int, int], size: tuple[int, int] = (24, 16)) -> np.ndarray:
    """A 1xHxWx3 ComfyUI-layout float32 tensor of a solid color. *size* = (width, height)."""
    img = Image.new("RGB", size, color)
    return np.asarray(img, dtype=np.float32)[None, ...] / 255.0


RED = (255, 0, 0)
GREEN = (0, 255, 0)
BLUE = (0, 0, 255)


def make_batch(colors, size: tuple[int, int] = (24, 16)) -> np.ndarray:
    """An NxHxWx3 ComfyUI-layout tensor: one solid-color frame per color.

    Models a batched IMAGE socket (e.g. a VAE Decode emitting multiple images).
    """
    return np.concatenate([make_tensor(c, size) for c in colors], axis=0)


def make_rgba(
    color: tuple[int, int, int], alpha: int = 255, size: tuple[int, int] = (24, 16)
) -> np.ndarray:
    """A 1xHxWx4 ComfyUI-layout float32 RGBA tensor of a solid color + *alpha*.

    Models a 4-channel IMAGE socket, e.g. a layer-decomposition model like "Qwen
    Image Layered Control" emitting transparent decomposed layers. *size* =
    (width, height).
    """
    r, g, b = color
    img = Image.new("RGBA", size, (r, g, b, alpha))
    return np.asarray(img, dtype=np.float32)[None, ...] / 255.0


def raises_interrupt():
    """The interrupt this test environment surfaces as (no real ComfyUI installed).

    ``nodes._raise_interrupt`` falls back to a plain ``RuntimeError`` when
    ``comfy.model_management`` isn't importable -- exactly the same fallback
    ``test_nodes.py``/``test_annotate.py``'s own blocking-wait tests rely on.
    """
    return pytest.raises(RuntimeError, match=r"comfy\.model_management")


def _assert_written_path(payload: dict, context: CpsbContext) -> None:
    """Shared assertions for the ``path`` field ``_emit_compose_written`` adds
    to a ``cpsb.compose_written`` event payload alongside the pre-existing
    ``filename`` (PROTOCOL-adjacent build brief: "Copy Path" needs the full,
    absolute, server-side location, not just the bare filename): *path* is
    absolute, sits directly inside this test's fixture ``context.input_dir``
    (every compose write lands there or at an ``existing_psd_path`` override
    that these tests always also point inside ``input_dir``, never in a
    subfolder -- matching the payload's own always-``""`` ``subfolder``), and
    ends with the same bare name the payload's ``filename`` field carries.
    """
    path = Path(payload["path"])
    assert path.is_absolute()
    assert path.parent == context.input_dir.resolve()
    assert payload["path"].endswith(payload["filename"])


@pytest.fixture
def configured_with_app(context: CpsbContext, manager: HandoffManager, loop_thread, launches):
    """Full wiring (real loop + real routes app) for the open-Photoshop modes,
    which need ``_open_in_photoshop`` -> ``routes.tier2_connected(state.app)``
    to have a real ``aiohttp.web.Application`` to inspect.
    """
    app = web.Application()
    routes_module.install(app, context, manager)
    nodes_module.configure(context, manager, app, loop_thread)
    yield
    nodes_module._state = None


class TestImportability:
    def test_module_imports_without_torch(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import cpsb.compose_psd as m, sys\n"
                "assert m.PhotoshopComposePSD is not None\n"
                "print('torch' in sys.modules)",
            ],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.strip() == "False", result.stderr


class TestContractShape:
    def test_node_attributes(self):
        assert ComposePSD.CATEGORY == "Photoshop Bridge/Handoffs"
        # `layers` (v0.5.25) is APPENDED so saved workflows' existing links,
        # which ComfyUI stores by output slot index, keep their meaning.
        assert ComposePSD.RETURN_TYPES == ("IMAGE", "MASK", "STRING", "IMAGE")
        assert ComposePSD.RETURN_NAMES == ("image", "mask", "filename", "layers")
        assert ComposePSD.FUNCTION == "execute"

    def test_input_types_shape(self):
        spec = ComposePSD.INPUT_TYPES()
        assert "filename_prefix" not in spec["required"]  # removed widget
        group_type, group_config = spec["required"]["group_name"]
        assert group_type == "STRING"
        assert group_config["default"] == "ComfyUI Layers"
        # `layer_name` (a single base-name textbox) is REMOVED (product owner:
        # "Remove the separate layer name textbox") -- `layer_names` (hidden,
        # per-slot JSON) replaces it at the same required position.
        assert "layer_name" not in spec["required"]
        names_type, names_config = spec["required"]["layer_names"]
        assert names_type == "STRING"
        assert names_config["default"] == ""
        assert spec["hidden"] == {"unique_id": "UNIQUE_ID"}

    def test_mode_combo_is_the_three_protocol_strings(self):
        """PROTOCOL.md §6c: the SAME two BridgeMode strings + the compose-only
        third, default "Wait for first save".
        """
        mode_spec = ComposePSD.INPUT_TYPES()["required"]["mode"]
        options, config = mode_spec
        assert options == [WAIT, RERUN, DONT_OPEN]
        assert options == [
            "Wait for first save",
            "Re-run on every save",
            "Don't open (composite only)",
        ]
        assert config["default"] == WAIT
        # The third string is NOT the bridge node's OPEN_ONLY ("Open only (don't
        # wait)") -- different text, different behavior (PROTOCOL.md §6c).
        assert DONT_OPEN != nodes_module.BridgeMode.OPEN_ONLY

    def test_timeout_seconds_input(self):
        spec = ComposePSD.INPUT_TYPES()
        timeout_type, timeout_config = spec["required"]["timeout_seconds"]
        assert timeout_type == "INT"
        assert timeout_config["default"] == 1800
        assert timeout_config["min"] == 10
        assert timeout_config["max"] == 86400

    def test_optional_images_generous_and_all_image_type(self):
        spec = ComposePSD.INPUT_TYPES()
        optional = spec["optional"]
        # MAX_IMAGE_INPUTS image sockets + the optional LAYERS stack socket
        # (docs/roadmap/layered-images.md L2).
        assert len(optional) == compose_module.MAX_IMAGE_INPUTS + 1
        assert "image_1" in optional
        assert f"image_{compose_module.MAX_IMAGE_INPUTS}" in optional
        assert optional["layers"][0] == "LAYERS"
        assert all(
            value[0] == "IMAGE" for name, value in optional.items() if name != "layers"
        )


class TestSanitizeFilenamePrefix:
    def test_blank_falls_back_to_default(self):
        assert compose_module._sanitize_filename_prefix("") == "compose"
        assert compose_module._sanitize_filename_prefix("   ") == "compose"

    def test_dot_and_dotdot_fall_back(self):
        assert compose_module._sanitize_filename_prefix(".") == "compose"
        assert compose_module._sanitize_filename_prefix("..") == "compose"

    def test_path_separators_are_stripped(self):
        assert compose_module._sanitize_filename_prefix("../secret") == ".._secret"
        assert compose_module._sanitize_filename_prefix("a/b\\c") == "a_b_c"

    def test_ordinary_value_passes_through(self):
        assert compose_module._sanitize_filename_prefix("my_comp") == "my_comp"

    def test_strips_surrounding_whitespace(self):
        assert compose_module._sanitize_filename_prefix("  padded  ") == "padded"


class TestCollectConnectedImages:
    """Returns ``(index, tensor)`` pairs (not bare tensors) so a disconnected
    MIDDLE gap never shifts a later socket's own index -- needed for
    per-slot custom-name lookup (:class:`TestResolveLayerNames`)."""

    def test_only_connected_indices_in_order(self):
        kwargs = {"image_3": "c", "image_1": "a", "image_20": "t"}
        assert compose_module._collect_connected_images(kwargs) == [(1, "a"), (3, "c"), (20, "t")]

    def test_empty_when_none_connected(self):
        assert compose_module._collect_connected_images({}) == []

    def test_ignores_indices_beyond_max(self):
        kwargs = {f"image_{compose_module.MAX_IMAGE_INPUTS + 1}": "ignored", "image_1": "a"}
        assert compose_module._collect_connected_images(kwargs) == [(1, "a")]


class TestCenteredOffset:
    def test_exact_fit_is_zero(self):
        assert compose_module._centered_offset(10, 10) == 0

    def test_even_difference(self):
        assert compose_module._centered_offset(4, 10) == 3

    def test_odd_difference_floors(self):
        # (9 - 4) // 2 == 2 (not 2.5) -- floor-division centering.
        assert compose_module._centered_offset(4, 9) == 2


class TestBuildGroupPsd:
    """Low-level structural verification, same discipline as
    ``tests/test_psd_io.py``: build, save, REOPEN via a fresh ``PSDImage.open``,
    assert on the reopened structure -- not the in-memory object.
    """

    def test_group_structure_and_layer_order(self, tmp_path):
        images = [
            Image.new("RGB", (10, 6), RED),
            Image.new("RGB", (8, 8), GREEN),
            Image.new("RGB", (4, 4), BLUE),
        ]
        psd, canvas_w, canvas_h, placements = compose_module._build_group_psd(images, "My Group")
        assert (canvas_w, canvas_h) == (10, 8)
        assert len(placements) == 3

        out = tmp_path / "grouped.psd"
        psd.save(out)
        reopened = PSDImage.open(out)

        assert reopened.size == (10, 8)
        assert len(reopened) == 1  # one top-level child: the group
        group = reopened[0]
        assert group.kind == "group"
        assert group.name == "My Group"
        assert len(group) == 3
        assert [layer.name for layer in group] == ["Layer 1", "Layer 2", "Layer 3"]

    def test_explicit_layer_names_used_verbatim(self, tmp_path):
        """An explicit ``layer_names`` list (what ``execute()`` passes, already
        resolved via ``_resolve_layer_names``) is used verbatim, one per image,
        in order."""
        images = [Image.new("RGB", (4, 4), RED), Image.new("RGB", (4, 4), GREEN)]
        psd, _, _, _ = compose_module._build_group_psd(images, "G", ["Frame 1", "Frame 2"])
        out = tmp_path / "named.psd"
        psd.save(out)
        group = PSDImage.open(out)[0]
        assert [layer.name for layer in group] == ["Frame 1", "Frame 2"]

    def test_omitted_layer_names_falls_back_to_default_numbering(self, tmp_path):
        """``layer_names=None`` (the default) falls back to the long-standing
        ``"Layer 1".."Layer N"`` scheme -- unchanged pre-rename behavior for a
        direct/low-level caller that has nothing to say about naming."""
        images = [Image.new("RGB", (4, 4), RED), Image.new("RGB", (4, 4), GREEN)]
        psd, _, _, _ = compose_module._build_group_psd(images, "G")
        out = tmp_path / "default_named.psd"
        psd.save(out)
        group = PSDImage.open(out)[0]
        assert [layer.name for layer in group] == ["Layer 1", "Layer 2"]

    def test_odd_size_centering_reopens_at_expected_bbox(self, tmp_path):
        images = [Image.new("RGB", (7, 9), RED), Image.new("RGB", (4, 4), BLUE)]
        psd, canvas_w, canvas_h, _ = compose_module._build_group_psd(images, "G")
        assert (canvas_w, canvas_h) == (7, 9)

        out = tmp_path / "odd.psd"
        psd.save(out)
        group = PSDImage.open(out)[0]
        bboxes = {layer.name: layer.bbox for layer in group}
        assert bboxes["Layer 1"] == (0, 0, 7, 9)  # exact-fit dimension: offset 0
        assert bboxes["Layer 2"] == (1, 2, 5, 6)  # (7-4)//2=1, (9-4)//2=2

    def test_single_image_n1(self, tmp_path):
        images = [Image.new("RGB", (13, 17), RED)]
        psd, canvas_w, canvas_h, placements = compose_module._build_group_psd(images, "Solo")
        assert (canvas_w, canvas_h) == (13, 17)
        assert placements[0][1:] == (0, 0)  # single image: no offset

        out = tmp_path / "n1.psd"
        psd.save(out)
        group = PSDImage.open(out)[0]
        assert len(group) == 1
        assert group[0].bbox == (0, 0, 13, 17)

    def test_eight_images_n8_order_preserved(self, tmp_path):
        images = [Image.new("RGB", (10 + i, 10 + i * 2), (i * 10 % 255, 0, 0)) for i in range(1, 9)]
        psd, _, _, _ = compose_module._build_group_psd(images, "Eight")
        out = tmp_path / "n8.psd"
        psd.save(out)
        group = PSDImage.open(out)[0]
        assert len(group) == 8
        assert [layer.name for layer in group] == [f"Layer {i}" for i in range(1, 9)]

    def test_canvas_is_max_across_mismatched_dimensions(self, tmp_path):
        # Widest image is short; tallest image is narrow -- canvas takes the
        # max of EACH dimension independently, from possibly different inputs.
        images = [Image.new("RGB", (20, 5), RED), Image.new("RGB", (5, 20), BLUE)]
        _, canvas_w, canvas_h, _ = compose_module._build_group_psd(images, "G")
        assert (canvas_w, canvas_h) == (20, 20)

    def test_rgba_layer_reopens_with_transparency(self, tmp_path):
        """PROTOCOL.md §6c use case: a transparent decomposed layer written into
        the PSD reopens (fresh ``PSDImage.open``) still carrying per-pixel
        transparency -- some alpha < 255 -- not flattened to opaque.
        """
        opaque = Image.new("RGB", (8, 8), RED)  # bottom, fully opaque
        top = Image.new("RGBA", (8, 8), (0, 255, 0, 0))  # start fully transparent
        for x in range(4):  # left half half-opaque, right half fully transparent
            for y in range(8):
                top.putpixel((x, y), (0, 255, 0, 128))

        psd, _w, _h, placements = compose_module._build_group_psd([opaque, top], "G")
        # The RGBA source is kept RGBA (alpha not dropped before the write).
        assert placements[1][0].mode == "RGBA"

        out = tmp_path / "rgba.psd"
        psd.save(out)
        group = PSDImage.open(out)[0]
        top_layer = group[1]  # Layer 2 == the RGBA top
        alphas = np.asarray(top_layer.composite().convert("RGBA"))[..., 3]
        assert alphas.min() < 255  # transparency survived the round trip
        assert alphas.max() > 0  # ... and it is not uniformly transparent either


class TestFlattenPlacements:
    def test_covers_union_of_layer_bboxes_only(self):
        placements = [
            (Image.new("RGB", (4, 4), RED), 0, 0),
            (Image.new("RGB", (2, 2), BLUE), 6, 6),
        ]
        result = compose_module._flatten_placements(placements, 10, 10)
        assert result.mode == "RGBA"
        assert result.size == (10, 10)
        assert result.getpixel((0, 0)) == (255, 0, 0, 255)  # inside layer 1
        assert result.getpixel((7, 7)) == (0, 0, 255, 255)  # inside layer 2
        assert result.getpixel((9, 9))[3] == 0  # outside every layer: transparent

    def test_later_placement_paints_over_earlier(self):
        placements = [
            (Image.new("RGB", (4, 4), RED), 0, 0),
            (Image.new("RGB", (4, 4), BLUE), 0, 0),  # same bbox, on top
        ]
        result = compose_module._flatten_placements(placements, 4, 4)
        assert result.getpixel((0, 0)) == (0, 0, 255, 255)  # top layer wins

    def test_full_coverage_when_bottom_layer_fills_canvas(self):
        placements = [(Image.new("RGB", (5, 5), GREEN), 0, 0)]
        result = compose_module._flatten_placements(placements, 5, 5)
        assert all(result.getpixel((x, y))[3] == 255 for x in range(5) for y in range(5))

    def test_semi_transparent_top_blends_with_layer_below(self):
        """Alpha-aware "over" compositing: a half-opaque top layer BLENDS with the
        opaque layer beneath it rather than fully replacing it.
        """
        placements = [
            (Image.new("RGBA", (4, 4), (255, 0, 0, 255)), 0, 0),  # opaque red (bottom)
            (Image.new("RGBA", (4, 4), (0, 0, 255, 128)), 0, 0),  # ~half blue (top)
        ]
        result = compose_module._flatten_placements(placements, 4, 4)
        r, g, b, a = result.getpixel((0, 0))
        assert a == 255  # bottom is opaque -> composite fully opaque
        # A plain overwrite would give pure blue (255, 0). Blended: both nonzero.
        assert 0 < r < 255
        assert 0 < b < 255
        assert g == 0

    def test_fully_transparent_top_reveals_layer_below(self):
        """A fully-transparent upper layer lets the layer below show through
        (an opaque overwrite would have hidden it).
        """
        placements = [
            (Image.new("RGBA", (4, 4), (255, 0, 0, 255)), 0, 0),  # opaque red
            (Image.new("RGBA", (4, 4), (0, 0, 255, 0)), 0, 0),  # fully transparent blue
        ]
        result = compose_module._flatten_placements(placements, 4, 4)
        assert result.getpixel((0, 0)) == (255, 0, 0, 255)  # red beneath shows through

    def test_rgb_layer_still_overwrites_bbox_opaquely(self):
        """3-channel (all-opaque) path is unchanged: a later RGB layer overwrites
        the earlier one exactly, alpha 255 across its bbox.
        """
        placements = [
            (Image.new("RGB", (4, 4), RED), 0, 0),
            (Image.new("RGB", (4, 4), BLUE), 0, 0),
        ]
        result = compose_module._flatten_placements(placements, 4, 4)
        assert result.getpixel((0, 0)) == (0, 0, 255, 255)  # top RGB layer wins, opaque


class TestAllocateOutputPath:
    def test_first_call_uses_index_one(self, tmp_path):
        path = compose_module._allocate_output_path(tmp_path, "compose")
        assert path == tmp_path / "compose_00001.psd"

    def test_skips_existing_indices(self, tmp_path):
        (tmp_path / "compose_00001.psd").write_bytes(b"x")
        (tmp_path / "compose_00002.psd").write_bytes(b"x")
        path = compose_module._allocate_output_path(tmp_path, "compose")
        assert path == tmp_path / "compose_00003.psd"

    def test_creates_missing_input_dir(self, tmp_path):
        missing = tmp_path / "not_yet_created"
        path = compose_module._allocate_output_path(missing, "compose")
        assert missing.is_dir()
        assert path == missing / "compose_00001.psd"

    def test_different_prefixes_do_not_collide(self, tmp_path):
        (tmp_path / "a_00001.psd").write_bytes(b"x")
        path = compose_module._allocate_output_path(tmp_path, "b")
        assert path == tmp_path / "b_00001.psd"


class TestComputeInputsHash:
    def test_deterministic_for_identical_inputs(self):
        images = [Image.new("RGB", (4, 4), RED)]
        h1 = compose_module._compute_inputs_hash(images, "compose", "Group", DONT_OPEN)
        h2 = compose_module._compute_inputs_hash(images, "compose", "Group", DONT_OPEN)
        assert h1 == h2
        assert len(h1) == 64

    def test_changes_with_pixel_content(self):
        h_red = compose_module._compute_inputs_hash(
            [Image.new("RGB", (4, 4), RED)], "compose", "Group", DONT_OPEN
        )
        h_blue = compose_module._compute_inputs_hash(
            [Image.new("RGB", (4, 4), BLUE)], "compose", "Group", DONT_OPEN
        )
        assert h_red != h_blue

    def test_changes_with_image_count(self):
        one = compose_module._compute_inputs_hash(
            [Image.new("RGB", (4, 4), RED)], "compose", "Group", DONT_OPEN
        )
        two = compose_module._compute_inputs_hash(
            [Image.new("RGB", (4, 4), RED)] * 2, "compose", "Group", DONT_OPEN
        )
        assert one != two

    def test_changes_with_order(self):
        a = compose_module._compute_inputs_hash(
            [Image.new("RGB", (4, 4), RED), Image.new("RGB", (4, 4), BLUE)],
            "compose",
            "Group",
            DONT_OPEN,
        )
        b = compose_module._compute_inputs_hash(
            [Image.new("RGB", (4, 4), BLUE), Image.new("RGB", (4, 4), RED)],
            "compose",
            "Group",
            DONT_OPEN,
        )
        assert a != b

    def test_changes_with_filename_prefix(self):
        images = [Image.new("RGB", (4, 4), RED)]
        a = compose_module._compute_inputs_hash(images, "compose", "Group", DONT_OPEN)
        b = compose_module._compute_inputs_hash(images, "other", "Group", DONT_OPEN)
        assert a != b

    def test_changes_with_group_name(self):
        images = [Image.new("RGB", (4, 4), RED)]
        a = compose_module._compute_inputs_hash(images, "compose", "Group", DONT_OPEN)
        b = compose_module._compute_inputs_hash(images, "compose", "Other", DONT_OPEN)
        assert a != b

    def test_changes_with_mode(self):
        """Switching mode changes the hash (so a handoff created under one mode
        never matches a run under another, PROTOCOL.md §6c).
        """
        images = [Image.new("RGB", (4, 4), RED)]
        a = compose_module._compute_inputs_hash(images, "compose", "Group", DONT_OPEN)
        b = compose_module._compute_inputs_hash(images, "compose", "Group", WAIT)
        c = compose_module._compute_inputs_hash(images, "compose", "Group", RERUN)
        assert a != b
        assert a != c
        assert b != c

    def test_changes_with_layer_names(self):
        """Renaming an ``image_N`` slot (the ``layer_names`` hidden widget's
        raw JSON) must change the hash -- PROTOCOL.md §6c: a rename has to
        correctly invalidate any cached/consumable result for this node."""
        images = [Image.new("RGB", (4, 4), RED)]
        a = compose_module._compute_inputs_hash(images, "compose", "Group", DONT_OPEN)
        b = compose_module._compute_inputs_hash(
            images, "compose", "Group", DONT_OPEN, layer_names='{"image_1": "Sky"}'
        )
        assert a != b

    def test_stable_when_layer_names_unchanged(self):
        images = [Image.new("RGB", (4, 4), RED)]
        a = compose_module._compute_inputs_hash(
            images, "compose", "Group", DONT_OPEN, layer_names='{"image_1": "Sky"}'
        )
        b = compose_module._compute_inputs_hash(
            images, "compose", "Group", DONT_OPEN, layer_names='{"image_1": "Sky"}'
        )
        assert a == b


class TestComputeIdentityHash:
    """:func:`compose_module._compute_identity_hash` directly -- the
    mode/prefix-FREE value a ``bridge_node`` handoff's ``source_hash`` is
    recorded as (see the many indirect exercises of it via ``TestIsChanged``/
    ``TestExecuteConsumePath`` for the reuse/supersede behavior this feeds).
    """

    def test_changes_with_layer_names(self):
        images = [Image.new("RGB", (4, 4), RED)]
        a = compose_module._compute_identity_hash(images, "Group")
        b = compose_module._compute_identity_hash(images, "Group", layer_names='{"image_1": "Sky"}')
        assert a != b

    def test_stable_when_layer_names_unchanged(self):
        images = [Image.new("RGB", (4, 4), RED)]
        a = compose_module._compute_identity_hash(images, "Group", layer_names='{"image_1": "Sky"}')
        b = compose_module._compute_identity_hash(images, "Group", layer_names='{"image_1": "Sky"}')
        assert a == b

    def test_different_names_change_the_hash(self):
        images = [Image.new("RGB", (4, 4), RED)]
        a = compose_module._compute_identity_hash(images, "Group", layer_names='{"image_1": "Sky"}')
        b = compose_module._compute_identity_hash(
            images, "Group", layer_names='{"image_1": "Ground"}'
        )
        assert a != b


class TestCollectLayerImages:
    """Batch expansion + the max_layers cap (multi-image IMAGE input -> layers),
    plus the ``origins`` list (:func:`compose_module._resolve_layer_names`'s
    own input) each layer's ``(slot_index, frame_index, frames_in_slot)``.
    """

    def test_frames_to_pils_expands_batch(self):
        pils = compose_module._tensor_frames_to_pils(make_batch([RED, GREEN]))
        assert [p.getpixel((0, 0)) for p in pils] == [RED, GREEN]

    def test_single_socket_batch_expands_to_layers(self):
        kwargs = {"image_1": make_batch([RED, GREEN, BLUE])}
        pils, total, origins = compose_module._collect_layer_images(kwargs, max_layers=64)
        assert total == 3
        assert [p.getpixel((0, 0)) for p in pils] == [RED, GREEN, BLUE]
        assert origins == [(1, 1, 3), (1, 2, 3), (1, 3, 3)]

    def test_multiple_sockets_concatenate_index_then_batch_order(self):
        kwargs = {"image_1": make_batch([RED, GREEN]), "image_2": make_batch([BLUE])}
        pils, total, origins = compose_module._collect_layer_images(kwargs, max_layers=64)
        assert total == 3
        assert [p.getpixel((0, 0)) for p in pils] == [RED, GREEN, BLUE]
        assert origins == [(1, 1, 2), (1, 2, 2), (2, 1, 1)]

    def test_cap_truncates_and_reports_total(self):
        kwargs = {"image_1": make_batch([RED] * 10)}
        pils, total, origins = compose_module._collect_layer_images(kwargs, max_layers=4)
        assert total == 10
        assert len(pils) == 4
        assert origins == [(1, 1, 4), (1, 2, 4), (1, 3, 4), (1, 4, 4)]

    def test_cap_spans_sockets(self):
        kwargs = {"image_1": make_batch([RED] * 3), "image_2": make_batch([BLUE] * 3)}
        pils, total, origins = compose_module._collect_layer_images(kwargs, max_layers=4)
        assert total == 6
        # 3 from image_1 (bottom), then 1 from image_2 -- cap hit mid-socket.
        assert [p.getpixel((0, 0)) for p in pils] == [RED, RED, RED, BLUE]
        assert origins == [(1, 1, 3), (1, 2, 3), (1, 3, 3), (2, 1, 1)]

    def test_gap_preserves_true_slot_index(self):
        """A disconnected MIDDLE slot (``image_2`` never connected) must not
        shift ``image_3``'s origin down to slot 2 -- origins track the REAL
        ``image_N``, not a compacted position (this is what lets a rename on
        ``image_3`` still resolve correctly with a gap at ``image_2``)."""
        kwargs = {"image_1": make_batch([RED]), "image_3": make_batch([BLUE])}
        pils, total, origins = compose_module._collect_layer_images(kwargs, max_layers=64)
        assert total == 2
        assert len(pils) == 2
        assert origins == [(1, 1, 1), (3, 1, 1)]

    def test_no_sockets_is_empty(self):
        pils, total, origins = compose_module._collect_layer_images({}, max_layers=64)
        assert pils == []
        assert total == 0
        assert origins == []


class TestParseLayerNames:
    """The hidden ``layer_names`` widget's JSON contract (PROTOCOL.md §6c):
    a JSON object mapping a renamed ``image_N`` slot to its label. Must never
    raise -- a malformed/foreign/pre-rename-stale value degrades to "no
    custom names" instead.
    """

    def test_empty_string_is_no_custom_names(self):
        assert compose_module._parse_layer_names("") == {}

    def test_whitespace_only_is_no_custom_names(self):
        assert compose_module._parse_layer_names("   ") == {}

    def test_valid_object_parses(self):
        assert compose_module._parse_layer_names('{"image_1": "Sky"}') == {"image_1": "Sky"}

    def test_multiple_entries_parse(self):
        raw = '{"image_1": "Sky", "image_3": "Foreground"}'
        assert compose_module._parse_layer_names(raw) == {
            "image_1": "Sky",
            "image_3": "Foreground",
        }

    def test_malformed_json_falls_back_to_empty(self):
        assert compose_module._parse_layer_names("{not valid json") == {}

    def test_bare_word_falls_back_to_empty(self):
        """BACKWARD-COMPAT: a pre-rename workflow's stale ``layer_name`` STRING
        value (e.g. the literal text ``Layer``, no quotes) is not valid JSON
        at all -- it must degrade gracefully, not raise."""
        assert compose_module._parse_layer_names("Layer") == {}

    def test_non_object_json_falls_back_to_empty(self):
        assert compose_module._parse_layer_names("[1, 2, 3]") == {}
        assert compose_module._parse_layer_names('"just a string"') == {}
        assert compose_module._parse_layer_names("42") == {}
        assert compose_module._parse_layer_names("null") == {}

    def test_non_string_values_are_dropped(self):
        raw = '{"image_1": 5, "image_2": "OK", "image_3": null}'
        assert compose_module._parse_layer_names(raw) == {"image_2": "OK"}

    def test_non_string_keys_are_dropped(self):
        # JSON object keys are always strings once parsed, but a numeric-looking
        # key is still just a string key ("1") -- not a special case, included
        # here to document that _parse_layer_names does not coerce it.
        assert compose_module._parse_layer_names('{"1": "Sky"}') == {"1": "Sky"}

    def test_blank_value_is_dropped(self):
        assert compose_module._parse_layer_names('{"image_1": "   "}') == {}

    def test_values_are_trimmed(self):
        assert compose_module._parse_layer_names('{"image_1": "  Sky  "}') == {"image_1": "Sky"}

    def test_logs_a_warning_on_malformed_json(self, caplog):
        with caplog.at_level(logging.WARNING, logger="cpsb"):
            compose_module._parse_layer_names("{not valid json")
        assert "layer_names" in caplog.text

    def test_logs_a_warning_on_non_object_json(self, caplog):
        with caplog.at_level(logging.WARNING, logger="cpsb"):
            compose_module._parse_layer_names("[1, 2, 3]")
        assert "layer_names" in caplog.text


class TestDefaultLayerNames:
    def test_generates_numbered_sequence(self):
        assert compose_module._default_layer_names(3) == ["Layer 1", "Layer 2", "Layer 3"]

    def test_zero_is_empty(self):
        assert compose_module._default_layer_names(0) == []


class TestResolveLayerNames:
    """``(origins, custom_names) -> per-layer names`` (PROTOCOL.md §6c) --
    the core of "renaming an ``image_N`` slot makes that its layer's name".
    """

    def test_no_custom_names_uses_default_numbered_scheme(self):
        origins = [(1, 1, 1), (2, 1, 1), (3, 1, 1)]
        assert compose_module._resolve_layer_names(origins, {}) == [
            "Layer 1",
            "Layer 2",
            "Layer 3",
        ]

    def test_custom_name_used_verbatim_for_single_frame_slot(self):
        """A renamed slot's label becomes the layer's name EXACTLY -- not
        suffixed with a number -- when that slot contributed one layer."""
        origins = [(1, 1, 1), (2, 1, 1)]
        names = compose_module._resolve_layer_names(origins, {"image_1": "Sky"})
        assert names == ["Sky", "Layer 2"]

    def test_only_the_renamed_slot_is_affected(self):
        """Per-slot resolution: naming one slot must not change another
        slot's own (default) name."""
        origins = [(1, 1, 1), (2, 1, 1), (3, 1, 1)]
        names = compose_module._resolve_layer_names(origins, {"image_2": "Midground"})
        assert names == ["Layer 1", "Midground", "Layer 3"]

    def test_multi_frame_slot_suffixes_the_custom_name(self):
        """A renamed slot whose own IMAGE batch produced more than one layer
        gets its custom name suffixed per frame, so the layers stay
        distinguishable rather than colliding on one identical name."""
        origins = [(1, 1, 3), (1, 2, 3), (1, 3, 3)]
        names = compose_module._resolve_layer_names(origins, {"image_1": "Sky"})
        assert names == ["Sky 1", "Sky 2", "Sky 3"]

    def test_gap_slot_number_used_for_lookup_not_flat_position(self):
        """``image_2`` is a disconnected gap; ``image_3`` keeps ITS OWN slot
        number for custom-name lookup, not a compacted index."""
        origins = [(1, 1, 1), (3, 1, 1)]
        names = compose_module._resolve_layer_names(origins, {"image_3": "Foreground"})
        assert names == ["Layer 1", "Foreground"]

    def test_blank_custom_name_falls_back_to_default(self):
        """Defensive: even if a caller passed an entry with a blank value
        (``_parse_layer_names`` itself never would), a falsy custom name
        falls back to the default rather than emitting a blank layer name."""
        origins = [(1, 1, 1)]
        assert compose_module._resolve_layer_names(origins, {"image_1": ""}) == ["Layer 1"]

    def test_empty_origins_is_empty(self):
        assert compose_module._resolve_layer_names([], {"image_1": "Sky"}) == []


class TestChannelAwareConversion:
    """The channel count -- not a forced ``"RGB"`` mode -- drives the PIL mode, so
    a 4-channel (RGBA) IMAGE tensor (e.g. "Qwen Image Layered Control") expands
    un-garbled AND keeps its alpha, while the normal 3-channel path is unchanged.
    """

    def test_four_channel_batch_expands_ungarbled_full_array(self):
        """The confirmed bug: forcing mode="RGB" on a 4-byte-per-pixel buffer
        byte-misaligned every pixel past (0, 0) into noise. A per-pixel-distinct
        RGBA frame must now round-trip on the FULL array (not just the corner).
        """
        rng = np.random.default_rng(1234)
        frame = rng.integers(0, 256, size=(5, 7, 4), dtype=np.uint8)  # (H, W, RGBA)
        tensor = frame[None, ...].astype(np.float32) / 255.0

        pil = compose_module._tensor_frames_to_pils(tensor)[0]
        assert pil.mode == "RGBA"
        arr = np.asarray(pil)
        assert arr.shape == (5, 7, 4)
        # Whole-array match, not just (0, 0): proves un-garbling.
        assert np.array_equal(arr[..., :3], frame[..., :3])
        # Alpha preserved end to end.
        assert np.array_equal(arr[..., 3], frame[..., 3])

    def test_solid_rgba_batch_keeps_alpha(self):
        pils = compose_module._tensor_frames_to_pils(make_rgba(RED, alpha=64, size=(6, 6)))
        assert pils[0].mode == "RGBA"
        assert pils[0].getpixel((0, 0)) == (255, 0, 0, 64)

    def test_three_channel_path_unchanged(self):
        """The normal-VAE (3-channel) path stays RGB with the same pixels."""
        pils = compose_module._tensor_frames_to_pils(make_batch([RED, GREEN]))
        assert all(p.mode == "RGB" for p in pils)
        assert [p.getpixel((0, 0)) for p in pils] == [RED, GREEN]

    def test_single_channel_becomes_rgb(self):
        arr = np.zeros((1, 3, 5, 1), dtype=np.float32)
        arr[0, 1, 2, 0] = 1.0  # white at (x=2, y=1)
        pils = compose_module._tensor_frames_to_pils(arr)
        assert pils[0].mode == "RGB"
        assert pils[0].getpixel((2, 1)) == (255, 255, 255)

    def test_two_channel_treated_as_grayscale_rgb(self):
        arr = np.zeros((1, 2, 2, 2), dtype=np.float32)
        arr[0, 0, 0, 0] = 1.0  # first band drives luminance; second band ignored
        pils = compose_module._tensor_frames_to_pils(arr)
        assert pils[0].mode == "RGB"
        assert pils[0].getpixel((0, 0)) == (255, 255, 255)

    def test_frame_without_channel_dim_is_grayscale(self):
        arr = np.zeros((1, 2, 2), dtype=np.float32)  # (N, H, W): each frame is 2-D
        arr[0, 0, 0] = 1.0
        pils = compose_module._tensor_frames_to_pils(arr)
        assert pils[0].mode == "RGB"
        assert pils[0].getpixel((0, 0)) == (255, 255, 255)

    def test_five_channel_keeps_first_four_as_rgba(self):
        """Extra channels beyond RGBA are dropped (first four kept); the sliced
        view is made contiguous so ``Image.fromarray`` reads it correctly.
        """
        rng = np.random.default_rng(99)
        frame = rng.integers(0, 256, size=(4, 4, 5), dtype=np.uint8)
        tensor = frame[None, ...].astype(np.float32) / 255.0
        pil = compose_module._tensor_frames_to_pils(tensor)[0]
        assert pil.mode == "RGBA"
        assert np.array_equal(np.asarray(pil), frame[..., :4])


class TestFlattenAlphaDrivesMask:
    """The flatten's alpha becomes the node's MASK output (via
    ``nodes._tensors_from_image``): opaque -> MASK 0, transparent -> MASK 1.
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_transparent_region_yields_mask_one_covered_yields_zero(self):
        # One opaque 4x4 layer on an 8x8 canvas: covered corner opaque, far
        # corner never reached (transparent).
        placements = [(Image.new("RGBA", (4, 4), (0, 255, 0, 255)), 0, 0)]
        result = compose_module._flatten_placements(placements, 8, 8)
        _image, mask = nodes_module._tensors_from_image(result)
        assert mask[0, 0, 0].item() == 0.0  # covered/opaque -> mask 0
        assert mask[0, 7, 7].item() == 1.0  # uncovered/transparent -> mask 1


class TestIsChanged:
    def test_bare_hash_when_no_active_handoff(self, configured):
        value = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        assert len(value) == 64

    def test_changes_when_input_pixels_change(self, configured):
        before = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        after = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(GREEN),
        )
        assert before != after

    def test_changes_when_param_changes(self, configured):
        before = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        after = ComposePSD.IS_CHANGED(
            filename_prefix="other",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        assert before != after

    def test_changes_when_mode_changes(self, configured):
        before = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        after = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        assert before != after

    def test_timeout_seconds_excluded_from_hash(self, configured):
        """PROTOCOL.md §6c/§6: timeout only bounds the wait, never the output,
        so it must NOT force re-execution -- mirrors the bridge/annotate nodes.
        """
        a = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=10,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        b = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=54321,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        assert a == b

    def test_changes_when_matching_edit_arrives(self, context, manager, configured):
        tensor = make_tensor(RED)
        pil_images = [nodes_module._tensor_to_pil(tensor)]
        prefix = compose_module._sanitize_filename_prefix("compose")
        inputs_hash = compose_module._compute_inputs_hash(pil_images, prefix, "Group", WAIT)
        # The handoff's OWN source_hash is the mode/prefix-FREE identity hash
        # (the defect-3 fix: a bridge_node handoff's source_hash must never
        # bake `mode` in, or a mere mode flip would strand it) -- NOT the
        # mode-sensitive inputs_hash above, which is IS_CHANGED's own return
        # value only.
        identity_hash = compose_module._compute_identity_hash(pil_images, "Group")

        before = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        assert before == inputs_hash

        meta = manager.create(
            origin_node_id="1",
            origin_kind="bridge_node",
            workflow_name="",
            source=SourceRef(filename="compose_00001.psd", subfolder="", type="input"),
            original_image=Image.new("RGBA", (4, 4), (0, 0, 0, 0)),
            source_hash=identity_hash,
        )
        manager.ingest_edit(meta.handoff_id, Image.new("RGB", (4, 4), (5, 5, 5)), "plugin")

        after = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        assert after != before
        assert after.startswith(inputs_hash + ":")

        # A second edit changes the value again.
        manager.ingest_edit(meta.handoff_id, Image.new("RGB", (4, 4), (6, 6, 6)), "plugin")
        after2 = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        assert after2 != after
        assert after2.startswith(inputs_hash + ":")

    def test_mismatched_source_hash_handoff_is_ignored(self, context, manager, configured):
        tensor = make_tensor(RED)
        meta = manager.create(
            origin_node_id="1",
            origin_kind="bridge_node",
            workflow_name="",
            source=SourceRef(filename="compose_00001.psd", subfolder="", type="input"),
            original_image=Image.new("RGBA", (4, 4), (0, 0, 0, 0)),
            source_hash="deadbeef" * 8,
        )
        manager.ingest_edit(meta.handoff_id, Image.new("RGB", (4, 4), (5, 5, 5)), "plugin")

        pil_images = [nodes_module._tensor_to_pil(tensor)]
        expected_bare = compose_module._compute_inputs_hash(pil_images, "compose", "Group", WAIT)
        value = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        assert value == expected_bare

    def test_wrong_origin_kind_handoff_is_ignored(self, context, manager, configured):
        """A ``load_psd`` handoff (the wrong kind now -- this node writes
        ``bridge_node``) must be ignored even with a matching source_hash+edit.
        """
        tensor = make_tensor(RED)
        pil_images = [nodes_module._tensor_to_pil(tensor)]
        inputs_hash = compose_module._compute_inputs_hash(pil_images, "compose", "Group", WAIT)
        meta = manager.create(
            origin_node_id="1",
            origin_kind="load_psd",
            workflow_name="",
            source=SourceRef(filename="compose_00001.psd", subfolder="", type="input"),
            original_image=Image.new("RGB", (4, 4), (0, 0, 0)),
            source_hash=inputs_hash,
        )
        manager.ingest_edit(meta.handoff_id, Image.new("RGB", (4, 4), (5, 5, 5)), "plugin")

        value = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        assert value == inputs_hash

    def test_unconfigured_returns_bare_hash_without_raising(self):
        assert nodes_module._state is None
        value = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        assert len(value) == 64

    def test_changes_when_layer_names_change(self, configured):
        """PROTOCOL.md §6c: renaming an ``image_N`` slot must re-execute this
        node even with pixel-identical inputs, so a stale (pre-rename)
        composite is never served after the rename."""
        before = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        after = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
            layer_names='{"image_1": "Sky"}',
        )
        assert before != after

    def test_stable_when_layer_names_unchanged(self, configured):
        kwargs = dict(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
            layer_names='{"image_1": "Sky"}',
        )
        assert ComposePSD.IS_CHANGED(**kwargs) == ComposePSD.IS_CHANGED(**kwargs)

    def test_malformed_layer_names_does_not_raise(self, configured):
        """A malformed ``layer_names`` value must never crash IS_CHANGED --
        ComfyUI calls this on every graph submission, including one with a
        currently-invalid widget value the user hasn't fixed yet."""
        value = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
            layer_names="{not valid json",
        )
        assert len(value) == 64


class TestExecuteErrors:
    def test_no_images_raises_value_error(self, context, manager, configured):
        node = ComposePSD()
        with pytest.raises(ValueError, match="at least one"):
            node.execute(
                filename_prefix="compose",
                group_name="Group",
                mode=DONT_OPEN,
                timeout_seconds=1800,
                unique_id="1",
            )

    def test_unconfigured_raises_runtime_error(self):
        assert nodes_module._state is None
        node = ComposePSD()
        with pytest.raises(RuntimeError, match="configure"):
            node.execute(
                filename_prefix="compose",
                group_name="Group",
                mode=DONT_OPEN,
                timeout_seconds=1800,
                unique_id="1",
                image_1=make_tensor(RED),
            )


class TestExecuteCompose:
    """Compose-only behavior, exercised via "Don't open (composite only)"
    mode: build/write the PSD and return the flat composite, never opening
    Photoshop and never creating a handoff.
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_writes_psd_and_returns_outputs(self, context, manager, configured):
        node = ComposePSD()
        image_out, mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="My Layers",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(10, 6)),
            image_2=make_tensor(BLUE, size=(6, 10)),
        )
        written = context.input_dir / filename_out
        assert written.is_file()
        assert filename_out == "compose_00001.psd"

        reopened = PSDImage.open(written)
        assert reopened.size == (10, 10)  # max(10,6) x max(6,10)
        group = reopened[0]
        assert group.kind == "group"
        assert group.name == "My Layers"
        assert [layer.name for layer in group] == ["Layer 1", "Layer 2"]

        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert array.shape == (10, 10, 3)  # (height, width, channels)
        assert mask_out.shape == (1, 10, 10)

    def test_batched_input_becomes_layers(self, context, manager, configured):
        """A single batched IMAGE socket (e.g. a VAE Decode's multiple outputs)
        expands frame-by-frame into one PSD layer each."""
        node = ComposePSD()
        _, _, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Batch",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_batch([RED, GREEN, BLUE], size=(8, 8)),
        )
        group = PSDImage.open(context.input_dir / filename_out)[0]
        assert [layer.name for layer in group] == ["Layer 1", "Layer 2", "Layer 3"]

    def test_max_layers_caps_batch(self, context, manager, configured):
        """max_layers bounds the batch: only the first N images become layers."""
        node = ComposePSD()
        _, _, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Capped",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            max_layers=2,
            image_1=make_batch([RED, GREEN, BLUE, RED, GREEN], size=(8, 8)),
        )
        group = PSDImage.open(context.input_dir / filename_out)[0]
        assert [layer.name for layer in group] == ["Layer 1", "Layer 2"]

    def test_image_1_is_bottom_image_n_is_top(self, context, manager, configured):
        """image_1 bottom, image_2 top -- same-bbox overlap: top wins (PROTOCOL.md §6c)."""
        node = ComposePSD()
        image_out, _mask_out, _filename, _layers_out = node.execute(
            filename_prefix="stack",
            group_name="G",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
            image_2=make_tensor(BLUE, size=(8, 8)),
        )
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[4, 4]) == BLUE  # top layer (image_2) wins the overlap

    def test_single_image_n1(self, context, manager, configured):
        node = ComposePSD()
        image_out, mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="solo",
            group_name="G",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(GREEN, size=(12, 9)),
        )
        reopened = PSDImage.open(context.input_dir / filename_out)
        assert len(reopened[0]) == 1
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert array.shape == (9, 12, 3)
        assert tuple(array[0, 0]) == GREEN
        # A single image exactly fills the canvas: fully opaque mask.
        import torch

        assert torch.count_nonzero(mask_out).item() == 0  # 1-alpha == 0 everywhere: fully covered

    def test_eight_images_n8(self, context, manager, configured):
        node = ComposePSD()
        kwargs = {
            f"image_{i}": make_tensor((i * 10 % 255, 0, 0), size=(10 + i, 10 + i))
            for i in range(1, 9)
        }
        _image_out, _mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="eight",
            group_name="G",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            **kwargs,
        )
        reopened = PSDImage.open(context.input_dir / filename_out)
        group = reopened[0]
        assert len(group) == 8
        assert [layer.name for layer in group] == [f"Layer {i}" for i in range(1, 9)]

    def test_mask_reflects_uncovered_canvas_regions(self, context, manager, configured):
        """Canvas dims taken from DIFFERENT inputs: neither alone covers it all."""
        node = ComposePSD()
        _image_out, mask_out, _filename, _layers_out = node.execute(
            filename_prefix="uneven",
            group_name="G",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(20, 4)),
            image_2=make_tensor(BLUE, size=(4, 20)),
        )
        import torch

        assert torch.count_nonzero(mask_out).item() > 0  # some canvas region is uncovered

    def test_filename_collision_safety_across_executions(self, context, manager, configured):
        node = ComposePSD()
        _, _, first, _layers_out = node.execute(
            filename_prefix="dup",
            group_name="G",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED),
        )
        _, _, second, _layers_out = node.execute(
            filename_prefix="dup",
            group_name="G",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(GREEN),  # different pixels -> genuinely re-executes
        )
        assert first != second
        assert first == "dup_00001.psd"
        assert second == "dup_00002.psd"

    def test_dont_open_never_opens_or_hands_off(self, context, manager, configured):
        """PROTOCOL.md §6c: "Don't open (composite only)" is the old always-flat
        behavior -- no Photoshop, no handoff.
        """
        node = ComposePSD()
        image_out, _mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
        )
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[0, 0]) == RED  # the flat composite, not an edit
        assert filename_out == "compose_00001.psd"
        assert manager.find_active_for_node("1") is None  # never handed off


class TestLayersOutput:
    """The 4th output, ``layers`` (v0.5.25, product-owner request: "when I
    connect this node to a preview node so I can see all of the layers it
    only shows one image"): an IMAGE batch with one canvas-sized frame per
    placed layer, so a Preview node fans out to one image per layer.
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_one_frame_per_layer_at_real_positions(self, context, manager, configured):
        node = ComposePSD()
        # Two different-sized inputs -> canvas 24x16; the 8x8 one is centered.
        _img, _mask, _name, layers = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(24, 16)),
            image_2=make_tensor(BLUE, size=(8, 8)),
        )
        arr = (layers.numpy() * 255.0).round().astype("uint8")
        assert arr.shape == (2, 16, 24, 3)  # N frames, canvas HxW
        # Frame 0: layer 1 alone, filling its own extent.
        assert tuple(arr[0, 0, 0]) == RED
        assert tuple(arr[0, 8, 12]) == RED
        # Frame 1: layer 2 alone, centered ((24-8)//2=8, (16-8)//2=4),
        # black (flattened transparency) everywhere else.
        assert tuple(arr[1, 8, 12]) == BLUE  # inside the centered 8x8
        assert tuple(arr[1, 0, 0]) == (0, 0, 0)  # outside it
        assert tuple(arr[1, 15, 23]) == (0, 0, 0)

    def test_batched_input_expands_to_one_frame_each(self, context, manager, configured):
        """A batched image_1 becomes one PSD layer per frame (v0.5.9), and
        `layers` must mirror that expansion, not the socket count."""
        node = ComposePSD()
        _img, _mask, _name, layers = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_batch([RED, GREEN, BLUE], size=(8, 8)),
        )
        arr = (layers.numpy() * 255.0).round().astype("uint8")
        assert arr.shape[0] == 3
        assert tuple(arr[0, 4, 4]) == RED
        assert tuple(arr[1, 4, 4]) == GREEN
        assert tuple(arr[2, 4, 4]) == BLUE

    def test_append_mode_frames_use_target_canvas(self, context, manager, configured, tmp_path):
        """Appending into an existing doc places layers against ITS fixed
        canvas -- the layers frames must be sized to match."""
        target = context.input_dir / "accumulate.psd"
        existing = PSDImage.new(mode="RGB", size=(40, 30), depth=8)
        existing.create_pixel_layer(
            Image.new("RGB", (40, 30), (9, 9, 9)), name="Base", top=0, left=0, opacity=255
        )
        existing.save(target)

        node = ComposePSD()
        _img, _mask, _name, layers = node.execute(
            filename_prefix="compose",
            group_name="Run",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
            existing_psd_path=str(target),
        )
        arr = (layers.numpy() * 255.0).round().astype("uint8")
        assert arr.shape == (1, 30, 40, 3)  # the TARGET's canvas, not 8x8
        assert tuple(arr[0, 15, 20]) == RED  # centered on that canvas

    def test_consume_path_still_returns_layers(self, context, manager, configured):
        """The consume path (an edit came back from Photoshop) returns the
        edited image/mask -- and `layers` must still be this run's WRITTEN
        layers, since identity matched, not crash or go empty. Handoff built
        directly, mirroring test_consumes_latest_edit_instead_of_recomposing.
        """
        tensor = make_tensor(RED, size=(8, 8))
        pil_images = [nodes_module._tensor_to_pil(tensor)]
        identity_hash = compose_module._compute_identity_hash(pil_images, "Group")
        meta = manager.create(
            origin_node_id="1",
            origin_kind="bridge_node",
            workflow_name="",
            source=SourceRef(filename="compose_00001.psd", subfolder="", type="input"),
            original_image=Image.new("RGBA", (8, 8), (0, 0, 0, 0)),
            source_hash=identity_hash,
        )
        manager.ingest_edit(meta.handoff_id, Image.new("RGB", (8, 8), GREEN), "plugin")

        node = ComposePSD()
        image_out, _mask, _name, layers = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        image_arr = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(image_arr[4, 4]) == GREEN  # the EDIT came through
        arr = (layers.numpy() * 255.0).round().astype("uint8")
        assert arr.shape[0] == 1
        assert tuple(arr[0, 4, 4]) == RED  # `layers` = what was written


class TestCustomLayerNaming:
    """End-to-end, via :meth:`ComposePSD.execute`: renaming an ``image_N``
    slot (the hidden ``layer_names`` widget's JSON, filled by
    ``web/cpsb/compose.js``'s double-click prompt) becomes that slot's
    layer's actual name in the written PSD (PROTOCOL.md §6c, product owner
    verbatim: "The name of the node should become the layer names").
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_custom_slot_name_becomes_the_layer_name(self, context, manager, configured):
        node = ComposePSD()
        _, _, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="G",
            layer_names='{"image_1": "Sky", "image_2": "Foreground"}',
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
            image_2=make_tensor(BLUE, size=(8, 8)),
        )
        group = PSDImage.open(context.input_dir / filename_out)[0]
        assert [layer.name for layer in group] == ["Sky", "Foreground"]

    def test_unnamed_slot_falls_back_to_default_among_named_ones(
        self, context, manager, configured
    ):
        """Per-slot resolution: naming ONE slot must not affect another,
        un-renamed slot's own default name."""
        node = ComposePSD()
        _, _, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="G",
            layer_names='{"image_1": "Sky"}',  # image_2 deliberately left unnamed
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
            image_2=make_tensor(BLUE, size=(8, 8)),
        )
        group = PSDImage.open(context.input_dir / filename_out)[0]
        assert [layer.name for layer in group] == ["Sky", "Layer 2"]

    def test_renamed_gap_slot_resolves_correctly(self, context, manager, configured):
        """A rename on a slot AFTER a disconnected gap (``image_2`` never
        connected) must still resolve against its own real slot number."""
        node = ComposePSD()
        _, _, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="G",
            layer_names='{"image_3": "Foreground"}',
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
            image_3=make_tensor(BLUE, size=(8, 8)),
        )
        group = PSDImage.open(context.input_dir / filename_out)[0]
        assert [layer.name for layer in group] == ["Layer 1", "Foreground"]

    def test_malformed_layer_names_json_falls_back_to_default(
        self, context, manager, configured, caplog
    ):
        node = ComposePSD()
        with caplog.at_level(logging.WARNING, logger="cpsb"):
            _, _, filename_out, _layers_out = node.execute(
                filename_prefix="compose",
                group_name="G",
                layer_names="{not valid json",
                mode=DONT_OPEN,
                timeout_seconds=1800,
                unique_id="1",
                image_1=make_tensor(RED, size=(8, 8)),
            )
        group = PSDImage.open(context.input_dir / filename_out)[0]
        assert [layer.name for layer in group] == ["Layer 1"]
        assert "layer_names" in caplog.text

    def test_empty_layer_names_is_the_ordinary_default(self, context, manager, configured):
        """The default (``layer_names=""``) must be byte-identical to the
        pre-rename output -- a workflow that never renames anything sees no
        change at all."""
        node = ComposePSD()
        _, _, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="G",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
            image_2=make_tensor(BLUE, size=(8, 8)),
        )
        group = PSDImage.open(context.input_dir / filename_out)[0]
        assert [layer.name for layer in group] == ["Layer 1", "Layer 2"]

    def test_multi_frame_batch_under_custom_name_gets_distinct_suffixes(
        self, context, manager, configured
    ):
        """A renamed slot whose own batch produced multiple layers keeps
        them distinguishable rather than colliding on one identical name."""
        node = ComposePSD()
        _, _, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="G",
            layer_names='{"image_1": "Sky"}',
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_batch([RED, GREEN, BLUE], size=(8, 8)),
        )
        group = PSDImage.open(context.input_dir / filename_out)[0]
        assert [layer.name for layer in group] == ["Sky 1", "Sky 2", "Sky 3"]

    def test_backward_compat_stale_layer_name_value_is_ignored(
        self, context, manager, configured
    ):
        """BACKWARD-COMPAT: a workflow saved before this feature existed may
        still deliver its old plain-string ``layer_name`` widget value here
        (not valid JSON) -- it must load and compose cleanly, falling back
        to the exact same default ``Layer N`` naming that workflow always
        produced, never raising."""
        node = ComposePSD()
        _, _, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="G",
            layer_names="Layer",  # the stale pre-rename value, not JSON
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
        )
        group = PSDImage.open(context.input_dir / filename_out)[0]
        assert [layer.name for layer in group] == ["Layer 1"]

    def test_rename_changes_output_on_requeue(self, context, manager, configured):
        """A rename (unchanged pixels) must produce a NEW write with the new
        name -- IS_CHANGED/identity-hash sensitivity to `layer_names`
        (:class:`TestIsChanged`/:class:`TestComputeIdentityHash`) exercised
        end-to-end through two real executions."""
        node = ComposePSD()
        tensor = make_tensor(RED, size=(8, 8))

        _, _, first_filename, _ = node.execute(
            filename_prefix="rename",
            group_name="G",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        first_group = PSDImage.open(context.input_dir / first_filename)[0]
        assert [layer.name for layer in first_group] == ["Layer 1"]

        _, _, second_filename, _ = node.execute(
            filename_prefix="rename",
            group_name="G",
            layer_names='{"image_1": "Sky"}',
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,  # same pixels -- only the name changed
        )
        assert second_filename != first_filename  # genuinely re-composed, not reused
        second_group = PSDImage.open(context.input_dir / second_filename)[0]
        assert [layer.name for layer in second_group] == ["Sky"]


class TestComposeWrittenEvent:
    """``cpsb.compose_written`` (product owner gap: "for 'don't open' how do
    I later find and open the file?"): a NEW, minimal, non-handoff event
    fired immediately after every REAL PSD write, for all three ``mode``
    values alike, carrying enough for the frontend to show "Written:
    <filename>" -- and, critically, never creating a handoff/meta.json/
    thumbnail, so "Don't open"'s zero-Photoshop-entanglement contract holds.
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_event_payload_shape(self, context, manager, configured, events):
        node = ComposePSD()
        node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="42",
            image_1=make_tensor(RED, size=(8, 8)),
        )
        written_events = events.of_type(compose_module.COMPOSE_WRITTEN_EVENT)
        assert len(written_events) == 1
        payload = written_events[0]
        assert payload["node_id"] == "42"
        assert payload["filename"] == "compose_00001.psd"
        assert payload["subfolder"] == ""
        assert payload["type"] == "input"
        _assert_written_path(payload, context)

    def test_dont_open_emits_the_event_but_creates_no_handoff_or_meta_json(
        self, context, manager, configured, events
    ):
        """The event fires alongside (not instead of) the pre-existing "no
        handoff" guarantee (see ``TestExecuteCompose.
        test_dont_open_never_opens_or_hands_off``) -- this is the regression
        test for the build's own CRITICAL CONSTRAINT: adding the event must
        not create a handoff, a thumbnail, or a ``meta.json``.
        """
        node = ComposePSD()
        _image_out, _mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
        )
        assert len(events.of_type(compose_module.COMPOSE_WRITTEN_EVENT)) == 1
        assert manager.find_active_for_node("1") is None  # no handoff
        assert manager.list_all(limit=50) == []  # not even a terminal/superseded one
        # No meta.json anywhere under the managed folder -- Path.glob on a
        # not-yet-created directory yields nothing rather than raising, so
        # this holds whether or not cpsb_input_dir exists at all.
        assert list(context.cpsb_input_dir.glob("*/meta.json")) == []
        assert filename_out == "compose_00001.psd"

    def test_rerun_every_save_emits_the_event(
        self, context, manager, configured_with_app, launches, events
    ):
        node = ComposePSD()
        node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id="2",
            image_1=make_tensor(RED, size=(8, 8)),
        )
        written_events = events.of_type(compose_module.COMPOSE_WRITTEN_EVENT)
        assert len(written_events) == 1
        assert written_events[0]["filename"] == "compose_00001.psd"
        assert written_events[0]["node_id"] == "2"
        # The event is unconditional and unrelated to the handoff this mode
        # ALSO creates -- both exist side by side, not one instead of the
        # other.
        assert manager.find_active_for_node("2") is not None

    def test_wait_first_save_emits_the_event(
        self, context, manager, configured_with_app, monkeypatch, events
    ):
        node_id = "3"

        def _save_shortly_after_open(psd_path, override=""):
            def _do_ingest():
                active = manager.find_active_for_node(node_id)
                edit = Image.new("RGB", (8, 8), (1, 2, 3))
                manager.ingest_edit(active.handoff_id, edit, "plugin")

            threading.Timer(0.2, _do_ingest).start()
            return LaunchResult(ok=True)

        monkeypatch.setattr(routes_module, "launch_photoshop", _save_shortly_after_open)

        node = ComposePSD()
        node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=10,
            unique_id=node_id,
            image_1=make_tensor(RED, size=(8, 8)),
        )
        written_events = events.of_type(compose_module.COMPOSE_WRITTEN_EVENT)
        # Fired once, for the ORIGINAL compose write -- before the blocking
        # wait even starts, not per-edit.
        assert len(written_events) == 1
        assert written_events[0]["filename"] == "compose_00001.psd"
        assert written_events[0]["node_id"] == node_id

    def test_append_into_existing_target_emits_event_with_target_filename(
        self, context, manager, configured, events
    ):
        target = context.input_dir / "review.psd"
        prior_images = [Image.new("RGB", (10, 10), RED)]
        psd, _, _, _ = compose_module._build_group_psd(prior_images, "Review 1")
        psd.save(target)

        node = ComposePSD()
        node.execute(
            group_name="Review",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="4",
            existing_psd_path=str(target),
            image_1=make_tensor(GREEN, size=(10, 10)),
        )
        written_events = events.of_type(compose_module.COMPOSE_WRITTEN_EVENT)
        assert len(written_events) == 1
        assert written_events[0]["filename"] == "review.psd"
        assert written_events[0]["subfolder"] == ""
        assert written_events[0]["type"] == "input"
        _assert_written_path(written_events[0], context)

    def test_append_creating_missing_target_emits_event(self, context, manager, configured, events):
        target = context.input_dir / "not_yet_created.psd"
        node = ComposePSD()
        node.execute(
            group_name="Review",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="5",
            existing_psd_path=str(target),
            image_1=make_tensor(RED, size=(8, 8)),
        )
        written_events = events.of_type(compose_module.COMPOSE_WRITTEN_EVENT)
        assert len(written_events) == 1
        assert written_events[0]["filename"] == "not_yet_created.psd"
        _assert_written_path(written_events[0], context)

    def test_requeue_while_unsaved_does_not_emit_a_second_event(
        self, context, manager, configured_with_app, launches, events
    ):
        """The duplicate-append guard (``TestAppendDuplicateGuard``) skips the
        real write on a re-queue against an already-open, still-unsaved
        handoff -- so this event, which only ever fires alongside a REAL
        write, must not double-fire either.
        """
        target = context.input_dir / "review.psd"
        node = ComposePSD()
        tensor = make_tensor(RED, size=(8, 8))
        node_id = "6"

        with raises_interrupt():
            node.execute(
                group_name="Review",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id=node_id,
                existing_psd_path=str(target),
                image_1=tensor,
            )
        assert len(events.of_type(compose_module.COMPOSE_WRITTEN_EVENT)) == 1

        with raises_interrupt():
            node.execute(
                group_name="Review",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id=node_id,
                existing_psd_path=str(target),
                image_1=tensor,
            )
        # Still just one -- the second call reused the pending handoff and
        # skipped the re-append (TestAppendDuplicateGuard), so no second
        # write means no second event.
        assert len(events.of_type(compose_module.COMPOSE_WRITTEN_EVENT)) == 1

    def test_consume_path_does_not_emit_a_new_event(self, context, manager, configured, events):
        """Serving an already-arrived edit (the consume path, run FIRST for
        every mode) never recomposes or rewrites the PSD -- so it must not
        emit this event either, exactly like it must not touch
        ``_build_group_psd`` (see ``TestExecuteConsumePath.
        test_consumes_latest_edit_instead_of_recomposing``, whose
        monkeypatch guard this test mirrors).
        """
        tensor = make_tensor(RED, size=(8, 8))
        pil_images = [nodes_module._tensor_to_pil(tensor)]
        identity_hash = compose_module._compute_identity_hash(pil_images, "Group")

        meta = manager.create(
            origin_node_id="7",
            origin_kind="bridge_node",
            workflow_name="",
            source=SourceRef(filename="compose_00001.psd", subfolder="", type="input"),
            original_image=Image.new("RGBA", (8, 8), (0, 0, 0, 0)),
            source_hash=identity_hash,
        )
        manager.ingest_edit(meta.handoff_id, Image.new("RGB", (8, 8), (200, 150, 100)), "plugin")
        events.events.clear()  # only care about what execute() itself emits below

        node = ComposePSD()
        node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="7",
            image_1=tensor,
        )
        assert events.of_type(compose_module.COMPOSE_WRITTEN_EVENT) == []


class TestExecuteConsumePath:
    """The consume path fires FIRST for every mode: an active ``bridge_node``
    handoff whose source_hash matches the current inputs and that carries an
    edit is returned (flattened) without recomposing or reopening.
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_consumes_latest_edit_instead_of_recomposing(
        self, context, manager, configured, monkeypatch
    ):
        tensor = make_tensor(RED, size=(8, 8))
        pil_images = [nodes_module._tensor_to_pil(tensor)]
        # WAIT mode (the blocking one) -- proving the consume check runs BEFORE
        # any open/block: an already-saved edit is served without touching PS.
        # The handoff's own source_hash is the mode/prefix-FREE identity hash
        # (see _compute_identity_hash's docstring) -- NOT the mode-sensitive
        # _compute_inputs_hash value, which would make execute()'s reuse
        # check treat this handoff as stale (source_hash mismatch) and
        # supersede it instead of consuming its edit.
        identity_hash = compose_module._compute_identity_hash(pil_images, "Group")

        meta = manager.create(
            origin_node_id="1",
            origin_kind="bridge_node",
            workflow_name="",
            source=SourceRef(filename="compose_00001.psd", subfolder="", type="input"),
            original_image=Image.new("RGBA", (8, 8), (0, 0, 0, 0)),
            source_hash=identity_hash,
        )
        manager.ingest_edit(meta.handoff_id, Image.new("RGB", (8, 8), (200, 150, 100)), "plugin")

        def _must_not_be_called(*args, **kwargs):
            raise AssertionError("_build_group_psd must not run on the consume path")

        monkeypatch.setattr(compose_module, "_build_group_psd", _must_not_be_called)

        node = ComposePSD()
        image_out, _mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[0, 0]) == (200, 150, 100)  # the EDIT's pixels
        assert filename_out == "compose_00001.psd"  # the ORIGINAL generated filename

    def test_stale_handoff_with_different_hash_composes_fresh_instead(
        self, context, manager, configured
    ):
        tensor = make_tensor(RED, size=(8, 8))
        meta = manager.create(
            origin_node_id="1",
            origin_kind="bridge_node",
            workflow_name="",
            source=SourceRef(filename="compose_00001.psd", subfolder="", type="input"),
            original_image=Image.new("RGBA", (8, 8), (0, 0, 0, 0)),
            source_hash="deadbeef" * 8,  # does not match the current inputs' real hash
        )
        manager.ingest_edit(meta.handoff_id, Image.new("RGB", (8, 8), (200, 150, 100)), "plugin")

        node = ComposePSD()
        image_out, _mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[0, 0]) == RED  # composed fresh, not the stale edit
        assert filename_out == "compose_00001.psd"  # freshly allocated (nothing existed yet)

    def test_no_edits_yet_composes_fresh(self, context, manager, configured):
        tensor = make_tensor(RED, size=(8, 8))
        pil_images = [nodes_module._tensor_to_pil(tensor)]
        inputs_hash = compose_module._compute_inputs_hash(pil_images, "compose", "Group", DONT_OPEN)
        manager.create(
            origin_node_id="1",
            origin_kind="bridge_node",
            workflow_name="",
            source=SourceRef(filename="compose_00001.psd", subfolder="", type="input"),
            original_image=Image.new("RGBA", (8, 8), (0, 0, 0, 0)),
            source_hash=inputs_hash,
        )  # pending: no edit ingested yet

        node = ComposePSD()
        image_out, _mask_out, _filename, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[0, 0]) == RED


class TestModeRerunEverySave:
    """PROTOCOL.md §6c: "Re-run on every save" never blocks -- it opens
    Photoshop once, passes the flat composite through, and relies on the
    frontend auto-queueing a re-run per save (each consuming the latest edit).
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_opens_once_and_passes_flat_composite_through(
        self, context, manager, configured_with_app, launches
    ):
        node = ComposePSD()
        image_out, _mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
        )
        # Passthrough: the flat composite, NOT a blocked-for edit.
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[0, 0]) == RED
        assert filename_out == "compose_00001.psd"

        active = manager.find_active_for_node("1")
        assert active is not None
        assert active.origin_kind == "bridge_node"
        assert active.source.filename == filename_out
        assert active.source.subfolder == ""
        assert active.source.type == "input"
        assert active.status == "editing"  # launch_photoshop (fake) succeeded

        # The REAL Tier-1 launch seam fired exactly once, on the handoff's copy.
        assert len(launches) == 1
        handoff_psd = manager.psd_path(active)
        assert handoff_psd.name == "compose_00001.psd"  # derived from the compose output's own name
        assert launches[0] == str(handoff_psd)

    def test_rerun_while_already_open_does_not_relaunch_photoshop(
        self, context, manager, configured_with_app, launches
    ):
        """Reusing an already-open handoff in a NON-BLOCKING mode must not
        reopen Photoshop -- same rule as cpsb/nodes.py:434-452.

        "Re-run on every save" re-executes on EVERY save, so relaunching on
        reuse would yank focus back to Photoshop (and re-issue an OS open on
        Tier 1) on every single one. That is the user-reported "fires off a
        bunch of quick commands" disruption, and it is distinct from the
        duplicate-handoff bug: even with reuse working correctly, an
        unconditional reopen here would still be wrong.
        """
        node = ComposePSD()
        tensor = make_tensor(RED, size=(8, 8))
        kwargs = dict(
            filename_prefix="compose",
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )

        node.execute(**kwargs)
        first = manager.find_active_for_node("1")
        assert len(launches) == 1  # the genuinely new handoff opened once

        # Re-run with IDENTICAL inputs, exactly as a save-triggered re-queue
        # does. Same handoff, and crucially no second launch.
        node.execute(**kwargs)
        assert manager.find_active_for_node("1").handoff_id == first.handoff_id
        assert len(launches) == 1, "reused an open handoff but relaunched Photoshop anyway"

    def test_handoff_is_a_managed_copy_not_edit_in_place(
        self, context, manager, configured_with_app, launches
    ):
        # v1: a MANAGED COPY of the generated LAYERED file, not edit_in_place.
        node = ComposePSD()
        _image_out, _mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
        )
        active = manager.find_active_for_node("1")
        assert active.edit_in_place is False
        assert active.original_path is None
        handoff_psd = manager.psd_path(active)
        assert handoff_psd.is_file()
        # Byte-for-byte copy of the generated file (layers preserved).
        assert handoff_psd.read_bytes() == (context.input_dir / filename_out).read_bytes()
        # note_source_written recorded the handoff's own managed copy (PATH-
        # keyed now, not handoff-id-keyed -- see HandoffManager.
        # record_own_write's docstring); the fresh compose output itself is
        # ALSO recorded (a separate path, cpsb/compose_psd.py's own
        # manager.record_own_write(output_path) call), covered by
        # tests/test_own_write_suppression.py rather than duplicated here.
        handoff_stat = handoff_psd.stat()
        assert manager.is_own_write(handoff_psd, handoff_stat.st_size, handoff_stat.st_mtime_ns)

    def test_source_hash_is_mode_free_identity(self, context, manager, configured_with_app):
        """A ``bridge_node`` handoff's ``source_hash`` is the mode/prefix-FREE
        identity hash, NOT :func:`compose_module._compute_inputs_hash`'s
        mode-sensitive value.

        This test used to assert the OPPOSITE (``source_hash ==
        _compute_inputs_hash(..., RERUN)``) -- that was the confirmed bug:
        folding ``mode`` into the recorded ``source_hash`` meant a later
        mode flip (e.g. to "Wait for first save") changed the identity a
        reused handoff is matched against, so the already-open handoff could
        never be recognized again and a second one (and a second live
        Photoshop document) got created underneath it. See
        ``_compute_identity_hash``'s docstring in ``cpsb/compose_psd.py``.
        """
        tensor = make_tensor(RED, size=(8, 8))
        node = ComposePSD()
        node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
        )
        active = manager.find_active_for_node("1")
        pil_images = [nodes_module._tensor_to_pil(tensor)]
        expected_hash = compose_module._compute_identity_hash(pil_images, "Group")
        assert active.source_hash == expected_hash

    def test_open_failure_is_logged_and_marked_error_not_a_crash(
        self, context, manager, configured_with_app, monkeypatch
    ):
        def fake_launch_fails(psd_path, override=""):
            return LaunchResult(ok=False, error="no Photoshop found")

        monkeypatch.setattr(routes_module, "launch_photoshop", fake_launch_fails)

        node = ComposePSD()
        # Must not raise -- the composed outputs are still returned.
        image_out, mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=make_tensor(RED, size=(8, 8)),
        )
        assert filename_out == "compose_00001.psd"
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[0, 0]) == RED  # the flat composite still comes back
        assert mask_out is not None

        active = manager.find_active_for_node("1")
        assert active is None  # error is a terminal status: no longer "active"
        matching = [h for h in manager.list_all(limit=10) if h.origin_node_id == "1"]
        assert len(matching) == 1
        assert matching[0].status == "error"
        assert matching[0].origin_kind == "bridge_node"


class TestModeWaitFirstSave:
    """PROTOCOL.md §6c (the default): "Wait for first save" BLOCKS execute()
    in manager.wait_for_edit until the first save, then returns that SAVED
    edit (flattened). Cancel/timeout/open-failure interrupt via
    InterruptProcessingException. Mirrors the bridge/annotate nodes.
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_blocks_until_edit_then_returns_saved_edit(
        self, context, manager, configured_with_app, monkeypatch
    ):
        node_id = "1"
        edit_color = (10, 20, 30)

        def _save_shortly_after_open(psd_path, override=""):
            # Deliver the edit from a delayed background thread: the launch
            # returning "ok" (mark_editing) is visible before the edit lands,
            # exactly as real Photoshop usage sequences.
            def _do_ingest():
                active = manager.find_active_for_node(node_id)
                manager.ingest_edit(
                    active.handoff_id, Image.new("RGB", (8, 8), edit_color), "plugin"
                )

            threading.Timer(0.3, _do_ingest).start()
            return LaunchResult(ok=True)

        monkeypatch.setattr(routes_module, "launch_photoshop", _save_shortly_after_open)

        node = ComposePSD()
        image_out, _mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=10,
            unique_id=node_id,
            image_1=make_tensor(RED, size=(8, 8)),
        )
        # IMAGE is the SAVED edit's pixels, not the flat RED composite.
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[0, 0]) == edit_color
        # STRING is still the written psd filename (unchanged from the old build).
        assert filename_out == "compose_00001.psd"

        active = manager.find_active_for_node(node_id)
        assert active is not None
        assert active.status == "edited"
        assert active.origin_kind == "bridge_node"

    def test_reaches_the_real_bridge_open_seam(
        self, context, manager, configured_with_app, monkeypatch
    ):
        """Regression: compose must reach ``nodes.PhotoshopBridge._open_in_photoshop``
        (the shared tier-selecting seam) and, through it, the real Tier-1
        launch -- not a private copy.
        """
        node_id = "1"
        seam_calls: list[Path] = []
        real_open = nodes_module.PhotoshopBridge._open_in_photoshop

        def spy_open(state, meta, psd_path):
            seam_calls.append(psd_path)
            return real_open(state, meta, psd_path)

        monkeypatch.setattr(
            nodes_module.PhotoshopBridge, "_open_in_photoshop", staticmethod(spy_open)
        )

        launch_calls: list[str] = []

        def _save_after_open(psd_path, override=""):
            launch_calls.append(str(psd_path))

            def _do_ingest():
                active = manager.find_active_for_node(node_id)
                edit = Image.new("RGB", (8, 8), (1, 2, 3))
                manager.ingest_edit(active.handoff_id, edit, "plugin")

            threading.Timer(0.2, _do_ingest).start()
            return LaunchResult(ok=True)

        monkeypatch.setattr(routes_module, "launch_photoshop", _save_after_open)

        node = ComposePSD()
        node.execute(
            filename_prefix="compose",
            group_name="Group",
            mode=WAIT,
            timeout_seconds=10,
            unique_id=node_id,
            image_1=make_tensor(RED, size=(8, 8)),
        )
        assert len(seam_calls) == 1  # the real bridge seam fired exactly once
        assert len(launch_calls) == 1  # ... and reached the underlying Tier-1 launch
        assert seam_calls[0] == Path(launch_calls[0])  # both on the handoff's own copy

    def test_open_failure_marks_error_and_interrupts_without_hanging(
        self, context, manager, configured_with_app, monkeypatch
    ):
        monkeypatch.setattr(
            routes_module,
            "launch_photoshop",
            lambda psd_path, override="": LaunchResult(ok=False, error="no Photoshop found"),
        )

        node = ComposePSD()
        with raises_interrupt():
            node.execute(
                filename_prefix="compose",
                group_name="Group",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id="1",
                image_1=make_tensor(RED, size=(8, 8)),
            )

        assert manager.find_active_for_node("1") is None  # error: no longer active
        matching = [h for h in manager.list_all() if h.origin_node_id == "1"]
        assert len(matching) == 1
        assert matching[0].status == "error"

    def test_timeout_interrupts_and_handoff_stays_editing(
        self, context, manager, configured_with_app, launches
    ):
        """PROTOCOL.md §6c/§6: on timeout the handoff stays `editing`, so a
        later save or re-queue resumes the same PSD.
        """
        node = ComposePSD()
        with raises_interrupt():
            node.execute(
                filename_prefix="compose",
                group_name="Group",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id="1",
                image_1=make_tensor(RED, size=(8, 8)),
            )
        active = manager.find_active_for_node("1")
        assert active is not None
        assert active.status == "editing"
        assert len(launches) == 1

    def test_cancel_interrupts_promptly(self, context, manager, configured_with_app, monkeypatch):
        """`/cpsb/cancel` (mark_cancelled) unblocks a waiting node immediately,
        without waiting out the full timeout (PROTOCOL.md §2).
        """
        node_id = "1"

        def _cancel_shortly_after_open(psd_path, override=""):
            def _do_cancel():
                active = manager.find_active_for_node(node_id)
                manager.mark_cancelled(active.handoff_id)

            threading.Timer(0.3, _do_cancel).start()
            return LaunchResult(ok=True)

        monkeypatch.setattr(routes_module, "launch_photoshop", _cancel_shortly_after_open)

        node = ComposePSD()
        start = time.monotonic()
        with raises_interrupt():
            node.execute(
                filename_prefix="compose",
                group_name="Group",
                mode=WAIT,
                timeout_seconds=30,
                unique_id=node_id,
                image_1=make_tensor(RED, size=(8, 8)),
            )
        elapsed = time.monotonic() - start
        assert elapsed < 5  # unblocked by cancellation, not the 30s timeout


class TestHandoffIdentityReuseAndSupersede:
    """Regression coverage for the confirmed "spins forever" / "slew of new
    documents" bug: HANDOFF IDENTITY. The waiter must poll the SAME
    handoff_id ingest_edit writes to -- across a plain re-queue while
    unsaved (defect 1: execute() had no reuse path at all, only
    ``nodes._find_consumable_handoff``, whose predicate requires non-empty
    ``edits`` and so never recognized an open-but-unsaved handoff as
    anything but "no handoff") and across a bare ``mode`` widget flip
    (defect 3: the OLD code folded ``mode`` into the very value recorded as
    ``source_hash``, so a mode flip alone changed a handoff's identity and
    it could never be matched again). Mirrors
    ``tests/test_annotate.py::TestPsModeBlocking``'s
    ``test_requeue_after_timeout_reuses_and_reopens_same_handoff`` /
    ``test_stale_handoff_from_changed_input_is_superseded_and_reopened``
    shapes.
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_requeue_while_unsaved_reuses_same_handoff_not_a_second_one(
        self, context, manager, configured_with_app, launches
    ):
        """THE actual spin bug: re-queueing "Wait for first save" while the
        previously-opened handoff is still unsaved must reuse it (and
        reopen it), never mint a second handoff/document.
        """
        node_id = "500"
        tensor = make_tensor(RED, size=(8, 8))
        node = ComposePSD()

        # First queue: nobody saves before the short timeout -- the user's
        # first (uninterrupted) attempt. The handoff stays "editing".
        with raises_interrupt():
            node.execute(
                group_name="Group",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id=node_id,
                image_1=tensor,
            )
        first_active = manager.find_active_for_node(node_id)
        assert first_active is not None
        assert first_active.status == "editing"
        assert len(launches) == 1

        # Re-queue: same inputs, same mode, STILL unsaved -- exactly the
        # user's "it just spins" report.
        with raises_interrupt():
            node.execute(
                group_name="Group",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id=node_id,
                image_1=tensor,
            )
        second_active = manager.find_active_for_node(node_id)
        assert second_active is not None
        assert second_active.handoff_id == first_active.handoff_id  # reused, not a fresh one
        assert len(launches) == 2  # reopened the SAME handoff's source.psd

        # No second handoff was ever created for this node.
        matching = [h for h in manager.list_all(limit=50) if h.origin_node_id == node_id]
        assert len(matching) == 1

    def test_mode_flip_alone_does_not_strand_or_duplicate_the_handoff(
        self, context, manager, configured_with_app, launches
    ):
        """Flipping ONLY the `mode` widget, with identical images, must not
        strand the open handoff nor mint a second one (the OLD code folded
        `mode` into the handoff's own source_hash, so a mode flip changed
        its identity and it could never be matched again).
        """
        node_id = "501"
        tensor = make_tensor(RED, size=(8, 8))
        node = ComposePSD()

        # Open via "Re-run on every save" (non-blocking) -- creates the handoff.
        node.execute(
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id=node_id,
            image_1=tensor,
        )
        first_active = manager.find_active_for_node(node_id)
        assert first_active is not None
        assert len(launches) == 1

        # Flip ONLY mode -- to "Wait for first save" -- with the SAME image.
        # Nobody saves, so this blocks until the short timeout.
        with raises_interrupt():
            node.execute(
                group_name="Group",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id=node_id,
                image_1=tensor,
            )
        second_active = manager.find_active_for_node(node_id)
        assert second_active is not None
        assert second_active.handoff_id == first_active.handoff_id  # same handoff, mode-flip-proof
        assert len(launches) == 2  # reopened (mode == WAIT_FIRST_SAVE always reopens)

        matching = [h for h in manager.list_all(limit=50) if h.origin_node_id == node_id]
        assert len(matching) == 1  # never stranded/duplicated across the mode flip

    def test_changed_images_still_supersede_and_create_a_new_handoff(
        self, context, manager, configured_with_app, launches
    ):
        """The behavior that MUST be preserved: genuinely different inputs
        retire the old handoff and open a real new one (unlike a mere mode
        flip, this really is "a different desired output").
        """
        node_id = "502"
        node = ComposePSD()
        node.execute(
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id=node_id,
            image_1=make_tensor(RED, size=(8, 8)),
        )
        old_active = manager.find_active_for_node(node_id)
        assert old_active is not None

        node.execute(
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id=node_id,
            image_1=make_tensor(GREEN, size=(8, 8)),  # genuinely different pixels
        )
        assert manager.get(old_active.handoff_id).status == "superseded"
        new_active = manager.find_active_for_node(node_id)
        assert new_active is not None
        assert new_active.handoff_id != old_active.handoff_id
        assert len(launches) == 2  # both the old and the new handoff got opened

    def test_dont_open_mode_supersedes_an_active_handoff(
        self, context, manager, configured_with_app, launches
    ):
        """Switching to "Don't open (composite only)" must retire a still-open
        handoff for this node -- otherwise it strands a live Photoshop
        document nobody will ever consume (item D of the fix).
        """
        node_id = "503"
        tensor = make_tensor(RED, size=(8, 8))
        node = ComposePSD()
        node.execute(
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id=node_id,
            image_1=tensor,
        )
        active = manager.find_active_for_node(node_id)
        assert active is not None

        image_out, _mask_out, _filename_out, _layers_out = node.execute(
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id=node_id,
            image_1=tensor,
        )
        assert manager.get(active.handoff_id).status == "superseded"
        assert manager.find_active_for_node(node_id) is None
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[0, 0]) == RED  # still returns the flat composite

    def test_ingest_into_reused_handoff_unblocks_the_waiting_node(
        self, context, manager, configured_with_app, monkeypatch
    ):
        """End-to-end-ish reproduction of the exact user report: open (wait),
        then simulate the Photoshop plugin's upload route ingesting a save
        into the handoff the node is ACTUALLY waiting on -- the wait must
        return the edited pixels, not time out.

        Before the fix, a re-queue while unsaved minted a brand-new second
        handoff and waited on THAT one, while the plugin/user's save always
        lands on the file physically open in Photoshop -- the ORIGINAL
        handoff's ``source.psd``, unchanged since the first call. Ingesting
        into ``first_active.handoff_id`` below models exactly that: it only
        unblocks the second call if that original handoff is the one being
        reused/waited on.
        """
        node_id = "504"
        tensor = make_tensor(RED, size=(8, 8))
        node = ComposePSD()

        monkeypatch.setattr(
            routes_module, "launch_photoshop", lambda p, override="": LaunchResult(ok=True)
        )
        with raises_interrupt():
            node.execute(
                group_name="Group",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id=node_id,
                image_1=tensor,
            )
        first_active = manager.find_active_for_node(node_id)
        assert first_active is not None
        assert first_active.status == "editing"

        edit_color = (11, 22, 33)

        def _save_partway_through(psd_path, override=""):
            def _do_ingest():
                manager.ingest_edit(
                    first_active.handoff_id,
                    Image.new("RGB", (8, 8), edit_color),
                    "plugin",
                )

            threading.Timer(0.3, _do_ingest).start()
            return LaunchResult(ok=True)

        monkeypatch.setattr(routes_module, "launch_photoshop", _save_partway_through)

        # Re-queue: the user still hasn't saved when this second call starts.
        image_out, _mask_out, filename_out, _layers_out = node.execute(
            group_name="Group",
            mode=WAIT,
            timeout_seconds=10,
            unique_id=node_id,
            image_1=tensor,
        )
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[0, 0]) == edit_color  # the save's pixels, NOT a timeout

        second_active = manager.find_active_for_node(node_id)
        assert second_active is not None
        assert second_active.handoff_id == first_active.handoff_id  # same handoff throughout
        assert filename_out == first_active.source.filename


def _write_target(path: Path, images, group_name: str, layer_name: str = "Layer") -> None:
    """Test helper: build a grouped PSD (:func:`compose_module._build_group_psd`)
    and save it directly to *path* -- used to set up a pre-existing append
    target (``existing_psd_path``) the way a prior run (or a hand-authored
    review document) would have left one. *layer_name* is a convenience base
    name (this helper's own contract, unrelated to the backend's per-slot
    ``layer_names`` JSON) -- expanded to the numbered ``_build_group_psd``
    list callers actually take now.
    """
    layer_names = [f"{layer_name} {i}" for i in range(1, len(images) + 1)]
    psd, _w, _h, _placements = compose_module._build_group_psd(images, group_name, layer_names)
    psd.save(path)


class TestAppendWidgetsShape:
    """INPUT_TYPES shape for the "append to existing document" feature --
    just ``existing_psd_path`` now (v0.5.28 removed the ``append_to_existing``
    BOOLEAN and ``existing_psd`` COMBO that used to sit alongside it, product
    owner request: "Remove the append_to_existing checkbox and always make
    that on. Also remove the existing_psd selector. Just have the browse
    capability."), appended at the END of ``required`` (widget-value-by-
    position means anywhere else would corrupt every saved workflow's
    existing values).
    """

    def test_widgets_appended_at_the_end_in_order(self):
        required = ComposePSD.INPUT_TYPES()["required"]
        keys = list(required.keys())
        assert keys[-1] == "existing_psd_path"
        # The full required-keys list, in order -- pins the exact shape:
        # only ONE trailing append-related widget now, not three.
        assert keys == [
            "group_name",
            "layer_names",
            "mode",
            "timeout_seconds",
            "max_layers",
            "existing_psd_path",
        ]

    def test_defaults(self):
        required = ComposePSD.INPUT_TYPES()["required"]
        path_type, path_config = required["existing_psd_path"]
        assert path_type == "STRING"
        assert path_config["default"] == ""
        assert "append_to_existing" not in required  # removed widget
        assert "existing_psd" not in required  # removed widget


class TestAppendTargetKey:
    def test_non_empty_is_stripped(self):
        assert compose_module._append_target_key("  /abs/target.psd  ") == "/abs/target.psd"

    def test_empty_is_empty(self):
        assert compose_module._append_target_key("") == ""

    def test_whitespace_only_is_empty(self):
        assert compose_module._append_target_key("   ") == ""


class TestResolveAppendTarget:
    def test_used_verbatim(self):
        result = compose_module._resolve_append_target("/somewhere/else/target.psd")
        assert result == Path("/somewhere/else/target.psd")

    def test_bad_suffix_raises(self):
        with pytest.raises(ValueError, match=r"existing_psd_path must be a \.psd/\.psb"):
            compose_module._resolve_append_target("/somewhere/else/target.png")

    def test_missing_target_is_still_a_valid_resolution(self, context):
        # Resolution succeeds even though nothing exists at the path yet --
        # "point at a file that isn't there yet" is a first-run convenience,
        # not a resolution-time error (execute() creates it fresh).
        target = context.input_dir / "not_yet_created.psd"
        result = compose_module._resolve_append_target(str(target))
        assert result == target
        assert not result.exists()

    def test_relative_path_is_not_resolved_against_input_dir(self):
        # No input-dir-relative resolution any more (the combo that used to
        # do that is gone) -- a relative value is returned exactly as given,
        # never joined to any input directory.
        result = compose_module._resolve_append_target("review.psd")
        assert result == Path("review.psd")


class TestNextRunGroupName:
    def test_missing_target_is_run_one(self):
        assert compose_module._next_run_group_name(None, "Review") == "Review 1"

    def test_increments_past_highest_existing_run(self, tmp_path):
        images = [Image.new("RGB", (4, 4), RED)]
        psd, _, _, _placements = compose_module._build_group_psd(images, "Review 1")
        compose_module._append_run_into_psd(psd, images, "Review 2")  # default numbered naming
        out = tmp_path / "t.psd"
        psd.save(out)
        reopened = PSDImage.open(out)
        assert compose_module._next_run_group_name(reopened, "Review") == "Review 3"

    def test_bare_unnumbered_group_is_ignored(self, tmp_path):
        images = [Image.new("RGB", (4, 4), RED)]
        psd, _, _, _ = compose_module._build_group_psd(images, "Review")  # no trailing number
        out = tmp_path / "t.psd"
        psd.save(out)
        reopened = PSDImage.open(out)
        # A bare "Review" (no number) must not be treated as "run 0".
        assert compose_module._next_run_group_name(reopened, "Review") == "Review 1"

    def test_unrelated_group_names_are_not_counted(self, tmp_path):
        images = [Image.new("RGB", (4, 4), RED)]
        psd, _, _, _ = compose_module._build_group_psd(images, "Manual Edits")
        out = tmp_path / "t.psd"
        psd.save(out)
        reopened = PSDImage.open(out)
        assert compose_module._next_run_group_name(reopened, "Review") == "Review 1"


class TestEnsureRgbTarget:
    def test_rgb_passes(self, tmp_path):
        psd = PSDImage.new(mode="RGB", size=(4, 4), depth=8)
        compose_module._ensure_rgb_target(psd, tmp_path / "x.psd")  # no raise

    def test_grayscale_raises_naming_the_mode(self, tmp_path):
        psd = PSDImage.new(mode="L", size=(4, 4), depth=8)
        with pytest.raises(ValueError, match="GRAYSCALE"):
            compose_module._ensure_rgb_target(psd, tmp_path / "gray.psd")

    def test_cmyk_raises_naming_the_mode(self, tmp_path):
        psd = PSDImage.new(mode="CMYK", size=(4, 4), depth=8)
        with pytest.raises(ValueError, match="CMYK"):
            compose_module._ensure_rgb_target(psd, tmp_path / "cmyk.psd")


class TestAtomicSave:
    """Unit-level coverage of :func:`compose_module._atomic_save` directly
    (CONSTRAINT 3 -- ``PSDImage.save`` truncates its destination immediately),
    complementing the execute()-level crash test in ``TestAppendExecute``.
    """

    def test_writes_successfully_and_no_temp_file_left_behind(self, tmp_path):
        target = tmp_path / "out.psd"
        images = [Image.new("RGB", (4, 4), RED)]
        psd, _, _, _ = compose_module._build_group_psd(images, "G")
        compose_module._atomic_save(psd, target)
        assert target.is_file()
        assert list(tmp_path.iterdir()) == [target]

    def test_failure_leaves_pre_existing_target_untouched_and_cleans_up_temp(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "protected.psd"
        original_images = [Image.new("RGB", (6, 6), RED)]
        _write_target(target, original_images, "Review 1")
        original_bytes = target.read_bytes()

        def _boom(self, fp, mode="wb", **kwargs):
            raise RuntimeError("simulated crash mid-serialize")

        monkeypatch.setattr(PSDImage, "save", _boom)

        new_images = [Image.new("RGB", (6, 6), BLUE)]
        psd, _, _, _ = compose_module._build_group_psd(new_images, "Review 2")
        with pytest.raises(RuntimeError, match="simulated crash"):
            compose_module._atomic_save(psd, target)

        assert target.read_bytes() == original_bytes  # byte-for-byte untouched
        assert list(tmp_path.iterdir()) == [target]  # no leftover .tmp file

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
    @pytest.mark.parametrize("mode", [0o644, 0o664, 0o600, 0o444])
    def test_a_save_keeps_the_files_permissions(self, tmp_path, mode):
        """A private (0600) temp file taking the target's name locked every
        other user of a share out of the PSD after one append."""
        target = tmp_path / "shared.psd"
        _write_target(target, [Image.new("RGB", (6, 6), RED)], "Review 1")
        before = target.read_bytes()
        target.chmod(mode)

        psd, _, _, _ = compose_module._build_group_psd([Image.new("RGB", (6, 6), BLUE)], "G")
        compose_module._atomic_save(psd, target)

        assert target.read_bytes() != before
        assert target.stat().st_mode & 0o777 == mode
        assert list(tmp_path.iterdir()) == [target]

    @pytest.mark.skipif(os.name != "posix", reason="POSIX groups")
    def test_a_save_keeps_the_files_group(self, tmp_path):
        """New files here get another group than the target has (a shared folder
        without setgid): the save hands the replacement to the target's group."""
        target = tmp_path / "shared.psd"
        _write_target(target, [Image.new("RGB", (6, 6), RED)], "Review 1")
        ours = target.stat().st_gid
        other = next((g for g in os.getgroups() if g != ours), None)
        if other is None:
            pytest.skip("this account is in one group only")
        os.chown(target, -1, other)
        target.chmod(0o640)

        psd, _, _, _ = compose_module._build_group_psd([Image.new("RGB", (6, 6), BLUE)], "G")
        compose_module._atomic_save(psd, target)

        assert target.stat().st_gid == other
        assert target.stat().st_mode & 0o777 == 0o640

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
    def test_a_new_file_gets_the_ordinary_permissions(self, tmp_path):
        ordinary = tmp_path / "ordinary.txt"
        ordinary.write_text("x", encoding="utf-8")
        target = tmp_path / "new.psd"

        psd, _, _, _ = compose_module._build_group_psd([Image.new("RGB", (4, 4), RED)], "G")
        compose_module._atomic_save(psd, target)

        assert target.stat().st_mode & 0o777 == ordinary.stat().st_mode & 0o777

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
    def test_a_private_file_stays_private_where_chmod_is_refused(self, tmp_path, monkeypatch):
        target = tmp_path / "private.psd"
        _write_target(target, [Image.new("RGB", (6, 6), RED)], "Review 1")
        target.chmod(0o600)

        def refuse(*args, **kwargs):
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(compose_module.os, "chmod", refuse)
        psd, _, _, _ = compose_module._build_group_psd([Image.new("RGB", (6, 6), BLUE)], "G")
        compose_module._atomic_save(psd, target)

        assert target.stat().st_mode & 0o777 == 0o600

    @pytest.mark.parametrize("mode", [0o664, 0o600])
    def test_replaces_the_file_on_a_share_that_refuses_replace(
        self, tmp_path, refusing_share, mode
    ):
        target = tmp_path / "review.psd"
        _write_target(target, [Image.new("RGB", (6, 6), RED)], "Review 1")
        target.chmod(mode)

        psd, _, _, _ = compose_module._build_group_psd([Image.new("RGB", (6, 6), BLUE)], "New")
        compose_module._atomic_save(psd, target)

        assert [group.name for group in PSDImage.open(target)] == ["New"]
        assert list(tmp_path.iterdir()) == [target]
        if os.name == "posix":
            assert target.stat().st_mode & 0o777 == mode

    def test_a_share_that_goes_away_mid_save_still_names_the_backup(
        self, tmp_path, refusing_share, monkeypatch
    ):
        """Installing, moving back AND removing the temp file all fail."""
        target = tmp_path / "review.psd"
        _write_target(target, [Image.new("RGB", (6, 6), RED)], "Review 1")
        rename = os.rename

        def failing_rename(src, dst):
            if dst == target:
                raise OSError("share went away")
            rename(src, dst)

        def failing_unlink(self, missing_ok=False):
            raise OSError("share went away")

        monkeypatch.setattr(os, "rename", failing_rename)
        monkeypatch.setattr(Path, "unlink", failing_unlink)
        psd, _, _, _ = compose_module._build_group_psd([Image.new("RGB", (6, 6), BLUE)], "New")
        with pytest.raises(OSError) as raised:
            compose_module._atomic_save(psd, target)

        (backup,) = tmp_path.glob(".*.bak")
        assert str(backup) in str(raised.value)

    def test_append_is_recorded_as_our_own_write_before_the_old_file_is_removed(
        self, context, manager, configured, refusing_share, monkeypatch
    ):
        """Removing it can outlast the watcher's debounce on a slow share, and
        the watcher would take the new PSD for a Photoshop save."""
        pytest.importorskip("torch")
        target = context.input_dir / "review.psd"
        _write_target(target, [Image.new("RGB", (10, 10), RED)], "Review 1")
        recognised = []
        unlink = Path.unlink

        def checking_unlink(self, missing_ok=False):
            if self.suffix == ".bak":
                now = target.stat()
                recognised.append(manager.is_own_write(target, now.st_size, now.st_mtime_ns))
            unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", checking_unlink)
        ComposePSD().execute(
            group_name="Review",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            existing_psd_path=str(target),
            image_1=make_tensor(GREEN, size=(10, 10)),
        )

        assert recognised == [True]


class TestAppendExecute:
    """A non-empty ``existing_psd_path`` end-to-end, via :meth:`ComposePSD.execute`
    (mode="Don't open (composite only)" unless a test specifically needs the
    handoff/Photoshop-open machinery).
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_appends_into_existing_doc_preserves_prior_layers_and_groups(
        self, context, manager, configured
    ):
        target = context.input_dir / "review.psd"
        # A prior run's own group, PLUS an unrelated hand-authored group --
        # both must survive completely untouched.
        prior_images = [Image.new("RGB", (10, 10), RED)]
        psd, _, _, _ = compose_module._build_group_psd(prior_images, "Review 1")
        manual_layer = psd.create_pixel_layer(
            Image.new("RGB", (4, 4), (9, 9, 9)), name="Manual Layer", top=0, left=0
        )
        psd.create_group(layer_list=[manual_layer], name="Manual Edits")
        psd.save(target)

        node = ComposePSD()
        node.execute(
            group_name="Review",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            existing_psd_path=str(target),
            image_1=make_tensor(GREEN, size=(10, 10)),
        )

        reopened = PSDImage.open(target)
        assert [c.name for c in reopened] == ["Review 1", "Manual Edits", "Review 2"]
        # Prior content byte-identical in structure/position/pixels.
        prior_group = reopened[0]
        assert prior_group.kind == "group"
        assert [layer.name for layer in prior_group] == ["Layer 1"]
        assert prior_group[0].bbox == (0, 0, 10, 10)
        arr = np.asarray(prior_group[0].composite().convert("RGB"))
        assert tuple(int(v) for v in arr[0, 0]) == RED
        # The unrelated manual group is untouched too.
        manual_group = reopened[1]
        assert [layer.name for layer in manual_group] == ["Manual Layer"]
        # The new run landed on top, correctly named/numbered.
        new_group = reopened[2]
        assert new_group.name == "Review 2"
        assert [layer.name for layer in new_group] == ["Layer 1"]
        new_arr = np.asarray(new_group[0].composite().convert("RGB"))
        assert tuple(int(v) for v in new_arr[0, 0]) == GREEN

    def test_three_successive_appends_accumulate_distinguishably(
        self, context, manager, configured
    ):
        target = context.input_dir / "review.psd"
        node = ComposePSD()
        colors = [RED, GREEN, BLUE]
        for color in colors:
            node.execute(
                group_name="Review",
                mode=DONT_OPEN,
                timeout_seconds=1800,
                unique_id="1",
                existing_psd_path=str(target),
                image_1=make_tensor(color, size=(8, 8)),
            )

        reopened = PSDImage.open(target)
        assert [c.name for c in reopened] == ["Review 1", "Review 2", "Review 3"]
        for group, color in zip(reopened, colors, strict=True):
            arr = np.asarray(group[0].composite().convert("RGB"))
            assert tuple(int(v) for v in arr[0, 0]) == color

    def test_missing_target_is_created_fresh(self, context, manager, configured):
        target = context.input_dir / "not_yet_created.psd"
        assert not target.exists()
        node = ComposePSD()
        _, _, filename_out, _layers_out = node.execute(
            group_name="Review",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            existing_psd_path=str(target),
            image_1=make_tensor(RED, size=(8, 8)),
        )
        assert target.is_file()
        assert filename_out == "not_yet_created.psd"
        reopened = PSDImage.open(target)
        assert [c.name for c in reopened] == ["Review 1"]  # first run: numbered from 1

    def test_empty_path_is_the_old_fresh_auto_numbered_behavior_byte_identical(
        self, context, manager, configured
    ):
        """The new (v0.5.28) default -- ``existing_psd_path=""`` -- must
        reproduce the pre-v0.5.28 non-append behavior exactly: a fresh,
        auto-numbered ``compose_%05d.psd`` in the input dir, structurally
        identical to what :func:`compose_module._build_group_psd` alone
        would write.
        """
        node = ComposePSD()
        image_out, mask_out, filename_out, _layers_out = node.execute(
            filename_prefix="compose",
            group_name="My Layers",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            existing_psd_path="",  # explicit, but this is also the default
            image_1=make_tensor(RED, size=(10, 6)),
            image_2=make_tensor(BLUE, size=(6, 10)),
        )
        written = context.input_dir / filename_out
        assert filename_out == "compose_00001.psd"
        assert written.is_file()

        reopened = PSDImage.open(written)
        assert reopened.size == (10, 10)
        group = reopened[0]
        assert group.kind == "group"
        assert group.name == "My Layers"  # NOT run-numbered -- a plain fresh file
        assert [layer.name for layer in group] == ["Layer 1", "Layer 2"]
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert array.shape == (10, 10, 3)
        assert mask_out.shape == (1, 10, 10)

    def test_non_rgb_target_is_refused_with_clear_error(self, context, manager, configured):
        target = context.input_dir / "cmyk.psd"
        psd = PSDImage.new(mode="CMYK", size=(8, 8), depth=8)
        psd.save(target)

        node = ComposePSD()
        with pytest.raises(ValueError, match="CMYK"):
            node.execute(
                group_name="Review",
                mode=DONT_OPEN,
                timeout_seconds=1800,
                unique_id="1",
                existing_psd_path=str(target),
                image_1=make_tensor(RED, size=(8, 8)),
            )
        # Refused before any mutation: the file is untouched.
        reopened = PSDImage.open(target)
        assert len(reopened) == 0

    def test_canvas_mismatch_warns_but_succeeds(self, context, manager, configured, caplog):
        target = context.input_dir / "small_canvas.psd"
        _write_target(target, [Image.new("RGB", (6, 6), RED)], "Review 1")

        node = ComposePSD()
        with caplog.at_level(logging.WARNING, logger="cpsb"):
            node.execute(
                group_name="Review",
                mode=DONT_OPEN,
                timeout_seconds=1800,
                unique_id="1",
                existing_psd_path=str(target),
                image_1=make_tensor(GREEN, size=(20, 20)),  # bigger than the 6x6 canvas
            )

        assert "clipped" in caplog.text
        assert "6x6" in caplog.text
        assert "20x20" in caplog.text
        # Still succeeds and writes -- canvas itself cannot be resized.
        reopened = PSDImage.open(target)
        assert reopened.size == (6, 6)
        assert [c.name for c in reopened] == ["Review 1", "Review 2"]

    def test_atomic_write_crash_leaves_original_file_intact(
        self, context, manager, configured, monkeypatch
    ):
        """The mandatory atomic-write test (build brief item 4 / CONSTRAINT 3):
        force an exception partway through the append/serialize path and
        assert the original file still opens and still has its original
        layers.
        """
        target = context.input_dir / "protected.psd"
        _write_target(target, [Image.new("RGB", (8, 8), RED)], "Review 1")
        original_bytes = target.read_bytes()

        def _boom(self, fp, mode="wb", **kwargs):
            raise RuntimeError("simulated crash mid-serialize")

        monkeypatch.setattr(PSDImage, "save", _boom)

        node = ComposePSD()
        with pytest.raises(RuntimeError, match="simulated crash"):
            node.execute(
                group_name="Review",
                mode=DONT_OPEN,
                timeout_seconds=1800,
                unique_id="1",
                existing_psd_path=str(target),
                image_1=make_tensor(GREEN, size=(8, 8)),
            )

        # Original file byte-for-byte intact and still opens with its
        # original content -- never truncated by the failed write attempt.
        assert target.read_bytes() == original_bytes
        reopened = PSDImage.open(target)
        assert [c.name for c in reopened] == ["Review 1"]
        arr = np.asarray(reopened[0][0].composite().convert("RGB"))
        assert tuple(int(v) for v in arr[0, 0]) == RED
        # No leftover temp file in the input directory.
        assert list(context.input_dir.iterdir()) == [target]

    def test_flatten_output_reflects_only_this_runs_layers(self, context, manager, configured):
        """The IMAGE/MASK outputs stay THIS run's own composite -- never the
        whole accumulated document (class docstring: appending is
        orthogonal to the outputs).
        """
        target = context.input_dir / "review.psd"
        _write_target(target, [Image.new("RGB", (8, 8), RED)], "Review 1")

        node = ComposePSD()
        image_out, _mask_out, _filename, _layers_out = node.execute(
            group_name="Review",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            existing_psd_path=str(target),
            image_1=make_tensor(GREEN, size=(8, 8)),
        )
        array = (image_out[0].numpy() * 255.0).round().astype("uint8")
        assert tuple(array[0, 0]) == GREEN  # this run's own color, not RED from Review 1


class TestAppendIsChanged:
    """``existing_psd_path`` folded into IS_CHANGED: switching between empty
    and a path, or between two different paths, with unchanged upstream
    images must still force re-execution (the v0.5.28 replacement for the
    old ``append_to_existing`` BOOLEAN's own equivalent coverage).
    """

    def test_empty_to_path_changes_hash(self, configured):
        tensor = make_tensor(RED)
        empty = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
            existing_psd_path="",
        )
        non_empty = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
            existing_psd_path="/tmp/x.psd",
        )
        assert empty != non_empty

    def test_path_to_empty_changes_hash(self, configured):
        """Symmetric to the above: going back to empty must also change the
        hash, not just leaving it (a stale identity would otherwise never
        supersede).
        """
        tensor = make_tensor(RED)
        non_empty = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
            existing_psd_path="/tmp/x.psd",
        )
        empty = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
            existing_psd_path="",
        )
        assert non_empty != empty

    def test_changing_target_changes_hash(self, configured):
        tensor = make_tensor(RED)
        a = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
            existing_psd_path="/tmp/a.psd",
        )
        b = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
            existing_psd_path="/tmp/b.psd",
        )
        assert a != b

    def test_whitespace_only_path_hashes_the_same_as_empty(self, configured):
        """``_append_target_key`` strips whitespace-only input down to "" --
        IS_CHANGED must treat the two identically, not as a "changed target".
        """
        tensor = make_tensor(RED)
        empty = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
            existing_psd_path="",
        )
        whitespace = ComposePSD.IS_CHANGED(
            filename_prefix="compose",
            group_name="Group",
            mode=DONT_OPEN,
            timeout_seconds=1800,
            unique_id="1",
            image_1=tensor,
            existing_psd_path="   ",
        )
        assert empty == whitespace


class TestAppendTargetSwitchSupersedes:
    """Switching ``existing_psd_path`` between empty and a path -- either
    direction -- must supersede an active handoff and open a genuinely new
    one, exactly like a changed connected image would (the class docstring's
    "duplicate-append avoidance" section, and the old ``append_to_existing``
    toggle's own equivalent behavior before v0.5.28 removed it).
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_empty_to_path_supersedes_the_active_handoff(
        self, context, manager, configured_with_app, launches
    ):
        node_id = "800"
        tensor = make_tensor(RED, size=(8, 8))
        node = ComposePSD()

        # First run: existing_psd_path empty -- the old fresh-file behavior,
        # opened via the non-blocking "Re-run on every save" mode.
        node.execute(
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id=node_id,
            image_1=tensor,
            existing_psd_path="",
        )
        old_active = manager.find_active_for_node(node_id)
        assert old_active is not None

        # Same pixels, but now pointed at a real append target.
        target = context.input_dir / "review.psd"
        node.execute(
            group_name="Review",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id=node_id,
            image_1=tensor,
            existing_psd_path=str(target),
        )
        assert manager.get(old_active.handoff_id).status == "superseded"
        new_active = manager.find_active_for_node(node_id)
        assert new_active is not None
        assert new_active.handoff_id != old_active.handoff_id
        # The switch performed a REAL append (not skipped) -- the target
        # exists with the first run-numbered group.
        assert [c.name for c in PSDImage.open(target)] == ["Review 1"]

    def test_path_to_empty_supersedes_the_active_handoff(
        self, context, manager, configured_with_app, launches
    ):
        node_id = "801"
        tensor = make_tensor(RED, size=(8, 8))
        target = context.input_dir / "review.psd"
        node = ComposePSD()

        node.execute(
            group_name="Review",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id=node_id,
            image_1=tensor,
            existing_psd_path=str(target),
        )
        old_active = manager.find_active_for_node(node_id)
        assert old_active is not None

        # Same pixels, but now cleared back to empty -- a fresh auto-numbered
        # file, not another append into `target`.
        node.execute(
            group_name="Group",
            mode=RERUN,
            timeout_seconds=1800,
            unique_id=node_id,
            image_1=tensor,
            existing_psd_path="",
        )
        assert manager.get(old_active.handoff_id).status == "superseded"
        new_active = manager.find_active_for_node(node_id)
        assert new_active is not None
        assert new_active.handoff_id != old_active.handoff_id
        # `target` was never touched a second time -- still just its first group.
        assert [c.name for c in PSDImage.open(target)] == ["Review 1"]
        # A fresh, separate auto-numbered file was written for the empty-path run.
        assert (context.input_dir / "compose_00001.psd").is_file()


class TestAppendDuplicateGuard:
    """The chosen duplicate-append caching semantics (build brief item 7):
    a real append happens at most once per distinct identity per node --
    re-queuing "Wait for first save" while still unsaved (an ACTIVE handoff
    already matches the current identity) must NOT append a second group.
    """

    @pytest.fixture(autouse=True)
    def _require_torch(self):
        pytest.importorskip("torch")

    def test_requeue_while_unsaved_does_not_duplicate_the_appended_group(
        self, context, manager, configured_with_app, launches
    ):
        target = context.input_dir / "review.psd"
        node = ComposePSD()
        tensor = make_tensor(RED, size=(8, 8))
        node_id = "700"

        with raises_interrupt():
            node.execute(
                group_name="Review",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id=node_id,
                existing_psd_path=str(target),
                image_1=tensor,
            )
        assert len(launches) == 1
        assert [c.name for c in PSDImage.open(target)] == ["Review 1"]

        # Re-queue: SAME inputs, STILL unsaved -- must reuse the handoff and
        # must NOT append a second "Review 2" group for the same identity.
        with raises_interrupt():
            node.execute(
                group_name="Review",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id=node_id,
                existing_psd_path=str(target),
                image_1=tensor,
            )
        assert len(launches) == 2  # Photoshop reopened against the SAME handoff
        assert [c.name for c in PSDImage.open(target)] == ["Review 1"]  # still just one group

        active = manager.find_active_for_node(node_id)
        assert active is not None
        matching = [h for h in manager.list_all(limit=50) if h.origin_node_id == node_id]
        assert len(matching) == 1  # never a second handoff either

    def test_genuinely_new_identity_after_requeue_does_append_again(
        self, context, manager, configured_with_app, launches
    ):
        """The behavior that MUST be preserved alongside the guard above:
        once the images genuinely change (a real new generation), a new
        append DOES happen -- the guard only suppresses same-identity
        duplicates, never legitimate new runs.
        """
        target = context.input_dir / "review.psd"
        node = ComposePSD()
        node_id = "701"

        with raises_interrupt():
            node.execute(
                group_name="Review",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id=node_id,
                existing_psd_path=str(target),
                image_1=make_tensor(RED, size=(8, 8)),
            )
        assert [c.name for c in PSDImage.open(target)] == ["Review 1"]

        with raises_interrupt():
            node.execute(
                group_name="Review",
                mode=WAIT,
                timeout_seconds=_SHORT_TIMEOUT,
                unique_id=node_id,
                existing_psd_path=str(target),
                image_1=make_tensor(GREEN, size=(8, 8)),  # genuinely different pixels
            )
        assert [c.name for c in PSDImage.open(target)] == ["Review 1", "Review 2"]
