"""神象云账本：用 responses 模拟 login.sui.com/auth 与 yun.feidee.net，驱动真实 CLI 入口。

响应结构取自真实接口（字段名一致，数据为虚构）。
"""

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import responses

from feidee_cli import cloud
from feidee_cli.cli import main

FIX = Path(__file__).parent / "fixtures"
WWW = "https://www.sui.com"
LOGIN = "https://login.sui.com"
YUN = "https://yun.feidee.net"
BOOK = "700000000000000001"

SGD = {"symbol": "$", "code": "SGD", "name": "新加坡元"}
CNY = {"symbol": "¥", "code": "CNY", "name": "人民币"}

CATEGORIES = {
    "Expense": [
        {
            "id": "900000000000000100",
            "name": "饮食",
            "type": "Expense",
            "hidden": False,
            "parent_id": "0",
            "sub_categories": [
                {
                    "id": "900000000000000101",
                    "name": "早餐",
                    "type": "Expense",
                    "hidden": False,
                    "parent_id": "900000000000000100",
                    "sub_categories": [],
                },
                {
                    "id": "900000000000000102",
                    "name": "午餐",
                    "type": "Expense",
                    "hidden": False,
                    "parent_id": "900000000000000100",
                    "sub_categories": [],
                },
            ],
        },
        {
            "id": "900000000000000200",
            "name": "交通",
            "type": "Expense",
            "hidden": False,
            "parent_id": "0",
            "sub_categories": [
                {
                    "id": "900000000000000201",
                    "name": "打车",
                    "type": "Expense",
                    "hidden": False,
                    "parent_id": "900000000000000200",
                    "sub_categories": [],
                },
            ],
        },
    ],
    "Income": [
        {
            "id": "900000000000000300",
            "name": "职业收入",
            "type": "Income",
            "hidden": False,
            "parent_id": "0",
            "sub_categories": [
                {
                    "id": "900000000000000301",
                    "name": "工资",
                    "type": "Income",
                    "hidden": False,
                    "parent_id": "900000000000000300",
                    "sub_categories": [],
                },
            ],
        },
    ],
}
ACCOUNTS = [
    {
        "id": "1",
        "name": "现金账户",
        "type": "0",
        "amount": "10",
        "accounts": [
            {
                "id": "800000000000000001",
                "name": "钱包",
                "type": "Cash",
                "balance": "10.00",
                "currency": SGD,
                "sub_accounts": [],
                "hidden": False,
            },
        ],
    },
    {
        "id": "2",
        "name": "储蓄账户",
        "type": "0",
        "amount": "1000",
        "accounts": [
            {
                "id": "800000000000000002",
                "name": "DBS",
                "type": "Debit_Card",
                "balance": "1000.00",
                "currency": SGD,
                "sub_accounts": [],
                "hidden": False,
            },
            {
                "id": "800000000000000003",
                "name": "招行",
                "type": "Debit_Card",
                "balance": "500.00",
                "currency": CNY,
                "sub_accounts": [],
                "hidden": False,
            },
        ],
    },
    {
        "id": "3",
        "name": "信用账户",
        "type": "1",
        "amount": "-200",
        "accounts": [
            {
                "id": "800000000000000004",
                "name": "Citi",
                "type": "Credit_Card",
                "balance": "-200.00",
                "currency": SGD,
                "sub_accounts": [],
                "hidden": False,
            },
        ],
    },
]
MERCHANTS = [{"id": "600000000000000001", "name": "FairPrice", "hidden": False, "parent_id": "0"}]
MEMBERS = [{"id": "610000000000000001", "name": "本人", "hidden": False, "parent_id": "0"}]
PROJECTS = [{"id": "620000000000000001", "name": "日本旅行", "hidden": False, "parent_id": "0"}]


def make_xlsx(extra: bytes = b"") -> bytes:
    """最小但完整的 xlsx（zip，含必需部件）。"""
    import io
    import zipfile

    def entry(name: str) -> zipfile.ZipInfo:
        # 固定时间戳：writestr(文件名) 会写入当前时间，两次调用跨过 2 秒边界时内容就不同，测试会偶发失败
        return zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(entry("[Content_Types].xml"), "<Types/>")
        z.writestr(entry("xl/workbook.xml"), "<workbook/>")
        z.writestr(entry("xl/worksheets/sheet1.xml"), b"<worksheet/>" + extra)
    return buf.getvalue()


