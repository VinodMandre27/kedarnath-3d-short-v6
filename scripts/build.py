#!/usr/bin/env python3
"""
Kedarnath short, Step 2 (v5): build, animate and render the 3D scene in Blender 5.3 (EEVEE).

SAFE BY DESIGN
  * Writes only to renders/, stills/, build/, and sfx_events.json.
  * Never touches renders/ (your earlier render) and refuses to overwrite an existing clip
    unless you pass --overwrite.
  * Nothing renders unless you run it. --build-only just builds and saves the .blend.

USAGE (from the project folder, after 01_generate_audio.py):
  BLENDER=/Applications/Blender.app/Contents/MacOS/Blender
  $BLENDER -b -P v5/02_build_and_animate_blender.py -- --preview --build-only
  $BLENDER -b -P v5/02_build_and_animate_blender.py -- --preview --stills --only 5,6,9
  $BLENDER -b -P v5/02_build_and_animate_blender.py -- --preview                    # 540x960, 15fps, 8 samples
  $BLENDER -b -P v5/02_build_and_animate_blender.py -- --only 9 --overwrite         # final quality, one segment
  $BLENDER -b -P v5/02_build_and_animate_blender.py                                 # final, all segments

FLAGS
  --preview        use config render.preview
  --only 4,9       restrict to these segments (video or stills)
  --stills         one still per shot (stills/) instead of video
  --build-only     build the scene and save the .blend, render nothing
  --overwrite      allow replacing existing renders clips
  --resume         keep already-rendered frames of an interrupted segment
  --keep-frames    keep the JPEG frame folders after encoding
  --seed N         random seed (default 13)

Scene time equals audio time: everything is keyed from timeline.json, and key moments are pinned to
narrated words when found. It writes build/sfx_events.json for the v5 compiler.
"""
import argparse
import json
import math
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path

import bpy
import bmesh
from mathutils import Matrix, Vector, noise

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
LAYOUT = None

# --------------------------------------------------------------------------- constants
BOULDER_Y = 9.2          # Bhim Shila rests north (+Y) of the temple
LAKE = (0.0, 395.0)
FLOOD_Y0 = 350.0
PED = {"y": -22.5, "hx": 1.5, "hy": 2.1}  # Nandi pedestal centre and half sizes
PATH_HALF = 3.5                           # approach path half width
SLAB_TOP = 3.0                            # top of the adhishthana slabs
BASE_COURSES = [(10.8, 0.50), (10.3, 0.35), (10.6, 0.30), (10.1, 0.25), (10.4, 0.35)]
N_TIERS, TIER_H, TIER_W0, TIER_DW = 16, 1.1, 9.6, 0.2875
MANDAPA = {"fy": -14.2, "wt": 0.65, "wh": 4.8, "half": 6.2, "back": -5.2}

# --------------------------------------------------------------------------- globals
CFG = TL = None
SEGS = {}
FPS = 30
HOOK_END = 0
RND = random.Random(13)
MAT = {}
S = {}
EVENTS = []
_uid = [0]
_LAKE_Z = [None]


def uid(prefix):
    _uid[0] += 1
    return f"{prefix}_{_uid[0]:04d}"


def fr(t):
    return int(round(t * FPS))


def clamp(x, a=0.0, b=1.0):
    return a if x < a else b if x > b else x


def lerp(a, b, t):
    return a + (b - a) * t


def sstep(x):
    x = clamp(x)
    return x * x * (3.0 - 2.0 * x)


def log(*a):
    print("[kedarnath]", *a, flush=True)


def try_set(obj, attr, *values):
    """Set the first value Blender accepts (property types differ between Blender versions)."""
    for v in values:
        try:
            setattr(obj, attr, v)
            return True
        except (TypeError, AttributeError, ValueError, RuntimeError):
            continue
    return False


def set_input(node, name, value):
    sock = node.inputs.get(name)
    if sock is not None:
        sock.default_value = value


def add_event(kind, t, gain=1.0, pitch=1.0, t1=None):
    e = {"type": kind, "t": round(float(t), 3), "gain": round(float(gain), 3), "pitch": round(float(pitch), 3)}
    if t1 is not None:
        e["t1"] = round(float(t1), 3)
    EVENTS.append(e)


def cue(seg_id, word, default_frac):
    """Time (s) the narrator says `word` in a segment, else a fraction of the segment."""
    seg = SEGS[seg_id]
    for w in seg["words"]:
        if w["text"] == word or w["text"].startswith(word):
            return w["start"]
    return seg["scene_start"] + default_frac * (seg["scene_end"] - seg["scene_start"])


def seg_t0(i):
    return SEGS[i]["scene_start"]


def seg_t1(i):
    return SEGS[i]["scene_end"]


# --------------------------------------------------------------------------- terrain function
def raw_h(x, y):
    r = math.hypot(x, y)
    north = sstep((y - 60.0) / 420.0)
    side = sstep((abs(x) - 130.0) / 240.0)
    south = sstep((-y - 110.0) / 300.0)
    big = 230.0 * (north ** 1.15) + 190.0 * side
    # Round crest tips and keep the dominant folds below the mesh sampling frequency.
    ridge = noise.fractal(Vector((x * .0039, y * .0046, 1.7)), .46, 2.0, 4)
    rounded_crest = math.hypot(ridge, .17) - .17
    mount = big * (1.23 - .86 * min(1.0, rounded_crest))
    local = noise.fractal(Vector((x * .016, y * .016, 5.3)), .47, 2.0, 3)
    local *= .5 + 8.0 * (north + side)
    # Subtle geometric rock relief, faded out of the plateau and river corridor.
    alpine = sstep((big - 70) / 100) * sstep((abs(x) - 24) / 65)
    micro = noise.noise_vector(Vector((x * .043, y * .043, 7.2))).x
    local += CFG["look"]["ridge_micro_relief"] * alpine * micro
    z = mount - 38.0 * south + local
    p = 1.0 - sstep((r - 35.0) / 45.0)                      # flat plateau around the temple
    return z * (1.0 - p) + noise.fractal(Vector((x * 0.08, y * 0.08, 9.1)), 0.6, 2.0, 4) * 0.35 * p


def ground_h(x, y):
    z = raw_h(x, y)
    z -= 7.0 * sstep((y - 15.0) / 45.0) * math.exp(-(x / 17.0) ** 2)       # gully the flood follows
    if _LAKE_Z[0] is None:
        _LAKE_Z[0] = raw_h(LAKE[0], LAKE[1]) - 5.0
    b = 1.0 - sstep((math.hypot(x - LAKE[0], y - LAKE[1]) - 42.0) / 28.0)   # glacier-lake basin
    rim = 3.8 * math.exp(-((math.hypot(x-LAKE[0], y-LAKE[1])-42)/6.5)**2)
    return z * (1.0 - b) + (_LAKE_Z[0] + rim) * b


def G(x, y, dz=0.0):
    return Vector((x, y, ground_h(x, y) + dz))


# --------------------------------------------------------------------------- GPU setup
def configure_metal_gpu(sc):
    """Request Apple's Metal backend and activate all Cycles Metal devices when present."""
    metal_devices = []
    try:
        system_prefs = bpy.context.preferences.system
        if hasattr(system_prefs, "gpu_backend"):
            system_prefs.gpu_backend = "METAL"

        if "cycles" not in bpy.context.preferences.addons:
            bpy.ops.preferences.addon_enable(module="cycles")
        bpy.context.preferences.addons["cycles"].preferences.compute_device_type = "METAL"
        cycles_prefs = bpy.context.preferences.addons["cycles"].preferences
        cycles_prefs.get_devices()
        devices = list(cycles_prefs.devices)
        metal_devices = [device for device in devices if device.type.upper() == "METAL"]
        for device in devices:
            device.use = device in metal_devices
        if not metal_devices:
            raise RuntimeError("Blender reports no accessible Metal devices")
        if hasattr(sc, "cycles"):
            sc.cycles.device = "GPU"
        names = ", ".join(device.name for device in metal_devices)
        log(f"Metal GPU active: {names}; Eevee engine={sc.render.engine}")
    except Exception as exc:
        try:
            cycles_prefs = bpy.context.preferences.addons.get("cycles")
            if cycles_prefs:
                cycles_prefs = cycles_prefs.preferences
                cycles_prefs.compute_device_type = "NONE"
                cycles_prefs.get_devices()
                for device in cycles_prefs.devices:
                    device.use = device.type.upper() == "CPU"
            if hasattr(sc, "cycles"):
                sc.cycles.device = "CPU"
        except Exception:
            pass
        log(f"Metal unavailable; using CPU/software fallback for headless rendering: {exc}")


# --------------------------------------------------------------------------- scene setup
def setup_scene(preview):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    r = CFG["render"]["preview" if preview else "final"]
    sc.render.resolution_x, sc.render.resolution_y = r["width"], r["height"]
    sc.render.resolution_percentage = 100
    sc.render.fps, sc.render.fps_base = FPS, 1.0
    for eng in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
        if try_set(sc.render, "engine", eng):
            break
    configure_metal_gpu(sc)
    ev = sc.eevee
    try_set(ev, "taa_render_samples", int(r["eevee_samples"]))
    try_set(ev, "taa_samples", int(min(r["eevee_samples"], 16)))
    try_set(ev, "use_raytracing", not preview or bool(r.get("raytracing", False)))
    # shadow budget: integer pool size, never overflow the 2048-page shadow buffer
    try_set(ev, "shadow_pool_size", "1024MB", 1024, "1024")
    try_set(ev, "use_volumetric_shadows", False)
    try_set(ev, "volumetric_end", 600.0)
    try_set(ev, "volumetric_tile_size", "8" if preview else "4")
    try_set(ev, "volumetric_samples", 20 if preview else 48)
    try_set(sc.render, "use_motion_blur", not preview)
    try_set(sc.render, "motion_blur_shutter", 0.3)
    sc.render.film_transparent = False
    sc.render.image_settings.file_format = "JPEG"
    sc.render.image_settings.quality = 85 if preview else 95
    try_set(sc.view_settings, "view_transform", "AgX")
    for look in ("AgX - Medium High Contrast", "Medium High Contrast", "AgX - Punchy", "Punchy"):
        if try_set(sc.view_settings, "look", look):
            break
    sc.view_settings.exposure = CFG["look"]["exposure"]
    sc.frame_start, sc.frame_end = 0, TL["total_frames"]
    S["scene"], S["preview"] = sc, preview
    return sc


def link_obj(obj):
    S["scene"].collection.objects.link(obj)
    return obj


def no_shadow(obj):
    try_set(obj, "visible_shadow", False)
    return obj


# --------------------------------------------------------------------------- materials
def rgba(c):
    return (c[0], c[1], c[2], 1.0)


def mat_new(name):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    b = nt.nodes.new("ShaderNodeBsdfPrincipled")
    nt.links.new(b.outputs["BSDF"], out.inputs["Surface"])
    return m, nt, b


def nn(nt, typ, **props):
    n = nt.nodes.new(typ)
    for k, v in props.items():
        setattr(n, k, v)
    return n


def lk(nt, a, b):
    nt.links.new(a, b)


def object_mapping(nt, scale):
    tc = nn(nt, "ShaderNodeTexCoord")
    mp = nn(nt, "ShaderNodeMapping")
    mp.inputs["Scale"].default_value = (scale, scale, scale)
    lk(nt, tc.outputs["Object"], mp.inputs["Vector"])
    oi = nn(nt, "ShaderNodeObjectInfo")
    mul = nn(nt, "ShaderNodeMath", operation="MULTIPLY")
    mul.inputs[1].default_value = 97.0
    cb = nn(nt, "ShaderNodeCombineXYZ")
    lk(nt, oi.outputs["Random"], mul.inputs[0])
    for ax in ("X", "Y", "Z"):
        lk(nt, mul.outputs[0], cb.inputs[ax])
    lk(nt, cb.outputs["Vector"], mp.inputs["Location"])
    return mp


def set_coat(b, w, rough=0.08):
    set_input(b, "Coat Weight", w)
    set_input(b, "Coat Roughness", rough)


def mat_rock(name, dark=(0.03, 0.032, 0.035), light=(0.17, 0.17, 0.175), scale=1.0,
             rough_lo=0.3, rough_hi=0.85, bump=0.55, wet=0.25):
    m, nt, b = mat_new(name)
    mp = object_mapping(nt, scale)
    n1 = nn(nt, "ShaderNodeTexNoise")
    n1.inputs["Scale"].default_value = 1.6
    n1.inputs["Detail"].default_value = 14.0
    n1.inputs["Roughness"].default_value = 0.6
    vr = nn(nt, "ShaderNodeTexVoronoi")
    vr.inputs["Scale"].default_value = 5.0
    lk(nt, mp.outputs[0], n1.inputs["Vector"])
    lk(nt, mp.outputs[0], vr.inputs["Vector"])
    add = nn(nt, "ShaderNodeMath", operation="ADD")
    lk(nt, n1.outputs["Fac"], add.inputs[0])
    lk(nt, vr.outputs["Distance"], add.inputs[1])
    ramp = nn(nt, "ShaderNodeValToRGB")
    el = ramp.color_ramp.elements
    el[0].position, el[0].color = 0.25, rgba(dark)
    el[1].position, el[1].color = 1.05, rgba(light)
    lk(nt, add.outputs[0], ramp.inputs["Fac"])
    lk(nt, ramp.outputs["Color"], b.inputs["Base Color"])
    rr = nn(nt, "ShaderNodeValToRGB")
    e2 = rr.color_ramp.elements
    e2[0].position, e2[0].color = 0.30, rgba((rough_lo,) * 3)
    e2[1].position, e2[1].color = 0.85, rgba((rough_hi,) * 3)
    lk(nt, n1.outputs["Fac"], rr.inputs["Fac"])
    lk(nt, rr.outputs["Color"], b.inputs["Roughness"])
    bp = nn(nt, "ShaderNodeBump")
    bp.inputs["Strength"].default_value = bump
    lk(nt, add.outputs[0], bp.inputs["Height"])
    lk(nt, bp.outputs["Normal"], b.inputs["Normal"])
    set_coat(b, wet)
    return m


def mat_stone(name, c1=(0.2, 0.195, 0.19), c2=(0.14, 0.14, 0.145), mortar=(0.03, 0.03, 0.03),
              bw=1.6, rh=0.8, scratch=0.22, rough=(0.4, 0.85), wet=0.2):
    """Dressed temple stone: brick courses, rough/wet variation, faint glacial scratches."""
    m, nt, b = mat_new(name)
    mp = object_mapping(nt, 1.0)
    br = nn(nt, "ShaderNodeTexBrick")
    br.offset, br.offset_frequency = 0.5, 2
    br.inputs["Color1"].default_value = rgba(c1)
    br.inputs["Color2"].default_value = rgba(c2)
    br.inputs["Mortar"].default_value = rgba(mortar)
    br.inputs["Scale"].default_value = 1.0
    br.inputs["Mortar Size"].default_value = 0.025
    br.inputs["Brick Width"].default_value = bw
    br.inputs["Row Height"].default_value = rh
    lk(nt, mp.outputs[0], br.inputs["Vector"])
    lk(nt, br.outputs["Color"], b.inputs["Base Color"])
    n1 = nn(nt, "ShaderNodeTexNoise")
    n1.inputs["Scale"].default_value = 2.5
    n1.inputs["Detail"].default_value = 10.0
    lk(nt, mp.outputs[0], n1.inputs["Vector"])
    rr = nn(nt, "ShaderNodeValToRGB")
    e = rr.color_ramp.elements
    e[0].position, e[0].color = 0.3, rgba((rough[0],) * 3)
    e[1].position, e[1].color = 0.75, rgba((rough[1],) * 3)
    lk(nt, n1.outputs["Fac"], rr.inputs["Fac"])
    lk(nt, rr.outputs["Color"], b.inputs["Roughness"])
    mp2 = nn(nt, "ShaderNodeMapping")
    mp2.inputs["Scale"].default_value = (0.35, 0.35, 55.0)
    tc2 = nn(nt, "ShaderNodeTexCoord")
    lk(nt, tc2.outputs["Object"], mp2.inputs["Vector"])
    n2 = nn(nt, "ShaderNodeTexNoise")
    n2.inputs["Scale"].default_value = 3.0
    n2.inputs["Detail"].default_value = 6.0
    lk(nt, mp2.outputs[0], n2.inputs["Vector"])
    b1 = nn(nt, "ShaderNodeBump")
    b1.inputs["Strength"].default_value = scratch * CFG["look"]["stone_relief_scale"]
    lk(nt, n2.outputs["Fac"], b1.inputs["Height"])
    b2 = nn(nt, "ShaderNodeBump")
    b2.inputs["Strength"].default_value = 0.6
    lk(nt, br.outputs["Fac"], b2.inputs["Height"])
    lk(nt, b1.outputs["Normal"], b2.inputs["Normal"])
    lk(nt, b2.outputs["Normal"], b.inputs["Normal"])
    # Project courses across both vertical elevations; XYZ brick texture alone
    # turns side walls into vertical stripes.
    normal = nn(nt, "ShaderNodeNewGeometry").outputs["Normal"]
    axes = nn(nt, "ShaderNodeSeparateXYZ")
    lk(nt, mp.outputs[0], axes.inputs[0])
    n_axes = nn(nt, "ShaderNodeSeparateXYZ")
    lk(nt, normal, n_axes.inputs[0])
    side = nn(nt, "ShaderNodeMath", operation="ABSOLUTE")
    lk(nt, n_axes.outputs["X"], side.inputs[0])
    elevation = nn(nt, "ShaderNodeCombineXYZ")
    across = nn(nt, "ShaderNodeMath", operation="SUBTRACT")
    lk(nt, axes.outputs["Y"], across.inputs[0])
    lk(nt, axes.outputs["X"], across.inputs[1])
    along = nn(nt, "ShaderNodeMath", operation="MULTIPLY_ADD")
    lk(nt, side.outputs[0], along.inputs[0])
    lk(nt, across.outputs[0], along.inputs[1])
    lk(nt, axes.outputs["X"], along.inputs[2])
    lk(nt, along.outputs[0], elevation.inputs["X"])
    lk(nt, axes.outputs["Z"], elevation.inputs["Y"])
    projection = nn(nt, "ShaderNodeMixRGB")
    lk(nt, n_axes.outputs["Z"], projection.inputs[0])
    lk(nt, elevation.outputs[0], projection.inputs[1])
    lk(nt, mp.outputs[0], projection.inputs[2])
    lk(nt, projection.outputs[0], br.inputs["Vector"])

    mineral = nn(nt, "ShaderNodeValToRGB")
    mineral.color_ramp.elements[0].position = 0.32
    mineral.color_ramp.elements[0].color = rgba((0.56, 0.54, 0.51))
    mineral.color_ramp.elements[1].position = 0.67
    mineral.color_ramp.elements[1].color = rgba((1.10, 1.08, 1.04))
    lk(nt, n1.outputs["Fac"], mineral.inputs[0])
    grain = nn(nt, "ShaderNodeMixRGB", blend_type="MULTIPLY")
    grain.inputs[0].default_value = 0.68
    lk(nt, br.outputs["Color"], grain.inputs[1])
    lk(nt, mineral.outputs[0], grain.inputs[2])
    lk(nt, grain.outputs[0], b.inputs["Base Color"])
    b2.inputs["Distance"].default_value = 0.045
    b1.inputs["Distance"].default_value = 0.025
    if name in ("Wall", "Tier", "Roof", "CarvedMedallion"):
        # Wind-scoured upright faces remain bare; exposed shelves catch a patchy mantle.
        surface = nn(nt, "ShaderNodeMath", operation="MULTIPLY")
        lk(nt, n_axes.outputs["Z"], surface.inputs[0])
        lk(nt, n1.outputs["Fac"], surface.inputs[1])
        drift = nn(nt, "ShaderNodeValToRGB")
        drift.color_ramp.elements[0].position = 0.20
        drift.color_ramp.elements[1].position = 0.53
        lk(nt, surface.outputs[0], drift.inputs[0])
        cover = nn(nt, "ShaderNodeMath", operation="MULTIPLY")
        lk(nt, drift.outputs[0], cover.inputs[0])
        for sid, head, tail in ((1,0,0),(3,0,1),(4,0,0),(7,0,1),(8,1,1),(9,0,0)):
            for frame, amount in ((SEGS[sid]["scene_start_frame"], head),
                                  (SEGS[sid]["scene_start_frame"]+fr(1.2), tail),
                                  (SEGS[sid]["scene_end_frame"]-1, tail)):
                cover.inputs[1].default_value = 0 if name == "Plinth" and sid == 3 else amount
                cover.inputs[1].keyframe_insert("default_value", frame=frame)
        cap = nn(nt, "ShaderNodeMixRGB")
        lk(nt, cover.outputs[0], cap.inputs[0])
        lk(nt, grain.outputs[0], cap.inputs[1])
        cap.inputs[2].default_value = rgba((0.83, 0.88, 0.95))
        lk(nt, cap.outputs[0], b.inputs["Base Color"])
    set_coat(b, wet)
    return m


def mat_simple(name, color, rough=0.5, metal=0.0, emission=None, strength=0.0, coat=0.0):
    m, nt, b = mat_new(name)
    b.inputs["Base Color"].default_value = rgba(color)
    b.inputs["Roughness"].default_value = rough
    b.inputs["Metallic"].default_value = metal
    if emission is not None:
        set_input(b, "Emission Color", rgba(emission))
        set_input(b, "Emission Strength", strength)
    if coat:
        set_coat(b, coat)
    return m


def mat_ice():
    """Frosted glacier ice with powder collecting on the gentler ridge tops."""
    m, nt, b = mat_new("Compressed glacier ice")
    tc = nn(nt, "ShaderNodeTexCoord")
    grain = nn(nt, "ShaderNodeTexNoise")
    grain.inputs["Scale"].default_value = 1.35
    grain.inputs["Detail"].default_value = 5
    lk(nt, tc.outputs["Object"], grain.inputs["Vector"])
    normal = nn(nt, "ShaderNodeSeparateXYZ")
    lk(nt, nn(nt, "ShaderNodeNewGeometry").outputs["Normal"], normal.inputs[0])
    texture = nn(nt, "ShaderNodeMath", operation="MULTIPLY_ADD")
    texture.inputs[1].default_value = .32
    lk(nt, grain.outputs["Fac"], texture.inputs[0])
    lk(nt, normal.outputs["Z"], texture.inputs[2])
    ramp = nn(nt, "ShaderNodeValToRGB")
    stops = ramp.color_ramp.elements
    stops[0].position, stops[0].color = .42, rgba((.055,.20,.28))
    stops[1].position, stops[1].color = .99, rgba((.85,.90,.94))
    stops.new(.84).color = rgba((.28,.53,.62))
    lk(nt, texture.outputs[0], ramp.inputs[0])
    lk(nt, ramp.outputs[0], b.inputs["Base Color"])
    bump = nn(nt, "ShaderNodeBump")
    bump.inputs["Distance"].default_value = .10
    bump.inputs["Strength"].default_value = .27
    lk(nt, grain.outputs["Fac"], bump.inputs["Height"])
    lk(nt, bump.outputs[0], b.inputs["Normal"])
    b.inputs["Roughness"].default_value = .58
    set_input(b, "Transmission Weight", .035)
    set_input(b, "Subsurface Weight", .14)
    set_input(b, "IOR", 1.31)
    return m


def mat_terrain():
    m, nt, b = mat_new("Terrain")
    tc = nn(nt, "ShaderNodeTexCoord")
    sep = nn(nt, "ShaderNodeSeparateXYZ")
    lk(nt, tc.outputs["Object"], sep.inputs["Vector"])
    mr = nn(nt, "ShaderNodeMapRange")
    mr.inputs["From Min"].default_value = 92.0
    mr.inputs["From Max"].default_value = 254.0
    lk(nt, sep.outputs["Z"], mr.inputs["Value"])
    n1 = nn(nt, "ShaderNodeTexNoise")
    n1.inputs["Scale"].default_value = 0.08
    n1.inputs["Detail"].default_value = 12.0
    lk(nt, tc.outputs["Object"], n1.inputs["Vector"])
    n1b = nn(nt, "ShaderNodeMath", operation="MULTIPLY")
    n1b.inputs[1].default_value = 0.45
    lk(nt, n1.outputs["Fac"], n1b.inputs[0])
    add = nn(nt, "ShaderNodeMath", operation="ADD")
    lk(nt, mr.outputs["Result"], add.inputs[0])
    lk(nt, n1b.outputs[0], add.inputs[1])
    ramp = nn(nt, "ShaderNodeValToRGB")
    el = ramp.color_ramp.elements
    el[0].position, el[0].color = 0.0, rgba((0.115, 0.155, 0.071))
    el[1].position, el[1].color = 1.0, rgba((0.86, 0.89, 0.94))
    el.new(0.45).color = rgba((0.22, 0.255, 0.13))
    el.new(0.72).color = rgba((0.29, 0.30, 0.285))
    lk(nt, add.outputs[0], ramp.inputs["Fac"])
    lk(nt, ramp.outputs["Color"], b.inputs["Base Color"])
    n2 = nn(nt, "ShaderNodeTexNoise")
    n2.inputs["Scale"].default_value = 0.6
    n2.inputs["Detail"].default_value = 14.0
    lk(nt, tc.outputs["Object"], n2.inputs["Vector"])
    bp = nn(nt, "ShaderNodeBump")
    bp.inputs["Strength"].default_value = 0.7
    bp.inputs["Distance"].default_value = 0.6
    lk(nt, n2.outputs["Fac"], bp.inputs["Height"])
    lk(nt, bp.outputs["Normal"], b.inputs["Normal"])
    b.inputs["Roughness"].default_value = 0.75
    return m


def mat_water():
    m, nt, b = mat_new("FloodWater")
    tc = nn(nt, "ShaderNodeTexCoord")
    mp = nn(nt, "ShaderNodeMapping")
    lk(nt, tc.outputs["Object"], mp.inputs["Vector"])
    n1 = nn(nt, "ShaderNodeTexNoise")
    n1.inputs["Scale"].default_value = 0.045
    n1.inputs["Detail"].default_value = 5.0
    lk(nt, mp.outputs[0], n1.inputs["Vector"])
    ramp = nn(nt, "ShaderNodeValToRGB")
    el = ramp.color_ramp.elements
    el[0].position, el[0].color = 0.0, rgba((0.20, 0.085, 0.035))
    el[1].position, el[1].color = 0.5, rgba((0.39, 0.22, 0.105))
    el.new(0.68).color = rgba((0.42, 0.28, 0.15))
    lk(nt, n1.outputs["Fac"], ramp.inputs["Fac"])
    lk(nt, ramp.outputs["Color"], b.inputs["Base Color"])
    n2 = nn(nt, "ShaderNodeTexNoise")
    n2.inputs["Scale"].default_value = 0.16
    n2.inputs["Detail"].default_value = 7.0
    stretch = nn(nt, "ShaderNodeVectorMath", operation="MULTIPLY")
    stretch.inputs[1].default_value = (7.5, 1.25, 2.0)
    lk(nt, mp.outputs[0], stretch.inputs[0])
    lk(nt, stretch.outputs[0], n2.inputs["Vector"])
    waves = nn(nt,"ShaderNodeTexWave")
    waves.wave_type = "BANDS"
    waves.bands_direction = "Y"
    waves.inputs["Scale"].default_value = .30
    waves.inputs["Distortion"].default_value = 4.8
    waves.inputs["Detail"].default_value = 3.5
    lk(nt,mp.outputs[0],waves.inputs["Vector"])
    broken = nn(nt,"ShaderNodeMath",operation="MULTIPLY")
    lk(nt,waves.outputs["Fac"],broken.inputs[0])
    lk(nt,n2.outputs["Fac"],broken.inputs[1])
    whitecaps = nn(nt,"ShaderNodeValToRGB")
    whitecaps.color_ramp.elements[0].position=.55
    whitecaps.color_ramp.elements[1].position=.70
    lk(nt,broken.outputs[0],whitecaps.inputs[0])
    muddy_foam = nn(nt,"ShaderNodeMixRGB")
    lk(nt,whitecaps.outputs[0],muddy_foam.inputs[0])
    lk(nt,ramp.outputs["Color"],muddy_foam.inputs[1])
    muddy_foam.inputs[2].default_value=rgba((.76,.69,.53))
    lk(nt,muddy_foam.outputs[0],b.inputs["Base Color"])
    bp = nn(nt, "ShaderNodeBump")
    bp.inputs["Strength"].default_value = .25
    bp.inputs["Distance"].default_value = .12
    lk(nt,broken.outputs[0],bp.inputs["Height"])
    lk(nt, bp.outputs["Normal"], b.inputs["Normal"])
    b.inputs["Roughness"].default_value = 0.14
    S["water_mapping"] = mp
    return m


def mat_volume(name, density, color=(0.8, 0.86, 0.95)):
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    vol = nt.nodes.new("ShaderNodeVolumePrincipled")
    vol.inputs["Density"].default_value = density
    vol.inputs["Color"].default_value = rgba(color)
    vol.inputs["Anisotropy"].default_value = 0.3
    lk(nt, vol.outputs["Volume"], out.inputs["Volume"])
    return m, vol


_cloth_cache = {}


def cloth_mat(color):
    key = tuple(round(c, 3) for c in color)
    if key not in _cloth_cache:
        _cloth_cache[key] = mat_simple(uid("cloth"), color, rough=0.85)
    return _cloth_cache[key]


