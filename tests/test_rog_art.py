"""只用合成图块验证开发期素材工具。"""

import struct

import pytest

np = pytest.importorskip("numpy")

from tools.rog_art import atlas_blocks, inventory_index, rank_icons, silhouette


def texture():
    header = struct.pack("<4sIHHHI", b"KTEX", (1 << 13) | (2 << 4), 64, 64, 256, 4096)
    return header + bytes(4096)


def test_alpha_endpoints_and_vertical_origin():
    blocks = atlas_blocks(texture()).copy()
    blocks[:2, :, 0] = 200
    blocks[2:4, :, 2:8] = 255
    coverage = silhouette(blocks)
    assert coverage[-1] == [200] * 8
    assert coverage[-2] == [255] * 8
    assert coverage[0] == [0] * 8


def test_invalid_texture_or_bounds(tmp_path):
    with pytest.raises(ValueError):
        atlas_blocks(texture()[:-1])
    with pytest.raises(ValueError):
        atlas_blocks(b"KTEX" + bytes(14))
    (tmp_path / "inventoryimages.tex").write_bytes(texture())
    (tmp_path / "inventoryimages.xml").write_text(
        '<Atlas><Texture filename="inventoryimages.tex"/><Elements>'
        '<Element name="one.tex" u1="-0.01" u2="1" v1="0" v2="1"/></Elements></Atlas>',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="坐标越界"):
        inventory_index(tmp_path)


def test_shape_ranking_ignores_count_and_blank_slots():
    pytest.importorskip("cv2")
    empty = np.full((32, 32, 3), 230, dtype=np.uint8)
    slot = empty.copy()
    slot[:6, :8] = 0
    shape = np.zeros((8, 8), dtype=np.uint8)
    shape[3:7, 1:3] = 255
    icons = {"left": {"coverage": shape}, "right": {"coverage": shape[:, ::-1]}}
    assert rank_icons(empty, empty, icons) == []
    assert rank_icons(slot, empty, icons) == []
    slot[12:28, 4:12] = 0
    assert rank_icons(slot, empty, icons)[0] == ("left", 1.0)
