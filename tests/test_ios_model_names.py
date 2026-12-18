import pytest

from services.devices.ios_model_names import has_home_indicator, ios_model_name


@pytest.mark.parametrize(
    ("product_type", "model_name"),
    [
        ("iPhone11,8", "iPhone XR"),
        ("iPhone11,4", "iPhone XS Max"),
        ("iPhone11,6", "iPhone XS Max"),
        ("iPhone16,1", "iPhone 15 Pro"),
        ("iPad13,1", "iPad Air (4th generation)"),
        ("iPad13,2", "iPad Air (4th generation)"),
        ("iPad17,2", "iPad Pro 11-inch (M5)"),
        ("iPhone99,1", "iPhone99,1"),
        ("iPad13,3", "iPad13,3"),
        ("", ""),
    ],
)
def test_displays_market_name_or_original_product_type(product_type, model_name):
    assert ios_model_name(product_type) == model_name


@pytest.mark.parametrize(("model", "expected"), [
    ("iPhone10,1", False), ("iPhone10,3", True), ("iPhone11,8", True),
    ("iPhone12,8", False), ("iPhone14,6", False), ("iPhone15,2", True),
    ("iPad7,4", False), ("iPad8,1", True), ("iPad11,7", False), ("iPad12,1", False),
    ("iPad13,1", True), ("iPad13,18", True), ("iPad99,1", False), ("", False),
])
def test_indicator_shortcut_requires_known_model_without_home_button(model, expected):
    assert has_home_indicator(model) is expected
