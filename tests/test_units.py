import json
from datetime import date
from pathlib import Path

import pytest

from feidee_cli import jsonish, models, parsing
from feidee_cli.errors import Ambiguous, InvalidArgument, NotFound
from feidee_cli.resolver import resolve

FIX = Path(__file__).parent / "fixtures"


# ---------- jsonish ----------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("{result:'ok'}", {"result": "ok"}),
        ("{result:'2'}", {"result": "2"}),
        ("{id:{id:123},result:'ok'}", {"id": {"id": 123}, "result": "ok"}),
        ("{result:'ok', id:{outId:1,inId:2}}", {"result": "ok", "id": {"outId": 1, "inId": 2}}),
        ('{"a": [1, 2.5, -3], "b": null}', {"a": [1, 2.5, -3], "b": None}),
        ("{msg:'it\\'s, ok: yes', flag:true, u:undefined}", {"msg": "it's, ok: yes", "flag": True, "u": None}),
        ("{'k':\"v\",}", {"k": "v"}),
    ],
)
def test_jsonish(text, expected):
    assert jsonish.loads(text) == expected


def test_jsonish_rejects_garbage():
    with pytest.raises(ValueError):
        jsonish.loads("<html>")


# ---------- parsing ----------


def test_parse_meta():
    meta = parsing.parse_meta((FIX / "tally_new.html").read_text())
    cats = {(c["type"], c["id"]): c for c in meta["categories"]}
    assert cats[("payout", 100)]["is_leaf"] is False
    assert cats[("payout", 101)] == {
        "id": 101,
        "name": "早午晚餐",
        "type": "payout",
        "parent_id": 100,
        "is_leaf": True,
        "parent_name": "食品酒水",
    }
    assert cats[("income", 301)]["parent_name"] == "职业收入"
    assert [a["name"] for a in meta["accounts"]] == ["现金", "招商银行", "微信钱包"]
    assert meta["stores"] == [{"id": 21, "name": "超市"}, {"id": 22, "name": "美团外卖"}]
    assert meta["members"] == [{"id": 31, "name": "本人"}]
    assert meta["projects"] == [{"id": 41, "name": "旅游"}]


def test_parse_books():
    books = parsing.parse_books((FIX / "report_index.html").read_text())
    assert books == [
        {"id": 1001, "name": "日常账本", "current": True},
        {"id": 1002, "name": "装修账本", "current": False},
    ]


def test_auto_submit_form():
    method, action, data = parsing.auto_submit_form(
        (FIX / "sso_form.html").read_text(), "https://login.sui.com/auth.do"
    )
    assert method == "POST" and action == "https://www.sui.com/sso/redirect.do"
    assert data == {"token": "abc", "returnUrl": "https://www.sui.com/"}
    assert parsing.auto_submit_form("<html></html>", "x") is None
    assert parsing.looks_like_login_page((FIX / "login_page.html").read_text())


# ---------- models ----------


def _raw_list():
    return list(models.iter_raw_tallies(json.loads((FIX / "tally_list.json").read_text())))


def test_normalize_tally_payout():
    t = models.normalize_tally(_raw_list()[0], {22: "美团外卖"})
    assert t == {
        "id": 5001,
        "type": "payout",
        "type_name": "支出",
        "time": "2026-12-19T12:00:00+08:00",
        "amount": 32.5,
        "category": {"id": 101, "name": "早午晚餐"},
        "account": {"id": 13, "name": "微信钱包"},
        "to_account": None,
        "member": {"id": 31, "name": "本人"},
        "project": None,
        "store": {"id": 22, "name": "美团外卖"},
        "memo": "牛肉面",
    }


def test_normalize_tally_transfer():
    t = models.normalize_tally(_raw_list()[2])
    assert t["type"] == "transfer"
    assert t["account"] == {"id": 12, "name": "招商银行"} and t["to_account"] == {"id": 13, "name": "微信钱包"}
    assert t["category"] is None


def test_update_form_keeps_fields():
    form = models.tally_update_form(_raw_list()[0])
    assert form == {
        "id": "5001",
        "store": "22",
        "category": "101",
        "project": "0",
        "member": "31",
        "memo": "牛肉面",
        "url": "",
        "time": "2026.12.19 12:00",
        "price": "32.50",
        "account": "13",
    }
    tform = models.tally_update_form(_raw_list()[2])
    assert tform["out_account"] == "12" and tform["in_account"] == "13" and "account" not in tform
    assert tform["price2"] == "500.00"