def tx_row(id_, bt, amount, t_ms, **kw):
    row = {
        "id": id_,
        "business_type": bt,
        "transaction_time": str(t_ms),
        "created_time": str(t_ms),
        "remark": kw.get("remark", ""),
        "amount": amount,
    }
    if bt == "Transfer":
        row.update(
            from_amount=amount,
            to_amount=kw.get("to_amount", amount),
            from_account={"id": "800000000000000002", "name": "DBS", "currency": SGD},
            to_account=kw.get("to_account", {"id": "800000000000000001", "name": "钱包", "currency": SGD}),
        )
    else:
        row.update(
            category=kw.get("category", {"id": "900000000000000102", "name": "午餐", "type": bt}),
            account=kw.get("account", {"id": "800000000000000001", "name": "钱包", "currency": SGD}),
        )
    for k in ("merchant", "member", "project"):
        if k in kw:
            row[k] = kw[k]
    return row


T1 = 1797652800000  # 2026-12-19 12:00 +08:00
ROWS = [
    tx_row(
        "500000000000000001",
        "Expense",
        "12.50",
        T1,
        remark="laksa &amp; kopi",
        merchant=MERCHANTS[0],
        member=MEMBERS[0],
    ),
    tx_row(
        "500000000000000002",
        "Income",
        "5000.00",
        T1 - 86400000,
        category={"id": "900000000000000301", "name": "工资", "type": "Income"},
        account={"id": "800000000000000002", "name": "DBS", "currency": SGD},
    ),
    tx_row("500000000000000003", "Transfer", "100.00", T1 - 2 * 86400000),
    tx_row(
        "500000000000000004",
        "Expense",
        "30.00",
        T1 - 3 * 86400000,
        account={"id": "800000000000000003", "name": "招行", "currency": CNY},
    ),
]
for _r in ROWS:  # exchange_amount：按账本本位币 (SGD) 折算的金额
    _r["exchange_amount"] = "5.62" if _r["id"] == "500000000000000004" else _r["amount"]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FEIDEE_HOME", str(tmp_path))
    monkeypatch.delenv("FEIDEE_BOOK", raising=False)
    (tmp_path / "session.json").write_text(
        json.dumps(
            {
                "cookies": [
                    {
                        "name": "SESSION_SSO",
                        "value": "x",
                        "domain": "login.sui.com",
                        "path": "/",
                        "secure": True,
                        "expires": None,
                        "rest": {},
                    }
                ]
            }
        )
    )
    return tmp_path


@pytest.fixture
def mock():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as r:
        r.get(f"{WWW}/report_index.do", body=(FIX / "report_index.html").read_text(), content_type="text/html")
        r.get(f"{LOGIN}/auth", json={"resCode": "0", "resMsg": "", "object": {"token": "tok-1", "expires": 3600}})
        r.get(
            f"{YUN}/cab-service-ws/v2/user/account-books",
            json={
                "data": [
                    {"id": BOOK, "name": "云账本", "type": "7", "currency": SGD},
                ],
                "paging": {"has_more": False},
            },
        )

        def categories(req):
            tt = parse_qs(urlparse(req.url).query)["trade_type"][0]
            return 200, {}, json.dumps({"data": CATEGORIES[tt]})

        r.add_callback(responses.GET, f"{YUN}/cab-config-ws/v2/account-book/categories", callback=categories)
        r.get(f"{YUN}/cab-config-ws/v2/account-book/accounts", json={"data": ACCOUNTS})
        r.get(f"{YUN}/cab-config-ws/v2/account-book/merchants", json={"data": MERCHANTS})
        r.get(f"{YUN}/cab-config-ws/v2/account-book/members", json={"data": MEMBERS})
        r.get(f"{YUN}/cab-config-ws/v2/account-book/projects", json={"data": PROJECTS})
        r.post(f"{YUN}/cab-query-ws/v2/statistics/transactions", json={"data": ROWS, "paging": {"has_more": False}})
        yield r


def run(capsys, *args):
    with pytest.raises(SystemExit) as e:
        main(["-b", "云账本", *args])
    out, err = capsys.readouterr()
    i = err.rfind('{\n  "error"')  # stderr 里错误 JSON 前面可能有单行的 warning 事件
    err_json = json.loads(err[i:]) if i >= 0 else err
    return e.value.code, (json.loads(out) if out.strip() else None), err_json


def last(mock, method, url_part):
    return [c for c in mock.calls if c.request.method == method and url_part in c.request.url][-1]


def body_of(call):
    return json.loads(call.request.body)


# ---------------- 签名 ----------------