def river_material():
    m,nt,water = mat_new("Alpine current and seasonal ice")
    coords = nn(nt,"ShaderNodeTexCoord")
    mapping = nn(nt,"ShaderNodeMapping")
    lk(nt,coords.outputs["UV"],mapping.inputs["Vector"])
    mapping.inputs["Scale"].default_value = (1.7,.28,1)
    shift = mapping.inputs["Location"]
    ice = nn(nt,"ShaderNodeBsdfPrincipled")
    surface = nn(nt,"ShaderNodeMixShader")
    out = next(n for n in nt.nodes if n.type=="OUTPUT_MATERIAL")
    lk(nt,water.outputs[0],surface.inputs[1])
    lk(nt,ice.outputs[0],surface.inputs[2])
    lk(nt,surface.outputs[0],out.inputs["Surface"])
    distance = 0.
    for sid,seg in sorted(SEGS.items()):
        start,end = seg["scene_start_frame"],seg["scene_end_frame"]
        frozen = sid in (3,7,8)
        for f in (start,end-1):
            shift.default_value=(0,distance+(0 if frozen else (f-start)*.68/FPS),0)
            shift.keyframe_insert("default_value",frame=f)
            surface.inputs[0].default_value=float(frozen)
            surface.inputs[0].keyframe_insert("default_value",frame=f)
        if not frozen:
            distance += (end-start)*.68/FPS
    for layer in nt.animation_data.action.layers:
        for strip in layer.strips:
            for bag in strip.channelbags:
                for curve in bag.fcurves:
                    for point in curve.keyframe_points:
                        point.interpolation = "LINEAR"

    noise_tex = nn(nt,"ShaderNodeTexNoise")
    noise_tex.inputs["Scale"].default_value=1.1
    noise_tex.inputs["Detail"].default_value=8
    noise_tex.inputs["Distortion"].default_value=2.2
    lk(nt,mapping.outputs[0],noise_tex.inputs[0])
    # The high shoulders of warped, stretched noise break into irregular foam.
    crest = noise_tex.outputs["Fac"]
    tones = nn(nt,"ShaderNodeValToRGB")
    tones.color_ramp.interpolation="EASE"
    tones.color_ramp.elements[0].color=rgba((.02,.145,.255))
    tones.color_ramp.elements[1].position=.62
    tones.color_ramp.elements[1].color=rgba((.95,.97,.98))
    tones.color_ramp.elements.new(.55).color=rgba((.031,.23,.34))
    lk(nt,crest,tones.inputs[0])
    lk(nt,tones.outputs[0],water.inputs["Base Color"])
    bump = nn(nt,"ShaderNodeBump")
    bump.inputs["Distance"].default_value=.038
    bump.inputs["Strength"].default_value=.20
    lk(nt,crest,bump.inputs["Height"])
    lk(nt,bump.outputs[0],water.inputs["Normal"])
    water.inputs["Roughness"].default_value=.65
    water.inputs["Specular IOR Level"].default_value=.08
    water.inputs["Coat Weight"].default_value=0
    water.inputs["Emission Color"].default_value=rgba((.14,.22,.36))
    sheen=water.inputs["Emission Strength"]
    dusk=fr(seg_t1(10)-5)
    for frame,strength in ((0,0),(dusk,0),(dusk+FPS,.06),(SEGS[10]["scene_end_frame"]-1,.06)):
        sheen.default_value=strength
        sheen.keyframe_insert("default_value",frame=frame)

    frost = nn(nt,"ShaderNodeTexNoise")
    frost.inputs["Scale"].default_value=.78
    frost.inputs["Detail"].default_value=4
    lk(nt,coords.outputs["UV"],frost.inputs[0])
    patches = nn(nt,"ShaderNodeValToRGB")
    for stop,pos,color in zip(patches.color_ramp.elements,(.43,.62),
                              ((.24,.48,.62),(.85,.91,.95))):
        stop.position,stop.color=pos,rgba(color)
    lk(nt,frost.outputs["Fac"],patches.inputs[0])
    lk(nt,patches.outputs[0],ice.inputs["Base Color"])
    ice.inputs["Roughness"].default_value=.78
    return m


def build_materials():
    MAT["terrain"] = mat_terrain()
    MAT["grass"] = mat_simple("MeadowGrass", (0.24, 0.34, 0.08), rough=0.92)
    MAT["grass_light"] = mat_simple("MeadowGrassLight", (0.40, 0.48, 0.13), rough=0.9)
    MAT["flower_white"] = mat_simple("WildflowerWhite", (0.95, 0.92, 0.78), rough=0.7)
    MAT["flower_yellow"] = mat_simple("WildflowerYellow", (0.95, 0.65, 0.08), rough=0.7)
    MAT["stream"] = river_material()
    MAT["foam"] = mat_simple("Flood spindrift",(.80,.85,.82),rough=.65)
    MAT["medallion"] = mat_stone("CarvedMedallion", c1=(0.31,0.29,0.26), c2=(0.22,0.21,0.20), bw=0.4, rh=0.25)
    MAT["house_wall"] = mat_stone("Weathered village limewash",
                                  c1=(.66,.61,.49), c2=(.81,.76,.65), mortar=(.46,.42,.34),
                                  bw=.90, rh=.36, scratch=.07, rough=(.76,.91))
    MAT["house_base"] = mat_stone("Village fieldstone", c1=(.21,.22,.22),
                                  c2=(.31,.29,.25), mortar=(.17,.17,.16), bw=.75, rh=.27)
    MAT["house_trim"] = mat_rock("Weathered village timber", dark=(.085,.05,.025),
                                light=(.23,.15,.085), rough_lo=.53, rough_hi=.83)
    MAT["house_window"] = mat_simple("Deep window recess", (.026,.025,.023), rough=.9)
    for roof_name, roof_color in (("red",(0.62,0.07,0.035)),("blue",(0.035,0.13,0.55)),
                                  ("teal",(0.025,0.37,0.34)),("slate",(0.16,0.20,0.25))):
        MAT[f"roof_{roof_name}"] = mat_simple(f"Roof_{roof_name}", roof_color, rough=0.65)
    MAT["rock"] = mat_rock("Rock")
    MAT["river"] = mat_rock("RiverStone", dark=(0.09, 0.087, 0.082), light=(0.27, 0.26, 0.245), scale=2.0,
                            rough_lo=0.62, rough_hi=0.91, wet=0.12)
    foundation = mat_stone("Foundation granite", c1=(.135,.14,.15), c2=(.16,.165,.175),
                           mortar=(.105,.11,.12), bw=2.8, rh=1.4, scratch=.07,
                           rough=(.40,.82), wet=.12)
    foundation.node_tree.nodes.get("Brick Texture").inputs["Mortar Size"].default_value = .009
    for key in ("plinth","slab","slab2"):
        MAT[key] = foundation
    MAT["wall"] = mat_stone("Wall", c1=(0.26, 0.245, 0.23), c2=(0.19, 0.18, 0.17), bw=1.4, rh=0.5, scratch=0.35)
    MAT["tier"] = mat_stone("Tier", c1=(0.28, 0.26, 0.24), c2=(0.23, 0.22, 0.20),
                            mortar=(0.12, 0.11, 0.10), bw=1.1, rh=0.45, scratch=0.12)
    MAT["roof"] = mat_stone("Roof", c1=(0.1, 0.1, 0.105), c2=(0.075, 0.075, 0.08), bw=0.5, rh=0.18, scratch=0.05)
    iron, graph, metal = mat_new("Weathered forged iron")
    metal.inputs["Metallic"].default_value = .92
    pitting = nn(graph, "ShaderNodeTexNoise")
    pitting.inputs["Scale"].default_value = 19
    pitting.inputs["Detail"].default_value = 3
    lk(graph, nn(graph, "ShaderNodeTexCoord").outputs["Object"], pitting.inputs["Vector"])
    oxide = nn(graph, "ShaderNodeValToRGB")
    oxide.color_ramp.elements[0].color = rgba((.038,.043,.050))
    oxide.color_ramp.elements[1].color = rgba((.16,.105,.067))
    lk(graph, pitting.outputs["Fac"], oxide.inputs[0])
    lk(graph, oxide.outputs[0], metal.inputs["Base Color"])
    specular = nn(graph, "ShaderNodeMapRange")
    specular.inputs["To Min"].default_value = .25
    specular.inputs["To Max"].default_value = .62
    lk(graph, pitting.outputs["Fac"], specular.inputs["Value"])
    lk(graph, specular.outputs["Result"], metal.inputs["Roughness"])
    pits = nn(graph, "ShaderNodeBump")
    pits.inputs["Strength"].default_value = .24
    pits.inputs["Distance"].default_value = .018
    lk(graph, pitting.outputs["Fac"], pits.inputs["Height"])
    lk(graph, pits.outputs[0], metal.inputs["Normal"])
    MAT["iron"] = iron
    MAT["brass"] = mat_simple("Brass", (0.68, 0.44, 0.16), rough=0.36, metal=0.88)
    MAT["blue_trim"] = mat_simple("RoyalBlueTrim", (0.06, 0.24, 0.68), rough=0.45)
    MAT["vermilion"] = mat_simple("Vermilion mineral paint",(.58,.038,.019),rough=.52)
    MAT["ochre"] = mat_simple("Gilded ochre",(.81,.44,.065),rough=.46,metal=.14)
    MAT["terracotta"] = mat_simple("TerracottaTrim", (0.62, 0.16, 0.08), rough=0.52)
    MAT["gold"] = mat_simple("Gold", (1.0, 0.72, 0.12), rough=0.22, metal=1.0)
    MAT["wood"] = mat_simple("Wood", (0.11, 0.065, 0.04), rough=0.55)
    MAT["niche"] = mat_simple("Niche", (0.015, 0.014, 0.013), rough=0.9)
    basalt,nt,shader = mat_new("Hewn dark basalt")
    shader.inputs["Base Color"].default_value=rgba((.034,.036,.039))
    shader.inputs["Roughness"].default_value=.43
    shader.inputs["Specular IOR Level"].default_value=.38
    grain=nn(nt,"ShaderNodeTexNoise")
    grain.inputs["Scale"].default_value=74
    lk(nt,nn(nt,"ShaderNodeTexCoord").outputs["Object"],grain.inputs[0])
    pores=nn(nt,"ShaderNodeBump")
    pores.inputs["Strength"].default_value=.14
    pores.inputs["Distance"].default_value=.009
    lk(nt,grain.outputs["Fac"],pores.inputs["Height"])
    lk(nt,pores.outputs[0],shader.inputs["Normal"])
    MAT["nandi"]=basalt
    MAT["snow"] = mat_simple("Snow", (0.82, 0.86, 0.95), rough=0.55)
    MAT["striations"] = mat_simple("AbradedGranite", (0.34,0.33,0.31), rough=0.76)
    MAT["ice"] = mat_ice()
    MAT["lake"] = mat_simple("Lake", (0.12, 0.3, 0.38), rough=0.12)
    MAT["flake"] = mat_simple("Flake", (1, 1, 1), rough=0.9, emission=(0.9, 0.93, 1.0), strength=2.0)
    MAT["rain"] = mat_simple("Rain", (0.75, 0.8, 0.9), rough=0.4, emission=(0.65, 0.72, 0.85), strength=0.9)
    MAT["lantern"] = mat_simple("Lantern", (1, 0.6, 0.2), rough=0.5, emission=(1.0, 0.5, 0.15), strength=30.0)
    MAT["water"] = mat_water()
    for i, c in enumerate([(0.26, 0.22, 0.18), (0.3, 0.16, 0.13), (0.17, 0.22, 0.26), (0.28, 0.26, 0.15)]):
        MAT[f"house{i}"] = mat_simple(f"House{i}", c, rough=0.8)
    # No volumetric fog materials in the crisp v5 look.
    for i, c in enumerate([(0.36, 0.22, 0.14), (0.28, 0.17, 0.1), (0.2, 0.12, 0.07), (0.44, 0.29, 0.19)]):
        MAT[f"skin{i}"] = mat_simple(f"Skin{i}", c, rough=0.6)
    MAT["hair_black"] = mat_simple("HairBlack", (0.012, 0.01, 0.01), rough=0.5)
    MAT["hair_white"] = mat_simple("HairWhite", (0.8, 0.8, 0.82), rough=0.6)
    MAT["dark"] = mat_simple("DarkDetail", (0.01, 0.01, 0.01), rough=0.6)
    MAT["sandal"] = mat_simple("Sandal", (0.06, 0.04, 0.03), rough=0.7)


# --------------------------------------------------------------------------- mesh helpers
def bm_to_mesh(bm, name, mats=None, smooth=True):
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    if smooth:
        for p in me.polygons:
            p.use_smooth = True
    if mats is not None:
        for m in (mats if isinstance(mats, (list, tuple)) else [mats]):
            me.materials.append(m)
    me.update()
    return me


def _tag(verts, mi):
    if mi:
        for f in {f for v in verts for f in v.link_faces}:
            f.material_index = mi


def add_box(bm, c, s, mi=0, rot=None):
    ret = bmesh.ops.create_cube(bm, size=1.0)
    for v in ret["verts"]:
        p = Vector((v.co.x * s[0], v.co.y * s[1], v.co.z * s[2]))
        if rot is not None:
            p = rot @ p
        v.co = p + Vector(c)
    _tag(ret["verts"], mi)


def add_cone(bm, c, r1, r2, h, seg=24, mi=0, scale=(1, 1, 1), rot=None):
    ret = bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=False, segments=seg, radius1=r1, radius2=r2, depth=h)
    for v in ret["verts"]:
        p = Vector((v.co.x * scale[0], v.co.y * scale[1], v.co.z * scale[2]))
        if rot is not None:
            p = rot @ p
        v.co = p + Vector(c)
    _tag(ret["verts"], mi)


def add_sph(bm, c, s, mi=0, sub=2):
    ret = bmesh.ops.create_icosphere(bm, subdivisions=sub, radius=1.0)
    for v in ret["verts"]:
        v.co = Vector((v.co.x * s[0] + c[0], v.co.y * s[1] + c[1], v.co.z * s[2] + c[2]))
    _tag(ret["verts"], mi)


def add_beam(bm, p0, p1, t, mi=0):
    p0, p1 = Vector(p0), Vector(p1)
    d = p1 - p0
    rot = d.normalized().to_track_quat("Z", "Y").to_matrix()
    add_box(bm, (p0 + p1) / 2.0, (t, t, d.length), mi, rot)


def add_prism(bm, c, span, rise, thick, axis="x", mi=0):
    """Triangular gable. axis 'x': triangle in the YZ plane, extruded along X. axis 'y': XZ plane, along Y."""
    hs, ht = span / 2.0, thick / 2.0
    tri = [(-hs, 0.0), (hs, 0.0), (0.0, rise)]
    pts = []
    for side in (-ht, ht):
        for a, z in tri:
            pts.append((side, a, z) if axis == "x" else (a, side, z))
    vs = [bm.verts.new((c[0] + p[0], c[1] + p[1], c[2] + p[2])) for p in pts]
    faces = [(0, 2, 1), (3, 4, 5), (0, 1, 4, 3), (1, 2, 5, 4), (2, 0, 3, 5)]
    fs = [bm.faces.new([vs[i] for i in f]) for f in faces]
    for f in fs:
        f.material_index = mi
    bmesh.ops.recalc_face_normals(bm, faces=fs)


_block_cache = {}


def block_mesh(w, d, h, mat, bevel=0.04):
    key = (round(w, 3), round(d, 3), round(h, 3), mat.name, bevel)
    if key in _block_cache:
        return _block_cache[key]
    bm = bmesh.new()
    add_box(bm, (0, 0, 0), (w, d, h))
    if bevel > 0:
        bmesh.ops.bevel(bm, geom=bm.edges[:], offset=min(bevel, 0.4 * min(w, d, h)), segments=1, affect="EDGES")
    me = bm_to_mesh(bm, uid("blk"), mat, smooth=False)
    _block_cache[key] = me
    return me


def new_obj(name, me, loc=(0, 0, 0), rot=(0, 0, 0), scale=(1, 1, 1)):
    o = bpy.data.objects.new(name, me)
    o.location, o.rotation_euler, o.scale = loc, rot, scale
    return link_obj(o)


def grid_mesh(xs, ys, zfun, name, mat=None, smooth=True):
    bm = bmesh.new()
    rows = [[bm.verts.new((x, y, zfun(x, y))) for x in xs] for y in ys]
    for j in range(len(ys) - 1):
        for i in range(len(xs) - 1):
            bm.faces.new((rows[j][i], rows[j][i + 1], rows[j + 1][i + 1], rows[j + 1][i]))
    return bm_to_mesh(bm, name, mat, smooth)


def rock_blob_mesh(name, mat, sub=3, rough=0.35, seed=1.0, squash=(1, 1, 1)):
    bm = bmesh.new()
    bmesh.ops.create_icosphere(bm, subdivisions=sub, radius=1.0)
    for v in bm.verts:
        p = v.co.copy()
        n = noise.fractal(p * 1.3 + Vector((seed, seed * 0.7, seed * 1.3)), 0.6, 2.0, 5)
        k = 1.0 + rough * n
        v.co = Vector((p.x * k * squash[0], p.y * k * squash[1], p.z * k * squash[2]))
    return bm_to_mesh(bm, name, mat, True)


# --------------------------------------------------------------------------- keyframe helpers
def set_hide_keys(obj, trans):
    ev = {int(f): h for f, h in trans}
    for f in sorted(ev):
        obj.hide_render = ev[f]
        obj.keyframe_insert("hide_render", frame=f)


def vis_window(obj, windows):
    ev = {0: not any(a <= 0 for a, b in windows)}
    for a, b in windows:
        if a > 0:
            ev[a] = False
        if b is not None:
            ev[b] = True
    set_hide_keys(obj, sorted(ev.items()))


def pose(obj, loc, rot, sc, f):
    obj.location, obj.rotation_euler, obj.scale = loc, rot, sc
    obj.keyframe_insert("location", frame=f)
    obj.keyframe_insert("rotation_euler", frame=f)
    obj.keyframe_insert("scale", frame=f)


def sched(obj, fin_loc, f_reveal, f_land, fin_rot=(0, 0, 0), style="drop", drop_h=14.0, hook=True, jitter=1.6):
    """Hidden until f_reveal, then drops (or pops) into place; visible fully built during the segment-1 hook."""
    fin_loc = Vector(fin_loc)
    fin_scale = tuple(obj.scale)
    if style == "drop":
        st_loc = fin_loc + Vector((RND.uniform(-jitter, jitter), RND.uniform(-jitter, jitter),
                                   drop_h + RND.uniform(0, 4)))
        st_rot = (fin_rot[0] + RND.uniform(-0.3, 0.3), fin_rot[1] + RND.uniform(-0.3, 0.3),
                  fin_rot[2] + RND.uniform(-0.6, 0.6))
        st_scale = fin_scale
    elif style == "seat":
        st_loc, st_rot, st_scale = fin_loc + Vector((0,0,-0.32)), fin_rot, (1,1,0.18)
    else:
        st_loc, st_rot = fin_loc, fin_rot
        st_scale = tuple(s * 0.01 for s in fin_scale)
    f_land = max(f_land, f_reveal + 3)
    trans = []
    if hook:
        pose(obj, fin_loc, fin_rot, fin_scale, 0)
        trans.append((0, False))
        pose(obj, fin_loc, fin_rot, fin_scale, HOOK_END)
        pose(obj, st_loc, st_rot, st_scale, HOOK_END + 1)
        trans.append((HOOK_END + 1, True))
    else:
        pose(obj, st_loc, st_rot, st_scale, 0)
        trans.append((0, True))
    if f_reveal > HOOK_END + 1 or not hook:
        pose(obj, st_loc, st_rot, st_scale, f_reveal)
    trans.append((f_reveal, False))
    if style == "pop":
        pose(obj, fin_loc, fin_rot, tuple(s * 1.18 for s in fin_scale), f_land)
        pose(obj, fin_loc, fin_rot, fin_scale, f_land + 4)
    else:
        pose(obj, fin_loc, fin_rot, fin_scale, f_land)
    set_hide_keys(obj, trans)
    obj.location, obj.rotation_euler, obj.scale = fin_loc, fin_rot, fin_scale


def spread(n, t0, t1):
    return [t0] if n <= 1 else [lerp(t0, t1, i / (n - 1)) for i in range(n)]


# --------------------------------------------------------------------------- world, lights, mist
# Clear Himalayan daylight: low mist, readable stone. Segments 1 and 9 are overcast, not dark.
LOOKS = {
    1: dict(sun=(-0.4, 0.6, 0.50), e=2.6, c=(0.85, 0.9, 1.0), world=0.8, top=(0.18, 0.26, 0.40), hor=(0.42, 0.48, 0.55), mist=0.0010, low=0.0030, lamp=0),
    2: dict(sun=(0.6, -0.5, 0.55), e=5.0, c=(1.0, 0.86, 0.69), world=1.0, top=(0.10, 0.24, 0.55), hor=(0.55, 0.68, 0.85), mist=0.0008, low=0.0025, lamp=0),
    3: dict(sun=(0.3, -0.6, 0.50), e=3.4, c=(0.9, 0.93, 1.0), world=1.0, top=(0.14, 0.26, 0.50), hor=(0.60, 0.70, 0.82), mist=0.0014, low=0.0035, lamp=0),
    4: dict(sun=(-0.6, -0.4, 0.50), e=5.2, c=(1.0, 0.83, 0.64), world=1.0, top=(0.10, 0.24, 0.55), hor=(0.55, 0.68, 0.85), mist=0.0008, low=0.0025, lamp=0),
    5: dict(sun=(0.55, -0.55, 0.50), e=5.2, c=(1.0, 0.83, 0.64), world=1.0, top=(0.10, 0.24, 0.55), hor=(0.55, 0.68, 0.85), mist=0.0008, low=0.0025, lamp=0),
    6: dict(sun=(0.55, -0.55, 0.50), e=5.2, c=(1.0, 0.83, 0.64), world=1.0, top=(0.10, 0.24, 0.55), hor=(0.55, 0.68, 0.85), mist=0.0008, low=0.0025, lamp=300),
    7: dict(sun=(0.4, -0.7, 0.40), e=3.6, c=(0.8, 0.88, 1.0), world=1.0, top=(0.12, 0.24, 0.5), hor=(0.58, 0.68, 0.8), mist=0.0014, low=0.0035, lamp=600),
    8: dict(sun=(0.9, 0.1, 0.35), e=3.2, c=(0.8, 0.9, 1.0), world=1.0, top=(0.10, 0.22, 0.48), hor=(0.55, 0.66, 0.8), mist=0.0012, low=0.0030, lamp=0),
    9: dict(sun=(-0.3, 0.7, 0.45), e=1.8, c=(0.7, 0.76, 0.9), world=0.7, top=(0.12, 0.16, 0.24), hor=(0.30, 0.34, 0.40), mist=0.0020, low=0.0045, lamp=0),
    10: dict(sun=(0.5, -0.6, 0.35), e=5.5, c=(1.0, 0.82, 0.62), world=0.95, top=(0.10, 0.22, 0.50), hor=(0.70, 0.55, 0.42), mist=0.0010, low=0.0028, lamp=400),
}


def make_light(name, kind, energy, color=(1, 1, 1), loc=(0, 0, 0)):
    ld = bpy.data.lights.new(name, kind)
    ld.energy, ld.color = energy, color
    try_set(ld, "shadow_maximum_resolution", 0.025 if kind == "SUN" else 0.06)
    o = bpy.data.objects.new(name, ld)
    o.location = loc
    return link_obj(o)


def aim_euler(direction_from, prev=None):
    d = -Vector(direction_from).normalized()
    e = d.to_track_quat("-Z", "Y").to_euler()
    if prev is not None:
        e.make_compatible(prev)
    return e


def setup_world_and_lights():
    sc = S["scene"]
    w = bpy.data.worlds.new("KedarWorld")
    sc.world = w
    w.use_nodes = True
    nt = w.node_tree
    bg = nt.nodes["Background"]
    tc = nn(nt, "ShaderNodeTexCoord")
    sep = nn(nt, "ShaderNodeSeparateXYZ")
    ramp = nn(nt, "ShaderNodeValToRGB")
    lk(nt, tc.outputs["Generated"], sep.inputs["Vector"])
    lk(nt, sep.outputs["Z"], ramp.inputs["Fac"])
    ramp.color_ramp.elements[0].position = 0.0
    ramp.color_ramp.elements[1].position = 0.75
    lk(nt, ramp.outputs["Color"], bg.inputs["Color"])
    clouds = nn(nt, "ShaderNodeTexNoise")
    clouds.inputs["Scale"].default_value = 4.3
    clouds.inputs["Detail"].default_value = 4.0
    lk(nt, tc.outputs["Normal"], clouds.inputs["Vector"])
    cloud_palette = nn(nt, "ShaderNodeValToRGB")
    cloud_palette.color_ramp.elements[0].position = 0.24
    cloud_palette.color_ramp.elements[0].color = rgba((0.06, 0.095, 0.15))
    cloud_palette.color_ramp.elements[1].position = 0.74
    cloud_palette.color_ramp.elements[1].color = rgba((0.54, 0.62, 0.71))
    lk(nt, clouds.outputs[0], cloud_palette.inputs[0])
    sky = nn(nt, "ShaderNodeMixRGB")
    lk(nt, ramp.outputs[0], sky.inputs[1])
    lk(nt, cloud_palette.outputs[0], sky.inputs[2])
    lk(nt, sky.outputs[0], bg.inputs["Color"])
    for sid, segment in SEGS.items():
        for f in (segment["scene_start_frame"], segment["scene_end_frame"]-1):
            sky.inputs[0].default_value = 0.88 if sid in (1,9) else 0
            sky.inputs[0].keyframe_insert("default_value", frame=f)
    S["bg"], S["ramp"] = bg, ramp

    sun = make_light("Sun", "SUN", 3.0, (1, 0.9, 0.8), (0, 0, 100))
    sun.data.angle = math.radians(CFG["look"]["sun_radius_degrees"])
    lamp = make_light("TempleLamp", "POINT", 0.0, (1.0, 0.7, 0.4), (0, -7.5, 5.8))
    lamp.data.shadow_soft_size = 0.8
    flash = make_light("Lightning", "SUN", 0.0, (0.75, 0.82, 1.0), (30, 40, 120))
    flash.rotation_euler = aim_euler((0.3, 0.4, 1.0))
    flash.data.angle = math.radians(4)
    try_set(flash.data, "use_shadow", False)
    S["sun"], S["lamp"], S["flash"] = sun, lamp, flash

    build_valley_haze()
    rim = make_light("Grazing plinth and basalt fill", "AREA", CFG["look"]["iron_light_watts"],
                     (0.83, 0.9, 1.0), (-5.5, -10.5, 8.0))
    rim.data.shape, rim.data.size = "DISK", 4.5
    for segment in (4, 6):
        start, end = SEGS[segment]["scene_start_frame"], SEGS[segment]["scene_end_frame"]
        if segment == 6:
            rim.location = (-5.5, -24.5, 8.0)
        rim.rotation_euler = (Vector((0, rim.location.y + 3, 2)) - rim.location).to_track_quat("-Z", "Y").to_euler()
        rim.keyframe_insert("location", frame=start)
        rim.keyframe_insert("rotation_euler", frame=start)
        for frame, power in ((start-1, 0), (start, CFG["look"]["iron_light_watts"]), (end-1, CFG["look"]["iron_light_watts"]), (end, 0)):
            rim.data.energy = power
            rim.data.keyframe_insert("energy", frame=frame)


def build_valley_haze():
    """A height-faded scatter layer above the valley floor."""
    material, volume = mat_volume("Valley aerosol", 0, (.68, .76, .84))
    volume.inputs["Anisotropy"].default_value = .28
    graph = material.node_tree
    coord = nn(graph, "ShaderNodeTexCoord")
    axes = nn(graph, "ShaderNodeSeparateXYZ")
    lk(graph, coord.outputs["Generated"], axes.inputs["Vector"])
    height = nn(graph, "ShaderNodeMapRange")
    height.inputs["From Min"].default_value = .08
    height.inputs["From Max"].default_value = .65
    height.inputs["To Min"].default_value = CFG["look"]["valley_volume"]
    height.inputs["To Max"].default_value = 0
    height.interpolation_type = "SMOOTHSTEP"
    lk(graph, axes.outputs["Z"], height.inputs["Value"])
    lk(graph, height.outputs["Result"], volume.inputs["Density"])
    layer = block_mesh(980, 980, 190, material, 0)
    new_obj("Height-faded valley haze", layer, (0, 240, 66))


def setup_compositor():
    sc = S["scene"]
    sc.view_layers[0].use_pass_mist = True
    sc.world.mist_settings.start = 65
    sc.world.mist_settings.depth = 510
    sc.world.mist_settings.falloff = "LINEAR"
    graph = bpy.data.node_groups.new("Atmosphere and diya bloom", "CompositorNodeTree")
    sc.compositing_node_group = graph
    graph.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")
    output = graph.nodes.new("NodeGroupOutput")
    layers = graph.nodes.new("CompositorNodeRLayers")
    density = nn(graph, "ShaderNodeMath", operation="MULTIPLY")
    for sid,seg in SEGS.items():
        for f in (seg["scene_start_frame"],seg["scene_end_frame"]-1):
            density.inputs[1].default_value = CFG["look"]["storm_haze" if sid in (1, 9) else "distance_haze"]
            density.inputs[1].keyframe_insert("default_value",frame=f)
    lk(graph, layers.outputs["Mist"], density.inputs[0])
    haze = nn(graph, "ShaderNodeMixRGB")
    haze.inputs[2].default_value = (0.50,0.63,0.78,1.0)
    lk(graph, density.outputs[0], haze.inputs[0])
    lk(graph, layers.outputs["Image"], haze.inputs[1])
    bloom = nn(graph, "CompositorNodeGlare")
    bloom.inputs["Type"].default_value = "Fog Glow"
    bloom.inputs["Quality"].default_value = "High"
    bloom.inputs["Threshold"].default_value = 2.4
    bloom.inputs["Strength"].default_value = 0.16
    lk(graph, haze.outputs[0], bloom.inputs["Image"])
    lk(graph, bloom.outputs["Image"], output.inputs["Image"])