def test_id_prefers_sid_and_store_fields():
    raw = {
        "tranId": 1,
        "sId": "9007199254740993",
        "tranType": 2,
        "transferStoreId": 7,
        "sellerAcountId": 13,
        "date": {"time": 1797652800000},
    }
    t = models.normalize_tally(raw, {7: "加油站"})
    assert t["id"] == 9007199254740993
    assert t["store"] == {"id": 7, "name": "加油站"} and t["to_account"]["id"] == 13
    assert models.tally_update_form(raw)["store"] == "7"


def test_web_time():
    from datetime import datetime

    assert models.web_time(datetime(2026, 1, 5, 8, 3)) == "2026.01.05 08:03"
    assert models.web_time(datetime(2026, 1, 5, 8, 3, 7)) == "2026.01.05 08:03:7"


def test_parse_time_and_dates():
    assert models.parse_time("2026-12-19 08:30").strftime("%Y-%m-%d %H:%M") == "2026-12-19 08:30"
    assert models.parse_time("2026.12.19").hour == 12
    assert models.parse_day("20261219") == date(2026, 12, 19)
    assert models.parse_month("2026-02") == (date(2026, 2, 1), date(2026, 2, 28))
    assert models.parse_month("2026-12") == (date(2026, 12, 1), date(2026, 12, 31))
    with pytest.raises(InvalidArgument):
        models.parse_day("2026-13-40")
    assert models.norm_type("支出") == "payout" and models.norm_type("Expense") == "payout"


def test_year_sum():
    rows = models.normalize_year_sum({"2026": {"1": {"income": 10, "payout": 3}, "12": {"income": 1, "payout": 2.5}}})
    assert rows == [
        {"month": "2026-01", "income": 10.0, "payout": 3.0, "balance": 7.0},
        {"month": "2026-12", "income": 1.0, "payout": 2.5, "balance": -1.5},
    ]


# ---------- resolver ----------


@pytest.fixture
def meta():
    return parsing.parse_meta((FIX / "tally_new.html").read_text())


def test_resolve_exact_and_id(meta):
    assert resolve("category", "早午晚餐", meta["categories"], cat_type="payout", leaf_only=True)["id"] == 101
    assert resolve("category", "#301", meta["categories"], cat_type="income")["name"] == "工资收入"
    assert resolve("account", "招商银行", meta["accounts"])["id"] == 12
    assert resolve("account", "12", meta["accounts"])["name"] == "招商银行"


def test_resolve_ambiguous_and_path(meta):
    with pytest.raises(Ambiguous) as e:
        resolve("category", "其他", meta["categories"], cat_type="payout", leaf_only=True)
    assert {c["id"] for c in e.value.details["candidates"]} == {202, 501}
    assert resolve("category", "行车交通/其他", meta["categories"], cat_type="payout", leaf_only=True)["id"] == 202


def test_resolve_parent_category_requires_leaf(meta):
    with pytest.raises(Ambiguous) as e:
        resolve("category", "食品酒水", meta["categories"], cat_type="payout", leaf_only=True)
    assert [c["name"] for c in e.value.details["candidates"]] == ["早午晚餐", "烟酒茶"]


def test_resolve_not_found_suggests(meta):
    with pytest.raises(NotFound) as e:
        resolve("account", "招商", meta["accounts"])
    assert e.value.details["candidates"][0]["name"] == "招商银行"
    with pytest.raises(NotFound):
        resolve("category", "工资收入", meta["categories"], cat_type="payout")


def test_compare_row():
    row = models.normalize_compare_row(
        {
            "balance": -120.5,
            "dayBalance": 30,
            "date": {"time": 1797652800000},
            "money": {"in": 0, "out": 30, "income": 0, "payout": 0, "claims": 0, "debet": 0},
        }
    )
    assert row == {"date": "2026-12-19", "inflow": 0.0, "outflow": 30.0, "day_change": 30.0, "balance": -120.5}


def test_memo_html_unescaped_on_read_and_update():
    raw = {
        "sId": "1",
        "tranType": 1,
        "memo": "a&amp;b &lt;x&gt;",
        "categoryName": "R&amp;D",
        "categoryId": 5,
        "itemAmount": 1,
        "date": {"time": 1797652800000},
    }
    assert models.normalize_tally(raw)["memo"] == "a&b <x>"
    assert models.normalize_tally(raw)["category"]["name"] == "R&D"
    assert models.tally_update_form(raw)["memo"] == "a&b <x>"


# ---------- review fixes ----------


@pytest.mark.parametrize("bad", ["25:00", "2026-02-30 10:00", "2026-12-19 24:61"])
def test_parse_time_invalid_is_structured(bad):
    with pytest.raises(InvalidArgument):
        models.parse_time(bad)