def test_sign_headers():
    h = cloud.sign_headers(now_ms=1700000000000, nonce="0000000000000042")
    expected = hashlib.md5(
        (cloud.API_CLIENT_KEY + "0000000000000042" + "1700000000000" + cloud.SIGN_SECRET).encode()
    ).hexdigest()
    assert h == {
        "Client-Key": cloud.API_CLIENT_KEY,
        "Nonce-Str": "0000000000000042",
        "Timestamp": "1700000000000",
        "Sign": expected,
    }


# ---------------- 账本 / 基础数据 ----------------


def test_books_list_includes_cloud(mock, capsys):
    with pytest.raises(SystemExit) as e:
        main(["books", "list"])
    out = json.loads(capsys.readouterr()[0])
    assert e.value.code == 0
    kinds = {(b["name"], b["kind"]) for b in out}
    assert ("云账本", "cloud") in kinds and ("日常账本", "classic") in kinds
    sg = next(b for b in out if b["name"] == "云账本")
    assert sg["id"] == BOOK and sg["currency"] == "SGD"


def test_cloud_meta_and_signed_headers(mock, capsys):
    code, out, _ = run(capsys, "categories", "--type", "payout")
    assert code == 0
    assert {c["name"] for c in out} == {"饮食", "早餐", "午餐", "交通", "打车"}
    lunch = next(c for c in out if c["name"] == "午餐")
    assert lunch == {
        "id": "900000000000000102",
        "name": "午餐",
        "type": "payout",
        "parent_id": "900000000000000100",
        "is_leaf": True,
        "parent_name": "饮食",
        "hidden": False,
    }
    req = last(mock, "GET", "/categories").request
    assert req.headers["Authorization"] == "Bearer tok-1"
    assert req.headers["Trading-Entity"] == BOOK
    assert req.headers["Client-Key"] == cloud.API_CLIENT_KEY
    assert (
        req.headers["Sign"]
        == hashlib.md5(
            (cloud.API_CLIENT_KEY + req.headers["Nonce-Str"] + req.headers["Timestamp"] + cloud.SIGN_SECRET).encode()
        ).hexdigest()
    )
    assert json.loads(req.headers["Device"])["product_name"] == "cab-web"


def test_cloud_accounts(mock, capsys):
    code, out, _ = run(capsys, "accounts")
    assert code == 0
    citi = next(a for a in out if a["name"] == "Citi")
    assert citi["liability"] is True and citi["currency"] == "SGD" and citi["group"] == "信用账户"


# ---------------- 流水 ----------------


def test_cloud_list(mock, capsys):
    code, out, _ = run(capsys, "tx", "list", "--from", "2026-12-01", "--to", "2026-12-19")
    assert code == 0 and out["book_kind"] == "cloud" and out["count"] == 4
    t = out["transactions"][0]
    assert t == {
        "id": "500000000000000001",
        "type": "payout",
        "type_name": "支出",
        "time": "2026-12-19T12:00:00+08:00",
        "amount": 12.5,
        "currency": "SGD",
        "category": {"id": "900000000000000102", "name": "午餐"},
        "account": {"id": "800000000000000001", "name": "钱包"},
        "to_account": None,
        "member": {"id": "610000000000000001", "name": "本人"},
        "project": None,
        "store": {"id": "600000000000000001", "name": "FairPrice"},
        "memo": "laksa & kopi",
    }
    tr = out["transactions"][2]
    assert tr["type"] == "transfer" and tr["account"]["name"] == "DBS" and tr["to_account"]["name"] == "钱包"
    # 外币流水带本位币金额；合计按本位币，另附按原币种的汇总
    cny = out["transactions"][3]
    assert cny["currency"] == "CNY" and cny["amount"] == 30.0 and cny["book_amount"] == 5.62
    assert "book_amount" not in t
    assert out["totals"] == {
        "income": 5000.0,
        "payout": 18.12,
        "balance": 4981.88,
        "currency": "SGD",
        "by_currency": {
            "SGD": {"income": 5000.0, "payout": 12.5, "balance": 4987.5},
            "CNY": {"income": 0.0, "payout": 30.0, "balance": -30.0},
        },
    }
    q = body_of(last(mock, "POST", "/statistics/transactions"))
    assert q["query"]["start_time"] == 1796054400000 and q["query"]["end_time"] == 1797695999999
    assert q["sort"] == {"sort_by": "ACCOUNT_TIME", "order_by": "DESC"}


