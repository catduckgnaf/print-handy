"""Restock orders share the forecast's material and color key (#1757)."""
from print_handy.webui import data as data_module


def test_saving_an_order_replaces_the_same_material_and_color_in_any_case(tmp_path):
    data = {"paths": {"state_home": str(tmp_path)}}
    data_module.save_restock_order(data, {"material": "pla", "color": "matte black",
                                          "pinned": True})
    orders = data_module.save_restock_order(data, {"material": "PLA", "color": "Matte  Black",
                                                   "pinned": False, "cleared": True})
    assert len(orders) == 1
    assert data_module.load_restock_orders(data)[0]["cleared"] is True