def apply_looks():
    prev = None
    sun, lamp, bg, ramp = S["sun"], S["lamp"], S["bg"], S["ramp"]
    for sid in sorted(SEGS):
        L = LOOKS[sid]
        f0, f1 = SEGS[sid]["scene_start_frame"], SEGS[sid]["scene_end_frame"] - 1
        e = aim_euler(L["sun"], prev)
        prev = e
        for f in (f0, fr(seg_t1(10)-5) if sid == 10 else f1, f1):
            if sid == 10 and f == f1:
                L = dict(L, e=.75, c=(.63,.59,.83), world=.46, lamp=720,
                         hor=(.045,.047,.16), top=(.009,.014,.045))
                e = aim_euler((-.38,.58,.13),prev)
            sun.rotation_euler = e
            sun.keyframe_insert("rotation_euler", frame=f)
            sun.data.energy, sun.data.color = L["e"], L["c"]
            sun.data.keyframe_insert("energy", frame=f)
            sun.data.keyframe_insert("color", frame=f)
            lamp.data.energy = float(L["lamp"])
            lamp.data.keyframe_insert("energy", frame=f)
            bg.inputs["Strength"].default_value = L["world"]
            bg.inputs["Strength"].keyframe_insert("default_value", frame=f)
            ramp.color_ramp.elements[0].color = rgba(L["hor"])
            ramp.color_ramp.elements[1].color = rgba(L["top"])
            ramp.color_ramp.elements[0].keyframe_insert("color", frame=f)
            ramp.color_ramp.elements[1].keyframe_insert("color", frame=f)


def build_twilight():
    end = SEGS[10]["scene_end_frame"]-1
    onset = fr(seg_t1(10)-5)
    phrase = fr(cue(10,"यही",.90))
    fy = MANDAPA["fy"]

    ramp = S["ramp"].color_ramp
    ramp.interpolation = "EASE"
    top = ramp.elements[1]
    top.keyframe_insert("position",frame=onset)
    top.position = 1.0
    top.keyframe_insert("position",frame=phrase)
    # Reach the twilight palette as the crescent appears.
    for stop,color in zip(ramp.elements,((.045,.047,.16),(.009,.014,.045))):
        stop.color = rgba(color)
        stop.keyframe_insert("color",frame=phrase)

    def fade(socket, first, last, value):
        for frame, amount in ((first,0.),(last,value)):
            socket.default_value = amount
            socket.keyframe_insert("default_value",frame=frame)

    for name,pos,target,color,watts,size in (
            ("Twilight sky fill",(-15,-21,33),(0,-4,9),(.47,.62,1),26100,28),
            ("Warm dusk rake",(24,-32,20),(0,-6,10),(1,.68,.42),32400,12)):
        light = make_light(name,"AREA",0,color,pos)
        light.data.shape="DISK"
        light.data.size=size
        light.rotation_euler=(Vector(target)-Vector(pos)).to_track_quat("-Z","Y").to_euler()
        for frame,energy in ((onset,0),(phrase,watts),(end,watts)):
            light.data.energy=energy
            light.data.keyframe_insert("energy",frame=frame)
        vis_window(light,[(onset,None)])

    # Broad, cross-valley moonlight grazes the high snow faces on both sides.
    # Keep its receivers on the terrain to preserve the temple's warm dusk lighting.
    ridge_receivers = bpy.data.collections.new("Moonlit valley terrain")
    ridge_receivers.objects.link(bpy.data.objects["Terrain"])
    moon_rim = make_light("Silver-blue Himalayan rim","SUN",0,(.49,.67,1))
    moon_rim.rotation_euler = aim_euler((-.72,-.38,.43))
    moon_rim.data.angle = math.radians(11)
    moon_rim.light_linking.receiver_collection = ridge_receivers
    for frame,energy in ((onset,0),(phrase,.98),(end,.98)):
        moon_rim.data.energy=energy
        moon_rim.data.keyframe_insert("energy",frame=frame)
    vis_window(moon_rim,[(onset,None)])

    def warm_light(name, pos, watts, radius):
        light = make_light(name,"POINT",0,(1,.39,.085),pos)
        light.data.shadow_soft_size = radius
        start = fr(seg_t1(10)-8)
        for frame,energy in ((start,0),(phrase,watts),(end,watts)):
            light.data.energy = energy
            light.data.keyframe_insert("energy",frame=frame)
        vis_window(light,[(start,None)])

    for side in (-1,1):
        warm_light("Canopy amber", (side*3,-3,23.23), 520, .48)
        warm_light("Gable amber", (side*3.3,fy-.63,8.45), 280, .46)
    warm_light("Doorway amber",(0,fy+.4,5.65),215,.55)

    def stroke(name, points, radius, mat):
        data = bpy.data.curves.new(name,"CURVE")
        data.dimensions = "3D"
        data.bevel_depth, data.bevel_resolution = radius,3
        spline = data.splines.new("POLY")
        spline.points.add(len(points)-1)
        for point, (xyz, width) in zip(spline.points,points):
            point.co, point.radius = (*xyz,1),width
        data.materials.append(mat)
        return new_obj(name,data)

    start = fr(seg_t1(10)-8)
    for radius,depth,color,width in ((1.16,.24,(.44,.035,.012),.078),
                                     (1.06,.23,(1,.43,.075),.032)):
        mat,nt,b = mat_new("Recessed arch enamel")
        b.inputs["Base Color"].default_value = rgba(color)
        b.inputs["Emission Color"].default_value = rgba(color)
        fade(b.inputs["Emission Strength"],start,phrase,1.35)
        y = fy+depth
        line = [((-radius,y,3.04),1)]
        for k in range(41):
            a = math.pi*(1-k/40)
            line.append(((radius*math.cos(a),y,5.51+radius*.86*math.sin(a)),1))
        line.append(((radius,y,3.04),1))
        vis_window(stroke("Sanctum arch",line,width,mat),[(start,None)])

    # A distant crescent over the north ridge, aligned with the finale camera.
    moon, _, shader = mat_new("Twilight silver moon")
    silver = rgba((.84, .91, 1.0))
    shader.inputs["Base Color"].default_value = silver
    shader.inputs["Emission Color"].default_value = silver
    shader.inputs["Emission Strength"].default_value = 1.5
    fade(shader.inputs["Alpha"], onset, phrase, 1)
    points = []
    for k in range(51):
        u = k / 50
        angle = math.radians(164 + 160*u)
        points.append(((-70 + 20*math.cos(angle), 865, 847 + 21*math.sin(angle)),
                       .015 + math.sin(math.pi*u)**.8))
    crescent = stroke("Chandra crescent", points, 3.0, moon)
    vis_window(crescent, [(onset, None)])

    # Noise density fades to zero at the mist bank's boundary.
    fog,nt,b = mat_new("Drifting courtyard vapour")
    nt.nodes.remove(b)
    out = next(n for n in nt.nodes if n.type=="OUTPUT_MATERIAL")
    vol = nn(nt,"ShaderNodeVolumeScatter")
    vol.inputs["Color"].default_value = rgba((.68,.56,.58))
    tc = nn(nt,"ShaderNodeTexCoord")
    n = nn(nt,"ShaderNodeTexNoise")
    n.inputs["Scale"].default_value = 5
    lk(nt,tc.outputs["Generated"],n.inputs["Vector"])
    distance = nn(nt,"ShaderNodeVectorMath",operation="DISTANCE")
    lk(nt,tc.outputs["Generated"],distance.inputs[0])
    distance.inputs[1].default_value = (.5,.5,.5)
    fall = nn(nt,"ShaderNodeMapRange")
    fall.inputs["From Max"].default_value=.5
    fall.inputs["To Min"].default_value=1
    fall.inputs["To Max"].default_value=0
    lk(nt,distance.outputs["Value"],fall.inputs["Value"])
    mask = nn(nt,"ShaderNodeMath",operation="MULTIPLY")
    lk(nt,n.outputs["Fac"],mask.inputs[0])
    lk(nt,fall.outputs[0],mask.inputs[1])
    density = nn(nt,"ShaderNodeMath",operation="MULTIPLY")
    lk(nt,mask.outputs[0],density.inputs[0])
    fade(density.inputs[1],onset,phrase,.13)
    lk(nt,density.outputs[0],vol.inputs["Density"])
    lk(nt,vol.outputs[0],out.inputs["Volume"])
    bm = bmesh.new()
    add_sph(bm,(0,0,0),(17,6,1.25),sub=2)
    fog_obj = new_obj("Plinth mist",bm_to_mesh(bm,"Ground mist",fog,True),(-6,-16,1.1))
    fog_obj.keyframe_insert("location",frame=onset)
    fog_obj.location.x += 8
    fog_obj.keyframe_insert("location",frame=end)
    vis_window(fog_obj,[(onset,None)])


def lightning(times_s):
    fl = S["flash"]
    fl.data.energy = 0.0
    fl.data.keyframe_insert("energy", frame=0)
    rng = random.Random(1901)
    for t in sorted(times_s):
        f = fr(t)
        for off, val in ((-1, 0.0), (0, 22.0), (1, 4.0), (2, 16.0), (4, 0.0)):
            fl.data.energy = val
            fl.data.keyframe_insert("energy", frame=max(0, f + off))
        onset = f / FPS + rng.uniform(0.16, 0.39)
        add_event("thunder", onset, gain=rng.uniform(.60, .74),
                  pitch=rng.uniform(.94, 1.05), t1=onset + rng.uniform(2.5, 3.2))


# --------------------------------------------------------------------------- terrain, snow, rocks, lake
def build_terrain():
    n, half, p = CFG["look"]["terrain_samples"], 720.0, 1.55
    xs = [math.copysign(half * abs(u) ** p, u) for u in (-1.0 + 2.0 * i / (n - 1) for i in range(n))]
    me = grid_mesh(xs, xs, ground_h, "TerrainMesh", MAT["terrain"], True)
    new_obj("Terrain", me)
    from mathutils.bvhtree import BVHTree
    S["terrain_surface"] = BVHTree.FromPolygons([v.co for v in me.vertices],
                                                [p.vertices[:] for p in me.polygons])
    me2 = me.copy()
    me2.materials.clear()
    me2.materials.append(MAT["snow"])
    snow = new_obj("SnowLayer", me2, (0, 0, -9.0))

    # Keep a conforming cover through the final winter frame, including the
    # seams of the unfinished chabutara. The second winter retains its snowfall.
    for frame,height in ((SEGS[3]["scene_start_frame"],.20),
                         (SEGS[3]["scene_end_frame"]-1,.20),
                         (SEGS[7]["scene_start_frame"],-.24),
                         (fr(seg_t0(7)+1.6),.20)):
        snow.location.z=height
        snow.keyframe_insert("location",frame=frame)
    vis_window(snow,[(SEGS[3]["scene_start_frame"],SEGS[3]["scene_end_frame"]),
                     (SEGS[7]["scene_start_frame"],SEGS[9]["scene_start_frame"])])
    bm = bmesh.new()
    add_cone(bm, (0, 0, 0), 39.0, 39.0, 0.35, 64)
    S["lake"] = new_obj("GlacierLake", bm_to_mesh(bm, "LakeMesh", MAT["lake"], True),
                        (LAKE[0], LAKE[1], _LAKE_Z[0] + 1.3))


def terrain_surface_z(x,y):
    hit,_,_,_ = S["terrain_surface"].ray_cast((x,y,900),(0,0,-1))
    return hit.z if hit is not None else ground_h(x,y)


def dress_river(path,banks,stream):
    from mathutils.bvhtree import BVHTree
    rng = random.Random(731)
    riverbed = MAT["river"].copy()  # Keep the cairn's later snow animation local.
    MAT["channel_stone"] = riverbed
    nt = riverbed.node_tree
    shader = next(node for node in nt.nodes if node.type=="BSDF_PRINCIPLED")
    pigment = shader.inputs["Base Color"]
    charcoal = nn(nt,"ShaderNodeMixRGB",blend_type="MULTIPLY")
    charcoal.inputs[0].default_value=1
    charcoal.inputs[2].default_value=rgba((.28,.30,.32))
    lk(nt,pigment.links[0].from_socket,charcoal.inputs[1])
    lk(nt,charcoal.outputs[0],pigment)
    # Snow settles on upward-facing surfaces. Local noise breaks up the snowline.
    normal = nn(nt,"ShaderNodeSeparateXYZ")
    lk(nt,nn(nt,"ShaderNodeNewGeometry").outputs["Normal"],normal.inputs[0])
    grain = nn(nt,"ShaderNodeTexNoise")
    grain.inputs["Scale"].default_value=5.5
    lk(nt,nn(nt,"ShaderNodeTexCoord").outputs["Object"],grain.inputs["Vector"])
    rim = nn(nt,"ShaderNodeMath",operation="MULTIPLY_ADD")
    lk(nt,grain.outputs["Fac"],rim.inputs[0])
    rim.inputs[1].default_value=.38
    lk(nt,normal.outputs["Z"],rim.inputs[2])
    cap = nn(nt,"ShaderNodeMapRange")
    cap.label="Winter cap coverage"
    cap.inputs["From Min"].default_value=.48
    cap.inputs["From Max"].default_value=.71
    lk(nt,rim.outputs[0],cap.inputs["Value"])
    for sid,seg in SEGS.items():
        for frame in (seg["scene_start_frame"],seg["scene_end_frame"]-1):
            cap.inputs["To Max"].default_value=float(sid in (3,7,8))
            cap.inputs["To Max"].keyframe_insert("default_value",frame=frame)
    snow = nn(nt,"ShaderNodeBsdfPrincipled")
    snow.inputs["Base Color"].default_value=rgba((.84,.89,.96))
    snow.inputs["Roughness"].default_value=.89
    crust = nn(nt,"ShaderNodeMixShader")
    lk(nt,cap.outputs[0],crust.inputs[0])
    lk(nt,shader.outputs[0],crust.inputs[1])
    lk(nt,snow.outputs[0],crust.inputs[2])
    output = next(n for n in nt.nodes if n.type=="OUTPUT_MATERIAL")
    lk(nt,crust.outputs[0],output.inputs["Surface"])
    variants = [rock_blob_mesh(f"Channel stone {i}",riverbed,2,.32,i+6,(1,.78,.68))
                for i in range(6)]
    surface = BVHTree.FromPolygons([v.co for v in stream.data.vertices],
                                   [p.vertices[:] for p in stream.data.polygons])
    wakes = bmesh.new()
    weights = wakes.verts.layers.float.new("Foam coverage")
    for i,(a,b) in enumerate(zip(path,path[1:])):
        start,end = Vector(a),Vector(b)
        tangent = (end-start).normalized()
        normal = Vector((-tangent.y,tangent.x))
        for side in (0,1):
            edge = Vector(banks[i][side*2:side*2+2])
            next_edge = Vector(banks[i+1][side*2:side*2+2])
            length = (next_edge-edge).length
            # Irregular clusters alternate with pockets of exposed bank.
            count = max(1,round(length*rng.uniform(.35,1.15)))
            for j in range(count):
                xy = edge.lerp(next_edge,(j+rng.random())/count)
                xy += normal*rng.uniform(-.48,.48)
                r = rng.uniform(.35,1.04)
                new_obj(uid("Bank boulder"),rng.choice(variants),
                        (*xy,terrain_surface_z(*xy)+r*.24),(0,rng.uniform(-.3,.3),rng.random()*math.tau),
                        (r,r*rng.uniform(.75,1.25),r))
        if rng.random()>.45:
            continue
        center = start.lerp(end,rng.uniform(.18,.82))+normal*(rng.uniform(-.85,.85))
        hit = surface.ray_cast((*center,900),(0,0,-1))[0]
        if hit is None:
            continue
        r = rng.uniform(.43,.92)
        new_obj(uid("Channel boulder"),rng.choice(variants),(*center,hit.z+.06),
                (0,.12,rng.random()*math.tau),(r,r,r*rng.uniform(.85,1.15)))
        # Two broken foam collars wrap upstream and trail out along the current.
        for sign in (-1,1):
            previous = None
            reach = rng.uniform(.8,1.8)
            for j in range(25):
                u = j/24
                angle = -.15+u*2.53
                arc = center + tangent*(r*.91*math.cos(angle)-reach*u**3)
                arc += sign*normal*(r*.97+.07*math.sin(9*u+i))*math.sin(angle)
                thickness = (.045+.085*math.sin(math.pi*u))*(1-.7*u)
                row = []
                for band in (-1,0,1):
                    xy = arc+sign*normal*band*thickness+tangent*band*thickness*(1-u)
                    point = surface.ray_cast((*xy,900),(0,0,-1))[0]
                    if point is None:
                        break
                    vert = wakes.verts.new((*xy,point.z+.016))
                    vert[weights] = math.sin(math.pi*u)**.45 if band==0 else 0
                    row.append(vert)
                if previous and len(row)==3:
                    for k in (0,1):
                        wakes.faces.new((previous[k],row[k],row[k+1],previous[k+1]))
                previous = row if len(row)==3 else None
    foam,nt,shader = mat_new("Aerated rock wakes")
    MAT["channel_wake"] = foam
    shader.inputs["Base Color"].default_value=rgba((.86,.93,.92))
    shader.inputs["Roughness"].default_value=.62
    coords=nn(nt,"ShaderNodeTexCoord")
    flecks=nn(nt,"ShaderNodeTexNoise",noise_dimensions="4D")
    flecks.inputs["Scale"].default_value=6
    lk(nt,coords.outputs["Object"],flecks.inputs["Vector"])
    for frame in (0,TL["total_frames"]):
        flecks.inputs["W"].default_value=frame/FPS*1.8
        flecks.inputs["W"].keyframe_insert("default_value",frame=frame)
    attr=nn(nt,"ShaderNodeAttribute")
    attr.attribute_name="Foam coverage"
    opacity=nn(nt,"ShaderNodeMath",operation="MULTIPLY")
    lk(nt,attr.outputs["Fac"],opacity.inputs[0])
    lk(nt,flecks.outputs["Fac"],opacity.inputs[1])
    lk(nt,opacity.outputs[0],shader.inputs["Alpha"])
    obj=new_obj("Rock-bound eddies",bm_to_mesh(wakes,"Broken foam collars",foam,False))
    vis_window(obj,[(SEGS[2]["scene_start_frame"],SEGS[3]["scene_start_frame"]),
                    (SEGS[4]["scene_start_frame"],SEGS[7]["scene_start_frame"]),
                    (SEGS[9]["scene_start_frame"],None)])


def build_mandakini():
    """The single perennial channel, ordered from downstream to upstream."""
    control = [(-52,-195),(-49,-161),(-51,-130),(-50,-93),(-52,-54),
            (-60,-23),(-63,-3),(-61,19),(-58,48),(-51,83),(-55,121),(-64,155),
            (-61,190),(-55,225),(-47,260),(-42,265)]
    bm = bmesh.new()
    path = []
    for i in range(len(control) - 1):
        p0 = control[max(0, i - 1)]
        p1, p2 = control[i], control[i + 1]
        p3 = control[min(len(control) - 1, i + 2)]
        for j in range(10):
            u = j / 10.0
            u2, u3 = u*u, u*u*u
            def cr(k):
                return 0.5 * ((2*p1[k]) + (-p0[k]+p2[k])*u +
                              (2*p0[k]-5*p1[k]+4*p2[k]-p3[k])*u2 +
                              (-p0[k]+3*p1[k]-3*p2[k]+p3[k])*u3)
            x, y = cr(0), cr(1)
            path.append((x,y))
    path.append(control[-1])
    left, right = [], []
    uv = bm.loops.layers.uv.new("River metres")
    distances = [0.]
    for a,b in zip(path,path[1:]):
        distances.append(distances[-1]+math.dist(a,b))
    for i, (x, y) in enumerate(path):
        dx = path[min(i + 1, len(path)-1)][0] - path[max(0, i-1)][0]
        dy = path[min(i + 1, len(path)-1)][1] - path[max(0, i-1)][1]
        mag = max(0.001, math.hypot(dx, dy))
        nx, ny = -dy / mag, dx / mag
        width = 2.7*(1+.18*math.sin(i*1.7))
        for side, target in ((-1, left), (1, right)):
            xx, yy = x + nx * width * side, y + ny * width * side
            target.append(bm.verts.new((xx,yy,terrain_surface_z(xx,yy)+.36)))
    banks = [(v.co.x,v.co.y,w.co.x,w.co.y) for v,w in zip(left,right)]
    for i in range(len(path)-1):
        face = bm.faces.new((right[i],left[i],left[i+1],right[i+1]))
        for loop,(u,j) in zip(face.loops,((0,i),(4,i),(4,i+1),(0,i+1))):
            loop[uv].uv = (u,distances[j])
    stream = new_obj("Mandakini",bm_to_mesh(bm,"Mandakini channel",MAT["stream"],True))
    # The flood reconstruction is fully brown in Segment 1. Hold the blue
    # perennial channel below visibility through the hook, then restore it for
    # Segment 2's river-stone origin shot.
    seg2_start = SEGS[2]["scene_start_frame"]
    vis_window(stream,[(seg2_start,None)])
    # Retain the actual ribbon edges so foundations clear every bend.
    S["river_quads"] = list(zip(banks,banks[1:]))
    dress_start = len(bpy.data.objects)
    dress_river(path,banks,stream)
    for obj in list(bpy.data.objects)[dress_start:]:
        if obj.name.startswith(("Bank boulder", "Channel boulder")):
            vis_window(obj,[(seg2_start,None)])


def build_meadow_and_stream():
    build_mandakini()


    # Shared low-poly blade and flower meshes keep the 350+ instances inexpensive.
    blade_mesh = block_mesh(0.12, 0.18, 0.75, MAT["grass"], 0.025)
    blade2_mesh = block_mesh(0.10, 0.15, 0.58, MAT["grass_light"], 0.02)
    white_mesh = rock_blob_mesh("WhiteFlowerMesh", MAT["flower_white"], 1, 0.02, 2.4, (0.16,0.16,0.08))
    yellow_mesh = rock_blob_mesh("YellowFlowerMesh", MAT["flower_yellow"], 1, 0.02, 4.1, (0.17,0.17,0.08))
    for i in range(420):
        x, y = RND.uniform(-118, 118), RND.uniform(-138, 138)
        if math.hypot(x, y + 7.0) < 19 or (abs(x) < 5 and -20 < y < 12):
            continue
        z = ground_h(x, y) + 0.18
        for j, mesh in enumerate((blade_mesh, blade2_mesh)):
            o = new_obj(uid("grass"), mesh, (x + RND.uniform(-0.35,0.35), y, z),
                        (RND.uniform(-0.12,0.12), RND.uniform(-0.12,0.12), RND.random()*math.tau))
            sc = RND.uniform(0.55, 1.25)
            o.scale = (sc, sc, sc)
            no_shadow(o)
            if abs(x)<18 and abs(y+3.2)<20:
                set_hide_keys(o,[(0,False),(SEGS[3]["scene_start_frame"],True),
                                 (SEGS[3]["scene_end_frame"],False)])
        if i % 5 == 0:
            fl = new_obj(uid("wildflower"), white_mesh if i % 2 else yellow_mesh,
                         (x + 0.3, y + 0.25, z + 0.32), scale=(0.9,0.9,0.9))
            no_shadow(fl)


def scatter_rocks():
    variants = [rock_blob_mesh(f"RockV{i}", MAT["rock"], sub=2, rough=0.4, seed=3.1 * (i + 1),
                               squash=(1.0, 0.9, 0.7)) for i in range(4)]
    S["rock_variants"] = variants
    for _ in range(110):
        a, r = RND.uniform(0, math.tau), RND.uniform(40, 150)
        x, y = r * math.cos(a), r * math.sin(a)
        if abs(x) < 20 and y > 20:
            continue
        if abs(x) < 6 and y < -10:                       # keep the approach path clear
            continue
        s = RND.uniform(0.5, 2.6)
        new_obj(uid("scatter"), RND.choice(variants), (x, y, ground_h(x, y) + 0.25 * s),
                (RND.uniform(0, 1), RND.uniform(0, 1), RND.uniform(0, 6.28)), (s, s * RND.uniform(0.8, 1.2), s * 0.8))


def build_cone_rock():
    h = 5.6
    bm = bmesh.new()
    bmesh.ops.create_cone(bm, cap_ends=True, segments=48, radius1=4.4, radius2=0.03, depth=h)
    cap = max(bm.faces, key=lambda face: face.calc_center_median().z)
    rim = list(cap.verts)
    previous = rim
    bm.faces.remove(cap)
    for angle in (math.pi/6, math.pi/3):
        ring = [bm.verts.new((v.co.x*math.cos(angle), v.co.y*math.cos(angle),
                              h/2 + .03*math.sin(angle))) for v in rim]
        for i in range(len(ring)):
            bm.faces.new((previous[i-1], previous[i], ring[i], ring[i-1]))
        previous = ring
    tip = bm.verts.new((0, 0, h/2 + .03))
    for i in range(len(previous)):
        bm.faces.new((previous[i-1], previous[i], tip))
    bmesh.ops.subdivide_edges(bm, edges=bm.edges[:], cuts=5, use_grid_fill=True)
    for v in bm.verts:
        v.co.z += 2.4
        z = clamp((v.co.z + 0.4) / h, 0.0, 1.0)
        taper = max(0.0, 1.0 - z ** 1.6)
        ang = math.atan2(v.co.y, v.co.x)
        n = noise.fractal(v.co * 0.55 + Vector((3.3, 1.1, 0.4)), 0.6, 2.0, 5)
        rad = Vector((v.co.x, v.co.y, 0.0))
        if rad.length > 1e-4:
            v.co += rad.normalized() * ((n * 0.55 + 0.25 * math.sin(5 * ang + v.co.z)) * taper)
        v.co.z += n * 0.2 * taper
    stone = mat_rock("SacredBlackShila", dark=(.015,.015,.018), light=(.055,.055,.062),
                     scale=2.6, rough_lo=.52, rough_hi=.74, wet=.12)
    nt = stone.node_tree
    shader = next(n for n in nt.nodes if n.type=="BSDF_PRINCIPLED")
    geo = nn(nt,"ShaderNodeNewGeometry")
    coords = nn(nt,"ShaderNodeTexCoord")
    z = nn(nt,"ShaderNodeSeparateXYZ")
    slope = nn(nt,"ShaderNodeSeparateXYZ")
    lk(nt,coords.outputs["Generated"],z.inputs[0])
    lk(nt,geo.outputs["Normal"],slope.inputs[0])
    speckle = nn(nt,"ShaderNodeTexNoise")
    speckle.inputs["Scale"].default_value = 7.5
    lk(nt,coords.outputs["Object"],speckle.inputs[0])
    ridge = nn(nt,"ShaderNodeMath",operation="MULTIPLY")
    base = nn(nt,"ShaderNodeMapRange")
    base.inputs["From Min"].default_value=.12
    base.inputs["From Max"].default_value=.52
    base.inputs["To Min"].default_value=1
    base.inputs["To Max"].default_value=0
    lk(nt,z.outputs["Z"],base.inputs[0])
    lk(nt,base.outputs[0],ridge.inputs[0])
    lk(nt,slope.outputs["Z"],ridge.inputs[1])
    patches = nn(nt,"ShaderNodeMath",operation="MULTIPLY")
    lk(nt,ridge.outputs[0],patches.inputs[0])
    lk(nt,speckle.outputs["Fac"],patches.inputs[1])
    mask = nn(nt,"ShaderNodeMapRange")
    mask.inputs["From Min"].default_value=.15
    mask.inputs["From Max"].default_value=.34
    lk(nt,patches.outputs[0],mask.inputs["Value"])
    for frame,amount in ((SEGS[3]["scene_start_frame"]-1,0),(fr(cue(3,"बर्फबारी",.2)),.82),
                         (SEGS[3]["scene_end_frame"]-1,.82),(SEGS[3]["scene_end_frame"],0)):
        mask.inputs["To Max"].default_value=amount
        mask.inputs["To Max"].keyframe_insert("default_value",frame=frame)
    mix = nn(nt,"ShaderNodeMixRGB")
    lk(nt,shader.inputs["Base Color"].links[0].from_socket,mix.inputs[1])
    mix.inputs[2].default_value=rgba((.80,.85,.92))
    lk(nt,mask.outputs[0],mix.inputs[0])
    lk(nt,mix.outputs[0],shader.inputs["Base Color"])
    rock = new_obj("ConeRock", bm_to_mesh(bm, "ConeRockMesh", stone, True))
    # Keep the narrated founding-rock depiction, then clear the plinth cutaway.
    set_hide_keys(rock, [(0, False), (SEGS[4]["scene_start_frame"], True),
                         (SEGS[4]["scene_end_frame"], False)])