def test_cloud_list_filters(mock, capsys):
    code, out, _ = run(capsys, "tx", "list", "-c", "饮食", "-a", "钱包", "--type", "payout", "-k", "kopi")
    assert code == 0 and [t["id"] for t in out["transactions"]] == ["500000000000000001"]
    q = body_of(last(mock, "POST", "/statistics/transactions"))["query"]
    assert q["category_ids"] == ["900000000000000100", "900000000000000101", "900000000000000102"]
    assert q["account_ids"] == ["800000000000000001"]


def test_cloud_get(mock, capsys):
    code, out, _ = run(capsys, "tx", "get", "500000000000000003", "--date", "2026-12-17")
    assert code == 0 and out["type"] == "transfer" and out["amount"] == 100.0


def test_cloud_add_payout(mock, capsys):
    mock.post(f"{YUN}/cab-accounting-ws/v2/account-book/transaction/expense", json={"id": "500000000000000099"})
    code, out, _ = run(
        capsys,
        "tx",
        "add",
        "payout",
        "8.8",
        "-c",
        "早餐",
        "-a",
        "钱包",
        "--store",
        "FairPrice",
        "-m",
        "kaya toast",
        "-t",
        "2026-12-19 08:30",
    )
    assert code == 0 and out["created"] is True and out["id"] == "500000000000000099"
    assert out["transaction"]["currency"] == "SGD"
    b = body_of(last(mock, "POST", "/transaction/expense"))
    assert b == {
        "business_type": "Expense",
        "transaction_time": 1797640200000,
        "remark": "kaya toast",
        "images": [],
        "amount": "8.80",
        "category": {"id": "900000000000000101"},
        "account": {"id": "800000000000000001"},
        "merchant": {"id": "600000000000000001"},
    }


def test_cloud_add_dry_run_sends_nothing(mock, capsys):
    code, out, _ = run(capsys, "tx", "add", "income", "100", "-c", "工资", "-a", "DBS", "--dry-run")
    assert code == 0 and out["dry_run"] is True
    assert out["request"]["endpoint"].endswith("/transaction/income")
    assert not [c for c in mock.calls if "/cab-accounting-ws/" in c.request.url]


def test_cloud_transfer_cross_currency(mock, capsys):
    mock.get(f"{YUN}/cab-config-ws/v2/account-book/currency-code/convert", json={"rate": "5.3333"})
    mock.post(f"{YUN}/cab-accounting-ws/v2/account-book/transaction/transfer", json={"id": "500000000000000098"})
    code, out, _ = run(capsys, "tx", "add", "transfer", "10", "-a", "DBS", "--to-account", "招行")
    assert code == 0
    b = body_of(last(mock, "POST", "/transaction/transfer"))
    assert b["from_amount"] == "10.00" and b["to_amount"] == "53.33"  # 向下取整到分，与网页端一致
    assert b["from_account"] == {"id": "800000000000000002"} and b["to_account"] == {"id": "800000000000000003"}
    assert out["transaction"]["to_amount"] == 53.33 and out["transaction"]["to_currency"] == "CNY"
    conv = parse_qs(urlparse(last(mock, "GET", "/currency-code/convert").request.url).query)
    assert conv == {"original_currency": ["SGD"], "target_currency": ["CNY"]}


def test_cloud_transfer_explicit_to_amount(mock, capsys):
    mock.post(f"{YUN}/cab-accounting-ws/v2/account-book/transaction/transfer", json={})
    code, out, _ = run(capsys, "tx", "add", "transfer", "10", "-a", "DBS", "--to-account", "招行", "--to-amount", "52")
    assert code == 0 and out["warning"]
    assert body_of(last(mock, "POST", "/transaction/transfer"))["to_amount"] == "52.00"
    assert not [c for c in mock.calls if "/currency-code/convert" in c.request.url]


def test_cloud_update(mock, capsys):
    mock.patch(f"{YUN}/cab-accounting-ws/v2/account-book/transaction/500000000000000001", json={})
    code, out, _ = run(capsys, "tx", "update", "500000000000000001", "--amount", "13", "--date", "2026-12-19")
    assert code == 0 and out["updated"] is True and out["changes"] == {"amount": 13.0}
    b = body_of(last(mock, "PATCH", "/transaction/500000000000000001"))
    # 未改动字段原样带上，备注已反转义
    assert b == {
        "business_type": "Expense",
        "transaction_time": str(T1),
        "remark": "laksa & kopi",
        "merchant": {"id": "600000000000000001"},
        "member": {"id": "610000000000000001"},
        "category": {"id": "900000000000000102"},
        "account": {"id": "800000000000000001"},
        "amount": "13.00",
    }


