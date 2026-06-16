"""水印配置与 HTML 片段生成。"""

from src.utils.watermark import (
    apply_watermark_to_report,
    load_watermark_config,
    watermark_html_banner,
    watermark_html_footer,
    watermark_json_meta,
)


def test_load_watermark_defaults():
    cfg = load_watermark_config({})
    assert cfg["enabled"] is True
    assert "安大叔" in cfg["banner"]


def test_watermark_json_meta():
    cfg = load_watermark_config({"watermark": {"banner": "ACME QA", "footer": "internal only"}})
    meta = watermark_json_meta(cfg)
    assert meta["_watermark"]["banner"] == "ACME QA"
    assert meta["_watermark"]["generator"] == "ui-automation-v3"


def test_apply_watermark_to_report():
    data = {"case_id": "T1"}
    cfg = load_watermark_config({"watermark": {"banner": "X"}})
    apply_watermark_to_report(data, cfg)
    assert data["_watermark"]["banner"] == "X"


def test_watermark_html_disabled():
    cfg = load_watermark_config({"watermark": {"enabled": False}})
    assert watermark_html_banner(cfg) == ""
    assert watermark_html_footer(cfg) == ""


def test_watermark_html_enabled():
    cfg = load_watermark_config({"watermark": {"banner": "Demo", "footer": "Foot"}})
    assert "Demo" in watermark_html_banner(cfg)
    assert "Foot" in watermark_html_footer(cfg)