# --------------------------------------------------------------------------- Segment 2/3: riverstone cairn
def build_cairn():
    """Segment 2: river stones stacked in rings around the conical rock. Segment 3: scattered by the snow."""
    mat=MAT["river"]
    nt=mat.node_tree
    stone=next(n for n in nt.nodes if n.type=="BSDF_PRINCIPLED")
    color=stone.inputs["Base Color"]
    old=color.links[0].from_socket
    normal=nn(nt,"ShaderNodeSeparateXYZ")
    lk(nt,nn(nt,"ShaderNodeNewGeometry").outputs["Normal"],normal.inputs[0])
    dust=nn(nt,"ShaderNodeMath",operation="MULTIPLY")
    dust.use_clamp=True
    lk(nt,normal.outputs["Z"],dust.inputs[0])
    for t,amount in ((0,0),(seg_t0(3),0),(cue(3,"बर्फबारी",.2)+.55,.95)):
        dust.inputs[1].default_value=amount
        dust.inputs[1].keyframe_insert("default_value",frame=fr(t))
    mix=nn(nt,"ShaderNodeMixRGB")
    lk(nt,dust.outputs[0],mix.inputs[0])
    lk(nt,old,mix.inputs[1])
    mix.inputs[2].default_value=(.82,.85,.91,1)
    lk(nt,mix.outputs[0],color)
    stone.inputs["Coat Weight"].default_value=.12
    variants = [rock_blob_mesh(f"RiverV{i}", MAT["river"], sub=2, rough=0.22, seed=2.3 * (i + 1),
                               squash=(1.0, 0.85, 0.65)) for i in range(5)]
    layers = [(4.9, 15, 0.45, (0.9, 1.35)), (4.3, 11, 1.1, (0.8, 1.15)), (3.6, 8, 1.65, (0.7, 1.0))]
    items = []
    for r, n, zl, (smin, smax) in layers:
        for i in range(n):
            a = math.tau * i / n + RND.uniform(-0.12, 0.12)
            x, y = r * math.cos(a), r * math.sin(a)
            items.append((x, y, ground_h(x, y) + zl, RND.uniform(smin, smax), a))
    t0, t1 = cue(2, "नदी", 0.5), seg_t1(2) - 1.0
    t_scatter = cue(3, "बर्फबारी", 0.2) + 0.75                            # when the snow hits
    t_gone = seg_t1(3) - 0.25
    slip_cue = cue(3, "खिसक", .45)
    for (x, y, z, s, a), t in zip(items, spread(len(items), t0, t1)):
        o = new_obj(uid("river"), RND.choice(variants), (x, y, z),
                    (RND.uniform(0, 3), RND.uniform(0, 3), RND.uniform(0, 6)), (s, s * 0.85, s * 0.65))
        rot0 = tuple(o.rotation_euler)
        sched(o, (x, y, z), fr(t), fr(t + 0.45), fin_rot=rot0, hook=False, drop_h=9, jitter=0.8)
        add_event("pebble", t + 0.45, gain=0.5, pitch=RND.uniform(0.8, 1.2))
        ts = t_scatter + RND.uniform(0.0, 0.13)
        f_s = fr(ts)
        dist = RND.uniform(2.7, 5.6)
        ang = a + RND.uniform(-0.6, 0.6)
        tx, ty = x + dist * math.cos(ang), y + dist * math.sin(ang)
        tz = ground_h(tx, ty) + 0.4 * s
        # Slide over the snow, settling the upper ring down onto the terrain.
        # First creep under the snow load, then slide visibly on “खिसक”.
        main_slide = max(8, fr(slip_cue) - f_s)
        for df,u in ((0,0),(main_slide-5,.14),(main_slide+4,.41),
                     (main_slide+12,.78),(main_slide+22,1)):
            xx, yy = lerp(x,tx,u), lerp(y,ty,u)
            floor = ground_h(xx,yy) + 0.22 + 0.34*s
            o.location = (xx, yy, lerp(z,floor,min(1,2.5*u)))
            o.rotation_euler = (rot0[0]+.16*u,rot0[1]-.12*u,rot0[2]+.3*u)
            o.keyframe_insert("location",frame=f_s+df)
            o.keyframe_insert("rotation_euler",frame=f_s+df)
        add_event("pebble", (f_s + main_slide + 12) / FPS, gain=0.4, pitch=RND.uniform(0.7, 1.3))
        o.hide_render = True
        o.keyframe_insert("hide_render", frame=fr(t_gone))
        o.hide_render = False


# --------------------------------------------------------------------------- flood
def bow_contact(x):
    profile=S["bow_profile"]
    index=clamp((x+6)*4,0,len(profile)-1.001)
    k=int(index)
    return lerp(profile[k],profile[k+1],index-k)


def flood_depth(x, y, t, P):
    ax = abs(x)
    front = P["front"](t)
    # Break up the shoreline across the valley. The surge travels south.
    s = y - front + 5 * math.sin(0.095*x) + 2 * math.sin(0.17*x + 0.8)
    edge = 1 - sstep((ax - P.get("half_width", 96) - 5 * math.sin(y * .09)) / 22)
    wet = sstep((s + 3) / 12) * edge
    if P.get("extended_tail"):
        # Let the water intersect rising ground along an irregular far bank.
        bank = -307 + 18*math.sin(.024*x) + 8*math.cos(.061*x)
        wet *= sstep((y-bank)/47)
    if wet <= 0:
        return 0.0
    turbulence = noise.noise(Vector((x * 0.19, y * 0.25, t * 1.6)))
    d = P["dmax"](t) * wet * (0.86 + 0.28 * turbulence + 0.25 * math.exp(-((s-5)/8)**2))
    phase = 0.64*y + 2.9*t + .78*math.sin(x*.19)
    d *= 1 + .12*math.sin(phase) + .045*math.sin(1.9*phase+x*.08)
    if P["shadow"]:
        # Keep the diversion pocket tight around the temple mass and doorway.
        # It ends before the outer steps/plinth and Nandi, so the downstream
        # forecourt receives the same muddy surge as the flanking V arms.
        width = 4.5 + max(0, 9.5-y) * 0.18
        downstream = sstep((10.1-y)/0.6) * sstep((y+30)/14)
        temple_zone = sstep((y+19.0)/2.2)
        core_shelter = (1 - sstep((ax-width)/2.2)) * temple_zone
        shelter = 1 - downstream * core_shelter
        flank = downstream * sstep((ax-4.5)/1.5) * (1-sstep((ax-19)/3))
        d = shelter * (d + 0.85 * flank * wet * min(1, P["dmax"](t)) * (1 + 0.5*turbulence))
        # Around Nandi the surge laps just over the feet/base, keeping the
        # torso, head and horns readable while the forecourt remains flooded.
        nandi_apron = math.exp(-((x/4.2)**4) - (((y+22.5)/5.0)**4))
        d = lerp(d, min(d, 1.28), nandi_apron)
    else:
        d *= sstep((math.hypot(x * 0.9, (y + 6) * 0.65) - 11.5) / 5)
    return d



_ground_cache = {}


def flood_grid(extended_tail=False):
    if extended_tail not in _ground_cache:
        # Refine the mesh around the temple and the sheltered wake;
        # the coarser valley grid otherwise rasterizes the fade into rectangles.
        xs = sorted(set([-125 + 1.5625*i for i in range(161)] + [-24+.5*i for i in range(97)]))
        ys = sorted(set([-185 + 2*j for j in range(277)] + [-48+.5*i for i in range(193)]))
        if extended_tail:
            xs = sorted(set(xs + [side*x for side in (-1,1) for x in range(129,202,4)]))
            ys = list(range(-345,-185,4)) + ys
        _ground_cache[extended_tail] = (xs, ys, [[terrain_surface_z(x, y) for x in xs] for y in ys])
    return _ground_cache[extended_tail]


def flood_surface(x, y, t, P, ground, d, z_offset):
    # Sink dry vertices below the triangulated ground, including on cliffs.
    water_z = ground - 2.5 + d + (2.5 + z_offset) * sstep(d / 0.45)
    if P["shadow"] and d > 0:
        # Pond against the face at the rear courtyard elevation.
        # Downstream, the raised water surface follows only the two channels.
        wing = 5.85+10.8*sstep((11.4-y)/18)
        bank = math.exp(-((abs(x)-wing)/3.15)**2)
        apron = (1-sstep((abs(y-11.8)-2.1)/4.5)) * (1-sstep((abs(x)-5.6)/2.3))
        ridge = max(apron,bank*sstep((13-y)/2)*sstep((y+34)/8))
        arrival = sstep(d/.8)
        head = 3.46+.12*math.sin(2.8*t+.95*y)
        water_z = lerp(water_z,max(water_z,head),ridge*arrival)
    return lerp(min(water_z,3.6), water_z, sstep((y-18)/32))


def build_flood(name, P, t_origin, duration, step=0.30, z_offset=0.45):
    """Water surface as a mesh with pre-baked shape keys blended over time (no fluid sim needed)."""
    xs, ys, zg = flood_grid(P.get("extended_tail", False))
    nx,ny = len(xs),len(ys)
    top = [(x,y,zg[j][i]-2.5) for j,y in enumerate(ys) for i,x in enumerate(xs)]
    rim = (list(range(nx)) + [j*nx+nx-1 for j in range(1,ny)]
           + list(range(nx*ny-2,nx*(ny-1)-1,-1)) + [j*nx for j in range(ny-2,0,-1)])
    skirt = [top[i] for i in rim]
    faces = [(i,i+1,i+nx+1,i+nx) for j in range(ny-1)
             for i in range(j*nx,j*nx+nx-1)]
    for k,idx in enumerate(rim):
        nxt = (k+1)%len(rim)
        faces.append((rim[nxt],idx,len(top)+k,len(top)+nxt))
    me = bpy.data.meshes.new(name+"Mesh")
    me.from_pydata(top+skirt,[],faces)
    me.materials.append(MAT["water"])
    me.polygons.foreach_set("use_smooth",[True]*len(faces))
    skirt_coords = [n for v in skirt for n in v]
    if P["shadow"]:
        # Two aerated crests fan out from the upstream face of the rock.
        crest = me.attributes.new("BowWave", "FLOAT", "POINT")
        for v in me.vertices:
            x, y, _ = v.co
            distance = 12.5 - y
            # The bow crest hugs the upstream face before it turns the corners.
            nose_y = bow_contact(x)+.15
            nose = math.exp(-((y-nose_y)/.92)**2)*(1-sstep((abs(x)-4.65)/1.4))
            wing = 5.8 + 10.8*sstep((11.4-y)/18)
            # Break symmetry and disperse the foam laterally as it leaves the bow.
            side = math.copysign(1, x)
            lateral = .92*math.sin(.42*y+side*.95)+.35*math.sin(1.22*y)
            offset = abs(x)-wing-lateral
            feather = 1.05 + .050*max(0,distance)
            channel = math.exp(-(offset/feather)**2)
            tail = (1-sstep((distance-7)/29)) * sstep((12.5-y)/2.3)
            eddies = .67+.22*math.sin(.63*y+side)+.11*math.cos(1.67*y-.8*x)
            wake = max(nose,channel*tail*eddies)
            # A broken white eddy collar wraps the flooded base of Nandi.
            nandi_radius = math.hypot(x/1.1, (y+22.5)/1.9)
            nandi_eddy = 0.92*math.exp(-((nandi_radius-1.0)/0.20)**2)
            crest.data[v.index].value = min(1, max(wake, nandi_eddy))
        mat = MAT["water"].copy()
        me.materials[0] = mat
        S["flood_b_mapping"] = mat.node_tree.nodes[S["water_mapping"].name]
        nt = mat.node_tree
        bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
        color = bsdf.inputs["Base Color"]
        water = color.links[0].from_socket
        mask = nn(nt, "ShaderNodeAttribute")
        mask.attribute_name = "BowWave"
        foam_noise = nn(nt, "ShaderNodeTexNoise")
        foam_noise.inputs["Scale"].default_value = 1.33
        foam_noise.inputs["Detail"].default_value = 4.0
        foam_noise.inputs["Distortion"].default_value = 1.8
        lk(nt, S["flood_b_mapping"].outputs[0], foam_noise.inputs["Vector"])
        breakup = nn(nt, "ShaderNodeValToRGB")
        breakup.color_ramp.elements[0].position = .30
        breakup.color_ramp.elements[1].position = .76
        lk(nt, foam_noise.outputs["Fac"], breakup.inputs[0])
        product = nn(nt, "ShaderNodeMath", operation="MULTIPLY")
        lk(nt, mask.outputs["Fac"], product.inputs[0])
        lk(nt, breakup.outputs[0], product.inputs[1])
        ramp = nn(nt, "ShaderNodeValToRGB")
        ramp.color_ramp.elements[0].position = 0.16
        ramp.color_ramp.elements[1].position = 0.68
        lk(nt, product.outputs[0], ramp.inputs[0])
        mix = nn(nt, "ShaderNodeMixRGB")
        lk(nt, ramp.outputs[0], mix.inputs[0])
        lk(nt, water, mix.inputs[1])
        mix.inputs[2].default_value = rgba((0.92, 0.91, 0.83))
        lk(nt, mix.outputs[0], color)
        roughness = nn(nt, "ShaderNodeMapRange")
        roughness.inputs["To Min"].default_value = .23
        roughness.inputs["To Max"].default_value = .67
        lk(nt, ramp.outputs[0], roughness.inputs["Value"])
        lk(nt, roughness.outputs["Result"], bsdf.inputs["Roughness"])
        bsdf.inputs["Emission Color"].default_value = rgba((0.44, 0.42, 0.36))
    obj = new_obj(name, me)
    obj.shape_key_add(name="Basis", from_mix=False)
    n_keys = int(math.ceil(duration / step)) + 1
    keys = []
    for k in range(n_keys):
        t = k * step
        sk = obj.shape_key_add(name=f"t{k}", from_mix=False)
        flat = []
        for j, y in enumerate(ys):
            row = zg[j]
            for i, x in enumerate(xs):
                d = flood_depth(x, y, t, P)
                flat.extend((x, y, flood_surface(x, y, t, P, row[i], d, z_offset)))
        flat.extend(skirt_coords)
        sk.data.foreach_set("co", flat)
        keys.append((k, sk))
    f_step = max(1, fr(step))
    for k, sk in keys:
        fk = fr(t_origin) + k * f_step
        for f, value in ((fk-f_step, 0), (fk, 1), (fk+f_step, 0)):
            if f < 0 or (k == n_keys-1 and f > fk):
                continue
            sk.value = value
            sk.keyframe_insert("value", frame=f)
    # Adjacent shape weights must sum to one, including between sample frames.
    action = obj.data.shape_keys.animation_data.action
    for layer in action.layers:
        for strip in layer.strips:
            for bag in strip.channelbags:
                for curve in bag.fcurves:
                    for key in curve.keyframe_points:
                        key.interpolation = "LINEAR"
    return obj


def build_foam_streaks(name, P, origin, t0, t1, seed, z_offset=0.55):
    """Animated whitewater flecks ride over the brown flood surface."""
    rng = random.Random(seed)
    for idx in range(52):
        x0 = rng.uniform(-42.0, 42.0)
        if P["shadow"]:
            x0 = (1 if idx % 2 else -1) * (idx % 9 + 1.5)
        offset = rng.uniform(-3.0, 44.0)
        obj = new_obj(uid("foamstreak"), block_mesh(rng.uniform(0.28,0.68), rng.uniform(0.65,2.3), 0.075, MAT["foam"], 0.025))
        no_shadow(obj)
        frames = list(range(fr(t0), fr(t1)+1, 12))
        if frames[-1] != fr(t1): frames.append(fr(t1))
        for f in frames:
            t = f / FPS - origin
            front = P["front"](t)
            x = x0 + 2.5 * math.sin(t * 0.9 + idx)
            y = front + offset + (t * (1.4 + idx % 3 * 0.3)) % 48.0
            if P["shadow"]:
                # Follow one V arm. Reset each fleck upstream while submerged.
                y = 14 - (offset + 7*t) % 45
                width = 4.5 + max(0, 9.5-y)*0.18
                x = math.copysign(width + abs(x0) + 0.45*math.sin(t*3+idx), x0)
            depth = flood_depth(x, y, t, P)
            z = min(3.6, ground_h(x, y) - 2 + depth + (2 + z_offset) * sstep(depth / 0.45)) + 0.045
            obj.location = (x, y, z)
            obj.rotation_euler.z = 0.15 * math.sin(t + idx)
            obj.hide_render = depth <= 0.45 or ground_h(x, y) >= 3.6 or (P["shadow"] and y > 10)
            obj.keyframe_insert("hide_render", frame=f)
            obj.keyframe_insert("location", frame=f)
            obj.keyframe_insert("rotation_euler", frame=f)
        set_hide_keys(obj, [(fr(t1), True)] + ([(0, True)] if fr(t0) else []))


def build_split_current(origin,duration,P):
    """Advect intermittent foam flecks outward from the boulder impact."""
    rng=random.Random(853)
    points=[(.4,32),(1.0,20),(1.3,13.4),(2.9,11.2),(4.9,10.9),
            (6.3,10.1),(7.5,7.3),(11.8,2.2),(15.3,-2.7),(16.6,-9),(16.9,-21),(18,-30)]
    trails=[]
    for side in (-1,1):
        for _ in range(46):
            trails.append((side,rng.random(),rng.uniform(-1.6,2.1),rng.uniform(.018,.052),rng.uniform(.75,1.25)))
    count=8
    faces=[(base+2*j,base+2*j+1,base+2*j+3,base+2*j+2)
           for base in range(0,len(trails)*count*2,count*2) for j in range(count-1)]
    def coordinates(t):
        verts=[]
        for side,phase,lane,width,speed in trails:
            progress=(phase+t*.14*speed)%1
            for j in range(count):
                a=j/(count-1)
                u=clamp(progress-.012*a)
                k=min(len(points)-2,int(u*(len(points)-1)))
                h=u*(len(points)-1)-k
                dispersion = 1 + 1.2*sstep((u-.42)/.52)
                x=side*(lerp(points[k][0],points[k+1][0],h)+lane*dispersion
                        +.42*math.sin(t*3+phase*24+a*2+side))
                y=lerp(points[k][1],points[k+1][1],h)+lane*.39
                depth=flood_depth(x,y,t,P)
                # At the bow the aerated filaments skim the raised head. Outside it
                # they ride just above the procedural water surface.
                z=ground_h(x,y)-2+depth+2.85*sstep(depth/.45)
                wing=5.85+10.8*sstep((11.4-y)/18)
                bank=math.exp(-((abs(x)-wing)/3.15)**2)*sstep((13-y)/2)*sstep((y+34)/8)
                apron=(1-sstep((abs(y-11.8)-2.1)/4.5))*(1-sstep((abs(x)-5.6)/2.3))
                z=lerp(z,max(z,3.46+.12*math.sin(2.8*t+.95*y)),max(bank,apron)*sstep(depth/.8))
                z=min(3.6,z)+.045
                pulse = sstep((math.sin(7*t+phase*41+3*a)+.18)/.8)
                tail = 1-sstep((u-.50)/.49)
                radius=width*math.sin(math.pi*a)**.5*sstep(progress/.055)*tail*pulse*sstep((depth-.4)/.5)
                # Use the local normal to the streamline, including where it turns sideways.
                dx=side*(points[k+1][0]-points[k][0]); dy=points[k+1][1]-points[k][1]
                length=math.hypot(dx,dy)
                for sign in (-1,1):
                    verts.extend((x+sign*radius*dy/length,y-sign*radius*dx/length,z))
        return verts
    coords=coordinates(0)
    me=bpy.data.meshes.new("Split current ribbons")
    me.from_pydata(list(zip(coords[::3],coords[1::3],coords[2::3])),[],faces)
    me.materials.append(mat_simple("Aerated current",(.82,.77,.65),rough=.42,emission=(.40,.36,.27),strength=.35))
    obj=new_obj("Advected bow foam",me)
    obj.shape_key_add(name="Basis")
    obj.data.shape_keys.use_relative=False
    for k in range(math.ceil(duration*FPS/3)+1):
        key=obj.shape_key_add(name=f"flow {k}",from_mix=False)
        key.data.foreach_set("co",coordinates(k*3/FPS))
        key.interpolation="KEY_LINEAR"
    keys=obj.data.shape_keys
    for f,val in ((fr(origin),0),(fr(origin)+k*3,k*10)):
        keys.eval_time=val
        keys.keyframe_insert("eval_time",frame=f)
    for layer in keys.animation_data.action.layers:
        for strip in layer.strips:
            for bag in strip.channelbags:
                for curve in bag.fcurves:
                    for pt in curve.keyframe_points: pt.interpolation="LINEAR"
    vis_window(obj,[(fr(origin+duration*.27),SEGS[10]["scene_start_frame"]-1)])


def build_impact_spray(origin, duration, flood):
    """Ballistic, wind-carried droplets at the two upstream shoulders of the rock."""
    rng = random.Random(1809)
    bm = bmesh.new()
    add_sph(bm, (0,0,0), (1,1,1), sub=1)
    mesh = bm_to_mesh(bm, "Spindrift", MAT["foam"], True)
    mist, volume = mat_volume("BoulderMist", 0.0, (0.79,0.85,0.90))
    nt = mist.node_tree
    uv = nn(nt, "ShaderNodeTexCoord").outputs["Generated"]
    distance = nn(nt, "ShaderNodeVectorMath", operation="DISTANCE")
    lk(nt, uv, distance.inputs[0])
    distance.inputs[1].default_value = (0.5,0.5,0.5)
    falloff = nn(nt, "ShaderNodeValToRGB")
    falloff.color_ramp.elements[0].color = rgba((1,1,1))
    falloff.color_ramp.elements[1].position = 0.49
    falloff.color_ramp.elements[1].color = rgba((0,0,0))
    lk(nt, distance.outputs["Value"], falloff.inputs[0])
    billow = nn(nt, "ShaderNodeTexNoise", noise_dimensions="4D")
    lk(nt, uv, billow.inputs["Vector"])
    billow.inputs["Scale"].default_value = 4.5
    for t in (0,duration):
        billow.inputs["W"].default_value = t*0.8
        billow.inputs["W"].keyframe_insert("default_value", frame=fr(origin+t))
    density = nn(nt, "ShaderNodeMath", operation="MULTIPLY")
    lk(nt, falloff.outputs[0], density.inputs[0])
    lk(nt, billow.outputs[0], density.inputs[1])
    lk(nt, density.outputs[0], volume.inputs["Density"])
    for side in (-1,1):
        plume = new_obj(uid("MistSpray"), block_mesh(1,1,1,mist,0),
                        (side*5.35,11.1,3.8), (0,side*0.55,0))
        wet = flood["arrival"]/duration
        for u, size in ((wet,0.01),(wet+.06,1),(0.84,0.86),(0.96,0.01)):
            plume.scale = (2.8*size,3.4*size,4.2*size)
            plume.keyframe_insert("scale", frame=fr(origin+u*duration))
        vis_window(plume, [(fr(origin+flood["arrival"]),fr(origin+duration*0.96))])
    for i in range(145):
        side = -1 if i % 2 else 1
        x = side*rng.uniform(.3,5.6)
        y = bow_contact(x) + rng.uniform(.18, .95)
        lift, drift = rng.uniform(3.6,8.5), rng.uniform(.5,3.0)
        life = 2*lift/9.81
        radius = rng.uniform(0.034,0.125)
        drop = new_obj(uid("split_spray"), mesh)
        no_shadow(drop)
        start = flood["arrival"] + rng.uniform(0,life)
        while start < duration-1.4:
            depth = flood_depth(x,y,start,flood)
            z0 = min(3.6, ground_h(x,y)+depth+0.85)
            for u in (0,0.22,0.5,0.78,1):
                t = u*life
                f = fr(origin+start+t)
                drop.location = (x+side*drift*t, y-3.6*t, z0+lift*t-4.905*t*t)
                size = radius*math.sin(math.pi*u)
                drop.scale = (size,size,1.4*size)
                drop.keyframe_insert("location", frame=f)
                drop.keyframe_insert("scale", frame=f)
            start += life + rng.uniform(0.08,0.32)
        vis_window(drop, [(fr(origin+flood["arrival"]),fr(origin+duration-0.4))])


def bhim_pigment():
    """Pack a weathered paint mask, including the Devanagari glyph from the project font."""
    import blf
    import imbuf
    import numpy as np

    w,h = 1536,544
    folder = LAYOUT.build
    folder.mkdir(exist_ok=True)
    buf = imbuf.new((w,h))
    face = blf.load(str(ROOT / CFG["captions"]["font_path"]))
    with blf.bind_imbuf(face,buf):
        blf.size(face,137)
        blf.color(face,1,1,1,1)
        blf.position(face,0.38*w,0.29*h,0)
        blf.draw_buffer(face,"ॐ")
    mask_file = folder/"bhim_glyph.png"
    imbuf.write(buf,filepath=str(mask_file))
    glyph = bpy.data.images.load(str(mask_file))
    values = np.empty(w*h*4,dtype=np.float32)
    glyph.pixels.foreach_get(values)
    script = values.reshape(h,w,4)[:,:,3].copy()
    bpy.data.images.remove(glyph)
    mask_file.unlink()
    y,x = np.mgrid[0:h,0:w]
    u,v = x/w,y/h
    # Three prongs, a curved yoke and a tapered shaft, in physical face proportions.
    for stroke in ([(0,-.12),(0,1.05)], [(-.055,.89),(0,1.08),(.055,.89)],
                   [(-.38,.92),(-.44,1.01)],[(.38,.92),(.44,1.01)], [(-.38,.92),(-.32,.61),(-.16,.54),(0,.52),
                          (.16,.54),(.32,.61),(.38,.92)], [(-.16,.38),(.16,.38)]):
        for a,b in zip(stroke,stroke[1:]):
            ax,ay = 0.62*w+100*a[0],0.25*h+117*a[1]
            dx,dy = 100*(b[0]-a[0]),117*(b[1]-a[1])
            t = np.clip(((x-ax)*dx+(y-ay)*dy)/(dx*dx+dy*dy),0,1)
            script = np.maximum(script,np.clip(3.7-np.hypot(x-ax-t*dx,y-ay-t*dy),0,1))
    rng = np.random.default_rng(724)
    grit = rng.uniform(0,1,(h,w))
    grain = (np.sin(24*u+6*v)+0.6*np.sin(52*u-32*v)+0.42*np.sin(84*v+16*u))/2
    rough = 0.018*grain+0.008*grit
    upper = 0.63+0.068*u+0.018*np.sin(7*u)+rough
    area = np.minimum.reduce((v-0.075+rough,upper-v,u-0.074+rough,0.92-u+rough))
    alpha = np.clip(area*55,0,1)*(0.64+0.14*grain+0.12*grit)
    chalk = script*(0.76+0.20*grit)
    rgba_map = np.empty((h,w,4),np.float32)
    for channel, color in enumerate((0.30,0.060,0.026)):
        rgba_map[:,:,channel] = (1-chalk)*color*(0.86+0.22*grain+0.18*grit)+chalk*(0.76-0.04*channel)
    rgba_map[:,:,3] = np.maximum(alpha,chalk)
    paint = bpy.data.images.new("Weathered sindoor and chalk",width=w,height=h,alpha=True)
    paint.colorspace_settings.name = "Non-Color"
    paint.pixels.foreach_set(rgba_map.ravel())
    paint.pack()
    return paint


