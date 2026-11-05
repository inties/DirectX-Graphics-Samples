"""Convert the pinned niagara_bistro asset to MiniEngine's core PBR/DDS path.

Requires Pillow, NumPy and tools/texconv.exe (Microsoft DirectXTex).
The source asset stays untouched. Intermediate images go in tmp/bistro.
"""

import copy
import json
from pathlib import Path
import subprocess

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "source"
OUTPUT = ROOT / "prepared"
TEMP = ROOT.parents[1] / "tmp/bistro/textures"
TEXCONV = ROOT / "tools/texconv.exe"
MAX_TEXTURE_SIZE = 2048


def to_linear(rgb):
    return np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)


def to_srgb(rgb):
    rgb = np.clip(rgb, 0, 1)
    return np.where(rgb <= 0.0031308, rgb * 12.92, 1.055 * rgb ** (1 / 2.4) - 0.055)


def metal_rough(diffuse, specular):
    """Khronos' spec/gloss workflow conversion, evaluated in linear RGB.

    Reference: glTF KHR_materials_pbrSpecularGlossiness examples,
    convert-between-workflows/js/three.pbrUtilities.js.
    """
    brightness = lambda rgb: np.sqrt(np.sum(rgb * rgb * np.array([0.299, 0.587, 0.114], dtype=np.float32), axis=-1))
    strength = 1 - np.max(specular, axis=-1)
    spec_brightness = brightness(specular)
    b = brightness(diffuse) * strength / 0.96 + spec_brightness - 0.08
    metallic = np.clip((-b + np.sqrt(np.maximum(b * b - 0.16 * (0.04 - spec_brightness), 0))) / 0.08, 0, 1)
    metallic = np.where(spec_brightness < 0.04, 0, metallic)[..., None]
    from_diffuse = diffuse * strength[..., None] / 0.96 / np.maximum(1 - metallic, 1e-6)
    from_specular = (specular - 0.04 * (1 - metallic)) / np.maximum(metallic, 1e-6)
    base = np.clip(from_diffuse * (1 - metallic**2) + from_specular * metallic**2, 0, 1)
    return base, metallic[..., 0]


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    TEMP.mkdir(parents=True, exist_ok=True)
    asset = json.loads((SOURCE / "bistro.gltf").read_text(encoding="utf-8"))
    source_textures, source_images = asset["textures"], asset["images"]
    asset["textures"], asset["images"] = [], []
    converted = {}
    compression_jobs = {False: [], True: []}

    def cached(name):
        return (OUTPUT / (name + ".dds")).exists() or (TEMP / (name + ".png")).exists()

    def source_image(info):
        texture = source_textures[info["index"]]
        index = texture.get("extensions", {}).get("MSFT_texture_dds", {}).get("source", texture["source"])
        return SOURCE / source_images[index]["uri"]

    def load(info, size=None):
        if info is None:
            return np.ones((1, 1, 4), dtype=np.float32)
        with Image.open(source_image(info)) as original:
            image = original.convert("RGBA")
            image.thumbnail((MAX_TEXTURE_SIZE, MAX_TEXTURE_SIZE), Image.Resampling.LANCZOS)
            if size is not None and image.size != size:
                image = image.resize(size, Image.Resampling.BILINEAR)
            return np.asarray(image, dtype=np.float32) / 255

    def save_texture(pixels, name, srgb, template=None):
        image_path = TEMP / (name + ".png")
        dds_path = OUTPUT / (name + ".dds")
        if not dds_path.exists():
            if not image_path.exists():
                pending_path = image_path.with_suffix(".png.part")
                Image.fromarray(np.uint8(np.clip(pixels * 255 + 0.5, 0, 255))).save(pending_path, format="PNG", compress_level=1)
                pending_path.replace(image_path)
            compression_jobs[srgb].append(image_path)
        image_index = len(asset["images"])
        asset["images"].append({"uri": dds_path.name})
        texture = {"source": image_index}
        if template and "sampler" in source_textures[template["index"]]:
            texture["sampler"] = source_textures[template["index"]]["sampler"]
        asset["textures"].append(texture)
        info = {"index": len(asset["textures"]) - 1}
        if template and "texCoord" in template:
            info["texCoord"] = template["texCoord"]
        return info

    def convert_texture(info, srgb):
        key = (info["index"], srgb)
        if key not in converted:
            name = f"texture_{key[0]}_{int(srgb)}"
            converted[key] = save_texture(None if cached(name) else load(info), name, srgb, info)
        result = copy.deepcopy(info)
        result["index"] = converted[key]["index"]
        return result

    for index, material in enumerate(asset["materials"]):
        extensions = material.pop("extensions", {})
        spec_gloss = extensions.get("KHR_materials_pbrSpecularGlossiness")
        if spec_gloss:
            diffuse_info = spec_gloss.get("diffuseTexture")
            specular_info = spec_gloss.get("specularGlossinessTexture")
            base_name, mr_name = f"material_{index}_base", f"material_{index}_mr"
            reuse = (diffuse_info or specular_info) and cached(base_name) and cached(mr_name)
            base, mr = None, None
            if not reuse:
                sizes = []
                for info in (diffuse_info, specular_info):
                    if info:
                        with Image.open(source_image(info)) as image:
                            scale = min(1, MAX_TEXTURE_SIZE / max(image.size))
                            sizes.append(tuple(max(1, round(v * scale)) for v in image.size))
                size = tuple(map(max, zip(*sizes))) if sizes else (1, 1)
                diffuse, specular = load(diffuse_info, size), load(specular_info, size)
                diffuse_factor = np.array(spec_gloss.get("diffuseFactor", [1, 1, 1, 1]), dtype=np.float32)
                base, metallic = metal_rough(
                    to_linear(diffuse[..., :3]) * diffuse_factor[:3],
                    to_linear(specular[..., :3]) * np.array(spec_gloss.get("specularFactor", [1, 1, 1]), dtype=np.float32))
                roughness = 1 - specular[..., 3] * spec_gloss.get("glossinessFactor", 1)
            pbr = {"metallicFactor": 1, "roughnessFactor": 1}
            if diffuse_info or specular_info:
                if not reuse:
                    shape = base.shape[:2]
                    alpha = np.broadcast_to(diffuse[..., 3] * diffuse_factor[3], shape)
                    base = np.dstack((to_srgb(base), alpha))
                    mr = np.dstack((np.ones(shape, dtype=np.float32), np.broadcast_to(roughness, shape), metallic))
                pbr["baseColorTexture"] = save_texture(base, base_name, True, diffuse_info or specular_info)
                pbr["metallicRoughnessTexture"] = save_texture(mr, mr_name, False, specular_info or diffuse_info)
            else:
                pbr.update(baseColorFactor=[*base[0, 0].tolist(), float(diffuse_factor[3])],
                           metallicFactor=float(metallic[0, 0]), roughnessFactor=float(roughness[0, 0]))
            material["pbrMetallicRoughness"] = pbr
        else:
            pbr = material.setdefault("pbrMetallicRoughness", {})
            for slot, srgb in [("baseColorTexture", True), ("metallicRoughnessTexture", False)]:
                if slot in pbr:
                    pbr[slot] = convert_texture(pbr[slot], srgb)

        # MiniEngine has alpha blending, but no refractive transmission pass.
        transmission = extensions.get("KHR_materials_transmission", {}).get("transmissionFactor", 0)
        if transmission:
            material["alphaMode"] = "BLEND"
            pbr.setdefault("baseColorFactor", [1, 1, 1, 1])[3] *= 1 - transmission
        for slot, srgb in [("normalTexture", False), ("occlusionTexture", False), ("emissiveTexture", True)]:
            if slot in material:
                material[slot] = convert_texture(material[slot], srgb)
        if (index + 1) % 10 == 0:
            print(f"Prepared {index + 1}/{len(asset['materials'])} materials", flush=True)

    # Batch files so GPU compression only initializes Direct3D once per color space.
    for srgb, paths in compression_jobs.items():
        if not paths:
            continue
        file_list = TEMP / f"compress_{int(srgb)}.txt"
        file_list.write_text("\n".join(map(str, paths)), encoding="utf-8")
        args = [str(TEXCONV), "-nologo", "-y", "-m", "0", "-f",
                "BC7_UNORM_SRGB" if srgb else "BC7_UNORM", "-o", str(OUTPUT)]
        args += ["-srgb"] if srgb else ["--ignore-srgb"]
        print(f"Compressing {len(paths)} {'sRGB' if srgb else 'linear'} textures", flush=True)
        result = subprocess.run(args + ["-flist", str(file_list)], capture_output=True, text=True)
        (TEMP / f"compress_{int(srgb)}.log").write_text(result.stdout + result.stderr, encoding="utf-8")
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        for path in paths:
            if not (OUTPUT / (path.stem + ".dds")).exists():
                raise RuntimeError(f"Missing compressed texture: {path.stem}")

    # Preserve all meshes, nodes and animation data. Lighting uses the viewer's sun/IBL.
    for buffer in asset["buffers"]:
        buffer["uri"] = "../source/" + buffer["uri"]
    for node in asset["nodes"]:
        node.pop("extensions", None)
    for key in ("extensions", "extensionsUsed", "extensionsRequired"):
        asset.pop(key, None)
    output_path = OUTPUT / "bistro.gltf"
    output_path.write_text(json.dumps(asset, separators=(",", ":")), encoding="utf-8")
    print(f"Prepared {output_path}: {len(asset['nodes'])} nodes, {len(asset['images'])} textures")


if __name__ == "__main__":
    main()
