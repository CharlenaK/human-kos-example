"""User-facing names for the L1 core pack and the extension packs.

Pack ids are storage keys, not names: `aat` or `cn_rel` only mean something to someone
who already knows the vocabulary they point at. Every surface a reader can see (the
on-demand mount bar, the ShareAlike notice, toasts) shows `【中文全称（英文缩写）】`
instead, built from the table below so a pack is named in exactly one place.

`core` has no id in the mount bar, but it appears in licence notices, so it is named
here too.
"""

from __future__ import annotations

from typing import Dict, Tuple

# pack_id -> (中文全称, English abbreviation)
PACK_DISPLAY_NAMES: Dict[str, Tuple[str, str]] = {
    "core": ("Human KOS 核心知识库", "core"),
    "aat": ("盖蒂艺术与建筑叙词表", "AAT"),
    "cn_rel": ("概念网行动关系", "ConceptNet"),
    "compendium": ("成人身体活动能量代谢当量汇编", "Compendium"),
    "dila": ("法鼓文理学院佛学规范资料库", "DILA"),
    "edam": ("生物信息学本体", "EDAM"),
    "glottolog": ("世界语系与语言谱系", "Glottolog"),
    "iscedf": ("联合国教科文组织教育与培训学科分类", "ISCED-F"),
    "lcsh": ("美国国会图书馆主题标目表", "LCSH"),
    "periodo": ("历史分期目录", "PeriodO"),
    "unesco": ("联合国教科文组织叙词表", "UNESCO"),
}


def pack_display_name(pack_id: str) -> str:
    """`【中文全称（英文缩写）】`, or the bare id for a pack with no entry."""
    names = PACK_DISPLAY_NAMES.get(pack_id)
    if names is None:
        return pack_id
    return f"【{names[0]}（{names[1]}）】"


def pack_display_names(pack_ids: Tuple[str, ...] | list) -> Dict[str, str]:
    """`{pack_id: 【中文全称（英文缩写）】}` for the ids a caller is about to render."""
    return {pack_id: pack_display_name(pack_id) for pack_id in pack_ids}