def build_bhim_stone():
    from mathutils.bvhtree import BVHTree

    # Sections across a fractured granite prism. The narrowed end sections and
    # offset upper arrises produce the sloping fracture faces seen in the photos.
    sections = [(-5.75,.64,.64),(-5.22,.92,.89),(-4.05,.98,.95),(-2.55,1,.98),
                (-1.0,.98,.94),(.65,1,1),(2.4,.97,1.02),(4.25,.96,.90),
                (5.18,.85,.91),(5.75,.55,.70)]
    profile = [(-1.18,-2.0),(.38,-2.0),(1.63,-1.72),(2.10,-1.03),
               (2.00,.68),(1.68,1.53),(.92,1.87),(-.56,1.98),
               (-1.59,1.65),(-2.1,.75),(-1.98,-.95)]
    bm = bmesh.new()
    rng = random.Random(902)
    rings = []
    for k,(x,depth,height) in enumerate(sections):
        ring = []
        for j,(y,z) in enumerate(profile):
            xx = x+rng.uniform(-0.13,.13) + (0.19*y-0.16*z)*min(1,abs(x/4.5)**3)
            yy = depth*y+rng.uniform(-.09,.09)
            zz = height*z+0.10*math.sin(0.9*x+0.5*y)+rng.uniform(-.08,.08)
            ring.append(bm.verts.new((xx,yy,zz)))
        rings.append(ring)
    for a,b in zip(rings,rings[1:]):
        for j in range(len(profile)):
            k=(j+1)%len(profile)
            f=bm.faces.new((a[j],b[j],b[k],a[k]))
            f.material_index = int(j in (2,3,4,5))
    for end in (rings[0],rings[-1]):
        bm.faces.new(end)
    bmesh.ops.triangulate(bm,faces=list(bm.faces))
    bmesh.ops.subdivide_edges(bm,edges=list(bm.edges),cuts=2,use_grid_fill=True)
    bmesh.ops.recalc_face_normals(bm,faces=list(bm.faces))
    bm.normal_update()
    for v in bm.verts:
        p=v.co.copy()
        v.co += v.normal*(0.11*noise.noise(p*1.13)+0.045*noise.noise(p*3.5))
    mins = [min(v.co[i] for v in bm.verts) for i in range(3)]
    maxs = [max(v.co[i] for v in bm.verts) for i in range(3)]
    for v in bm.verts:
        for i,(extent,low) in enumerate(((11.5,-5.75),(4.2,-2.1),(4.0,0.90))):
            v.co[i] = low+extent*(v.co[i]-mins[i])/(maxs[i]-mins[i])
    uv = bm.loops.layers.uv.new("Rock face")
    for f in bm.faces:
        for loop in f.loops:
            x,y,z = loop.vert.co
            loop[uv].uv = (0.5-x/11.5,(z-0.90)/4.0)

    granite = mat_rock("Weathered Bhim granite",dark=(.075,.066,.059),light=(.52,.45,.34),
                       scale=0.81,rough_lo=0.54,rough_hi=0.91,bump=0.32,wet=0.11)
    nt = granite.node_tree
    bsdf = next(n for n in nt.nodes if n.type=="BSDF_PRINCIPLED")
    base = bsdf.inputs["Base Color"]
    mineral = nn(nt,"ShaderNodeTexNoise")
    mineral.inputs["Scale"].default_value = 21
    mineral.inputs["Detail"].default_value = 3.5
    lk(nt,nn(nt,"ShaderNodeTexCoord").outputs["Object"],mineral.inputs[0])
    speck = nn(nt,"ShaderNodeValToRGB")
    speck.color_ramp.elements[0].position = .37
    speck.color_ramp.elements[0].color = rgba((.18,.16,.15))
    speck.color_ramp.elements[1].position = .63
    lk(nt,mineral.outputs[0],speck.inputs[0])
    mix = nn(nt,"ShaderNodeMixRGB",blend_type="MULTIPLY")
    mix.inputs[0].default_value=.52
    lk(nt,base.links[0].from_socket,mix.inputs[1])
    lk(nt,speck.outputs[0],mix.inputs[2])
    # Long mineral seams interrupted by fractures along the top ridge.
    coords=nn(nt,"ShaderNodeVectorMath",operation="MULTIPLY")
    coords.inputs[1].default_value=(0.35,1.25,2.4)
    lk(nt,nn(nt,"ShaderNodeTexCoord").outputs["Object"],coords.inputs[0])
    grain=nn(nt,"ShaderNodeTexNoise")
    grain.inputs["Scale"].default_value=2.1
    grain.inputs["Distortion"].default_value=0.65
    lk(nt,coords.outputs[0],grain.inputs[0])
    veins=nn(nt,"ShaderNodeValToRGB")
    veins.color_ramp.elements[0].position=0.46
    veins.color_ramp.elements[0].color=rgba((.14,.12,.10))
    veins.color_ramp.elements[1].position=0.49
    veins.color_ramp.elements.new(.51).color=rgba((.23,.21,.18))
    veins.color_ramp.elements.new(.62).color=rgba((.46,.43,.38))
    lk(nt,grain.outputs[0],veins.inputs[0])
    weather=nn(nt,"ShaderNodeMixRGB")
    weather.inputs[0].default_value=.22
    lk(nt,mix.outputs[0],weather.inputs[1])
    lk(nt,veins.outputs[0],weather.inputs[2])
    lk(nt,weather.outputs[0],base)
    painted=granite.copy()
    nt=painted.node_tree
    base=next(n for n in nt.nodes if n.type=="BSDF_PRINCIPLED").inputs["Base Color"]
    ink=nn(nt,"ShaderNodeTexImage")
    ink.image=bhim_pigment()
    ink.extension="CLIP"
    season=nn(nt,"ShaderNodeMath",operation="MULTIPLY")
    lk(nt,ink.outputs["Alpha"],season.inputs[0])
    for f,value in ((0,0),(SEGS[10]["scene_start_frame"]-1,0),(SEGS[10]["scene_start_frame"],1)):
        season.inputs[1].default_value=value
        season.inputs[1].keyframe_insert("default_value",frame=f)
    mix=nn(nt,"ShaderNodeMixRGB")
    lk(nt,season.outputs[0],mix.inputs[0])
    lk(nt,base.links[0].from_socket,mix.inputs[1])
    lk(nt,ink.outputs["Color"],mix.inputs[2])
    lk(nt,mix.outputs[0],base)
    me=bm_to_mesh(bm,"Fractured granite monolith",[granite,painted],False)
    rock=new_obj("BhimShila",me)

    # Ray-cast the strands onto this specific ridge and shoulder so they follow
    # every facet, including the hanging ends on the broad north face.
    tree=BVHTree.FromPolygons([v.co for v in me.vertices],[p.vertices[:] for p in me.polygons])
    flowers=bmesh.new()
    marigolds=[mat_simple("Saffron marigold",(.94,.22,.012),rough=.89),
               mat_simple("Golden marigold",(1,.57,.023),rough=.85),
               mat_simple("Tangerine marigold",(.72,.105,.009),rough=.88)]
    for n in range(26):
        x=-4.45+n*.34+rng.uniform(-.10,.10)
        angle0=rng.uniform(-.89,-.47)
        angle1=rng.uniform(.99,1.56)
        for j in range(34):
            u=j/33
            angle=lerp(angle0,angle1,u)
            direction=Vector((0,math.sin(angle),math.cos(angle)))
            center=Vector((x+.15*math.sin(3.9*u+n)+0.40*(u-.5)*math.sin(n*1.8),0,2.9))
            hit,normal,_,_=tree.ray_cast(center+direction*8,-direction,16)
            if hit is None:
                continue
            r=rng.uniform(.058,.092)
            loc=hit+normal*r*.67
            color=(n//2 + (j//5 if n%4==0 else 0))%3
            add_sph(flowers,loc,(r,r*1.13,r),color,1)
            if j%2==0:
                add_sph(flowers,loc+Vector((r*.57,0,r*.24)),(r*.62,r*.7,r*.67),color,1)
    festoon=new_obj("Marigolds on the crest",bm_to_mesh(flowers,"Marigold strands",marigolds,True))
    festoon.parent=rock
    vis_window(festoon,[(SEGS[10]["scene_start_frame"],None)])
    return rock


def boulder_y(t_local, t_stop_local):
    u = clamp(t_local / t_stop_local)
    return lerp(FLOOD_Y0,BOULDER_Y,u*(.78+.22*u))


def build_boulder_and_flood():
    s9, s10 = SEGS[9], SEGS[10]
    T9 = s9["scene_start"]
    t_stop = fr(T9 + .44*(s9["scene_end"]-T9))/FPS
    t_stop_l = t_stop - T9
    S["T9"], S["t_stop"], S["impact_f"] = T9, t_stop, fr(t_stop)

    b = build_bhim_stone()
    # Sample the actual upstream silhouette at the flood crest elevation.
    from mathutils.bvhtree import BVHTree
    tree=BVHTree.FromPolygons([v.co for v in b.data.vertices],[p.vertices[:] for p in b.data.polygons])
    S["bow_profile"]=[]
    for k in range(49):
        hit,*_=tree.ray_cast(Vector((-6+k*.25,8,3.55-2.1)),Vector((0,-1,0)),16)
        S["bow_profile"].append(BOULDER_Y+(hit.y if hit is not None else .35))

    # flood A: the hook in segment 1
    # FloodA uses the same narrow temple-only diversion wake as FloodB; the
    # front steps, outer plinth and Nandi remain in the flooded downstream apron.
    PA = dict(y0=95.0, front=lambda t: 95.0 - 50.0 * t,
              dmax=lambda t: 1.55 + 1.10 * sstep(t / 0.55), shadow=True,
              extended_tail=True, half_width=161)
    floodA = build_flood("FloodA", PA, 0.0, seg_t1(1))
    vis_window(floodA, [(0, HOOK_END + 1)])
    build_foam_streaks("HookFoam", PA, 0.0, seg_t0(1), seg_t1(1)-0.05, 150, z_offset=0.45)
    S["PA"] = PA
    add_event("rumble", 0.2, gain=0.7, t1=seg_t1(1) - 0.2)

    # FloodB fills the valley floor through Segment 9, then subsides during
    # the final 1.8 seconds and is hidden on the last frame before Segment 10.
    t_end_B = s10["scene_start"] - 0.05
    duration_B = t_end_B - T9
    recede_start = max(0.0, duration_B - 1.8)

    surge_lag = .4
    arrival = t_stop_l + surge_lag

    def front_b(t):
        # Follow the stone down the same reach, then spread past the temple.
        if t <= arrival:
            return boulder_y(t-surge_lag,t_stop_l)
        return max(-155,BOULDER_Y-(t-arrival)*46)

    PB = dict(y0=FLOOD_Y0 + 8.0, front=front_b, arrival=arrival,
              dmax=lambda t: 1.65 * sstep(t / (duration_B * 0.40)) * (1.0 - sstep((t - recede_start) / max(0.01, duration_B - recede_start))),
              shadow=True)
    S["PB"] = PB
    floodB = build_flood("FloodB", PB, T9, duration_B, z_offset=0.85)
    vis_window(floodB, [(SEGS[9]["scene_start_frame"], SEGS[10]["scene_start_frame"] - 1)])
    build_split_current(T9,duration_B,PB)
    build_impact_spray(T9, duration_B, PB)
    add_event("rumble", T9, gain=1.0, t1=t_end_B)

    for mp in (S["water_mapping"], S["flood_b_mapping"]):
        for f in range(0, TL["total_frames"] + 1, 12):
            mp.inputs["Location"].default_value = (0.0, f / FPS * 5.5, 0.0)
            mp.inputs["Location"].keyframe_insert("default_value", frame=f)

    lake = S["lake"]
    z0 = _LAKE_Z[0] + 1.3
    for f, z in ((0, z0), (fr(T9) - 1, z0), (fr(T9) + 45, z0 - 5.5)):
        lake.location = (LAKE[0], LAKE[1], z)
        lake.keyframe_insert("location", frame=f)

    S["boulder"] = b
    final = Vector((0, BOULDER_Y, 2.1))
    b.location, b.rotation_euler = final, (0, 0, 0)
    for f in (0, HOOK_END):
        b.keyframe_insert("location", frame=f)
        b.keyframe_insert("rotation_euler", frame=f)
    f_a, f_b = fr(T9), fr(t_stop)
    for f in list(range(f_a, f_b, 3)) + [f_b]:
        tl = (f - f_a) / FPS
        u = clamp(tl / t_stop_l)
        y = boulder_y(tl, t_stop_l)
        x = 5.0 * math.sin(u * 9.0) * (1.0 - u) ** 2
        loc = final if f == f_b else Vector((x, y, ground_h(x, y) + 2.1 + .65*abs(math.sin(6*math.pi*u))))
        b.location = loc
        b.rotation_euler = (math.tau*3*(u-1), 0.12*math.sin(math.pi*u), 0.20*(1-u)) if f < f_b else (0,0,0)
        b.keyframe_insert("location", frame=f)
        b.keyframe_insert("rotation_euler", frame=f)
    set_hide_keys(b, [(0, False), (HOOK_END + 1, True), (f_a - 1, True), (f_a, False)])
    add_event("impact", f_b/FPS, gain=1.6, pitch=.76, t1=f_b/FPS+1.1)
    # Dust jets escape sideways at the contact between the stone and rear plinth.
    contact = Vector((0,BOULDER_Y-2.9,1.2))
    dust,_ = mat_volume("Rear plinth stone dust",.42,(.54,.43,.33))
    dust_mesh = rock_blob_mesh("Impact dust puff",dust,2,.25,12)
    rng = random.Random(919)
    for k in range(12):
        side = 1 if k%2 else -1
        origin = contact+Vector((side*rng.uniform(.8,3.7),rng.uniform(-.3,.3),0))
        drift = Vector((side*rng.uniform(1.1,3.2),-.5,rng.uniform(1.4,3.6)))
        puff = new_obj(uid("impact_dust"),dust_mesh)
        life = rng.uniform(.45,.85)
        for u,size in ((0,.04),(.23,.65),(.58,1),(1,.01)):
            puff.location = origin+drift*u
            puff.scale = (size*1.15,size*.76,size*.8)
            puff.keyframe_insert("location",frame=f_b+round(life*FPS*u))
            puff.keyframe_insert("scale",frame=f_b+round(life*FPS*u))
        vis_window(puff,[(f_b,f_b+round(life*FPS)+1)])


    for _ in range(16):                                    # debris thrown up at the impact
        s = RND.uniform(0.25, 0.8)
        o = new_obj(uid("debris"), RND.choice(S["rock_variants"]), final, scale=(s, s, s))
        a = RND.uniform(0, math.tau)
        v = Vector((math.cos(a) * RND.uniform(4, 9), math.sin(a) * RND.uniform(4, 9), RND.uniform(7, 13)))
        for df in range(0, 31, 5):
            tau = df / FPS
            p = contact + Vector((v.x * tau, v.y * tau, v.z * tau - 0.5 * 9.8 * tau * tau))
            p.z = max(p.z, ground_h(p.x, p.y) + 0.2)
            o.location = p
            o.keyframe_insert("location", frame=f_b + df)
        set_hide_keys(o, [(0, True), (f_b, False), (f_b + 34, True)])

    s1 = seg_t0(1)
    lightning([s1 + 1.6, s1 + 3.9, s1 + 6.2, T9 + 1.0, T9 + 3.0, T9 + 5.2, t_stop + 0.15])


# --------------------------------------------------------------------------- temple: plinth, slabs, clamps
def winter_plinth(base):
    """Accumulate snow on exposed tops during the built temple's winter."""
    cache = S.setdefault("winter_plinth_materials", {})
    if base.name in cache:
        return cache[base.name]
    mat = base.copy()
    mat.name = base.name + " - seasonal plinth"
    nt = mat.node_tree
    output = next(n for n in nt.nodes if n.type == "OUTPUT_MATERIAL" and n.is_active_output)
    stone = output.inputs["Surface"].links[0].from_socket
    normal = nn(nt, "ShaderNodeSeparateXYZ")
    lk(nt, nn(nt, "ShaderNodeNewGeometry").outputs["True Normal"], normal.inputs[0])
    slope = nn(nt, "ShaderNodeMapRange")
    slope.inputs["From Min"].default_value = .42
    slope.inputs["From Max"].default_value = .93
    lk(nt, normal.outputs["Z"], slope.inputs["Value"])
    season = nn(nt, "ShaderNodeMath")
    season.operation = "MULTIPLY"
    lk(nt, slope.outputs[0], season.inputs[0])
    start = SEGS[7]["scene_start_frame"]
    cut = SEGS[9]["scene_start_frame"]
    for frame, amount in ((0,0), (start,0), (start+FPS,1), (cut-1,1), (cut,0)):
        season.inputs[1].default_value = amount
        season.inputs[1].keyframe_insert("default_value", frame=frame)
    grain = nn(nt, "ShaderNodeTexNoise")
    grain.inputs["Scale"].default_value = 9
    lk(nt, nn(nt,"ShaderNodeNewGeometry").outputs["Position"], grain.inputs["Vector"])
    bump = nn(nt,"ShaderNodeBump")
    bump.inputs["Strength"].default_value = .18
    bump.inputs["Distance"].default_value = .035
    lk(nt,grain.outputs["Fac"],bump.inputs["Height"])
    powder = nn(nt,"ShaderNodeBsdfPrincipled")
    powder.inputs["Base Color"].default_value = rgba((.84,.90,.98))
    powder.inputs["Roughness"].default_value = .89
    lk(nt,bump.outputs["Normal"],powder.inputs["Normal"])
    mix = nn(nt,"ShaderNodeMixShader")
    lk(nt,season.outputs[0],mix.inputs[0])
    lk(nt,stone,mix.inputs[1])
    lk(nt,powder.outputs[0],mix.inputs[2])
    lk(nt,mix.outputs[0],output.inputs["Surface"])
    cache[base.name] = mat
    return mat


def plinth_snow_patches(blocks, thickness):
    """Wind-shaped remnants sit on the rising masonry and recede through the spring cut."""
    rng=random.Random(347)
    melt_start=fr(cue(3,"इसलिए",.55))
    melt_end=fr(seg_t0(4)+.6)
    for stone,land in blocks:
        if rng.random()>.39:
            continue
        bm=bmesh.new()
        verts=bmesh.ops.create_icosphere(bm,subdivisions=4,radius=1)["verts"]
        seed=Vector((rng.uniform(-10,10),rng.uniform(-10,10),0))
        rx,ry=rng.uniform(.55,1.03),rng.uniform(.35,.81)
        for v in verts:
            x,y,z=v.co
            offset=noise.fractal(seed+Vector((1.85*x,1.85*y,0)),.55,2,3)
            rim=1+.32*offset
            v.co=(rx*x*rim,ry*y*rim,.105*z*(1+.24*offset))
        patch=new_obj(uid("Thawing snow"),bm_to_mesh(bm,uid("Snow lens"),MAT["snow"],True),
                      (rng.uniform(-.32,.32),rng.uniform(-.4,.4),thickness/2-.017),
                      (0,0,rng.uniform(-.5,.5)))
        patch.parent=stone
        finish=rng.randint(max(land+5,melt_end-fr(1.3)),melt_end)
        begin=min(finish-1,max(land,melt_start))
        vis_window(patch,[(land,finish)])
        for frame,size in ((begin,1),(round((begin+finish)/2),.74),(finish,.015)):
            patch.scale=(size,size**1.22,size**1.5)
            patch.keyframe_insert("scale",frame=frame)


def lower_flood_paving(obj, position, amount):
    """Lower exposed perimeter pieces only during the rear flood shot."""
    start, end = SEGS[9]["scene_start_frame"], SEGS[9]["scene_end_frame"]
    for frame, drop in ((start-1,0), (start,amount), (end-1,amount), (end,0)):
        x, y, z = position
        obj.location = (x, y, z-drop)
        obj.keyframe_insert("location", frame=frame)


def build_plinth_slabs_clamps():
    bw = bd = 3.0
    bh = 0.8
    tiers = [(11, 12, 0.0), (10, 11, 0.8), (9, 10, 1.6)]
    t_cue, t_end = cue(3, "इसलिए", 0.55), seg_t1(3) - 1.0
    blocks = []
    for tier_index, (nx, ny, z0) in enumerate(tiers):
        tier = [(((i - (nx - 1) / 2.0) * bw,
                  (j - (ny - 1) / 2.0) * bd - 3.2,
                  z0 + bh / 2.0 + tier_index * 0.025), tier_index)
                for j in range(ny) for i in range(nx)]
        RND.shuffle(tier)
        blocks += tier
    snow_supports = []
    for idx, (((x, y, z), tier_index), t) in enumerate(zip(blocks, spread(len(blocks), t_cue, t_end))):
        inset = 0.025 if idx % 2 else 0.0
        o = new_obj(uid("plinth"), block_mesh(bw - 0.05 - inset, bd - 0.05 - inset, bh, winter_plinth(MAT["plinth"])), (x, y, z))
        sched(o, (x, y, z), fr(t), fr(t + 0.5), style="seat")
        if tier_index == 2 and abs(x) >= 11.9 and y > 3:
            lower_flood_paving(o, (x, y, z), .42)
        snow_supports.append((o,fr(t+.5)))
        nx, ny, _ = tiers[tier_index]
        face_x = abs(x) >= (nx-1)*bw/2 - 0.01
        face_y = abs(y+3.2) >= (ny-1)*bd/2 - 0.01
        if face_x or face_y:
            for level, projection, height in ((0.22,0.15,0.12),(0.35,0.23,0.085)):
                for axis, edge in (("x", face_x), ("y", face_y)):
                    if not edge:
                        continue
                    side_x = axis == "x"
                    dims = (projection,bw-0.045,height) if side_x else (bd-0.045,projection,height)
                    off = (math.copysign((bw+projection)/2-0.04,x),0,level) if side_x else (0,math.copysign((bd+projection)/2-0.04,y+3.2),level)
                    trim = new_obj(uid("plinth_moulding"), block_mesh(*dims, winter_plinth(MAT["plinth"]), 0.032), off)
                    trim.parent = o
                    set_hide_keys(trim, [(0, False), (HOOK_END+1, True), (fr(t), False)])
        add_event("plinth", fr(t + 0.5)/FPS, gain=0.23 + 0.04*(idx%4))

    plinth_snow_patches(snow_supports,bh)

    # The last course has two 25 mm tier offsets. Keep the finished walking
    # level and shorten the slab below it to leave the requested clearance.
    slab_bottom = tiers[-1][2] + bh + (len(tiers)-1)*.025 + .018
    slab_depth = SLAB_TOP-slab_bottom
    slabs = [((i - 1.5) * 6.2, (j - 1.5) * 6.2 - 3.0, SLAB_TOP-slab_depth/2) for j in range(4) for i in range(4)]
    RND.shuffle(slabs)
    t0 = seg_t0(4) + 0.2
    t1 = t0 + 0.55 * (seg_t1(4) - seg_t0(4))
    for (x, y, z), t in zip(slabs, spread(len(slabs), t0, t1)):
        o = new_obj(uid("slab"), block_mesh(6.14, 6.14, slab_depth, winter_plinth(MAT["slab" if RND.random() < 0.6 else "slab2"]), 0.05), (x, y, z))
        sched(o, (x, y, z), fr(t), fr(t + 0.7), drop_h=20, jitter=1.0)
        if abs(x) > 9:
            lower_flood_paving(o, (x, y, z), .42)
        add_event("slab", fr(t + 0.7)/FPS, gain=0.95, pitch=0.8)

    # Continue the upper courtyard paving across the rear setback. Its upper
    # surface meets both the original slab tops and the settled rock at z=3 m.
    rear = bmesh.new()
    for row in range(2):
        for column in range(6):
            add_box(rear, ((column-2.5)*2.42,10.29+row*1.45,2.70),
                    (2.40,1.43,.60), (row+column)%2)
    apron = new_obj("Rear courtyard paving",bm_to_mesh(rear,"Rear flagstones",[MAT["slab"],MAT["slab2"]]))
    vis_window(apron,[(0,HOOK_END+1),(fr(t1+.7),None)])

    t_arrow0, t_arrow1 = seg_t0(4) + 0.45, seg_t0(4) + 2.5
    for idx, x in enumerate((-8.0, -2.8, 2.8, 8.0)):
        bm_arrow = bmesh.new()
        add_box(bm_arrow, (0, 0, 0), (0.34, 2.1, 0.24))
        add_cone(bm_arrow, (0, -1.35, 0), 0.72, 0.0, 1.05, 4, 0,
                 rot=Matrix.Rotation(math.pi / 2.0, 3, "X"))
        red_arrow = mat_simple(f"SlideArrowRed{idx}", (0.78,0.012,0.012), rough=0.28,
                               emission=(0.95,0.015,0.012), strength=0.65)
        arrow = new_obj(uid("sliding_arrow"), bm_to_mesh(bm_arrow, uid("arrowmesh"), red_arrow, False),
                        (x, -10.0 + idx * 6.0, SLAB_TOP + 1.1))
        arrow.keyframe_insert("location", frame=fr(t_arrow0))
        arrow.location.y -= 2.0
        arrow.keyframe_insert("location", frame=fr((t_arrow0+t_arrow1)/2))
        arrow.location.y += 2.0
        arrow.keyframe_insert("location", frame=fr(t_arrow1))
        vis_window(arrow, [(fr(t_arrow0), fr(t_arrow1))])

    bm = bmesh.new()
    # The strap crosses the joint at x=0. The two keys straddle it and sit
    # partly below the slab surface so the clamp reads as anchored.
    add_box(bm, (0, 0, -.012), (1.50, .29, .075))
    add_box(bm, (-.77, 0, -.042), (.29, .64, .135))
    add_box(bm, (.77, 0, -.042), (.29, .64, .135))
    bmesh.ops.bevel(bm, geom=bm.edges[:], offset=.018, segments=2, affect="EDGES")
    clamp_me = bm_to_mesh(bm, "ClampMesh", MAT["iron"], False)
    pos = []
    for iy in range(3):
        for sx in (-6.2, 0.0, 6.2):
            for dy in (-1.6, 1.6):
                pos.append(((sx, (iy - 1.0) * 6.6 + dy, SLAB_TOP + 0.006), 0.0))
    for ix in range(4):
        for sy in (-3.3, 3.3):
            for dx in (-1.6, 1.6):
                pos.append((((ix - 1.5) * 6.2 + dx, sy, SLAB_TOP + 0.006), math.pi / 2))
    pos = [c for c in pos if math.hypot(c[0][0], c[0][1]) > 5.6]       # keep the cone rock clear
    tc0 = cue(4, "लोहे", 0.6)
    for k, (loc, rz) in enumerate(pos):
        o = new_obj(uid("clamp"), clamp_me, loc, (0, 0, rz))
        sched(o, loc, fr(tc0 + 0.04 * k), fr(tc0 + 0.04 * k + 0.3), fin_rot=(0, 0, rz), style="pop")
        end = SEGS[4]["scene_end_frame"]
        o.location = loc
        o.keyframe_insert("location", frame=end-1)
        o.location.z = -100.0
        o.keyframe_insert("location", frame=end)
        vis_window(o, [(fr(tc0+.04*k), end)])
        if loc[:2] == (0.0, -8.2):
            S["hud_clamp"] = (Vector(loc) + Vector((0, 0, 0.06)), fr(tc0 + 0.04 * k + 0.3))
        add_event("clank", fr(tc0 + 0.04 * k + 0.3)/FPS, gain=RND.uniform(0.45, 0.8), pitch=RND.uniform(0.85, 1.25))


# --------------------------------------------------------------------------- temple: sanctum and shikhara
def tier_w(k):
    return TIER_W0 - TIER_DW * k


def tier_mesh(k):
    """One shikhara tier: tapered core + cruciform bhadra projections (+ a molded band every 2nd tier).
    Projections are inset 4 cm top and bottom and sit on planes no other face shares, so nothing Z-fights."""
    w = tier_w(k)
    h = TIER_H + 0.02
    bm = bmesh.new()
    core_w = w - 0.12
    add_box(bm, (0, 0, h / 2.0), (core_w, core_w, h))
    wb = 0.38 * w - 0.12
    p = 0.5 * (1.0 - 0.03 * k)
    # Inset exposed projection edges by 6 cm, while overlapping the inset core
    # by 6 cm so the joint stays fully stone-backed with no dark slit.
    depth = p + 0.06
    off = w / 2.0 + p / 2.0 - 0.09
    for sx, sy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        dims = (depth, wb, h - 0.13) if sx else (wb, depth, h - 0.13)
        add_box(bm, (sx * off, sy * off, h / 2.0), dims)
    if k % 2 == 0:
        add_cone(bm, (0, -core_w / 2.0 - 0.045, h / 2.0), 0.34, 0.34, 0.09, 20, 1,
                 rot=Matrix.Rotation(math.pi / 2.0, 3, "X"))
    if k % 2 == 1:
        # Raised stone belt is set well below the tier top to avoid coplanar
        # horizontal faces with the core and projection blocks.
        add_box(bm, (0, 0, h - 0.12), (w + 0.35, w + 0.35, 0.12))
    # Exposed east face: shallow, tapered abrasion marks crossing the dressing.
    # Each run stays within one plane of the projecting masonry.
    if k < 5:
        rng = random.Random(170+k)
        for yc, span, face_x in ((0, wb, off+depth/2),
                                 (-(core_w+wb)/4, (core_w-wb)/2, core_w/2)):
            for _ in range(12):
                length = rng.uniform(0.35, span*0.85)
                y0 = yc - span/2 + rng.uniform(0,span-length)
                z0 = rng.uniform(0.16,h-0.30)
                rise = length*rng.uniform(0.017,0.065)
                thickness = rng.uniform(0.009,0.026)
                points = [(y0,z0),(y0+length*0.29,z0+rise*0.25-thickness),
                          (y0+length,z0+rise),(y0+length*0.47,z0+rise*0.52+thickness)]
                face = bm.faces.new([bm.verts.new((face_x+0.003,y,z)) for y,z in points])
                face.material_index = 2
    return bm_to_mesh(bm, uid("tier"), [MAT["tier"], MAT["medallion"], MAT["striations"]], False)


def shukanasa_mesh():
    """Front niche shrine on the shikhara: moulded base, body, framed niche with a lingam, gable, pilasters."""
    fy = -5.5
    bm = bmesh.new()
    add_box(bm, (0, fy + 1.4 - 0.15, 10.55), (3.7, 2.8, 0.3))                        # base moulding
    add_box(bm, (0, fy + 1.25, 12.4), (3.3, 2.5, 3.4))                               # body
    for sx in (-1, 1):
        add_box(bm, (sx * 0.86, fy - 0.07, 12.2), (0.22, 0.14, 2.5), 1)              # niche frame, sides
        add_box(bm, (sx * 1.45, fy - 0.09, 12.2), (0.28, 0.18, 3.0))                 # mini pilasters
    add_box(bm, (0, fy - 0.07, 13.45), (1.98, 0.14, 0.25), 1)                        # frame, top
    add_box(bm, (0, fy - 0.07, 11.0), (1.98, 0.14, 0.25), 1)                         # frame, bottom
    add_box(bm, (0, fy - 0.03, 12.2), (1.45, 0.06, 2.25), 2)                         # dark niche panel
    add_sph(bm, (0, fy - 0.1, 11.7), (0.22, 0.22, 0.26), 1)                          # lingam
    add_prism(bm, (0, fy + 1.0, 14.1), 3.7, 1.1, 2.0, "y")                           # pediment
    add_sph(bm, (0, fy, 15.35), (0.18, 0.18, 0.18), 1)
    return bm_to_mesh(bm, "ShukanasaMesh", [MAT["tier"], MAT["brass"], MAT["niche"]], False)


def canopy_mesh():
    zs = TIER_H * N_TIERS + 4.75 - 0.02
    bm = bmesh.new()
    add_box(bm, (0, 0, zs + 0.22), (5.5, 5.5, 0.46), 3)
    add_box(bm, (0, 0, zs + 0.85), (3.8, 3.8, 1.15), 3)
    zg = zs + 0.48
    add_box(bm, (0, 0, zg), (7.6, 7.6, 0.22), 0)
    add_box(bm, (0, 0, zg + 0.02), (7.72, 7.72, 0.12), 4)
    for sx, sy in ((-3.3,-3.3),(-3.3,3.3),(3.3,-3.3),(3.3,3.3)):
        add_box(bm, (sx, sy, zs + 0.96), (0.24, 0.24, 0.86), 0)
        add_box(bm, (sx, sy, zs + 1.32), (0.32, 0.32, 0.14), 5)
    ze = zs + 1.48
    add_box(bm, (0, 0, ze), (8.4, 8.4, 0.24), 0)
    add_box(bm, (0, 0, ze - 0.02), (8.52, 8.52, 0.14), 5)
    add_box(bm, (0, 0, ze + 0.08), (8.58, 8.58, 0.09), 4)
    add_cone(bm, (0, 0, ze + 0.62), 5.85, 1.25, 1.05, 4, 1, rot=Matrix.Rotation(math.pi / 4.0, 3, "Z"))
    return bm_to_mesh(bm, "CanopyMesh", [MAT["wood"], MAT["brass"], MAT["wood"], MAT["tier"], MAT["blue_trim"], MAT["terracotta"]], False)


def finial_mesh():
    bm = bmesh.new()
    add_cone(bm, (0, 0, 0.25), 1.0, 1.0, 0.5, 24, 1)
    add_sph(bm, (0, 0, 1.2), (0.85, 0.85, 0.95), 0)
    add_cone(bm, (0, 0, 2.2), 0.25, 0.25, 0.4, 16, 0)
    add_cone(bm, (0, 0, 3.2), 0.4, 0.03, 1.8, 16, 0)
    return bm_to_mesh(bm, "FinialMesh", MAT["gold"], True)


def build_sanctum_and_shikhara():
    t0, t1 = seg_t0(5) + 0.1, seg_t1(5) - 0.55
    pieces = []
    z = SLAB_TOP - 0.02
    for i, (w, h) in enumerate(BASE_COURSES):
        hh = h + (0.02 if i else 0.04)
        bm = bmesh.new()
        add_box(bm, (0, 0, hh / 2.0), (w, w, hh))
        pieces.append((bm_to_mesh(bm, uid("basecourse"), MAT["wall"], False), (0, 0, z), 0.55))
        z += h + (0.0 if i else 0.02)
    base = SLAB_TOP + sum(h for _, h in BASE_COURSES)
    for k in range(N_TIERS):
        pieces.append((tier_mesh(k), (0, 0, base + k * TIER_H - 0.02), 0.45))
    pieces.append((shukanasa_mesh(), (0, 0, 0), 0.5))
    pieces.append((canopy_mesh(), (0, 0, 0), 0.6))
    pieces.append((finial_mesh(), (0, 0, 24.85), 0.5))
    S["tower_courses"] = []
    for (me, loc, dur), t in zip(pieces, spread(len(pieces), t0, t1)):
        if me.name.startswith("tier"):
            extent = max(v.co.y for v in me.vertices)
            S["tower_courses"].append((fr(t+dur),Vector((0,-extent,loc[2]+0.55))))
        elif me.name == "FinialMesh":
            S["tower_courses"].append((fr(t+dur),Vector((0,0,loc[2]+4.1))))
        o = new_obj(uid("shikhara"), me, loc)
        sched(o, loc, fr(t), fr(t + dur), drop_h=26, jitter=0.0)
        add_event("thud", t + dur, gain=0.6, pitch=0.85)
    # Temple flag: slim pole and saffron-red triangular pennant above the open gallery.
    pole_me = block_mesh(0.10, 0.10, 3.0, MAT["gold"], 0.025)
    flag_pole = new_obj(uid("flagpole"), pole_me, (0,0,28.6))
    sched(flag_pole, flag_pole.location, fr(t1), fr(t1 + 0.45), drop_h=2.0, jitter=0.0)
    fb = bmesh.new()
    vv = [fb.verts.new(p) for p in ((0,0,0),(1.9,0,-0.22),(0,0,-0.95))]
    fb.faces.new(vv)
    flag = new_obj(uid("red_flag"), bm_to_mesh(fb, "RedTempleFlag", mat_simple("TempleFlagRed",(0.72,0.035,0.025),rough=0.72), False),
                   (4.86,-0.12,30.0))
    flag.parent = flag_pole
    flag.location = (0,0,1.41)
    vis_window(flag,[(0,HOOK_END+1),(fr(t1+.45),None)])


# --------------------------------------------------------------------------- temple: mandapa, portal, stairs, path
def mandapa_walls_mesh():
    fy, wt, wh, hf, back = MANDAPA["fy"], MANDAPA["wt"], MANDAPA["wh"], MANDAPA["half"], MANDAPA["back"]
    zc = SLAB_TOP + wh / 2.0
    bm = bmesh.new()
    wpw = hf - 1.3
    for sx in (-1, 1):
        add_box(bm, (sx * (1.3 + wpw / 2.0), fy + wt / 2.0, zc), (wpw, wt, wh))              # front wall, either side of the portal
        side_len = (fy + wt) - back
        add_box(bm, (sx * (hf - wt / 2.0), (fy + wt + back) / 2.0, zc), (wt, -side_len, wh))  # side wall (starts behind the front wall)
    add_box(bm, (0, fy + wt / 2.0, SLAB_TOP + 3.7 + 0.45), (2.6, wt, 0.9))                    # lintel
    add_box(bm, (0, (fy + back) / 2.0, SLAB_TOP + wh + 0.15), (2 * hf + 0.4, -(fy - back) + 0.3 + 0.0, 0.3))  # eave cornice
    return bm_to_mesh(bm, "MandapaWalls", MAT["wall"], False)


def pilasters_mesh():
    fy, hf = MANDAPA["fy"], MANDAPA["half"]
    bm = bmesh.new()
    for x in (-5.5, -3.5, 3.5, 5.5):                                    # front pilasters
        # A continuous profiled shaft, embedded at the back and proud of the facade.
        prev = None
        for z, width, depth in ((3.0,.85,.45),(3.38,.85,.45),(3.42,.55,.3),
                                (6.98,.55,.3),(7.02,.85,.45),(7.3,.85,.45)):
            front, back = fy - depth - .06, fy + .035
            ring = [bm.verts.new((x + dx, y, z)) for dx,y in
                    ((-width/2,front),(width/2,front),(width/2,back),(-width/2,back))]
            if prev is None:
                bm.faces.new(ring[::-1])
            else:
                for i in range(4):
                    j = (i+1)%4
                    bm.faces.new((prev[i],prev[j],ring[j],ring[i]))
            prev = ring
        bm.faces.new(prev)
    for sx in (-1, 1):                                                  # side pilasters
        for y in (-12.8, -10.8, -8.8, -6.8):
            add_box(bm, (sx * (hf + 0.225), y, 3.2), (0.45, 0.85, 0.4))
            add_box(bm, (sx * (hf + 0.15), y, 5.2), (0.3, 0.55, 3.6))
            add_box(bm, (sx * (hf + 0.225), y, 7.15), (0.45, 0.85, 0.3))
    return bm_to_mesh(bm, "MandapaPilasters", MAT["wall"], False)


def portal_mesh():
    """Ornate entrance portal: three stepped frames, brass disc, threshold step."""
    fy = MANDAPA["fy"]
    bm = bmesh.new()
    # Sweep the stepped stone section around both jambs and the lintel.
    # Its recessed return overlaps the masonry only inside the solid wall.
    rings = []
    for w, z, setback in ((1.27,6.68,.09),(1.27,6.68,-.18),(1.50,6.90,-.18),
                          (1.52,6.92,-.30),(1.72,7.10,-.30),(1.74,7.12,-.42),
                          (1.96,7.30,-.42),(1.96,7.30,.09)):
        rings.append([bm.verts.new((x,fy+setback,h)) for x,h in
                      ((-w,SLAB_TOP-.02),(-w,z),(w,z),(w,SLAB_TOP-.02))])
    for idx,a in enumerate(rings):
        b = rings[(idx+1)%len(rings)]
        for j in range(3):
            face=bm.faces.new((a[j],a[j+1],b[j+1],b[j]))
            face.material_index=(3,3,2,2,1,1,1,0)[idx]
    for end in (0,3):
        bm.faces.new([r[end] for r in rings])
    bmesh.ops.recalc_face_normals(bm,faces=bm.faces[:])
    # Blind niches have a shadowed back and three raised, concentric archivolts.
    for x in (-4.49,4.49):
        def outline(radius,depth):
            arch=[(x+radius,4.12)]+[(x+radius*math.cos(j*math.pi/32),
                   5.63+radius*math.sin(j*math.pi/32)) for j in range(33)]+[(x-radius,4.12)]
            return [bm.verts.new((xx,fy-depth,zz)) for xx,zz in arch]
        inner=outline(.47,.06)
        bm.faces.new(inner).material_index=4
        for r0,r1,depth,material in ((.47,.55,.18,3),(.55,.65,.15,2),(.65,.78,.12,1)):
            back=outline(r0,.045)
            front=outline(r0,depth)
            outer=outline(r1,depth)
            for j in range(len(front)-1):
                bm.faces.new((back[j],back[j+1],front[j+1],front[j])).material_index=material
                bm.faces.new((front[j],front[j+1],outer[j+1],outer[j])).material_index=material
        add_box(bm,(x,fy-.14,4.12),(1.65,.34,.13),3)
    for j in range(-11,12):
        x=j*.50
        add_box(bm,(x,fy-.19,7.57),(.22,.38,.24),5)
        add_box(bm,(x,fy-.17,7.42),(.16,.29,.12),5)
    add_box(bm,(0,fy-.19,7.72),(11.85,.42,.11),5)
    add_box(bm,(0,fy-.52,7.61),(4.35,.23,1.05),3)
    add_box(bm,(0,fy-.55,SLAB_TOP+.06),(3.6,.9,.12))
    # Face UVs read left-to-right when viewed from the approach (south).
    mat,nt,shader=mat_new("Jai Shree Kedar enamel")
    tex=nn(nt,"ShaderNodeTexImage")
    tex.image=bpy.data.images.load(str(LAYOUT.board),check_existing=True)
    tex.image.pack()
    lk(nt,tex.outputs["Color"],shader.inputs["Base Color"])
    lk(nt,tex.outputs["Color"],shader.inputs["Emission Color"])
    shader.inputs["Emission Strength"].default_value=.18
    shader.inputs["Roughness"].default_value=.55
    uv=bm.loops.layers.uv.verify()
    face=bm.faces.new([bm.verts.new((u*4.27-2.135,fy-.642,7.115+v*.99))
                       for u,v in ((0,0),(1,0),(1,1),(0,1))])
    face.material_index=6
    for loop,xy in zip(face.loops,((0,0),(1,0),(1,1),(0,1))):
        loop[uv].uv=xy
    return bm_to_mesh(bm,"MandapaPortal",[MAT["wall"],MAT["blue_trim"],MAT["vermilion"],
                      MAT["ochre"],MAT["niche"],MAT["roof"],mat],False)


def mandapa_roof_mesh():
    fy, back, hf = MANDAPA["fy"], MANDAPA["back"], MANDAPA["half"]
    th = math.radians(22.0)
    yc = (fy + back) / 2.0
    length = abs(back - fy) + 0.8
    hp = hf + 0.45
    base_z = SLAB_TOP + MANDAPA["wh"] + 0.28
    rise = hf * math.tan(th)
    ridge_z = base_z + rise
    bm = bmesh.new()
    for gy in (fy + 0.32, back - 0.32):
        add_prism(bm, (0, gy, base_z - 0.04), 2 * hf, rise, 0.62, "y", 2)
    slope_w = hp / math.cos(th)
    for sgn in (-1, 1):
        ang = sgn * th
        cz = ridge_z - (hp / 2.0) * math.tan(th)
        add_box(bm, (sgn * hp / 2.0, yc, cz), (slope_w, length, 0.32), 0, Matrix.Rotation(ang, 3, "Y"))
        add_box(bm, (sgn * hp / 2.0, fy - 0.36, cz + 0.04), (slope_w + 0.12, 0.16, 0.22), 3, Matrix.Rotation(ang, 3, "Y"))
    add_box(bm, (0, yc, ridge_z + 0.08), (0.48, length + 0.1, 0.24), 3)
    rot_x = Matrix.Rotation(math.pi / 2.0, 3, "X")
    # A shallow lotus relief is carved into the circular gable boss.
    med_z=base_z+1.13
    for radius,depth in ((.92,.13),(.84,.20),(.72,.25)):
        add_cone(bm,(0,fy-depth,med_z),radius,radius,.12,48,4,rot=rot_x)
    for k in range(12):
        angle=k*math.tau/12
        x,z=.43*math.sin(angle),med_z+.43*math.cos(angle)
        add_cone(bm,(x,fy-.33,z),.18,.08,.075,8,4,scale=(.76,1.63,1),
                 rot=Matrix.Rotation(angle,3,"Y") @ rot_x)
    add_cone(bm,(0,fy-.35,med_z),.17,.17,.09,24,4,rot=rot_x)
    for sign in (-1,1):
        add_box(bm,(sign*hp,yc,base_z-.13),(.17,length,.16),3)
    return bm_to_mesh(bm,"MandapaRoof",[MAT["tier"],MAT["brass"],MAT["wall"],
                      MAT["blue_trim"],MAT["medallion"]],False)


def door_leaf_mesh(w, d, h, hinge_dir):
    bm = bmesh.new()
    add_box(bm, (hinge_dir * w / 2.0, 0, 0), (w, d, h))
    for z in (-1.2, 0.0, 1.2):
        add_box(bm, (hinge_dir * w / 2.0, 0, z), (w + 0.02, d + 0.04, 0.12), 1)
    add_sph(bm, (hinge_dir * w * 0.85, -d / 2.0 - 0.03, 0.0), (0.07, 0.04, 0.07), 1)
    return bm_to_mesh(bm, uid("leaf"), [MAT["wood"], MAT["brass"]], False)


STAIR_START, TREAD, TREAD_COUNT = -23.9, 0.64, 14


def tread_height(k):
    y = STAIR_START+(k+1)*TREAD
    level = 0.42+k*.205
    for edge,top in ((-21.2,.8),(-19.7,1.625),(-18.2,2.45),(-15.57,3.0)):
        if y >= edge:
            level = max(level,top+0.03)
    return min(3.085,level)


def walking_surface(x,y):
    if y < STAIR_START:
        row = -19.2 - (math.floor((-19.2-y)/2)*2+1)
        return ground_h(math.copysign(PATH_HALF/2,x),row)+.275
    k = min(TREAD_COUNT-1,math.floor((y-STAIR_START)/TREAD))
    return tread_height(k)


def stairs_mesh():
    bm = bmesh.new()
    for k in range(TREAD_COUNT):
        h = tread_height(k)
        y = STAIR_START+(k+.5)*TREAD
        add_box(bm,(0,y,(h-.2)/2),(2*PATH_HALF,TREAD,h+.2))
    return bm_to_mesh(bm,"Stairs",winter_plinth(MAT["slab"]),False)


def path_chunk_mesh(y_start, y_end):
    """Dressed stone pavers with low curb walls and end piers."""
    bm = bmesh.new()
    length = abs(y_end - y_start)
    rows = max(1, int(round(length / 2.0)))
    row_d = length / rows
    sgn = -1.0 if y_end < y_start else 1.0
    for r in range(rows):
        yc = y_start + sgn * (r + 0.5) * row_d
        for cx in (-PATH_HALF / 2.0, PATH_HALF / 2.0):
            gz = ground_h(cx, yc)
            add_box(bm, (cx, yc, gz + 0.125), (PATH_HALF - 0.08, row_d - 0.05, 0.3), RND.randint(0, 1))
    ym = (y_start + y_end) / 2.0
    for sx in (-1, 1):
        gz = ground_h(sx * 3.75, ym)
        add_box(bm, (sx * 3.75, ym, gz + 0.35), (0.4, length - 0.9, 0.7), 2)
        for ye in (y_start, y_end):
            gze = ground_h(sx * 3.75, ye)
            add_box(bm, (sx * 3.75, ye, gze + 0.45), (0.7, 0.7, 0.95), 2)
    if "winter_pavers" not in S:
        materials = []
        for base in (MAT["slab"], MAT["slab2"]):
            mat = base.copy()
            nt = mat.node_tree
            color = nt.nodes.get("Principled BSDF").inputs["Base Color"]
            mix = nn(nt, "ShaderNodeMixRGB")
            if color.is_linked:
                lk(nt, color.links[0].from_socket, mix.inputs[1])
            else:
                mix.inputs[1].default_value = color.default_value
            mix.inputs[2].default_value = rgba((0.82, 0.86, 0.95))
            tex = nn(nt, "ShaderNodeTexNoise")
            lk(nt, nn(nt, "ShaderNodeTexCoord").outputs["Object"], tex.inputs["Vector"])
            tex.inputs["Scale"].default_value = 1.25
            frost = nn(nt, "ShaderNodeValToRGB")
            frost.color_ramp.elements[0].position = 0.25
            frost.color_ramp.elements[1].position = 0.54
            lk(nt, tex.outputs["Fac"], frost.inputs["Fac"])
            season = nn(nt, "ShaderNodeMath")
            season.operation = "MULTIPLY"
            lk(nt, frost.outputs["Color"], season.inputs[0])
            for sid, value in ((1, 0), (7, 0), (8, 1), (9, 0)):
                season.inputs[1].default_value = value
                season.inputs[1].keyframe_insert("default_value", frame=SEGS[sid]["scene_start_frame"])
                season.inputs[1].keyframe_insert("default_value", frame=SEGS[sid]["scene_end_frame"]-1)
            season.inputs[1].default_value = 1
            season.inputs[1].keyframe_insert("default_value", frame=fr(seg_t0(7) + 1.5))
            season.inputs[1].keyframe_insert("default_value", frame=SEGS[9]["scene_start_frame"] - 1)
            lk(nt, season.outputs[0], mix.inputs[0])
            lk(nt, mix.outputs[0], color)
            materials.append(mat)
        S["winter_pavers"] = materials + [MAT["wall"]]
    return bm_to_mesh(bm, uid("path"), S["winter_pavers"], False)


def pedestal_mesh():
    bm = bmesh.new()
    add_box(bm, (0, 0, 0.35), (3.0, 4.2, 0.9))
    add_box(bm, (0, 0, 1.05), (2.5, 3.6, 0.5))
    add_box(bm, (0, 0, 1.36), (2.8, 3.9, 0.12))
    return bm_to_mesh(bm, "NandiPedestal", MAT["plinth"], False)


def nandi_mesh():
    bm = bmesh.new()
    def loft(sections):
        # Elliptical cross sections along a curved spine, from rump to muzzle.
        rings=[]
        for y,z,rx,rz in sections:
            rings.append([bm.verts.new((rx*math.cos(a*math.tau/32),y,z+rz*math.sin(a*math.tau/32)))
                          for a in range(32)])
        bm.faces.new(rings[0])
        for rear,front in zip(rings,rings[1:]):
            for k in range(32):
                bm.faces.new((rear[k],front[k],front[k-1],rear[k-1]))
        bm.faces.new(rings[-1][::-1])

    loft([(-1.57,.73,.12,.17),(-1.46,.80,.52,.54),(-1.15,.87,.78,.70),
          (-.57,.91,.83,.77),(.02,.93,.79,.78),(.40,1.09,.69,.91),
          (.61,1.18,.54,.95),(.80,1.18,.46,.79),(1.00,1.28,.39,.56),
          (1.17,1.51,.36,.53),(1.34,1.73,.40,.46),(1.56,1.76,.39,.40),
          (1.76,1.68,.32,.31),(1.98,1.57,.29,.21),(2.08,1.57,.23,.15)])
    def sweep(points,radii):
        # Taper and turn within one section mesh to retain the horn and leg contours.
        rings=[]
        for i,(point,radius) in enumerate(zip(points,radii)):
            axis=Vector(points[min(i+1,len(points)-1)])-Vector(points[max(0,i-1)])
            orient=axis.to_track_quat("Z","Y").to_matrix()
            rings.append([bm.verts.new(Vector(point)+orient @ Vector((
                radius[0]*math.cos(a*math.tau/16),radius[1]*math.sin(a*math.tau/16),0)))
                          for a in range(16)])
        bm.faces.new(rings[0])
        for prev,nxt in zip(rings,rings[1:]):
            for k in range(16):
                bm.faces.new((prev[k],prev[k-1],nxt[k-1],nxt[k]))
        bm.faces.new(rings[-1][::-1])

    for side in (-1,1):
        def sided(points):
            return [(side*x,y,z) for x,y,z in points]
        sweep(sided([(.26,1.36,2.02),(.333,1.347,2.130),(.375,1.297,2.221),
                     (.366,1.235,2.302),(.328,1.201,2.359)]),
              [(.115,.13),(.088,.087),(.061,.065),(.036,.039),(.007,.007)])
        sweep(sided([(.28,1.37,1.91),(.48,1.33,1.91),(.66,1.23,1.85),(.73,1.19,1.81)]),
              [(.09,.11),(.09,.14),(.058,.09),(.014,.018)])
        add_sph(bm,(side*.348,1.59,1.85),(.061,.083,.049))
        # Rear haunch folds over the hock; the front cannon folds back under the brisket.
        add_sph(bm,(side*.60,-.86,.52),(.33,.62,.48),sub=3)
        sweep(sided([(.61,-1.06,.51),(.78,-.74,.27),(.79,-.35,.20),(.72,-.09,.20)]),
              [(.21,.22),(.17,.16),(.13,.13),(.12,.13)])
        sweep(sided([(.49,.57,.82),(.59,.94,.47),(.65,1.17,.26),(.66,.99,.18),(.68,.50,.16)]),
              [(.22,.24),(.18,.19),(.16,.15),(.14,.13),(.11,.12)])
    sweep([(.05,-1.39,1.17),(.27,-1.48,.88),(.50,-1.44,.54),(.62,-1.25,.31)],
          [(.09,.095),(.078,.07),(.068,.065),(.11,.12)])
    bmesh.ops.recalc_face_normals(bm,faces=bm.faces[:])
    base_z=min(v.co.z for v in bm.verts)
    for v in bm.verts:
        v.co.z-=base_z
    return bm_to_mesh(bm, "NandiMesh", MAT["nandi"], True)


def build_mandapa_and_approach():
    t0 = seg_t0(6) + 0.15
    fy = MANDAPA["fy"]
    dark = mat_simple("Sanctum interior charcoal", (.008,.006,.004), rough=.96)
    chamber = bmesh.new()
    back = fy+5.7
    inner_front = fy + .28
    center = (inner_front+back)/2
    add_box(chamber,(0,back,5.2),(5.6,.28,4.6))
    for side in (-1,1):
        add_box(chamber,(side*2.69,center,5.2),(.22,back-inner_front,4.6))
    for level in (SLAB_TOP+.04,7.49):
        add_box(chamber,(0,center,level),(5.6,back-inner_front,.16))
    chamber_obj = new_obj(uid("sanctum_interior"),bm_to_mesh(chamber,"Dark Sanctum Interior",dark,False))
    vis_window(chamber_obj,[(0,HOOK_END+1),(fr(t0),None)])
    lit = [(fr(t0+2.1),SEGS[7]["scene_end_frame"]),(SEGS[10]["scene_start_frame"],None)]

    def key_lamplight(owner, field, strength):
        keys = [(0,0.0)]
        for start,end in lit:
            keys.extend(((start-1,0.0),(start,strength)))
            if end is not None:
                keys.extend(((end-1,strength),(end,0.0)))
        for frame,value in keys:
            setattr(owner,field,value)
            owner.keyframe_insert(field,frame=frame)

    # A recessed luminous plaster wall gives the doorway depth, including at wide angles.
    amber, nt, shader = mat_new("Sanctum reflected lamplight")
    coords = nn(nt,"ShaderNodeTexCoord")
    dist = nn(nt,"ShaderNodeVectorMath",operation="DISTANCE")
    lk(nt,coords.outputs["Generated"],dist.inputs[0])
    dist.inputs[1].default_value=(.5,0,.42)
    tones = nn(nt,"ShaderNodeValToRGB")
    tones.color_ramp.elements[0].color=rgba((1.0,.39,.048))
    tones.color_ramp.elements[1].position=.62
    tones.color_ramp.elements[1].color=rgba((.13,.026,.003))
    lk(nt,dist.outputs["Value"],tones.inputs[0])
    lk(nt,tones.outputs[0],shader.inputs["Emission Color"])
    key_lamplight(shader.inputs["Emission Strength"],"default_value",1.9)
    shader.inputs["Base Color"].default_value=rgba((.23,.085,.018))
    wall = new_obj("Sanctum amber recess",block_mesh(5.3,.04,4.2,amber,0),
                   (0,back-.18,5.18))
    vis_window(wall,lit)
    interior = make_light("Sanctum golden spill","POINT",420,(1,.44,.11),(0,fy+1.65,5.05))
    interior.data.shadow_soft_size=.65
    key_lamplight(interior.data,"energy",420)
    vis_window(interior,lit)
    steps = [("MandapaWalls", mandapa_walls_mesh(), 0.55), ("Pilasters", pilasters_mesh(), 0.45),
             ("Portal", portal_mesh(), 0.45), ("Roof", mandapa_roof_mesh(), 0.6), ("Stairs", stairs_mesh(), 0.5)]
    for i, (nm, me, dur) in enumerate(steps):
        o = new_obj(uid(nm), me)
        t = t0 + 0.38 * i
        sched(o, (0, 0, 0), fr(t), fr(t + dur), drop_h=3.5, jitter=0.0)
        add_event("thud", t + dur, gain=0.8, pitch=0.8)

    # inward-swinging doors: hinged inside the opening, recessed 28 cm behind the masonry face
    open_a = math.radians(100.0)
    S["doors"] = []
    hinge_x, y_door, z_door = 1.22, fy + MANDAPA["wt"] - 0.15 - 0.0, SLAB_TOP + 1.85
    for side in (-1, 1):
        o = new_obj(uid("door"), door_leaf_mesh(1.18, 0.14, 3.6, -side))
        loc = (side * hinge_x, y_door, z_door)
        rot = (0, 0, side * -open_a if side < 0 else -open_a * 1.0)
        rot = (0, 0, open_a if side < 0 else -open_a)         # left leaf swings +Y (inward), right leaf swings +Y too
        sched(o, loc, fr(t0 + 1.6), fr(t0 + 2.1), fin_rot=rot, drop_h=8, jitter=0.05)
        S["doors"].append((o, loc, rot))

    flame = next(n for n in MAT["lantern"].node_tree.nodes if n.type=="BSDF_PRINCIPLED")
    key_lamplight(flame.inputs["Emission Strength"],"default_value",30)
    for side in (-1, 1):
        bm = bmesh.new()
        add_cone(bm, (0,0,0.20), 0.18, 0.075, 0.40, 16)
        add_cone(bm, (0,0,0.46), 0.12, 0.30, 0.17, 20)
        add_sph(bm, (0,0,0.67), (0.085,0.074,0.19), 1)
        lamp = new_obj(uid("Diya"), bm_to_mesh(bm, uid("diya"), [MAT["brass"], MAT["lantern"]], True),
                       (side*0.86, fy+1.18, SLAB_TOP+0.03))
        vis_window(lamp,lit)
        light = make_light(uid("DiyaLight"), "POINT", 135, (1,0.40,0.095),
                           (side*0.86, fy+1.18, SLAB_TOP+0.80))
        light.data.shadow_soft_size = 0.24
        key_lamplight(light.data,"energy",135)
        vis_window(light,lit)

    # dressed approach path with curb walls, laid down from the stairs outward
    ped = new_obj(uid("pedestal"), pedestal_mesh(), (0, PED["y"], ground_h(0, PED["y"])))
    tp = t0 + 0.3
    sched(ped, ped.location, fr(tp), fr(tp + 0.5), drop_h=10, jitter=0.05)
    add_event("thud", tp + 0.5, gain=0.9, pitch=0.9)
    y = -19.2
    for i in range(9):
        o = new_obj(uid("pathchunk"), path_chunk_mesh(y, y - 8.0))
        t = t0 + 0.2 + 0.22 * i
        sched(o, (0, 0, 0), fr(t), fr(t + 0.45), drop_h=6, jitter=0.0)
        add_event("thud", t + 0.45, gain=0.35, pitch=1.1)
        y -= 8.0

    hero_frame = (SEGS[6]["scene_start_frame"] + SEGS[6]["scene_end_frame"]) // 2
    S["nandi_cut"] = hero_frame
    nd = new_obj("Nandi", nandi_mesh(), (0, PED["y"], ground_h(0, PED["y"]) + 1.42))
    union = nd.modifiers.new("Join carved anatomy","REMESH")
    union.mode="VOXEL"
    union.voxel_size=.030
    union.use_smooth_shade=True
    polish=nd.modifiers.new("Soften carving seams","SMOOTH")
    polish.factor=.68
    polish.iterations=4
    S["nandi_target"] = nd.location.copy() + Vector((0,.15,1.28))
    sched(nd, nd.location.copy(), hero_frame-fr(.48), hero_frame-1, style="seat")
    add_event("thud",(hero_frame-1)/FPS,gain=.75,pitch=.75)

    tcl = cue(7, "कपाट", 0.45)                                 # doors close at winter's start
    for o, loc, rot in S["doors"]:
        o.location, o.rotation_euler = loc, rot
        o.keyframe_insert("rotation_euler", frame=fr(tcl))
        o.rotation_euler = (0, 0, 0)
        o.keyframe_insert("rotation_euler", frame=fr(tcl + 1.3))
        o.keyframe_insert("rotation_euler", frame=SEGS[10]["scene_start_frame"]-1)
        o.rotation_euler = rot
        o.keyframe_insert("rotation_euler", frame=SEGS[10]["scene_start_frame"])
    add_event("thud", tcl + 1.3, gain=0.8, pitch=0.7)


# --------------------------------------------------------------------------- ice dome, town, procession, weather
def build_ice_dome():
    start, end = SEGS[8]["scene_start_frame"], SEGS[8]["scene_end_frame"]
    # A valley tongue fed from the north. Its irregular toe and lateral
    # margins taper into terrain, while longitudinal ridges survive the melt.
    xs, ys = range(-35,36), range(-45,81)
    def surface(x, y):
        bend = 2.8*math.sin(y*.064)
        cross = (x-bend)/22
        toe = -37 + 10*cross**2 + 1.6*math.sin(x*.19)
        margin = sstep((1-abs(cross))/.44)*sstep((y-toe)/19)
        n = noise.fractal(Vector((x*.16,y*.086,2.3)),.55,2,4)
        ridge = math.sin(x*.67 + .9*math.sin(y*.15) + .5*n)
        fissure = max(0,math.cos(y*.57+x*.24+.7*n))**9
        return -1.5 + margin*(21.5+.043*y+1.45*ridge+1.9*n-1.65*fissure)

    mesh = grid_mesh(xs,ys,surface,"Glacier tongue",MAT["ice"],True)
    # Close the exposed margin and bed so oblique views see solid ice.
    bm = bmesh.new()
    bm.from_mesh(mesh)
    rim = [edge for edge in bm.edges if edge.is_boundary]
    skirt = bmesh.ops.extrude_edge_only(bm,edges=rim)["geom"]
    for v in skirt:
        if isinstance(v,bmesh.types.BMVert):
            v.co.z = -4
    bed = [e for e in skirt if isinstance(e,bmesh.types.BMEdge) and e.is_boundary]
    bmesh.ops.holes_fill(bm,edges=bed)
    bmesh.ops.recalc_face_normals(bm,faces=list(bm.faces))
    bm.to_mesh(mesh)
    bm.free()
    tongue = new_obj("Burial glacier",mesh)
    # Lower the melt surface past the actual (static) striations. The east
    # wall emerges first and ice remains banked farther up-valley.
    tongue.shape_key_add(name="Buried")
    melt = tongue.shape_key_add(name="Retreated")
    for v in melt.data:
        x,y,z = v.co
        if z > -1.5:
            remnant = 1.9 + 3.8*sstep((y-6)/35) + .55*math.sin(x*.28+y*.21)
            v.co.z = min(z, remnant + .035*z)
    for frame,amount in ((start,0),(fr(cue(8,"बारीक",.16)),.09),
                         (fr(cue(8,"ग्लेशियर",.42)),.62),
                         (fr(cue(8,"माना",.63)),.88),(end-1,1)):
        melt.value = amount
        melt.keyframe_insert("value",frame=frame)
    vis_window(tongue,[(start,end)])
    t0 = cue(8,"400",.65)
    add_event("rumble", t0, gain=.35, t1=min(t0+2.5,seg_t1(8)))


def house_mesh(w, d, h, roofmat):
    bm = bmesh.new()
    add_box(bm, (0, 0, h / 2.0), (w, d, h))
    r = 0.35 * w
    a = [bm.verts.new(p) for p in ((-w / 2, -d / 2, h), (w / 2, -d / 2, h), (w / 2, d / 2, h), (-w / 2, d / 2, h),
                                    (-w / 2, 0, h + r), (w / 2, 0, h + r))]
    fs = [bm.faces.new(f) for f in ((a[0], a[1], a[5], a[4]), (a[2], a[3], a[4], a[5]), (a[0], a[4], a[3]), (a[1], a[2], a[5]))]
    bmesh.ops.recalc_face_normals(bm, faces=fs)
    for face in fs:
        face.material_index = 1
    for side in (-1, 1):
        add_box(bm, (side * w * 0.245, 0, h + r * 0.51),
                (math.sqrt((w*0.53)**2 + r**2), d + 0.38, 0.24), 1,
                Matrix.Rotation(side * math.atan2(r, w*0.53), 3, "Y"))
    add_box(bm, (0, 0, .34), (w+.12, d+.12, .68), 2)
    for facing in (-1, 1):
        wall = facing*d/2
        add_box(bm, (0, wall, h-.18), (w+.22, .19, .21), 3)
        add_box(bm, (0, wall, h*.21), (w*.22, .18, h*.42), 3)
        for side in (-1, 1):
            x = side*w*.28
            z = h*.62
            add_box(bm, (x, wall, z), (w*.19, .18, h*.20), 3)
            add_box(bm, (x, wall+facing*.10, z+.012), (w*.146, .036, h*.155), 4)
            add_box(bm, (x, wall+facing*.139, z), (.08, .035, h*.155), 3)
            add_box(bm, (x, wall+facing*.12, z-h*.092), (w*.216, .23, .11), 3)
    return bm_to_mesh(bm, uid("house"),
                      [MAT["house_wall"], roofmat, MAT["house_base"], MAT["house_trim"], MAT["house_window"]], False)


def house_flood_motion(house, foundation, depth, yaw, sid, flow, rng):
    start = SEGS[sid]["scene_start_frame"]
    end = SEGS[sid]["scene_end_frame"]
    offset = .45 if sid == 1 else .85
    x, y, z = foundation
    # Sample the upstream wall at the same times as the baked water mesh.
    edge_x, edge_y = x - .5*depth*math.sin(yaw), y + .5*depth*math.cos(yaw)
    ground = ground_h(edge_x, edge_y)
    water = []
    step = .30
    stride = fr(step)
    for index in range(math.ceil((end-start)/stride)+1):
        t = index*step
        d = flood_depth(edge_x, edge_y, t, flow)
        water.append(flood_surface(edge_x, edge_y, t, flow, ground, d, offset))

    def key(frame, location, rotation):
        house.location = location
        house.rotation_euler = rotation
        house.keyframe_insert("location", frame=frame)
        house.keyframe_insert("rotation_euler", frame=frame)

    key(start, foundation, (0, 0, yaw))
    wet_since = None
    for frame in range(start, end):
        index, sub = divmod(frame-start, stride)
        if lerp(water[index], water[index+1], sub/stride) <= max(z, ground):
            wet_since = None
        elif wet_since is None:
            wet_since = frame
        elif frame-wet_since >= fr(2.0):
            break
    else:
        return start, end

    release = frame
    key(release, foundation, (0, 0, yaw))
    duration = fr(rng.uniform(2.65, 3.35))
    distance = rng.uniform(48, 68)
    drift = rng.uniform(-3.5, 3.5)
    roll = rng.uniform(-.48, .48)
    twist = rng.uniform(-.45, .45)
    for frame in range(release+1, min(end, release+duration+1)):
        u = (frame-release)/duration
        travel = u*u*(2-u)
        xx, yy = x + drift*travel, y - distance*travel
        t = (frame-start)/stride*step
        surface = flood_surface(xx, yy, t, flow, ground_h(xx, yy),
                                flood_depth(xx, yy, t, flow), offset)
        lift = sstep(u/.30)
        # Initially buoyant, the rolling wreck disappears beneath the torrent.
        zz = lerp(z, surface-.65, lift) - 10*sstep((u-.72)/.28)
        pitch = 1.1*sstep(u) + .16*math.sin(3*math.pi*u)*lift
        key(frame, (xx, yy, zz), (pitch, roll*lift, yaw+twist*travel))
    return start, min(end, release+duration+1)


def dry_foundation_x(x,y,w,d,yaw,occupied):
    # Bound the rotated roof and clip each river quad against its expanded Y span.
    c,s = abs(math.cos(yaw)),abs(math.sin(yaw))
    hx = (w*c+d*s)/2+.4
    hy = (w*s+d*c)/2+.4
    blocked = []
    for a,b in S["river_quads"]:
        corners = (a[:2],a[2:],b[2:],b[:2])
        xs = []
        for (x0,y0),(x1,y1) in zip(corners,corners[1:]+corners[:1]):
            if abs(y0-y)<=hy+3.5:
                xs.append(x0)
            for limit in (y-hy-3.5,y+hy+3.5):
                if min(y0,y1)<limit<max(y0,y1):
                    xs.append(lerp(x0,x1,(limit-y0)/(y1-y0)))
        if xs:
            blocked.append((min(xs)-hx-3.5,max(xs)+hx+3.5))
    blocked.extend((xx-rx-hx-1,xx+rx+hx+1) for xx,yy,rx,ry in occupied
                   if abs(y-yy)<hy+ry+1)
    blocked.append((-5-hx,5+hx))
    choices = [x]+[edge for interval in blocked for edge in interval]
    result = min((v for v in choices if v*x>0 and all(not lo<v<hi for lo,hi in blocked)),
                 key=lambda v:abs(v-x))
    occupied.append((result,y,hx,hy))
    return result


def build_town():
    # Identical buildings and foundations in both flood reconstructions. Keep a
    # central processional street; houses occupy staggered terraces on each side.
    occupied = []
    rng=random.Random(308)
    for row in range(6):
        for col in range(4):
            side = -1 if col < 2 else 1
            x = side*(10.5+9*(col%2)+rng.uniform(-1.1,1.1))
            y = -27.5-row*9.4+rng.uniform(-1.7,1.7)
            color=("red","teal","blue","slate")[(col+row)%4]
            width, depth, height = rng.uniform(4.7,6.4), rng.uniform(5,6.7), rng.uniform(4.3,5.8)
            yaw = rng.uniform(-.13,.13)
            x = dry_foundation_x(x,y,width,depth,yaw,occupied)
            base = (x, y, terrain_surface_z(x,y))
            house = new_obj(uid("house"), house_mesh(width, depth, height, MAT["roof_"+color]),
                            base, (0,0,yaw))
            motion = random.Random(4100 + 4*row + col)
            windows = [house_flood_motion(house, base, depth, yaw, sid, flow, motion)
                       for sid, flow in ((1, S["PA"]), (9, S["PB"]))]
            vis_window(house, windows)

    # Cluster embedded stones away from foundations, the river and procession.
    rng = random.Random(743)
    for cx, cy in ((-32,-31),(35,-37),(-43,-50),(37,-64),(-47,-83),(44,-92)):
        for _ in range(9):
            x, y = cx+rng.uniform(-4,4), cy+rng.uniform(-5,5)
            if any(abs(x-hx)<rx+1.0 and abs(y-hy)<ry+1.0 for hx,hy,rx,ry in occupied):
                continue
            if any(min(a[0],a[2],b[0],b[2])-1<x<max(a[0],a[2],b[0],b[2])+1
                   and min(a[1],a[3],b[1],b[3])-1<y<max(a[1],a[3],b[1],b[3])+1
                   for a,b in S["river_quads"]):
                continue
            scale = rng.uniform(.22,.71)
            new_obj(uid("meadow cobble"), rng.choice(S["rock_variants"]),
                    (x,y,terrain_surface_z(x,y)+.16*scale),
                    (0,0,rng.uniform(0,math.tau)), (scale,scale*.82,scale*.54))


def cyl_mesh(name, r1, r2, h, mat, seg=24):
    bm = bmesh.new()
    add_cone(bm, (0, 0, 0), r1, r2, h, seg)
    return bm_to_mesh(bm, name, mat, True)


def build_procession():
    t0, t1 = seg_t0(7), seg_t1(7)
    start, end = SEGS[7]["scene_start_frame"], SEGS[7]["scene_end_frame"]
    legs = []
    doli = link_obj(bpy.data.objects.new("Doli", None))
    bm = bmesh.new()
    teak, silver, gold, red, orange, yellow, flame, ink = range(8)
    mats = [mat_simple("Waxed dark teak", (.105,.032,.012), rough=.28, coat=.35),
            mat_simple("Hammered silver", (.80,.84,.88), rough=.26, metal=.78),
            MAT["gold"], cloth_mat((.35,.008,.027)), cloth_mat((.98,.20,.012)),
            cloth_mat((1,.58,.018)), mat_simple("Diya flame", (1,.48,.04),
            emission=(1,.35,.025), strength=5), MAT["dark"]]

    def orb(x,y,z,rx,ry,rz,material):
        add_sph(bm,(x,y,z),(rx,ry,rz),material)

    # Turned dandi and brass ferrules sit directly on the inner shoulders.
    along_y = Matrix.Rotation(math.pi/2,3,"X")
    for x in (-.69,.69):
        add_cone(bm,(x,0,1.54),.056,.056,4.08,24,teak,rot=along_y)
        for y in (-2,2):
            add_cone(bm,(x,y,1.54),.06,.06,.09,20,gold,rot=along_y)
    for z,w,d,h,material in ((1.62,1.58,1.38,.07,silver),(1.70,1.54,1.34,.12,teak),
                             (1.78,1.64,1.44,.05,gold)):
        add_box(bm,(0,0,z),(w,d,h),material)
    for side in (-1,1):
        for i in range(-5,6):
            x=i*.133
            orb(x,side*.673,1.70,.050,.018,.043,silver)
            orb(side*.77,x*.85,1.70,.018,.048,.043,gold)
    orb(0,0,1.87,.54,.45,.115,red)
    # Seated figure, knees in lotus posture and hands resting on the lap.
    orb(0,0,2.20,.265,.18,.32,silver)
    for side in (-1,1):
        orb(side*.18,-.05,1.99,.23,.16,.11,gold)
        orb(side*.235,-.055,2.21,.083,.10,.18,silver)
        orb(side*.18,-.155,2.09,.115,.085,.06,gold)
    for i in range(13):
        u=(i-6)/6
        orb(.225*u,-.175+.067*u*u,2.16+.17*u*u,.035,.035,.035,orange if i%3 else yellow)
    orb(0,-.189,2.29,.065,.023,.077,gold)

    # Four compass-facing masks share the crown with the fifth, upward-facing mask.
    def mask(center, orientation):
        def relief(offset, radii, material):
            origin=Vector(center)+orientation @ Vector(offset)
            vertices=bmesh.ops.create_icosphere(bm,subdivisions=2,radius=1)["verts"]
            for v in vertices:
                v.co=origin+orientation @ Vector(tuple(v.co[j]*radii[j] for j in range(3)))
            _tag(vertices,material)
        relief((0,0,0),(.149,.122,.182),silver)
        for side in (-1,1):
            relief((side*.054,-.110,.028),(.036,.012,.012),ink)
            relief((side*.134,-.018,-.055),(.022,.024,.043),gold)
        relief((0,-.122,-.002),(.023,.037,.050),silver)
        relief((0,-.109,-.073),(.042,.011,.009),gold)
        relief((0,-.105,.081),(.013,.013,.030),red)
    for k in range(4):
        angle=k*math.pi/2
        mask((.135*math.sin(angle),-.135*math.cos(angle),2.55),Matrix.Rotation(angle,3,"Z"))
    mask((0,0,2.75),Matrix.Rotation(-math.pi/2,3,"X"))
    add_cone(bm,(0,0,2.70),.26,.235,.073,32,gold)
    for i in range(12):
        a=i*math.tau/12
        add_cone(bm,(.216*math.cos(a),.216*math.sin(a),2.805),.061,.009,.19,10,silver)

    # Brass columns, velvet roof panels, stitched ribs and scalloped genda swags.
    corners=[(-.73,-.62),(.73,-.62),(.73,.62),(-.73,.62)]
    for i,(x,y) in enumerate(corners):
        add_cone(bm,(x,y,2.41),.035,.035,1.22,20,gold)
        for z in (1.87,2.92):
            add_cone(bm,(x,y,z),.065,.059,.11,20,gold)
        x1,y1=corners[(i+1)%4]
        left=(x*1.16,y*1.16,3.04)
        right=(x1*1.16,y1*1.16,3.04)
        peak=(0,0,3.49)
        for j in range(6):
            v0=Vector(left).lerp(Vector(right),j/6)
            v1=Vector(left).lerp(Vector(right),(j+1)/6)
            face=bm.faces.new([bm.verts.new(v) for v in (v0,v1,peak)])
            face.material_index=orange if j in (0,5) else red
        add_beam(bm,left,right,.062,gold)
        add_beam(bm,left,peak,.027,gold)
        for j in range(25):
            u=j/24
            v=Vector(left).lerp(Vector(right),u)
            orb(v.x,v.y,2.99-.105*abs(math.sin(2*math.pi*u)),.038,.038,.040,
                yellow if j%4==0 else orange)
    orb(0,0,3.55,.089,.089,.094,gold)
    add_cone(bm,(0,0,3.67),.060,.004,.16,20,gold)
    for x in (-.52,.52):
        add_cone(bm,(x,-.52,1.88),.066,.032,.15,16,gold)
        add_cone(bm,(x,-.52,1.98),.043,.109,.078,24,gold)
        orb(x,-.54,2.075,.030,.032,.075,flame)
    silk = len(mats)
    brocade,_,silk_shader = mat_new("Crimson brocade silk")
    silk_shader.inputs["Base Color"].default_value=rgba((.26,.004,.021))
    silk_shader.inputs["Sheen Weight"].default_value=.45
    silk_shader.inputs["Roughness"].default_value=.35
    mats.append(brocade)
    for i,(x,y) in enumerate(corners):
        edge_a = Vector((x*1.075,y*1.075,0))
        corner = corners[(i+1)%4]
        edge_b = Vector((corner[0]*1.075,corner[1]*1.075,0))
        outward = (edge_a+edge_b).normalized()
        for half in (-1,1):
            def drape(u,v,lift=0):
                # Gather the top hem; let the lower folds open a finger-width slit.
                gap = .010+.026*(1-v)
                t = .5+half*(gap+u*(.5-gap))
                point = edge_a.lerp(edge_b,t)
                point += outward*(.035*math.cos(5*math.tau*u)*(1-.35*v)+lift)
                point.z = 1.86+1.15*v+.026*math.cos(5*math.tau*u)*(1-v)
                return point

            heights = (0,.035,.056,.085,.88,.91,.94,1)
            rows = [[bm.verts.new(drape(j/40,v)) for j in range(41)] for v in heights]
            for h in range(len(rows)-1):
                for j in range(40):
                    vs = (rows[h][j],rows[h][j+1],rows[h+1][j+1],rows[h+1][j])
                    face = bm.faces.new(vs if half==1 else vs[::-1])
                    face.material_index = gold if h in (0,2,5) or j==0 else silk
                    face.smooth = True
            # Woven gold buta lozenges follow the folds without floating off the fabric.
            for row in range(4):
                for col in range(5):
                    u = .10+.19*col+.045*(row%2)
                    v = .19+.18*row
                    diamond = [bm.verts.new(drape(u+du,v+dv,.003)) for du,dv in
                               ((0,.028),(.018,0),(0,-.028),(-.018,0))]
                    bm.faces.new(diamond).material_index=gold
    body = new_obj("Panchmukhi Palkhi",bm_to_mesh(bm,"DoliCraft",mats,False))
    body.parent = doli
    focus = link_obj(bpy.data.objects.new("Palkhi focus",None))
    focus.parent = doli
    focus.location.z = 1.97
    tunic = cloth_mat((.53,.13,.052))
    wool = cloth_mat((.077,.064,.061))
    shawl = cloth_mat((.91,.51,.19))
    boots = mat_simple("Weathered leather boots",(.046,.028,.020),rough=.65)
    bearer_objects = []
    for k,(bx,by) in enumerate(((-.90,1.4),(.90,1.4),(-.90,-1.4),(.90,-1.4))):
        inward = 1 if bx<0 else -1
        skin = MAT[f"skin{k}"]
        clothes = [tunic,skin,wool,shawl,MAT["hair_black"],boots]
        # Upper bodies ride with the dandi so the shoulder and both hands stay in contact.
        upper = bmesh.new()
        add_cone(upper,(0,0,1.09),.253,.172,.70,20)
        add_sph(upper,(0,0,1.425),(.225,.157,.108))
        add_cone(upper,(0,0,1.14),.204,.20,.065,20,3)
        add_sph(upper,(0,0,1.515),(.083,.09,.10),1)
        add_sph(upper,(0,-.01,1.70),(.163,.148,.198),1,3)
        add_sph(upper,(0,.023,1.78),(.169,.148,.143),4)
        add_sph(upper,(0,-.158,1.69),(.032,.042,.057),1)
        add_sph(upper,(0,-.148,1.624),(.048,.012,.009),4)
        for side in (-1,1):
            add_sph(upper,(side*.157,-.003,1.70),(.029,.034,.048),1)
            add_sph(upper,(side*.064,-.145,1.733),(.019,.011,.013),4)
            add_beam(upper,(side*.031,-.15,1.759),(side*.097,-.13,1.766),.017,4)
        tilt = Matrix.Rotation(inward*.10,3,"Y")
        add_cone(upper,(0,.005,1.875),.177,.146,.13,28,2,scale=(1,.94,1),rot=tilt)
        add_cone(upper,(0,.005,1.836),.179,.177,.026,28,3,scale=(1,.94,1),rot=tilt)
        for side in (-1,1):
            shoulder = Vector((side*.17,-.025,1.43))
            elbow = Vector((side*.225,-.16,1.216))
            hand = Vector((inward*.21,-(.28 if side==inward else .46),1.554))
            for begin,finish,r0,r1,material in ((shoulder,elbow,.085,.067,0),
                                                (elbow,hand,.064,.042,1)):
                axis = finish-begin
                add_cone(upper,(begin+finish)/2,r0,r1,axis.length,16,material,
                         rot=axis.to_track_quat("Z","Y").to_matrix())
            add_sph(upper,hand,(.068,.068,.047),1)
            for j in range(3):
                add_sph(upper,(hand.x+inward*.044,hand.y+(j-1)*.031,1.527),
                        (.023,.014,.039),1)
        carrier = new_obj(uid("Garhwali_priest"),bm_to_mesh(upper,uid("Bearer"),clothes,True),(bx,by,0))
        carrier.parent = body
        bearer_objects.append(carrier)
        for side in (-1,1):
            limb = bmesh.new()
            # A rounded thigh overlaps the tunic through the full walking stride.
            add_sph(limb,(0,0,.04),(.081,.075,.17),2)
            add_cone(limb,(0,0,-.29),.080,.082,.58,16,2)
            add_cone(limb,(0,0,-.49),.081,.091,.24,16,5)
            add_sph(limb,(0,-.051,-.606),(.094,.163,.073),5)
            leg = new_obj(uid("bearer_leg"),bm_to_mesh(limb,uid("BootedLeg"),clothes,True),
                          (side*.079,-.025,.80))
            leg.parent = carrier
            legs.append((leg,side,k))
            bearer_objects.append(leg)
    for f in range(start, end):
        elapsed = (f-start)/FPS
        phase = math.pi*2.2*elapsed
        # A step covers the distance between the two opposing ankle positions.
        y = -32.0 - elapsed*(2*.68*math.sin(math.radians(16))*2.2)
        doli.location = (0, y, walking_surface(0,y))
        doli.keyframe_insert("location", frame=f)
        body.location.z = .05*math.cos(2*phase)
        body.rotation_euler.y = 0
        body.keyframe_insert("location", frame=f)
        body.keyframe_insert("rotation_euler", frame=f)
        for leg, side, k in legs:
            stride = phase + (k%2)*math.pi
            leg.rotation_euler.x = side*math.radians(16)*math.sin(stride)
            hip = leg.parent.location + leg.location
            sole_y = y+hip.y+.68*math.sin(leg.rotation_euler.x)
            clearance = .085*max(0, -side*math.cos(stride))
            reach = doli.location.z+body.location.z+hip.z-walking_surface(hip.x,sole_y)-clearance
            leg.scale.z = clamp(reach/(.68*math.cos(leg.rotation_euler.x)),.78,1.38)
            leg.keyframe_insert("scale",frame=f)
            leg.keyframe_insert("rotation_euler", frame=f)
    win = [(fr(t0) - 8, SEGS[7]["scene_end_frame"])]
    # Every bearer mesh part shares the Doli procession visibility window. This
    # prevents the orange bearers from appearing during the Seg 1/2 hook shots.
    for o in [doli, body] + bearer_objects:
        no_shadow(o)
        vis_window(o, win)
    pl = make_light("ProcessionLight", "POINT", 22.0, (1.0, 0.6, 0.25))
    pl.data.shadow_soft_size = .18
    try_set(pl.data, "use_shadow", True)
    pl.parent = body
    pl.location = (0, -.40, 2.18)
    vis_window(pl, win)


def build_precip(name, count, area, slab_h, copies, size, streak, mat, seed):
    bm = bmesh.new()
    for k in range(copies):
        r = random.Random(seed)
        for _ in range(count):
            x, y = r.uniform(-area, area), r.uniform(-area, area)
            z = r.uniform(0, slab_h) + k * slab_h
            s, a = size * r.uniform(0.7, 1.4), r.uniform(0, math.pi)
            dx, dy = math.cos(a) * s, math.sin(a) * s
            vs = [bm.verts.new((x - dx, y - dy, z)), bm.verts.new((x + dx, y + dy, z)),
                  bm.verts.new((x + dx, y + dy, z + streak)), bm.verts.new((x - dx, y - dy, z + streak))]
            bm.faces.new(vs)
    return no_shadow(new_obj(name, bm_to_mesh(bm, name + "Mesh", mat, False)))   # never casts shadows


def precip_run(obj, f_a, f_b, speed, slab_h, drift, wins):
    """Sawtooth fall: the particle slab repeats every slab_h metres, so the loop is seamless."""
    period = max(2, int(round(slab_h / speed * FPS)))
    cur = f_a
    while cur < f_b:
        end = min(cur + period, f_b)
        for f in list(range(cur, end, 5)) + [end - 1]:
            obj.location = (drift * (f - f_a) / FPS, 0.0, -slab_h * (f - cur) / float(period))
            obj.keyframe_insert("location", frame=f)
        cur = end
    wins.append((f_a, f_b))


def build_weather():
    snow = build_precip("Snowfall", 700, 60.0, 8.0, 7, 0.026, 0.035, MAT["flake"], 5)
    rain = build_precip("Rainfall", 240, 60.0, 10.0, 8, 0.008, 1.0, MAT["rain"], 9)     # thin, subtle streaks
    sw, rw = [], []
    for sid in (3, 7, 8):
        precip_run(snow, SEGS[sid]["scene_start_frame"], SEGS[sid]["scene_end_frame"], 2.4, 8.0, 1.2, sw)
    for sid in (1, 9):
        precip_run(rain, SEGS[sid]["scene_start_frame"], SEGS[sid]["scene_end_frame"], 28.0, 10.0, -4.0, rw)
    vis_window(snow, sw)
    vis_window(rain, rw)


# --------------------------------------------------------------------------- pilgrims
SAREE = [(0.62, 0.12, 0.02), (0.45, 0.02, 0.16), (0.02, 0.30, 0.14), (0.03, 0.08, 0.38),
         (0.35, 0.03, 0.04), (0.7, 0.42, 0.02), (0.02, 0.30, 0.34), (0.5, 0.12, 0.4)]
SHAWL = [(0.7, 0.55, 0.05), (0.6, 0.6, 0.55), (0.05, 0.3, 0.25), (0.55, 0.1, 0.1), (0.1, 0.15, 0.45)]
KURTA = [(0.62, 0.6, 0.52), (0.7, 0.5, 0.15), (0.12, 0.28, 0.5), (0.55, 0.2, 0.1), (0.12, 0.38, 0.2), (0.5, 0.5, 0.55)]
KID = [(0.7, 0.08, 0.06), (0.75, 0.55, 0.03), (0.05, 0.3, 0.6), (0.1, 0.5, 0.2), (0.6, 0.15, 0.45)]
ELDER = [(0.55, 0.55, 0.5), (0.4, 0.45, 0.2), (0.35, 0.25, 0.45), (0.5, 0.35, 0.25)]


def pick(pal):
    return RND.choice(pal)


def spec_person(kind):
    skin = RND.randrange(4)
    if kind == "man":
        return dict(kind=kind, h=RND.uniform(1.66, 1.78), main=pick(KURTA), acc=pick(SHAWL), pants=(0.62, 0.6, 0.55),
                    skin=skin, hair="hair_black", turban=RND.random() < 0.4, speed=1.4)
    if kind == "woman":
        return dict(kind=kind, h=RND.uniform(1.54, 1.64), main=pick(SAREE), acc=pick(SHAWL), skin=skin,
                    hair="hair_black", speed=1.3)
    if kind in ("boy", "girl"):
        return dict(kind=kind, h=RND.uniform(0.95, 1.2), main=pick(KID), acc=pick(KID), pants=pick(KURTA), skin=skin,
                    hair="hair_black", speed=1.25)
    return dict(kind="elder", h=RND.uniform(1.44, 1.52), main=pick(ELDER), acc=pick(SHAWL), skin=skin,
                hair="hair_white", stick=True, speed=0.8)


def person_parts(sp):
    """Build one pilgrim. Facing +Y, feet at z=0. Arms hang naturally; only the legs swing."""
    H, kind = sp["h"], sp["kind"]
    skin, hair = MAT[f"skin{sp['skin']}"], MAT[sp["hair"]]
    main, acc = cloth_mat(sp["main"]), cloth_mat(sp["acc"])
    pants = cloth_mat(sp.get("pants", sp["main"]))
    hip, sh = 0.5 * H, 0.32 * H                       # shoulder height above hip
    female = kind in ("woman", "girl", "elder")

    bm = bmesh.new()                                  # body: origin at the hip so elders can lean
    add_cone(bm, (0, 0, (sh - 0.02 * H) / 2.0), 0.115 * H, 0.13 * H, sh + 0.02 * H, 16, 2 if female else 1,
             scale=(1.0, 0.62, 1.0))
    if female:
        skirt_h = hip - 0.06 * H + (0.0 if kind != "girl" else -0.3 * H)
        add_cone(bm, (0, 0, -skirt_h / 2.0 + 0.02 * H), 0.16 * H, 0.11 * H, skirt_h, 16, 1, scale=(1.0, 0.8, 1.0))
        add_box(bm, (-0.07 * H, -0.085 * H, 0.15 * H), (0.22 * H, 0.025 * H, 0.42 * H), 2)    # pallu / dupatta
    else:
        add_cone(bm, (0, 0, -0.07 * H), 0.145 * H + .035, 0.125 * H, 0.15 * H, 16, 1, scale=(1.0, 0.7, 1.0))    # kurta skirt
        add_box(bm, (0.04 * H, 0.075 * H, 0.17 * H), (0.05 * H, 0.02 * H, 0.3 * H), 2,
                Matrix.Rotation(0.5, 3, "Y"))                                                      # stole
    add_cone(bm, (0, 0, sh + 0.03 * H), 0.028 * H, 0.028 * H, 0.06 * H, 10, 0)
    add_sph(bm, (0, 0.004 * H, sh + 0.11 * H), (0.058 * H, 0.062 * H, 0.068 * H), 0)
    add_sph(bm, (0, -0.012 * H, sh + 0.125 * H), (0.062 * H, 0.062 * H, 0.058 * H), 3)
    if female:
        add_sph(bm, (0, -0.07 * H, sh + 0.115 * H), (0.03 * H, 0.03 * H, 0.03 * H), 3)
    elif sp.get("turban"):
        add_sph(bm, (0, 0, sh + 0.165 * H), (0.066 * H, 0.068 * H, 0.04 * H), 2)
    for sx in (-1, 1):
        add_sph(bm, (sx * 0.02 * H, 0.058 * H, sh + 0.115 * H), (0.007 * H, 0.007 * H, 0.007 * H), 4, 1)
    add_sph(bm, (0, 0.063 * H, sh + 0.105 * H), (0.01 * H, 0.01 * H, 0.012 * H), 0, 1)
    body = bm_to_mesh(bm, uid("pbody"), [skin, main, acc, hair, MAT["dark"]], True)

    def arm_mesh():
        b = bmesh.new()
        sleeve = 0.3 * H if kind == "man" else 0.14 * H
        add_cone(b, (0, 0, -0.19 * H), 0.02 * H, 0.03 * H, 0.38 * H, 10, 0)
        add_cone(b, (0, 0, -sleeve / 2.0), 0.036 * H, 0.033 * H, sleeve, 10, 1)
        add_sph(b, (0, 0, -0.4 * H), (0.024 * H, 0.024 * H, 0.03 * H), 0, 1)
        return bm_to_mesh(b, uid("parm"), [skin, acc if female else main], True)

    def leg_mesh():
        b = bmesh.new()
        L = hip - 0.04 * H
        add_cone(b, (0, 0, -L * 0.3), 0.05 * H, 0.04 * H, L * 0.6, 10, 1)
        add_cone(b, (0, 0, -L * 0.8), 0.04 * H, 0.03 * H, L * 0.4, 10, 0)
        add_box(b, (0, 0.03 * H, -L - 0.01 * H), (0.045 * H, 0.1 * H, 0.035 * H), 2)
        return bm_to_mesh(b, uid("pleg"), [skin, pants, MAT["sandal"]], True)

    return body, arm_mesh(), leg_mesh(), hip, sh


def route_x(x0, y):
    """Lateral position that routes cleanly around the Nandi pedestal."""
    d = abs(x0)
    if d >= PED["hx"] + 0.9:
        return x0
    target = (1.0 if x0 >= 0 else -1.0) * (PED["hx"] + 1.12 + min(.32,abs(x0)*.09))
    w = sstep((y - (PED["y"] - PED["hy"] - 4.5)) / 2.0) * (1.0 - sstep((y - (PED["y"] + PED["hy"] + 2.0)) / 2.0))
    return lerp(x0, target, w)


def spawn_person(sp, x0, y0, t_start, f_end, stop_y=None, tag="p"):
    body_me, arm_me, leg_me, hip, sh = person_parts(sp)
    H = sp["h"]
    finale = f_end == SEGS[10]["scene_end_frame"]
    root = link_obj(bpy.data.objects.new(uid(tag), None))
    body = new_obj(uid("body"), body_me, (0, 0, hip))
    body.parent = root
    legs = []
    for sx in (-1, 1):
        o = new_obj(uid("leg"), leg_me, (sx * (.045 if finale else .055) * H, -.025 if finale else 0, hip))
        if finale:
            o.scale.x, o.scale.y = .81,.81
        o.parent = root
        legs.append(o)
    arms = []
    for sx in (-1, 1):
        o = new_obj(uid("arm"), arm_me, (sx * 0.15 * H, 0, sh), (0, 0.05 * sx * -1.0, 0))
        o.parent = body
        arms.append(o)
    parts = [root, body] + legs + arms
    stick = None
    if sp.get("stick"):
        sm = bpy.data.meshes.new(uid("stick"))
        b = bmesh.new()
        add_cone(b, (0, 0, 0.25 * H), 0.012 * H, 0.016 * H, 0.5 * H, 8, 0)
        b.to_mesh(sm)
        b.free()
        sm.materials.append(MAT["wood"])
        stick = new_obj(uid("stickobj"), sm, (0.16 * H, 0.15 * H, 0))
        stick.parent = root
        parts.append(stick)
        body.rotation_euler = (-0.14, 0, 0)                    # slight stoop
        arms[1].rotation_euler = (0.45, -0.05, 0)              # right hand on the stick
    f_a = fr(t_start)
    freq = 1.1 if finale else sp["speed"] / (0.82 * H)
    amp = 0.4 if H > 1.3 else 0.5
    if finale:
        amp = math.radians(16)
    track = []
    stop_y = min(stop_y if stop_y is not None else -15.5-(abs(x0)*0.23), -15.45)
    for f in range(f_a, f_end + 1):
        t = f / FPS
        y = y0 + sp["speed"] * max(0.0, t - t_start)
        moving = True
        if stop_y is not None and y >= stop_y:
            y, moving = stop_y, False
        x = route_x(x0, y)
        if finale:
            x = clamp(x, -2.5, 2.5)
        track.append((f, x, y, moving))
    sole_indices = sorted({i for face in leg_me.polygons if face.material_index == 2
                           for i in face.vertices})
    shoe = [leg_me.vertices[i].co.copy() for i in sole_indices]
    last_yaw = 0.0
    for i, (f, x, y, moving) in enumerate(track):
        nxt = track[min(i + 1, len(track) - 1)]
        dx, dy = nxt[1] - x, nxt[2] - y
        if moving and (dx or dy):
            last_yaw = -math.atan2(dx, dy)
        elif not moving:
            last_yaw = lerp(last_yaw, -math.atan2(0.0 - x, PED["y"] - y), 0.25)    # turn toward Nandi
        t = f / FPS
        ph = math.tau * freq * (t - t_start)
        bob = -.05*math.cos(2*ph) if finale else .018*H*abs(math.sin(ph/2))
        root.location = (x, y, walking_surface(x,y)+.025*H + (bob if moving else 0))
        root.rotation_euler = (0, 0, last_yaw)
        root.keyframe_insert("location", frame=f)
        root.keyframe_insert("rotation_euler", frame=f)
        swing = amp * math.sin(ph) if moving else 0.0
        legs[0].rotation_euler = (swing, 0, 0)
        legs[1].rotation_euler = (-swing, 0, 0)
        for side,lg in enumerate(legs):
            # Project the actual tilted sandal corners onto the built treads.
            lift = .065*H*max(0,math.sin(ph + side*math.pi)) if moving else 0
            if finale and moving:
                lift = .10*H*max(0, math.cos(ph + side*math.pi))
            leg_rotation = lg.rotation_euler.to_matrix()
            heading = root.rotation_euler.to_matrix()
            if finale:
                # Plant the sandal on the tread by adjusting reach below a fixed hip.
                length_scale = 1.0
                for _ in range(2):
                    limits = []
                    for corner in shoe:
                        lateral = leg_rotation @ Vector((corner.x*lg.scale.x,corner.y*lg.scale.y,0))
                        axial = leg_rotation @ Vector((0,0,corner.z))
                        offset = lg.location + lateral + axial*length_scale
                        point = root.location + heading @ offset
                        target = walking_surface(point.x,point.y)+lift+.012
                        limits.append((root.location.z+hip+lateral.z-target)/-axial.z)
                    length_scale = clamp(min(limits),.5,1.35)
                lg.scale.z = length_scale
                lg.keyframe_insert("scale",frame=f)
            else:
                heights = []
                for corner in shoe:
                    offset = leg_rotation @ corner
                    point = root.location + heading @ Vector((lg.location.x+offset.x, offset.y, 0))
                    heights.append(walking_surface(point.x,point.y)-root.location.z-offset.z)
                lg.location.z = max(heights)+lift+.012
                lg.keyframe_insert("location",frame=f)
            lg.keyframe_insert("rotation_euler", frame=f)
        if not sp.get("stick"):
            arms[0].rotation_euler = (-0.05 * math.sin(ph) if moving else 0.0, 0.05, 0)
            arms[1].rotation_euler = (0.05 * math.sin(ph) if moving else 0.0, -0.05, 0)
            for a in arms:
                a.keyframe_insert("rotation_euler", frame=f)
    win = [(f_a - 2, f_end + 1)]
    for o in parts:
        vis_window(o, win)


GROUP_KINDS = {
    "family": [("man", -0.6, 0.0), ("woman", 0.6, 0.0), ("boy", 0.0, -0.9)],
    "family_g": [("man", 0.6, 0.0), ("woman", -0.6, 0.2), ("girl", 0.0, -0.8)],
    "couple": [("man", -0.45, 0.0), ("woman", 0.45, 0.0)],
    "mother": [("woman", 0.0, 0.0), ("girl", -0.5, 0.0)],
    "mother2": [("woman", 0.0, 0.0), ("boy", 0.5, 0.0), ("girl", -0.5, -0.3)],
    "elder": [("elder", 0.0, 0.0)],
    "man": [("man", 0.0, 0.0)],
    "woman": [("woman", 0.0, 0.0)],
}


def spawn_group(name, lane, y0, t_start, f_end, stop_y=None):
    for kind, ox, oy in GROUP_KINDS[name]:
        sp = spec_person(kind)
        if name == "elder":
            sp["speed"] = 0.8
        spawn_person(sp, lane + ox, y0 + oy, t_start, f_end, stop_y)


def build_pilgrims():
    # segment 6: arrivals at the new temple; segment 10: a calm crowd after the flood has receded
    t6, f6 = seg_t0(6) + 1.0, SEGS[6]["scene_end_frame"]
    for name, lane, y0, stop in (("family", -1.6, -30.0, None), ("couple", 2.8, -29.0, None),
                                 ("mother", -3.0, -31.0, -24.3), ("elder", 2.4, -27.5, -23.8),
                                 ("family_g", 0.2, -32.5, None)):
        spawn_group(name, lane, y0, t6 + RND.uniform(0.0, 0.5), f6, stop)
    t10, f10 = seg_t0(10) + 5.0, SEGS[10]["scene_end_frame"]
    plan = (("family", -2.0, -33.0, None), ("family_g", 1.8, -30.5, None), ("couple", -0.6, -31.5, None),
            ("couple", 2.6, -35.0, None), ("mother2", -2.8, -28.5, -23.9), ("mother", 0.9, -29.5, None),
            ("elder", -1.2, -26.5, -24.2), ("elder", 2.9, -29.0, None), ("man", -3.0, -34.0, None),
            ("woman", 0.3, -36.0, None))
    for name, lane, y0, stop in plan:
        spawn_group(name, lane, y0, t10 + RND.uniform(0.0, 1.5), f10, stop)


# --------------------------------------------------------------------------- cameras
def PATH(p0, p1, t0, t1, lens=(32, 32), ease="io", dof=None, tgt_obj=None, clear=3.0):
    return dict(kind="path", p=(Vector(p0), Vector(p1)), t=(Vector(t0), Vector(t1)), lens=lens, ease=ease,
                dof=dof, tgt_obj=tgt_obj, clear=clear)


def ORBIT(c, r, h, a, lens=(32, 32), ease="io", dof=None, clear=3.0):
    return dict(kind="orbit", c=Vector(c), r=r, h=h, a=a, lens=lens, ease=ease, dof=dof, tgt_obj=None, clear=clear)


def build_recipes():
    return {
        1: [PATH(G(60, 150, 55), G(35, 70, 30), G(0, 10, 10), (0, 0, 12), (28, 32), "io"),
            PATH((-6,-44,10),(-2,-38,9),(0,-11,9),(0,-12,8),(38,41),"io"),
            PATH((3,-40,9),(5,-49,11),(0,-12,8),(0,-8,11),(40,38),"io")],
        2: [PATH(G(70, -120, 45), G(30, -45, 12), (0, 0, 3), (0, 0, 3), (30, 36), "io"),
            ORBIT((0, 0, 3), (17, 13), (5, 3), (-60, 40), (40, 40)),
            PATH((-15, -28, 6.0), (-11, -23, 4.8), (0, 0, 3.8), (0, 0, 4.2), (35, 42), "io")],
        3: [ORBIT((0, 0, 2), (22, 19), (6, 9), (30, 90), (32, 32)),
            PATH((-28, -30, 10), (-24, -26, 6), (0, 0, 1), (0, 0, 1.5), (35, 35)),
            PATH((0, -10, 60), (0, -6, 36), (0, 0, 1), (0, 0, 1), (30, 30), "io")],
        4: [PATH((-22, -22, 12), (-12, -16, 8), (0, 0, 2.8), (2, 0, 2.8), (32, 32)),
            PATH((-5, -14, 6.5), (-1.6, -10.8, 3.9), (0, -8.2, 3.1), (0, -8.2, 3.1), (35, 85), "io", dof=2.0),
            PATH((-3.5,-14.1,7.8), (-2.1,-13.4,7.0), (0,-8.2,3.02), (0,-8.2,3.02), (55,59), "io", dof=5.6)],
        5: [PATH((-16, -34, 2.5), (-14, -32, 3.0), (0, -4, 6), (0, -2, 24), (22, 24)),
            ORBIT((0, 0, 12), (38, 38), (2, 10), (-55, -15), (24, 24))],
        6: [PATH((-22,-40,10),(-12,-32,7.6),(0,-12,6.8),(0,-14,5),(30,36),"io"),
            PATH((5.4,-32.7,5.2),(4.2,-30.8,4.6),(0,-21.4,3.65),(0,-21.8,3.5),(39,40),"io")],
        7: [PATH((2.9, -5.9, 2.62), (2.4, -5.6, 2.56), (0, 0, 0), (0, 0, 0), (53, 55), tgt_obj="Palkhi focus", clear=0),
            PATH((8, -29, 5), (6, -31, 4.6), (0, 0, 0), (0, 0, 0), (40, 40), tgt_obj="Palkhi focus")],
        8: [PATH((33,-38,31),(11.8,-3.4,8.2),(0,0,18),(4.9,-.45,7.15),(32,43),"io")],
        # Segment 9 follows the rock down to the valley, then shows both downstream channels.
        9: [PATH((30,443,238),(25,242,102),(0,185,52),(0,95,8),(26,28),"linear"),
            PATH((25,242,102),(15,60,38),(0,95,8),(0,7,5),(28,30),"out"),
            PATH((-5,39,23), (-2,34,19), (0,5.5,6.2), (0,6,5.8), (30,32), "io"),
            PATH((5,26,34), (2,19,49), (0,5,3), (0,0,3), (29,32), "io")],
        10: [PATH((-10.3,26.4,8.3), (-6.5,24.4,7.35), (0,9.2,7.9), (0,9.2,7.3), (39,39), "io"),
             ORBIT((0, 10, 10), (55, 40), (18, 10), (-150, -190), (30, 30)),
             PATH((9, -36, 3.2), (5, -26, 2.6), (0, -22, 1.6), (0, -19, 1.8), (34, 40), "io"),
             PATH((0, -30, 7), (0, -90, 24), (0, 0, 14), (0, 0, 14), (34, 26), "io"),
             PATH((6,-59,6.5), (4,-51,6.6), (0,-3,16.4), (0,-2,20.2), (31,32), "io")],
    }


def ease_fn(u, kind):
    if kind == "out":
        return 1.0 - (1.0 - u) ** 2.2
    if kind == "io":
        return 0.5 - 0.5 * math.cos(math.pi * u)
    return u


def eval_recipe(rc, u):
    e = ease_fn(u, rc["ease"])
    if rc["kind"] == "orbit":
        c = rc["c"]
        r, h = lerp(rc["r"][0], rc["r"][1], e), lerp(rc["h"][0], rc["h"][1], e)
        a = math.radians(lerp(rc["a"][0], rc["a"][1], e))
        pos, tg = Vector((c.x + r * math.sin(a), c.y - r * math.cos(a), c.z + h)), Vector(c)
    else:
        pos, tg = rc["p"][0].lerp(rc["p"][1], e), rc["t"][0].lerp(rc["t"][1], e)
    pos.z = max(pos.z, ground_h(pos.x, pos.y) + rc["clear"])             # never inside terrain
    return pos, tg, lerp(rc["lens"][0], rc["lens"][1], e)


def pick_recipes(recipes, n):
    if n >= len(recipes):
        return [recipes[i % len(recipes)] for i in range(n)]
    if n == 1:
        return [recipes[0]]
    return [recipes[int(round(i * (len(recipes) - 1) / (n - 1.0)))] for i in range(n)]


def build_cameras(recipes):
    tracks = {}
    sc, impact = S["scene"], S["impact_f"]
    # Horizontal sensor fit keeps the existing shot direction. Scale the
    # focal length in landscape to keep the portrait vertical field of view.
    width, height = sc.render.resolution_x, sc.render.resolution_y
    aspect_scale = width / height
    focal_scale = (9 / 16) / aspect_scale if LAYOUT.landscape else 1
    for sid in sorted(SEGS):
        shots = SEGS[sid]["shots"]
        if sid == 6:
            cut = S["nandi_cut"]
            shots = [dict(shots[0], index=1, end_frame=cut),
                     dict(shots[-1], index=2, start_frame=cut)]
        if sid == 8:
            shots = [dict(shots[0], end_frame=SEGS[8]["scene_end_frame"])]
        for sh, rc in zip(shots, pick_recipes(recipes[sid], len(shots))):
            f0, f1 = sh["start_frame"], sh["end_frame"]
            name = f"Cam_{sid:02d}_{sh['index']}"
            cd = bpy.data.cameras.new(name)
            cd.sensor_fit, cd.sensor_width = "HORIZONTAL", 36.0
            cd.clip_start, cd.clip_end = 0.25, 3000.0
            cam = link_obj(bpy.data.objects.new(name, cd))
            tgt = bpy.data.objects.get(rc["tgt_obj"]) if rc.get("tgt_obj") else None
            if sid == 7 and sh["index"] == 1:
                cam.parent = bpy.data.objects["Doli"]
            has_empty = tgt is None
            if has_empty:
                tgt = link_obj(bpy.data.objects.new(name + "_T", None))
            con = cam.constraints.new("TRACK_TO")
            con.target, con.track_axis, con.up_axis = tgt, "TRACK_NEGATIVE_Z", "UP_Y"
            if rc.get("dof"):
                cd.dof.use_dof = True
                cd.dof.focus_object = tgt
                cd.dof.aperture_fstop = rc["dof"]
            # Ease into the narration pause before holding the final pose.
            settle = f1 - 1
            if f1 == SEGS[sid]["scene_end_frame"] and sid != 10:
                settle = max(f0+1, min(settle, fr(lerp(SEGS[sid]["audio_end"], seg_t1(sid), CFG["look"]["camera_settle_fraction"]))))
            n = max(1, settle - f0)
            frames = set(range(f0, settle + 1, 3)) | {settle, f1}
            shaking = f0 <= impact < f1
            if shaking:
                frames |= set(range(impact, min(f1, impact + 20) + 1))
            if f0:
                add_event("whoosh", max(0, f0/FPS-0.32), gain=0.42 if sh == shots[0] else 0.24)
            if sid in (2,4,5) or (sid == 6 and sh["index"] == 2):
                for f in range(f0, f1):
                    eye, aim, focal = eval_recipe(rc, clamp((f-f0)/n))
                    anchors = {}
                    if sid == 2:
                        anchors["elevation"] = Vector((0,0,2))
                    elif sid == 4:
                        anchor, landed = S["hud_clamp"]
                        if f >= landed:
                            anchors["clamp"] = anchor
                    elif sid == 6:
                        anchors["nandi"] = S["nandi_target"]
                    elif sid == 5:
                        # Use the front face of the highest settled course, then the roof.
                        settled = [a for ready,a in S["tower_courses"] if ready <= f]
                        if settled:
                            anchors["height"] = settled[-1]
                            anchors["shikhara"] = settled[max(0,len(settled)//2-1)]
                    for kind, point in anchors.items():
                        local = (aim-eye).to_track_quat("-Z","Y").inverted() @ (point-eye)
                        if local.z >= 0:
                            continue
                        scale = focal / (-local.z * cd.sensor_width)
                        if LAYOUT.landscape:
                            scale *= focal_scale
                            x, y = 0.5+local.x*scale, 0.5-local.y*scale*aspect_scale
                        else:
                            x, y = 0.5+local.x*scale, 0.5-local.y*scale*1080/1920
                        if 0.02 < x < 0.98 and 0.04 < y < 0.95:
                            tracks.setdefault(kind,{})[f] = (x,y)
            for f in sorted(frames):
                pos, tg, lens = eval_recipe(rc, clamp((f - f0) / float(n)))
                if sid == 7 and sh["index"] == 1:
                    pos = rc["p"][0].lerp(rc["p"][1], ease_fn(clamp((f-f0)/n), rc["ease"]))
                if shaking and f >= impact:
                    k = f - impact
                    pos = pos + Vector((RND.uniform(-1, 1), RND.uniform(-1, 1), RND.uniform(-1, 1))) * (1.1 * math.exp(-k / 6.0))
                    lens *= 1.0 + 0.10 * math.exp(-k / 4.0)
                cam.location = pos
                cam.keyframe_insert("location", frame=f)
                if has_empty:
                    tgt.location = tg
                    tgt.keyframe_insert("location", frame=f)
                cd.lens = lens * focal_scale
                cd.keyframe_insert("lens", frame=f)
            sc.timeline_markers.new(name, frame=f0).camera = cam
    LAYOUT.build.mkdir(exist_ok=True)
    (LAYOUT.build / "hud_tracks.json").write_text(json.dumps(tracks))
    first = bpy.data.objects.get("Cam_01_1")
    if first:
        sc.camera = first


# --------------------------------------------------------------------------- rendering
def encode(fdir, out_mp4, fps_out, preview):
    if not sorted(fdir.glob("f_*.jpg")):
        log(f"no frames in {fdir}")
        return False
    cmd = ["ffmpeg", "-n", "-v", "error", "-framerate", str(fps_out), "-pattern_type", "glob",
           "-i", str(fdir / "f_*.jpg"), "-c:v", "libx264", "-preset", "veryfast" if preview else "slow",
           "-crf", "23" if preview else "14", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out_mp4)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        log("ffmpeg failed:", r.stderr.strip())
        return False
    return True


def check_river_placement(sc):
    # The winter surface is a shader on the same mesh. Include hidden wakes
    # and snow-capped stones, whose origins may differ from their geometry.
    materials = {MAT["stream"], MAT["channel_stone"], MAT["channel_wake"]}
    parts = [o for o in sc.objects if o.type=="MESH" and
             any(mat in materials for mat in o.data.materials)]
    channels = [o.name for o in parts if MAT["stream"].name in o.data.materials]
    assert channels == ["Mandakini"], channels
    for seg in SEGS.values():
        sc.frame_set(seg["scene_start_frame"])
        deps = bpy.context.evaluated_depsgraph_get()
        eastmost = -math.inf
        for obj in parts:
            evaluated = obj.evaluated_get(deps)
            edge = max((evaluated.matrix_world @ Vector(v)).x for v in evaluated.bound_box)
            assert edge < 0, (seg["id"],obj.name,edge)
            eastmost = max(eastmost,edge)
        log(f"Segment {seg['id']}: one Mandakini, {len(parts)} channel meshes, "
            f"easternmost bounding point x={eastmost:.2f} m")


def check_narrated_scene():
    from bpy_extras.object_utils import world_to_camera_view
    sc = S["scene"]
    end = 0
    for segment in SEGS.values():
        assert segment["scene_start_frame"] == end
        end = segment["scene_end_frame"]
        assert end == (math.ceil if segment["id"] == 10 else round)(segment["scene_end"] * FPS)
        assert all(segment["audio_start"]-.04 <= w["start"] < w["end"] <= segment["scene_end"]
                   for w in segment["words"])
    assert end == TL["total_frames"]
    check_river_placement(sc)
    sc.frame_set(SEGS[5]["scene_start_frame"])
    clamps = [o for o in sc.objects if o.type == "MESH" and o.data.name == "ClampMesh"]
    assert clamps and all(o.hide_render and o.location.z == -100 for o in clamps)
    nandi = bpy.data.objects["Nandi"]
    cut = S["nandi_cut"]
    track = json.loads((LAYOUT.build / "hud_tracks.json").read_text())["nandi"]
    for f in range(cut,SEGS[6]["scene_end_frame"]):
        sc.frame_set(f)
        assert not nandi.hide_render and abs(nandi.location.x)<.001 and abs(nandi.location.y+22.5)<.001
        assert abs(nandi.rotation_euler.z)<.001
        assert sc.camera.name == "Cam_06_2" and str(f) in track
        for corner in nandi.bound_box:
            uv = world_to_camera_view(sc,sc.camera,nandi.matrix_world @ Vector(corner))
            assert uv.z>0 and .04<uv.x<.96 and .05<uv.y<.95, ("Nandi cropped",f,tuple(uv))
    for sid,f in ((6,cut),(10,SEGS[10]["scene_start_frame"])):
        sc.frame_set(f)
        for door,_,rotation in S["doors"]:
            assert abs(door.rotation_euler.z-rotation[2])<.005, ("Door closed",sid)
        lights = [o for o in sc.objects if o.name.startswith("DiyaLight")]
        assert lights and all(not o.hide_render and o.data.energy>0 for o in lights)
    sc.frame_set(0)
    log("Preflight passed: segment frames, narration spans, clamp cutoff, doors, diya lights and full Nandi framing")


def render_segments(args, ids):
    sc = S["scene"]
    mode = "preview" if args.preview else "final"
    fps_out = CFG["render"][mode]["fps"]
    sc.frame_step = max(1, int(round(FPS / float(fps_out))))
    out_dir = LAYOUT.renders / mode
    out_dir.mkdir(parents=True, exist_ok=True)
    for sid in ids:
        out = out_dir / f"seg_{sid:02d}.mp4"
        if out.exists() and not args.overwrite:
            log(f"skip segment {sid:02d}: {out} exists (use --overwrite to replace it)")
            continue
        pending = out.with_suffix(".partial.mp4")
        pending.unlink(missing_ok=True)
        seg = SEGS[sid]
        f0, f1 = seg["scene_start_frame"], seg["scene_end_frame"] - 1
        fdir = LAYOUT.renders / "_frames" / mode / f"seg_{sid:02d}"
        if fdir.exists() and not args.resume:
            shutil.rmtree(fdir)
        fdir.mkdir(parents=True, exist_ok=True)
        sc.frame_start, sc.frame_end = f0, f1
        sc.render.filepath = str(fdir / "f_")
        sc.render.use_overwrite = not args.resume
        t = time.time()
        log(f"rendering segment {sid:02d}: frames {f0}-{f1} step {sc.frame_step}")
        bpy.ops.render.render(animation=True)
        if encode(fdir, pending, fps_out, args.preview):
            pending.replace(out)
            log(f"  -> {out}  ({time.time() - t:.0f}s)")
            if not args.keep_frames:
                shutil.rmtree(fdir, ignore_errors=True)
        else:
            raise RuntimeError(f"Failed to encode {out}")


def render_stills(args, ids):
    sc = S["scene"]
    out_dir = LAYOUT.stills
    out_dir.mkdir(exist_ok=True)
    if args.still_frame:
        for frame in args.still_frame:
            if not any(SEGS[i]["scene_start_frame"] <= frame < SEGS[i]["scene_end_frame"] for i in ids):
                raise ValueError("Still frame is outside the selected segments")
            sc.frame_set(frame)
            sc.render.filepath = str(out_dir / f"frame_{frame:04d}.jpg")
            bpy.ops.render.render(write_still=True)
        return
    for sid in ids:
        for sh in SEGS[sid]["shots"]:
            sc.frame_set((sh["start_frame"] + sh["end_frame"]) // 2)
            sc.render.filepath = str(out_dir / f"seg{sid:02d}_shot{sh['index']}.jpg")
            bpy.ops.render.render(write_still=True)
            log(f"still {sc.render.filepath}")


# --------------------------------------------------------------------------- main
def main():
    global CFG, TL, SEGS, FPS, HOOK_END, RND, LAYOUT
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    ap = argparse.ArgumentParser()
    for flag in ("--preview", "--stills", "--build-only", "--overwrite", "--resume", "--keep-frames"):
        ap.add_argument(flag, action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--still-frame", type=int, action="append", help="Sample scene frames in stills mode")
    ap.add_argument("--seed", type=int, default=13)
    sys.path.insert(0, str(HERE))
    from paths import Layout, add_aspect_argument, require_isolated
    add_aspect_argument(ap)
    args = ap.parse_args(argv)
    LAYOUT = Layout(ROOT, args.aspect)
    require_isolated(ROOT)
    CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    CFG["render"] = LAYOUT.render_profiles(CFG)
    tl_path = ROOT / "timeline.json"
    if not tl_path.exists():
        sys.exit("timeline.json not found - run 01_generate_audio.py first")
    TL = json.loads(tl_path.read_text(encoding="utf-8"))
    SEGS = {s["id"]: s for s in TL["segments"]}
    FPS = TL["fps"]
    # Include the post-narration hold in the native clip, including camera and mist motion.
    finale = SEGS[10]
    finale["scene_end"] = max(TL["total_duration"], finale["words"][-1]["end"]+1.20)
    finale["scene_end_frame"] = TL["total_frames"] = math.ceil(finale["scene_end"]*FPS)
    finale["shots"][-1]["end_frame"] = finale["scene_end_frame"]
    TL["total_duration"] = finale["scene_end"]
    HOOK_END = SEGS[1]["scene_end_frame"] - 1
    RND = random.Random(args.seed)
    ids = sorted(int(x) for x in args.only.split(",")) if args.only else sorted(SEGS)
    if args.still_frame and not all(
        any(SEGS[i]["scene_start_frame"] <= frame < SEGS[i]["scene_end_frame"] for i in ids)
        for frame in args.still_frame
    ):
        ap.error("--still-frame is outside the selected segments")

    t0 = time.time()
    steps = [
        ("scene", lambda: (setup_scene(args.preview), build_materials(), setup_world_and_lights(), setup_compositor())),
        ("terrain + crisp alpine meadow", lambda: (build_terrain(), build_meadow_and_stream(), scatter_rocks(), build_cone_rock())),
        ("riverstone cairn", build_cairn),
        ("boulder + flood (slowest step)", build_boulder_and_flood),
        ("plinth, slabs, clamps", build_plinth_slabs_clamps),
        ("sanctum + shikhara + canopy", build_sanctum_and_shikhara),
        ("mandapa, portal, stairs, path", build_mandapa_and_approach),
        ("ice, town, procession, weather", lambda: (build_ice_dome(), build_town(), build_procession(), build_weather())),
        ("pilgrims", build_pilgrims),
        ("lighting + cameras", lambda: (apply_looks(), build_twilight(), build_cameras(build_recipes()))),
    ]
    for label, fn in steps:
        log(label)
        fn()
    LAYOUT.build.mkdir(exist_ok=True)
    check_narrated_scene()
    blend = LAYOUT.build / "kedarnath_scene.blend"
    bpy.ops.file.pack_all()
    bpy.ops.wm.save_as_mainfile(filepath=str(blend))
    (LAYOUT.build / "sfx_events.json").write_text(json.dumps(sorted(EVENTS, key=lambda e: e["t"]), indent=1), encoding="utf-8")
    log(f"built in {time.time() - t0:.0f}s; saved {blend} and {LAYOUT.build / 'sfx_events.json'} ({len(EVENTS)} cues)")
    if args.build_only:
        return
    (render_stills if args.stills else render_segments)(args, ids)
    log(f"done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