def test_parse_month_and_types():
    with pytest.raises(InvalidArgument):
        models.parse_month("2026-13")
    assert models.parse_time(20261219).date() == date(2026, 12, 19)  # 非字符串（批量 JSON 里的数字）也能处理


def test_transfer_edit_keeps_receiving_amount_when_currency_amount_zero():
    raw = {
        "sId": "1",
        "tranType": 2,
        "itemAmount": 50,
        "currencyAmount": 0,
        "buyerAcountId": 1,
        "sellerAcountId": 2,
        "date": {"time": 1797652800000},
    }
    assert models.tally_update_form(raw)["price2"] == "50.00"


def test_amount_must_be_finite_and_bounded():
    from feidee_cli.app import _parse_amount

    for bad in ("inf", "nan", "1e10", "-1", "0"):
        with pytest.raises(InvalidArgument):
            _parse_amount(bad)
    assert _parse_amount("12.5") == 12.5


def test_redact_login_material():
    from feidee_cli.client import redact

    assert redact({"email": "a", "password": "x", "uid": "u", "vccode": "v", "token": "t", "opt": "list2"}) == {
        "email": "a",
        "password": "***",
        "uid": "***",
        "vccode": "***",
        "token": "***",
        "opt": "list2",
    }


def test_store_writes_leave_no_temp_files(tmp_path):
    from feidee_cli.store import Store

    st = Store(tmp_path)
    for i in range(3):
        st.cache_set("k", {"i": i})
        st.update_session(x=i)
    assert st.cache_get("k", 60) == {"i": 2} and st.load_session()["x"] == 2
    assert not [p for p in tmp_path.rglob("*") if p.name.endswith(".tmp")]
    assert oct((tmp_path / "session.json").stat().st_mode & 0o777) == "0o600"


# ---------- terminal QR ----------


def _decode_terminal_qr(text: str) -> list[list[bool]]:
    """把半块字符二维码还原成「是否为暗模块」矩阵（True=暗）。"""
    import re

    rows: list[list[bool]] = []
    for line in re.sub(r"\x1b\[[0-9;]*m", "", text).splitlines():
        top, bottom = [], []
        for ch in line:
            # 亮模块画成实心（白），暗模块留空（黑）
            top.append(ch in ("\u00a0", " ", "\u2584"))  # 上半为暗：全空 或 下半块
            bottom.append(ch in ("\u00a0", " ", "\u2580"))  # 下半为暗：全空 或 上半块
        rows += [top, bottom]
    return rows


@pytest.mark.parametrize("color", [True, False])
def test_terminal_qr_polarity_matches_qr_matrix(color):
    import qrcode

    from feidee_cli.cli import render_terminal_qr

    content = "https://login.sui.com/api/qrcode_forward.do?type=1&uuid=0123456789abcdef0123456789abcdef"
    text = render_terminal_qr(content, color=color)
    assert ("\x1b[" in text) is color  # 只有 color 模式带 ANSI 颜色
    qr = qrcode.QRCode(border=2)
    qr.add_data(content)
    qr.make(fit=True)
    matrix = [[bool(m) for m in row] for row in qr.get_matrix()]  # 公开 API，含四周静区，True=暗
    grid = _decode_terminal_qr(text)
    # 整个画面（含静区）每个模块的黑白都要与二维码一致（暗=暗），扫码器才能识别
    assert grid[: len(matrix)] == matrix
    # 行数为奇数时渲染会补一行，补的这行必须是亮的（相当于加宽静区）
    assert all(not any(row) for row in grid[len(matrix) :])
    # 静区必须是亮的
    assert not any(matrix[0]) and not any(row[0] for row in matrix)


def test_terminal_qr_color_mode_pins_colors():
    from feidee_cli.cli import render_terminal_qr

    text = render_terminal_qr("hello", color=True)
    assert "\x1b[48;5;232m" in text and "\x1b[38;5;255m" in text  # 固定黑底、白前景


def test_version_is_single_sourced():
    import re
    from pathlib import Path

    import feidee_cli

    pyproject = (Path(__file__).parent.parent / "pyproject.toml").read_text()
    project = pyproject.split("[project]", 1)[1].split("\n[", 1)[0]  # 只看 [project] 表
    assert 'dynamic = ["version"]' in project and not re.search(r"^version\s*=", project, re.M)
    assert 'version = { attr = "feidee_cli.__version__" }' in pyproject
    assert re.fullmatch(r"\d+\.\d+\.\d+([ab]|rc)?\d*", feidee_cli.__version__)