def test_cloud_update_rejects_clear(mock, capsys):
    code, _, err = run(capsys, "tx", "update", "500000000000000001", "--store", "none", "--date", "2026-12-19")
    assert code == 2 and "清空" in err["error"]["message"]


def test_cloud_delete(mock, capsys):
    mock.delete(f"{YUN}/cab-accounting-ws/v2/account-book/transactions", body="")
    code, out, _ = run(capsys, "tx", "delete", "500000000000000001", "500000000000000002", "--yes")
    assert code == 0 and out["deleted"] == 2
    assert body_of(last(mock, "DELETE", "/transactions")) == {"ids": ["500000000000000001", "500000000000000002"]}


def test_cloud_token_refresh_on_401(mock, capsys):
    mock.replace(
        responses.GET,
        f"{YUN}/cab-config-ws/v2/account-book/accounts",
        json={"code": cloud.TOKEN_EXPIRED_CODE, "message": "token expired"},
        status=401,
    )
    mock.add(responses.GET, f"{YUN}/cab-config-ws/v2/account-book/accounts", json={"data": ACCOUNTS})
    code, out, _ = run(capsys, "accounts")
    assert code == 0 and len(out) == 4
    assert len([c for c in mock.calls if c.request.url.startswith(f"{LOGIN}/auth")]) == 2


def test_cloud_auth_failure(capsys):
    with responses.RequestsMock(assert_all_requests_are_fired=False) as r:
        r.get(f"{WWW}/report_index.do", body=(FIX / "report_index.html").read_text(), content_type="text/html")
        r.get(f"{LOGIN}/auth", json={"resCode": "-1", "resMsg": "未登录"})
        code, _, err = run(capsys, "accounts")
    assert code == 3 and err["error"]["code"] == "AUTH_REQUIRED"


# ---------------- 报表 ----------------


def metric(**kw):
    return [{"key": k, "label": k, "value": str(v), "value_mask": False} for k, v in kw.items()]


def test_cloud_report_monthly(mock, capsys):
    mock.post(
        f"{YUN}/cab-query-ws/v2/statistics/groups",
        json={
            "data": [
                {
                    "group_id": "202612",
                    "group_name": "2026年12月",
                    "metric_data": metric(INCOME=5000, EXPENSE=42.5, BALANCE=4957.5),
                    "children": [],
                },
                {
                    "group_id": "202611",
                    "group_name": "2026年11月",
                    "metric_data": metric(INCOME=0, EXPENSE=100, BALANCE=-100),
                    "children": [],
                },
            ],
            "paging": {"has_more": False},
        },
    )
    code, out, _ = run(capsys, "report", "monthly", "--year", "2026")
    assert code == 0
    assert out["months"] == [
        {"month": "2026-11", "income": 0.0, "payout": 100.0, "balance": -100.0},
        {"month": "2026-12", "income": 5000.0, "payout": 42.5, "balance": 4957.5},
    ]
    b = body_of(last(mock, "POST", "/statistics/groups"))
    assert b["group"] == {"group_by": "TIME_MONTH"} and b["measures"] == ["INCOME", "EXPENSE", "BALANCE"]


def test_cloud_report_category(mock, capsys):
    mock.post(
        f"{YUN}/cab-query-ws/v2/statistics/rollup-groups",
        json={
            "data": [
                {
                    "group_id": "900000000000000100",
                    "group_name": "饮食",
                    "metric_data": metric(EXPENSE=42.5, INCOME=0),
                    "children": [
                        {
                            "group_id": "900000000000000102",
                            "group_name": "午餐",
                            "metric_data": metric(EXPENSE=30),
                            "children": [],
                        },
                        {
                            "group_id": "900000000000000101",
                            "group_name": "早餐",
                            "metric_data": metric(EXPENSE=12.5),
                            "children": [],
                        },
                    ],
                },
            ],
            "paging": {"has_more": False},
        },
    )
    code, out, _ = run(capsys, "report", "category", "--month", "2026-12", "--type", "payout")
    assert code == 0 and "income" not in out
    assert out["payout"] == [
        {
            "id": "900000000000000100",
            "name": "饮食",
            "total": 42.5,
            "children": [
                {"id": "900000000000000102", "name": "午餐", "amount": 30.0},
                {"id": "900000000000000101", "name": "早餐", "amount": 12.5},
            ],
        }
    ]
    b = body_of(last(mock, "POST", "/rollup-groups"))
    assert b["query"]["category_types"] == ["Expense"] and b["group"]["group_by"] == "CATEGORY_SECOND"


