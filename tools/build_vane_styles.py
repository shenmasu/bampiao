#!/usr/bin/env python3
"""Build the Vane style catalog and compact previews for Bampiao.

Run after downloading the pinned Vane repository files listed in SOURCE_FILES.
The output is committed so production never downloads upstream assets at runtime.
"""

from __future__ import annotations

import argparse
import io
import json
import re
from pathlib import Path

from PIL import Image, ImageOps


SOURCE_COMMIT = "82cce89548afd91367e8a5286a2e37495ee27824"
SOURCE_REPO = "https://github.com/VaneAi888/vane-gpt-image-skills"
COVER_RANGES = tuple(range(1, 100, 9))
POSTER_RANGES = (1, 10, 19, 28)
REDPACKET_FILES = (
    "01-09-传统艺术.png",
    "10-18-趣味角色.png",
    "19-27-现代设计.png",
    "28-36-自然艺术.png",
)
PET_PRESETS = (
    ("01", "多样姿势", "01-varied-poses.png", "九种姿势与景别交错，主体清晰、动作自然"),
    ("02", "中国红影棚", "02-red-studio.png", "中国红摄影棚、暖金灯光与克制的春节道具"),
    ("03", "黑金影棚", "03-black-gold-studio.png", "黑金摄影棚、清晰轮廓光与精致节庆氛围"),
    ("04", "纯白影棚", "04-white-studio.png", "纯白高调摄影棚、干净留白与轻量春节元素"),
)
XHS_PRESETS = (
    ("01", "手帐拼贴", "scrapbook", "approved-plant-reference.png", "纸张纹理、手写感标题、贴纸与不规则拼贴"),
    ("02", "极简产品", "minimal-product", "strawberry-style-reference.png", "白底留白、单一主体、克制线条与统一产品视觉"),
    ("03", "撞色大字", "bold-color", "approved-color-reference.png", "高对比撞色、超大字标题、强节奏色块和清晰信息层级"),
)
GIF_STYLES = (
    ("01", "Q版萌系"), ("02", "真人实拍"), ("03", "像素风"),
    ("04", "日漫二次元"), ("05", "3D立体"), ("06", "手绘涂鸦"),
    ("07", "扁平矢量"), ("08", "极简线稿"), ("09", "毛绒布偶"),
    ("10", "拼贴剪纸"), ("11", "国风水墨"), ("12", "复古漫画"),
)

COVER_CATEGORIES = {
    1: "编辑与旅行",
    2: "建筑与人物",
    3: "拼贴与概念",
    4: "材质与动感",
    5: "生活与自然",
    6: "艺术与地貌",
    7: "色彩与器物",
    8: "电影感专题",
    9: "冷调与植物",
    10: "东方与工艺",
    11: "自然与实验",
}


def _image_file(root: Path, kind: str, start: int) -> Path:
    if kind == "cover":
        return root / "skills" / "versatile-cover-designer" / "assets" / "previews" / (
            "%02d-%02d.png" % (start, start + 8)
        )
    return root / "skills" / "vane-cinematic-poster" / "assets" / (
        "poster-layouts-zh-%02d-%02d.png" % (start, start + 8)
    )


def _parse_cover_catalog(path: Path) -> dict[int, tuple[str, str]]:
    entries: dict[int, tuple[str, str]] = {}
    pattern = re.compile(r"^(\d{1,2})\.\s*([^：]+)：(.+)$")
    for line in path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line.strip())
        if match:
            entries[int(match.group(1))] = (match.group(2).strip(), match.group(3).strip())
    if set(entries) != set(range(1, 100)):
        raise RuntimeError("cover catalog does not contain exactly styles 01-99")
    return entries


def _parse_poster_layouts(path: Path) -> dict[int, tuple[str, str]]:
    entries: dict[int, tuple[str, str]] = {}
    pattern = re.compile(r"^(\d{1,2})\.\s*\*\*(.+?)\*\*：(.+)$")
    for line in path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line.strip())
        if match:
            entries[int(match.group(1))] = (match.group(2).strip(), match.group(3).strip())
    if set(entries) != set(range(1, 37)):
        raise RuntimeError("poster catalog does not contain exactly layouts 01-36")
    return entries


