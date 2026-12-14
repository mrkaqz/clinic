import re
from datetime import date

from app.formatting import thaidate_short
from app.models import Role
from app.web import asset_hash, asset_url

IMMUTABLE = "public, max-age=31536000, immutable"


def test_asset_url_has_content_hash():
    h = asset_hash("app.css")
    assert h and re.fullmatch(r"[0-9a-f]{10}", h)
    assert asset_url("app.css") == f"/static/app.css?v={h}"


def test_pages_link_versioned_assets(admin_client):
    html = admin_client.get("/month").text
    assert asset_url("app.css") in html
    assert asset_url("app.js") in html and asset_url("vendor/htmx.min.js") in html
    assert "/static/dashboard.js?v=" in admin_client.get("/dashboard").text


def test_static_cache_headers(client):
    r = client.get(asset_url("app.css"))
    assert r.status_code == 200
    assert r.headers["cache-control"] == IMMUTABLE
    r = client.get("/static/app.css")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-cache"


def test_stale_version_is_not_immutable(client):
    r = client.get("/static/app.css?v=stale")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-cache"


def test_missing_static_file_not_cached(client):
    r = client.get("/static/nope.css?v=x")
    assert r.status_code == 404
    assert "immutable" not in r.headers["cache-control"]
    assert r.headers["cache-control"] == "no-store"


def test_html_pages_stay_no_store(admin_client):
    assert admin_client.get("/month").headers["cache-control"] == "no-store"


def test_month_page_uses_wide_layout_and_short_date(admin_client):
    assert thaidate_short(date(2026, 10, 1)) == "1 ต.ค."
    html = admin_client.get("/month?ym=2569-10").text
    assert "wide" in html and "grid-table" in html
    rows = html[html.index("<tbody>"):]
    assert "1 ต.ค.</a>" in rows
    date_cells = re.findall(r'<td data-label="วันที่"[^>]*><a[^>]*>([^<]*)</a>', rows)
    assert date_cells and all(not re.search(r"25\d\d", c) for c in date_cells)


def _form_attrs(html, prefix):
    used = set(re.findall(rf'form="({prefix}-\d+)"', html))
    ids = set(re.findall(rf'<form id="({prefix}-\d+)"', html))
    return used, ids


def test_setup_form_attributes_match_forms(admin_client):
    for path, prefix in (("/setup/people", "person"), ("/setup/categories", "cat")):
        used, ids = _form_attrs(admin_client.get(path).text, prefix)
        assert used and used == ids


def test_setup_viewer_has_no_cell_inputs(make_client):
    viewer = make_client(Role.viewer)
    for path in ("/setup/people", "/setup/categories"):
        html = viewer.get(path).text
        assert "cell-in" not in html
