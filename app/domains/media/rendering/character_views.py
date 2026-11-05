"""Blender --background --factory-startup --disable-autoexec로 실행하는 독립 스크립트.

정면 축은 임시 이름이다. 검수자가 네 방향 중 실제 얼굴을 보고 front_view를 적용한다.
기존 포즈를 회전·촬영하며, 리깅이나 새로운 동작을 생성하지 않는다.
"""
import argparse
import math
import sys
from pathlib import Path

import bpy
from mathutils import Vector


def aim(obj, point):
    obj.rotation_euler = (Vector(point) - obj.location).to_track_quat("-Z", "Y").to_euler()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(sys.argv[sys.argv.index("--") + 1:])
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete(use_global=False)
    bpy.ops.import_scene.gltf(filepath=args.input)
    for obj in list(bpy.context.scene.objects):
        if obj.type in ("LIGHT", "CAMERA"):
            bpy.data.objects.remove(obj, do_unlink=True)
    meshes = [obj for obj in bpy.context.scene.objects if obj.type == "MESH"]
    if not meshes:
        raise ValueError("GLB has no meshes")
    points = [obj.matrix_world @ Vector(corner) for obj in meshes for corner in obj.bound_box]
    lower = Vector(tuple(min(p[axis] for p in points) for axis in range(3)))
    upper = Vector(tuple(max(p[axis] for p in points) for axis in range(3)))
    dimensions = upper - lower
    if dimensions.z <= 1e-6 or not all(math.isfinite(x) for x in (*lower, *upper)):
        raise ValueError("Invalid model bounds")
    # 단일 루트 아래에 둬서 스킨·기존 계층의 상대 변환을 유지한다.
    roots = [obj for obj in bpy.context.scene.objects if obj.parent is None]
    root = bpy.data.objects.new("NormalizedCharacter", None)
    bpy.context.collection.objects.link(root)
    for obj in roots:
        obj.parent = root
    scale = 2.0 / dimensions.z
    root.scale = (scale,) * 3
    root.location = (-(lower.x + upper.x) * scale / 2,
                     -(lower.y + upper.y) * scale / 2, -lower.z * scale)

    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 16
    scene.cycles.use_denoising = False
    scene.render.resolution_x = 512
    scene.render.resolution_y = 768
    scene.render.resolution_percentage = 100
    scene.render.film_transparent = True
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"
    scene.render.image_settings.color_depth = "8"
    # 생성 이미지의 원색을 유지하는 중립적인 색 변환을 사용한다.
    scene.view_settings.view_transform = "Standard"
    scene.view_settings.look = "Medium High Contrast" if bpy.app.version < (4, 0, 0) else "None"
    scene.world = bpy.data.worlds.new("StudioWorld")
    scene.world.use_nodes = True
    scene.world.node_tree.nodes["Background"].inputs[0].default_value = (0.7, 0.7, 0.7, 1)
    scene.world.node_tree.nodes["Background"].inputs[1].default_value = 0.6
    for name, position, energy, size in (
        ("Key", (3, -4, 5), 450, 4),
        ("Fill", (-3, -1, 3), 300, 4),
        ("Rim", (0, 4, 4), 400, 3),
    ):
        light = bpy.data.lights.new(name, "AREA")
        light.energy, light.size = energy, size
        obj = bpy.data.objects.new(name, light)
        scene.collection.objects.link(obj)
        obj.location = position
        aim(obj, (0, 0, 1))
    camera_data = bpy.data.cameras.new("ReferenceCamera")
    camera_data.type = "ORTHO"
    camera = bpy.data.objects.new("ReferenceCamera", camera_data)
    scene.collection.objects.link(camera)
    scene.camera = camera
    # 팔·장식이 넓은 모델도 네 방향에서 프레임 안에 들어오도록 폭을 포함한다.
    horizontal = max(dimensions.x, dimensions.y) * scale
    full_scale = max(2.25, horizontal * 1.12 * 768 / 512)
    for view, angle in (("front", 0), ("left", math.pi / 2),
                        ("back", math.pi), ("right", 3 * math.pi / 2)):
        for closeup in (False, True):
            z = 1.55 if closeup else 1.0
            camera.location = (4 * math.sin(angle), -4 * math.cos(angle), z)
            aim(camera, (0, 0, z))
            camera_data.ortho_scale = max(1.0, horizontal * 0.7) if closeup else full_scale
            suffix = "_closeup" if closeup else ""
            scene.render.filepath = str(output / f"{view}{suffix}.png")
            bpy.ops.render.render(write_still=True)


if __name__ == "__main__":
    main()