def _parse_redpacket_styles(path: Path) -> dict[int, str]:
    text = path.read_text(encoding="utf-8")
    entries = {
        int(number): name.strip()
        for number, name in re.findall(r"\|\s*(\d{2})\s*\|\s*([^|\n]+?)\s*(?=\|)", text)
    }
    if set(entries) != set(range(1, 37)):
        raise RuntimeError("red packet catalog does not contain exactly styles 01-36")
    return entries


def _crop_tiles(source: Path, *, label_height: int) -> list[Image.Image]:
    image = Image.open(source).convert("RGB")
    width, height = image.size
    tiles: list[Image.Image] = []
    for row in range(3):
        y0 = round(row * height / 3)
        y1 = round((row + 1) * height / 3) - label_height
        for col in range(3):
            x0 = round(col * width / 3) + 2
            x1 = round((col + 1) * width / 3) - 2
            tiles.append(image.crop((x0, y0, x1, y1)))
    return tiles


def _normalize_tile(tile: Image.Image) -> Image.Image:
    tile = ImageOps.contain(tile, (384, 512), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (384, 512), "white")
    x = (canvas.width - tile.width) // 2
    y = (canvas.height - tile.height) // 2
    canvas.paste(tile, (x, y))
    return canvas


def _normalize_visual(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    visual = ImageOps.contain(image.convert("RGB"), size, Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", size, "white")
    canvas.paste(visual, ((size[0] - visual.width) // 2, (size[1] - visual.height) // 2))
    return canvas


def _save_webp(image: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, "WEBP", quality=78, method=6)


def build(source_root: Path, output: Path) -> None:
    covers = _parse_cover_catalog(
        source_root / "skills" / "versatile-cover-designer" / "references" / "style-catalog.md"
    )
    posters = _parse_poster_layouts(
        source_root
        / "skills"
        / "vane-cinematic-poster"
        / "references"
        / "layouts.md"
    )

    output.mkdir(parents=True, exist_ok=True)
    styles: list[dict] = []
    for group_index, start in enumerate(COVER_RANGES, start=1):
        tiles = _crop_tiles(_image_file(source_root, "cover", start), label_height=38)
        for offset, tile in enumerate(tiles):
            number = start + offset
            name, layout = covers[number]
            layout = layout.rstrip("。；; ")
            filename = "vane-cover-%03d.webp" % number
            _save_webp(_normalize_tile(tile), output / filename)
            styles.append({
                "id": "vane-cover-%03d" % number,
                "family": "cover",
                "number": number,
                "name": name,
                "category": COVER_CATEGORIES[group_index],
                "ratio": "3:4",
                "image": "vane/" + filename,
                "use_image_as_reference": True,
                "prompt": (
                    "封面视觉方向“%s”：%s。只迁移构图、配色、字体气质、材质和版面关系；"
                    "主体内容以用户提示词和用户参考图为准，不复刻示例主体、示例刊名或示例文字；"
                    "无文字要求优先：用户要求无文字或未提供文字时，画面中不得出现任何文字、"
                    "字母、数字、汉字、排版字样、标签或水印；用于标题和副标题的区域改用纯图像或干净留白。"
                ) % (name, layout),
            })

    for group_index, start in enumerate(POSTER_RANGES, start=1):
        tiles = _crop_tiles(_image_file(source_root, "poster", start), label_height=48)
        for offset, tile in enumerate(tiles):
            number = start + offset
            name, layout = posters[number]
            layout = layout.rstrip("。；; ")
            filename = "vane-poster-%02d.webp" % number
            _save_webp(_normalize_tile(tile), output / filename)
            styles.append({
                "id": "vane-poster-%02d" % number,
                "family": "poster",
                "number": number,
                "name": name,
                "category": ("人物主导", "字体主导", "场景与空间", "概念与图形")[
                    group_index - 1
                ],
                "ratio": "2:3",
                "image": "vane/" + filename,
                "use_image_as_reference": False,
                "prompt": (
                    "电影海报版式“%s”：%s。严格按该版式组织主体、片名、副标题和信息层级；"
                    "不复刻示例中的影片名、人物、奖项或文案，用户没有提供的文字不要虚构；"
                    "无文字要求优先：用户要求无文字或未提供文字时，画面中不得出现任何文字、"
                    "字母、数字、汉字、排版字样、标签或水印；用于标题和副标题的区域改用纯图像或干净留白。"
                ) % (name, layout),
            })

    redpacket = _parse_redpacket_styles(
        source_root / "skills" / "wechat-red-packet-cover" / "references" / "styles.md"
    )
    redpacket_groups = ("传统艺术", "趣味角色", "现代设计", "自然艺术")
    for group_index, filename in enumerate(REDPACKET_FILES, start=1):
        source_image = (
            source_root / "skills" / "wechat-red-packet-cover" / "assets" / "style-gallery" / filename
        )
        for offset, tile in enumerate(_crop_tiles(source_image, label_height=58)):
            number = (group_index - 1) * 9 + offset + 1
            name = redpacket[number]
            output_name = "vane-redpacket-%02d.webp" % number
            _save_webp(_normalize_tile(tile), output / output_name)
            styles.append({
                "id": "vane-redpacket-%02d" % number,
                "family": "redpacket",
                "number": number,
                "name": name,
                "category": redpacket_groups[group_index - 1],
                "ratio": "3:4",
                "image": "vane/" + output_name,
                "use_image_as_reference": False,
                "prompt": (
                    "微信静态红包封面视觉方向“%s”：%s。只生成封面插画本身，采用 3:4 竖版；"
                    "顶部为头像和祝福语留出干净空间，底部署名与按钮区域不要生成平台 UI；"
                    "不画微信头像、昵称、按钮、红包下摆或官方模板，除非用户明确要求文字，否则不添加文字。"
                ) % (name, redpacket_groups[group_index - 1]),
            })

    pet_root = source_root / "skills" / "vane-pet-new-year-portrait" / "assets"
    for number, name, filename, style_text in PET_PRESETS:
        output_name = "vane-pet-%s.webp" % number
        with Image.open(pet_root / filename) as opened:
            preview = _normalize_visual(opened, (384, 512))
        _save_webp(preview, output / output_name)
        styles.append({
            "id": "vane-pet-%s" % number,
            "family": "pet",
            "number": int(number),
            "name": name,
            "category": "宠物新年",
            "ratio": "3:4",
            "image": "vane/" + output_name,
            "use_image_as_reference": False,
            "prompt": (
                "宠物新年写真方向“%s”：%s。必须以用户提供的宠物照片为身份参考，"
                "保留可见品种、毛色、眼色、脸型、耳朵和花纹，不增加肢体或第二只宠物；"
                "构图完整、动物解剖自然、春节元素清楚；单次生成一张独立写真，不生成九宫格拼图，除非用户明确要求预览。"
            ) % (name, style_text),
        })

    xhs_root = source_root / "skills" / "vane-xhs-design" / "styles"
    for number, name, slug, filename, style_text in XHS_PRESETS:
        output_name = "vane-xhs-%s.webp" % number
        with Image.open(xhs_root / slug / "assets" / filename) as opened:
            preview = _normalize_visual(opened, (384, 512))
        _save_webp(preview, output / output_name)
        styles.append({
            "id": "vane-xhs-%s" % number,
            "family": "xhs",
            "number": int(number),
            "name": name,
            "category": "小红书图文",
            "ratio": "3:4",
            "image": "vane/" + output_name,
            "use_image_as_reference": False,
            "prompt": (
                "小红书图文风格“%s”：%s。单次生成一张完整封面或内页，不生成九宫格拼图；"
                "用户要做九页系列时分批生成并保持视觉统一；保留用户提供的标题、素材和事实，"
                "不复刻示例品牌、产品、文字或个人经历，无文字要求时标题区改为图像或留白。"
            ) % (name, style_text),
        })

    book_source = source_root / "skills" / "vane-book-cinema" / "assets" / "books-01-09.jpg"
    with Image.open(book_source) as opened:
        book_preview = _normalize_visual(opened, (384, 512))
    _save_webp(book_preview, output / "vane-book-cinema.webp")
    styles.append({
        "id": "vane-book-cinema",
        "family": "book",
        "number": 1,
        "name": "书页里的电影",
        "category": "书籍叙事",
        "ratio": "2:3",
        "image": "vane/vane-book-cinema.webp",
        "use_image_as_reference": False,
        "prompt": (
            "书籍电影海报：从用户给出的书名、作者、原文、摘要或主题中选取有依据的场景、人物、"
            "意象或论点，转译为一张原创 2:3 电影感海报；明确区分原书事实与视觉隐喻，"
            "不编造情节、引文、人物或非虚构案例，不复刻改编影视的演员和官方海报；"
            "用户要求不剧透时避开关键转折；用户要求无文字时禁止生成任何文字、字母或数字。"
        ),
    })

    gif_root = source_root / "previews"
    for number, name in GIF_STYLES:
        filename = "style-%s-%s.gif" % (
            number,
            {"01":"chibi","02":"realistic","03":"pixel","04":"anime","05":"3d","06":"doodle","07":"flat","08":"line","09":"plush","10":"papercut","11":"ink","12":"comic"}[number],
        )
        output_name = "vane-gif-%s.webp" % number
        with Image.open(gif_root / filename) as opened:
            opened.seek(0)
            preview = _normalize_visual(opened, (384, 384))
        _save_webp(preview, output / output_name)
        styles.append({
            "id": "vane-gif-%s" % number,
            "family": "gif",
            "number": int(number),
            "name": name,
            "category": "动态表情",
            "ratio": "1:1",
            "image": "vane/" + output_name,
            "use_image_as_reference": False,
            "gif": True,
            "prompt": (
                "单张循环动态表情，画风“%s”：保留用户照片或角色参考的脸型、发型、配色和识别特征，"
                "角色本人必须做清楚可辨的表情和肢体动作，不能只做整图平移、缩放或摇摆；"
                "输出一张方形循环 GIF，动作首尾自然衔接；除非用户要求文字，否则不添加文字；"
                "本风格可重复调用制作系列，但单次只生成一张。"
            ) % name,
        })

    payload = {
        "schema": 1,
        "source": {
            "repo": SOURCE_REPO,
            "commit": SOURCE_COMMIT,
            "license": "MIT",
            "copyright": ["Copyright (c) 2026 VaneAi888", "Copyright (c) 2026 WoYun520"],
        },
        "families": [
            {"id": "cover", "name": "封面风格", "count": 99},
            {"id": "poster", "name": "海报版式", "count": 36},
            {"id": "redpacket", "name": "红包封面", "count": 36},
            {"id": "pet", "name": "宠物写真", "count": 4},
            {"id": "xhs", "name": "小红书图文", "count": 3},
            {"id": "book", "name": "书籍电影", "count": 1},
            {"id": "gif", "name": "动态表情", "count": 12},
        ],
        "styles": styles,
    }
    (output / "styles.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    upstream_license = (source_root / "LICENSE").read_text(encoding="utf-8").strip()
    third_party_license = (
        source_root / "references" / "third-party-LICENSE"
    ).read_text(encoding="utf-8").strip()
    notices = """# Vane style notices

Style catalog descriptions and compact preview derivatives are adapted from:
%s
Source commit: %s

Bampiao uses only style descriptions, compact derivative previews and prompt
adaptations. The upstream generator scripts and large animated examples are
not redistributed.

## Upstream project license

%s

## Upstream third-party license

%s
""" % (SOURCE_REPO, SOURCE_COMMIT, upstream_license, third_party_license)
    (output / "THIRD_PARTY_NOTICES.txt").write_text(notices, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.source_root.resolve(), args.output.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