def test_cloud_report_assets(mock, capsys):
    mock.get(
        f"{YUN}/cab-config-ws/v2/account-book/accounts/summary",
        json={"asset": "1510.00", "liabilities": "200.00", "net_asset": "1310.00"},
    )
    code, out, _ = run(capsys, "report", "assets")
    assert code == 0 and out["net_assets"] == 1310.0
    assert [a["name"] for a in out["liabilities"]] == ["Citi"]
    assert {a["name"] for a in out["assets"]} == {"钱包", "DBS", "招行"}


def test_cloud_report_account(mock, capsys):
    mock.post(
        f"{YUN}/cab-query-ws/v2/statistics/groups",
        json={
            "data": [
                {
                    "group_id": "20261219",
                    "group_name": "2026年12月19日",
                    "metric_data": metric(INBOUND=0, OUTBOUND=12.5, BOTHBOUND=-12.5),
                    "children": [],
                },
            ],
            "paging": {"has_more": False},
        },
    )
    code, out, _ = run(capsys, "report", "account", "钱包", "--month", "2026-12")
    assert code == 0
    assert out["days"] == [{"date": "2026-12-19", "inflow": 0.0, "outflow": 12.5, "day_change": -12.5}]
    assert out["account"]["current_balance"] == 10.0
    assert body_of(last(mock, "POST", "/statistics/groups"))["query"]["account_ids"] == ["800000000000000001"]


def test_cloud_api_passthrough(mock, capsys):
    code, out, _ = run(capsys, "api", "--cloud", "/cab-config-ws/v2/account-book/merchants", "-d", "operation_codes=C")
    assert code == 0 and out["data"]["data"][0]["name"] == "FairPrice"
    assert re.search(r"operation_codes=C", last(mock, "GET", "/merchants").request.url)


def test_cloud_export(mock, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    mock.post(
        f"{YUN}/cab-migration-ws/v2/account-book/export", json={"export_id": "1", "status": "EXPORT_INIT"}, status=201
    )

    def listing(req):
        name = body_of(last(mock, "POST", "/account-book/export"))["file_name"]
        return (
            200,
            {},
            json.dumps(
                {
                    "list": [
                        {
                            "file_name": name,
                            "status": "EXPORT_SUCCESS",
                            "download_url": "https://file.feidee.com/file-gateway/v2/link/abc",
                        }
                    ]
                }
            ),
        )

    mock.add_callback(responses.GET, f"{YUN}/cab-migration-ws/v2/account-book/export/list", callback=listing)
    mock.get("https://file.feidee.com/file-gateway/v2/link/abc", body=make_xlsx())
    out_file = tmp_path / "x.xlsx"
    code, out, _ = run(capsys, "export", "--month", "2026-12", "--out", str(out_file))
    assert code == 0 and out["scope"] == "20261201-20261231" and out_file.read_bytes() == make_xlsx()
    b = body_of(last(mock, "POST", "/account-book/export"))
    assert b["start_time"] == 1796054400000 and b["categories"] == {}


def test_network_error_code(mock, capsys, monkeypatch):
    import requests as rq

    monkeypatch.setattr("time.sleep", lambda _s: None)
    mock.replace(
        responses.POST, f"{YUN}/cab-query-ws/v2/statistics/transactions", body=rq.ConnectionError("dns failed")
    )
    code, _, err = run(capsys, "tx", "list")
    assert code == 6 and err["error"]["code"] == "NETWORK_ERROR"
    # 统计查询是只读的：失败后重试过一次
    assert len([c for c in mock.calls if "/statistics/transactions" in c.request.url]) == 2


def test_write_not_retried_on_network_error(mock, capsys, monkeypatch):
    import requests as rq

    monkeypatch.setattr("time.sleep", lambda _s: None)
    mock.post(f"{YUN}/cab-accounting-ws/v2/account-book/transaction/expense", body=rq.ConnectionError("reset"))
    code, _, err = run(capsys, "tx", "add", "payout", "1", "-c", "早餐", "-a", "钱包")
    assert code == 6 and "tx list" in err["error"]["hint"]
    assert len([c for c in mock.calls if "/transaction/expense" in c.request.url]) == 1


# ---------------- review fixes ----------------


def test_cloud_api_rejects_foreign_host(mock, capsys):
    code, _, err = run(capsys, "api", "--cloud", "https://evil.example.com/steal")
    assert code == 2 and "yun.feidee.net" in err["error"]["message"]
    assert not [c for c in mock.calls if "evil.example.com" in c.request.url]


def test_classic_books_survive_cloud_auth_failure(capsys):
    with responses.RequestsMock(assert_all_requests_are_fired=False) as r:
        r.get(f"{WWW}/report_index.do", body=(FIX / "report_index.html").read_text(), content_type="text/html")
        r.get(f"{LOGIN}/auth", json={"resCode": "-1", "resMsg": "未登录"})
        with pytest.raises(SystemExit) as e:
            main(["books", "list"])
    out, err = capsys.readouterr()
    assert e.value.code == 0 and {b["kind"] for b in json.loads(out)} == {"classic"} and "warning" in err


def test_zero_book_amount_is_kept():
    from feidee_cli.cloud_book import _totals, normalize_cloud_tx

    t = normalize_cloud_tx(
        tx_row("1", "Expense", "0.01", T1, account={"id": "a", "name": "x", "currency": {"code": "IDR"}})
        | {"exchange_amount": "0.00"},
        "SGD",
    )
    assert t["book_amount"] == 0.0
    assert _totals([t], "SGD")["payout"] == 0.0


def test_cloud_to_amount_equal_to_source_counts_as_change(mock, capsys):
    row = tx_row(
        "500000000000000077",
        "Transfer",
        "10.00",
        T1,
        to_amount="53.00",
        to_account={"id": "800000000000000003", "name": "招行", "currency": CNY},
    )
    mock.replace(
        responses.POST,
        f"{YUN}/cab-query-ws/v2/statistics/transactions",
        json={"data": [row], "paging": {"has_more": False}},
    )
    code, out, _ = run(
        capsys, "tx", "update", "500000000000000077", "--to-amount", "10", "--date", "2026-12-19", "--dry-run"
    )
    assert code == 0 and out["changes"] == {"to_amount": 10.0}
    assert out["request"]["body"]["to_amount"] == "10.00" and out["request"]["body"]["from_amount"] == "10.00"


def test_batch_submits_prepared_payloads(mock, capsys, tmp_path):
    mock.get(f"{YUN}/cab-config-ws/v2/account-book/currency-code/convert", json={"rate": "5.3333"})
    mock.post(f"{YUN}/cab-accounting-ws/v2/account-book/transaction/transfer", json={"id": "1"})
    f = tmp_path / "b.json"
    f.write_text(json.dumps([{"type": "transfer", "amount": 10, "account": "DBS", "to_account": "招行"}]))
    code, out, _ = run(capsys, "tx", "batch", str(f))
    assert code == 0 and out["created"] == 1
    assert len([c for c in mock.calls if "/currency-code/convert" in c.request.url]) == 1  # 汇率只查一次
    assert body_of(last(mock, "POST", "/transaction/transfer"))["to_amount"] == "53.33"


def test_batch_preflight_keeps_auth_error_code(capsys, tmp_path):
    f = tmp_path / "b.json"
    f.write_text(json.dumps([{"type": "payout", "amount": 1, "category": "早餐", "account": "钱包"}]))
    with responses.RequestsMock(assert_all_requests_are_fired=False) as r:
        r.get(f"{WWW}/report_index.do", body=(FIX / "report_index.html").read_text(), content_type="text/html")
        r.get(f"{LOGIN}/auth", json={"resCode": "0", "object": {"token": "t", "expires": 3600}})
        r.get(
            f"{YUN}/cab-service-ws/v2/user/account-books",
            json={"data": [{"id": BOOK, "name": "云账本", "currency": SGD}], "paging": {"has_more": False}},
        )
        r.get(f"{YUN}/cab-config-ws/v2/account-book/categories", status=401, json={"code": 65283})
        code, _, err = run(capsys, "tx", "batch", str(f))
    assert code == 3 and err["error"]["code"] == "AUTH_REQUIRED"


def test_account_report_uses_live_balance(mock, capsys):
    run(capsys, "accounts")  # 先把元数据（余额 10.00）缓存下来
    live = json.loads(json.dumps(ACCOUNTS))
    live[0]["accounts"][0]["balance"] = "3.50"
    mock.replace(responses.GET, f"{YUN}/cab-config-ws/v2/account-book/accounts", json={"data": live})
    mock.post(f"{YUN}/cab-query-ws/v2/statistics/groups", json={"data": [], "paging": {"has_more": False}})
    code, out, _ = run(capsys, "report", "account", "钱包", "--month", "2026-12")
    assert code == 0 and out["account"]["current_balance"] == 3.5


def test_page_cap_is_an_error(mock, capsys, monkeypatch):
    monkeypatch.setattr("feidee_cli.cloud_book.MAX_PAGES", 2)
    mock.replace(
        responses.POST,
        f"{YUN}/cab-query-ws/v2/statistics/transactions",
        json={"data": ROWS, "paging": {"has_more": True}},
    )
    code, _, err = run(capsys, "tx", "list")
    assert code == 5 and "未完整读取" in err["error"]["message"]


def test_export_rejects_non_xlsx(mock, capsys, tmp_path):
    mock.post(f"{YUN}/cab-migration-ws/v2/account-book/export", json={"export_id": "1"}, status=201)

    def listing(req):
        name = body_of(last(mock, "POST", "/account-book/export"))["file_name"]
        return (
            200,
            {},
            json.dumps(
                {"list": [{"file_name": name, "status": "EXPORT_SUCCESS", "download_url": "https://file.feidee.com/x"}]}
            ),
        )

    mock.add_callback(responses.GET, f"{YUN}/cab-migration-ws/v2/account-book/export/list", callback=listing)
    mock.get("https://file.feidee.com/x", body="<html>login</html>", content_type="text/html")
    target = tmp_path / "keep.xlsx"
    target.write_bytes(b"PK\x03\x04previous")
    code, _, err = run(capsys, "export", "--month", "2026-12", "--out", str(target))
    assert code == 5 and target.read_bytes() == b"PK\x03\x04previous"  # 原文件未被覆盖


def test_cloud_delete_dry_run(mock, capsys):
    code, out, _ = run(capsys, "tx", "delete", "500000000000000001", "--dry-run")
    assert code == 0 and out["dry_run"] is True and out["book_kind"] == "cloud"
    assert not [c for c in mock.calls if c.request.method == "DELETE"]


# ---------------- second review ----------------


def test_is_xlsx_rejects_truncated_and_unrelated_zip():
    import io
    import zipfile

    good = make_xlsx(b"x" * 2000)
    assert cloud.is_xlsx(good)
    assert not cloud.is_xlsx(good[: len(good) // 2])  # 截断
    assert not cloud.is_xlsx(b"PK\x03\x04" + b"junk")  # 只有签名
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", "not a workbook")
    assert not cloud.is_xlsx(buf.getvalue())  # 无关的 zip


def _partial_mock(r, classic_html):
    r.get(f"{WWW}/report_index.do", body=classic_html, content_type="text/html")
    r.get(f"{LOGIN}/auth", json={"resCode": "-1", "resMsg": "未登录"})


def test_book_name_refused_when_list_is_partial(capsys):
    # 经典账本里有一个和云账本同名的「云账本」；云端登录失败时不能按名称把它当成唯一匹配
    html = '<ul><li data-bookid="1001" title="云账本" class="cur"></li></ul>'
    with responses.RequestsMock(assert_all_requests_are_fired=False) as r:
        _partial_mock(r, html)
        code, _, err = run(capsys, "tx", "add", "payout", "1", "-c", "早餐", "-a", "钱包", "--dry-run")
        assert code == 3 and err["error"]["code"] == "AUTH_REQUIRED" and "同名" in err["error"]["hint"]
        assert not [c for c in r.calls if "switchId" in c.request.url]


def test_book_id_still_works_when_list_is_partial(capsys):
    html = '<ul><li data-bookid="1001" title="云账本" class="cur"></li></ul>'
    with responses.RequestsMock(assert_all_requests_are_fired=False) as r:
        _partial_mock(r, html)
        r.get(re.compile(rf"{WWW}/systemSet/book.do.*"), body="ok")
        with pytest.raises(SystemExit) as e:
            main(["books", "use", "1001"])
    assert e.value.code == 0 and json.loads(capsys.readouterr()[0])["default_book"]["id"] == 1001


def test_transfer_book_amount_falls_back_when_empty():
    from feidee_cli.cloud_book import normalize_cloud_tx

    row = tx_row("1", "Transfer", "10.00", T1, to_account={"id": "a", "name": "x", "currency": CNY})
    row["from_account"]["currency"] = CNY
    row.update(from_exchange_amount=None, exchange_amount="1.88")
    assert normalize_cloud_tx(row, "SGD")["book_amount"] == 1.88
