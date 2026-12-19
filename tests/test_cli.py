"""端到端测试：用 responses 模拟 sui.com，驱动真实的 CLI 入口。"""

import json
import re
from pathlib import Path
from urllib.parse import parse_qs

import pytest
import responses

from feidee_cli.cli import main

FIX = Path(__file__).parent / "fixtures"
WWW = "https://www.sui.com"
LOGIN = "https://login.sui.com"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FEIDEE_HOME", str(tmp_path))
    monkeypatch.delenv("FEIDEE_BOOK", raising=False)
    (tmp_path / "session.json").write_text(
        json.dumps(
            {
                "cookies": [
                    {
                        "name": "SESSION",
                        "value": "x",
                        "domain": ".sui.com",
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
        r.get(f"{WWW}/tally/new.do", body=(FIX / "tally_new.html").read_text(), content_type="text/html")
        r.get(f"{WWW}/report_index.do", body=(FIX / "report_index.html").read_text(), content_type="text/html")
        # 神象云：没有云账本
        r.get(f"{LOGIN}/auth", json={"resCode": "0", "object": {"token": "tok", "expires": 3600}})
        r.get(
            "https://yun.feidee.net/cab-service-ws/v2/user/account-books",
            json={"data": [], "paging": {"has_more": False}},
        )
        yield r


def run(capsys, *args):
    with pytest.raises(SystemExit) as e:
        main(list(args))
    out, err = capsys.readouterr()
    return (
        e.value.code,
        (json.loads(out) if out.strip() else None),
        (json.loads(err) if err.strip().startswith("{") else err),
    )


def form_of(call):
    return {k: v[0] for k, v in parse_qs(call.request.body).items()}


def test_add_payout_dry_run(mock, capsys):
    code, out, _ = run(
        capsys,
        "tx",
        "add",
        "payout",
        "32.5",
        "-c",
        "早午晚餐",
        "-a",
        "微信钱包",
        "-m",
        "牛肉面",
        "-t",
        "2026-12-19 12:30",
        "--store",
        "美团外卖",
        "--dry-run",
    )
    assert code == 0
    assert out["dry_run"] is True
    assert out["request"]["endpoint"] == "/tally/payout.rmi"
    assert out["request"]["form"] == {
        "time": "2026.12.19 12:30",
        "price": "32.50",
        "memo": "牛肉面",
        "category": "101",
        "store": "22",
        "project": "0",
        "member": "0",
        "account": "13",
    }
    assert not [c for c in mock.calls if c.request.method == "POST"]


@pytest.fixture
def switch(mock):
    mock.get(re.compile(rf"{WWW}/systemSet/book.do.*"), body="ok")
    return mock


def test_add_payout_submits(mock, switch, capsys):
    mock.post(f"{WWW}/tally/payout.rmi", body="{id:{id:9001},result:'ok'}")
    code, out, _ = run(capsys, "tx", "add", "支出", "18", "-c", "食品酒水/早午晚餐", "-a", "现金")
    assert code == 0 and out["created"] is True and out["id"] == 9001
    # 写之前显式切换到当前账本（report_index 中 .cur 的 1001）
    assert any("switchId=1001" in c.request.url for c in mock.calls)
    form = form_of(mock.calls[-1])
    assert form["id"] == "0" and form["category"] == "101" and form["account"] == "11" and form["price"] == "18.00"
    assert mock.calls[-1].request.headers["Content-Type"] == "application/x-www-form-urlencoded; charset=UTF-8"


def test_add_transfer(mock, switch, capsys):
    mock.post(f"{WWW}/tally/transfer.rmi", body="{id:{outId:1,inId:2},result:'ok'}")
    code, out, _ = run(capsys, "tx", "add", "transfer", "500", "-a", "招商银行", "--to-account", "微信钱包")
    assert code == 0 and out["ids"] == {"outId": 1, "inId": 2}
    form = form_of(mock.calls[-1])
    assert form["out_account"] == "12" and form["in_account"] == "13"


def test_add_ambiguous_category(mock, switch, capsys):
    code, out, err = run(capsys, "tx", "add", "payout", "5", "-c", "其他", "-a", "现金")
    assert code == 4 and out is None
    assert err["error"]["code"] == "AMBIGUOUS"
    assert {c["parent_name"] for c in err["error"]["details"]["candidates"]} == {"行车交通", "其他杂项"}


def test_add_validation(mock, switch, capsys):
    code, _, err = run(capsys, "tx", "add", "payout", "0", "-c", "早午晚餐", "-a", "现金")
    assert code == 2 and err["error"]["code"] == "INVALID_ARGUMENT"
    code, _, err = run(capsys, "tx", "add", "payout", "1.234", "-c", "早午晚餐", "-a", "现金")
    assert code == 2 and "两位小数" in err["error"]["message"]
    code, _, err = run(capsys, "tx", "add", "payout", "-3", "-c", "早午晚餐", "-a", "现金")
    assert code == 2 and err["error"]["code"] == "INVALID_ARGUMENT" and "--help" in err["error"]["hint"]
    code, _, err = run(capsys, "tx", "add", "payout", "3", "-c", "早午晚餐")
    assert code == 2


def test_list(mock, capsys):
    mock.post(f"{WWW}/tally/new.rmi", body=(FIX / "tally_list.json").read_text())
    code, out, _ = run(capsys, "tx", "list", "--month", "2026-12", "--type", "payout")
    assert code == 0
    assert [t["id"] for t in out["transactions"]] == [5001, 5004]
    assert out["totals"]["payout"] == 57.5
    assert out["transactions"][0]["store"] == {"id": 22, "name": "美团外卖"}
    form = form_of(mock.calls[-1])
    assert form["opt"] == "list2" and form["beginDate"] == "2026.12.01" and form["endDate"] == "2026.12.31"
    assert form["order"] == "tran_time" and form["isDesc"] == "1" and form["mids"] == "1"


def test_list_category_filter_expands_parent(mock, capsys):
    mock.post(f"{WWW}/tally/new.rmi", body=(FIX / "tally_list.json").read_text())
    code, out, _ = run(
        capsys, "tx", "list", "--from", "2026-12-01", "--to", "2026-12-19", "-c", "食品酒水", "--limit", "1"
    )
    assert code == 0 and out["count"] == 1 and out["truncated"] is True
    assert form_of(mock.calls[-1])["cids"] == "100,101,102"


def test_update(mock, switch, capsys):
    mock.post(f"{WWW}/tally/new.rmi", body=(FIX / "tally_list.json").read_text())
    mock.post(f"{WWW}/tally/payout.rmi", body="{result:'ok'}")
    code, out, _ = run(capsys, "tx", "update", "5001", "--amount", "40", "-m", "牛肉面加蛋", "--date", "2026-12-19")
    assert code == 0 and out["updated"] is True
    form = form_of(mock.calls[-1])
    assert form["id"] == "5001" and form["price"] == "40.00" and "price2" not in form
    assert form["memo"] == "牛肉面加蛋" and form["category"] == "101" and form["store"] == "22"


def test_delete_requires_yes(mock, switch, capsys):
    code, _, err = run(capsys, "tx", "delete", "5001")
    assert code == 2 and "--yes" in err["error"]["message"]
    mock.post(f"{WWW}/tally/new.rmi", body="{result:'2'}")
    code, out, _ = run(capsys, "tx", "delete", "5001", "5002", "--yes")
    assert code == 0 and out == {"deleted": 2, "requested": 2, "ids": [5001, 5002]}
    assert form_of(mock.calls[-1]) == {"opt": "batchDel", "ids": "5001,5002"}


def test_batch_validates_before_submitting(mock, switch, capsys, monkeypatch, tmp_path):
    f = tmp_path / "items.jsonl"
    f.write_text(
        '{"type":"payout","amount":12,"category":"早午晚餐","account":"现金"}\n'
        '{"type":"payout","amount":3,"category":"不存在","account":"现金"}\n'
    )
    code, _, err = run(capsys, "tx", "batch", str(f))
    assert code == 2 and err["error"]["details"]["errors"][0]["index"] == 1
    assert not [c for c in mock.calls if c.request.method == "POST"]


def test_book_switch(mock, capsys, home):
    mock.get(re.compile(rf"{WWW}/systemSet/book.do.*"), body="ok")
    code, out, _ = run(capsys, "books", "use", "装修账本")
    assert code == 0 and out["default_book"]["id"] == 1002
    assert "switchId=1002" in mock.calls[-1].request.url
    assert json.loads((home / "config.json").read_text())["book_id"] == 1002


def test_auth_expired(capsys):
    with responses.RequestsMock() as r:
        r.get(
            f"{WWW}/tally/new.do",
            status=302,
            headers={"Location": f"{LOGIN}/auth.do?returnUrl=https://www.sui.com/sso/redirect.do"},
        )
        r.get(f"{LOGIN}/auth.do", status=302, headers={"Location": f"{LOGIN}/"})
        r.get(f"{LOGIN}/", body=(FIX / "login_page.html").read_text(), content_type="text/html")
        code, _, err = run(capsys, "accounts")
    assert code == 3 and err["error"]["code"] == "AUTH_REQUIRED"


def test_sso_refresh_then_retry(capsys):
    with responses.RequestsMock() as r:
        r.get(
            f"{WWW}/tally/new.do",
            status=302,
            headers={"Location": f"{LOGIN}/auth.do?returnUrl=https://www.sui.com/sso/redirect.do"},
        )
        r.get(f"{LOGIN}/auth.do", body=(FIX / "sso_form.html").read_text(), content_type="text/html")
        r.post(f"{WWW}/sso/redirect.do", status=302, headers={"Location": f"{WWW}/"})
        r.get(f"{WWW}/", body="<html>home</html>", content_type="text/html")
        r.get(f"{WWW}/tally/new.do", body=(FIX / "tally_new.html").read_text(), content_type="text/html")
        code, out, _ = run(capsys, "accounts")
    assert code == 0 and [a["name"] for a in out] == ["现金", "招商银行", "微信钱包"]


def test_rmi_error_maps_to_auth_required(mock, capsys):
    mock.post(f"{WWW}/tally/new.rmi", body="{error:{code:-1,msg:'未登录'}}")
    code, _, err = run(capsys, "tx", "list")
    assert code == 3 and err["error"]["code"] == "AUTH_REQUIRED"


def test_add_error_info(mock, switch, capsys):
    mock.post(f"{WWW}/tally/payout.rmi", body="{id:-999,errorInfo:'账户已被删除'}")
    code, _, err = run(capsys, "tx", "add", "payout", "1", "-c", "早午晚餐", "-a", "现金")
    assert code == 5 and err["error"]["message"] == "账户已被删除"


def test_common_options_after_subcommand(mock, capsys):
    with pytest.raises(SystemExit) as e:
        main(["accounts", "-o", "table"])
    out, _ = capsys.readouterr()
    assert e.value.code == 0 and "招商银行" in out and out.startswith("ID")


# ---------------- review fixes ----------------


def test_param_cannot_override_operation(mock, capsys):
    code, _, err = run(capsys, "tx", "list", "--param", "opt=batchDel", "--param", "ids=1,2")
    assert code == 2 and "opt" in err["error"]["message"]
    assert not [c for c in mock.calls if "/tally/new.rmi" in c.request.url]


def test_classic_api_rejects_foreign_host(mock, capsys):
    code, _, err = run(capsys, "api", "-X", "GET", "https://evil.example.com/x")
    assert code == 2 and not [c for c in mock.calls if "evil.example.com" in c.request.url]


def test_selected_classic_book_switches_before_metadata(mock, switch, capsys, home):
    (home / "config.json").write_text(json.dumps({"book_id": 1002, "book_name": "装修账本"}))
    (home / "session.json").write_text(json.dumps({"server_book_id": 1002, "cookies": []}))  # 本地记录可能已过期
    mock.post(f"{WWW}/tally/payout.rmi", body="{id:{id:1},result:'ok'}")
    code, out, _ = run(capsys, "tx", "add", "payout", "1", "-c", "早午晚餐", "-a", "现金")
    assert code == 0
    urls = [c.request.url for c in mock.calls]
    i_switch = next(i for i, u in enumerate(urls) if "switchId=1002" in u)
    i_meta = next(i for i, u in enumerate(urls) if u.endswith("/tally/new.do"))
    assert i_switch < i_meta  # 先切换到目标账本，再解析科目/账户


def test_classic_read_rmi_retries_but_write_does_not(mock, switch, capsys):
    import requests as rq

    mock.post(f"{WWW}/tally/new.rmi", body=rq.ConnectionError("blip"))
    mock.post(f"{WWW}/tally/new.rmi", body=(FIX / "tally_list.json").read_text())
    code, out, _ = run(capsys, "tx", "list", "--month", "2026-12")
    assert code == 0 and out["count"] == 4
    mock.post(f"{WWW}/tally/payout.rmi", body=rq.ConnectionError("reset"))
    code, _, err = run(capsys, "tx", "add", "payout", "1", "-c", "早午晚餐", "-a", "现金")
    assert code == 6 and len([c for c in mock.calls if "/tally/payout.rmi" in c.request.url]) == 1


def test_delete_dry_run_sends_nothing(mock, capsys):
    code, out, _ = run(capsys, "tx", "delete", "5001", "--dry-run")
    assert code == 0 and out["dry_run"] is True and out["ids"] == [5001]
    assert not [c for c in mock.calls if c.request.method == "POST"]


def test_table_has_currency_column(mock, capsys):
    mock.post(f"{WWW}/tally/new.rmi", body=(FIX / "tally_list.json").read_text())
    with pytest.raises(SystemExit):
        main(["tx", "list", "--month", "2026-12", "-o", "table"])
    assert "币种" in capsys.readouterr()[0].splitlines()[0]


def test_relogin_clears_cloud_token(home):
    from feidee_cli.client import FeideeClient
    from feidee_cli.store import Store

    st = Store(home)
    st.update_session(cloud_token="old-account-token", cloud_token_expires_at=9999999999)
    with responses.RequestsMock() as r:
        r.get(f"{LOGIN}/auth.do", status=302, headers={"Location": f"{WWW}/"})
        r.get(f"{WWW}/", body="<html>home</html>", content_type="text/html")
        FeideeClient(st)._complete_sso()
    sess = st.load_session()
    assert sess["cloud_token"] is None and sess["cloud_token_expires_at"] == 0


# ---------------- second review ----------------


def test_invalid_amount_fails_before_any_request(capsys):
    with responses.RequestsMock() as r:  # 任何请求都会失败
        code, _, err = run(capsys, "tx", "add", "payout", "0", "-c", "早午晚餐", "-a", "现金")
        assert code == 2 and err["error"]["code"] == "INVALID_ARGUMENT" and not r.calls


def test_implicit_read_reports_book_id(mock, capsys, home):
    (home / "session.json").write_text(json.dumps({"server_book_id": 1001, "cookies": []}))
    mock.post(f"{WWW}/tally/new.rmi", body=(FIX / "tally_list.json").read_text())
    code, out, _ = run(capsys, "tx", "list", "--month", "2026-12")
    assert code == 0 and out["book_id"] == 1001


def test_implicit_write_confirms_classic_book_only(mock, switch, capsys):
    mock.post(f"{WWW}/tally/payout.rmi", body="{id:{id:1},result:'ok'}")
    code, out, _ = run(capsys, "tx", "add", "payout", "1", "-c", "早午晚餐", "-a", "现金")
    assert code == 0 and out["book_id"] == 1001
    # 写入时只查经典账本列表确认当前账本，不依赖神象云接口
    assert not [c for c in mock.calls if "yun.feidee.net" in c.request.url]


def test_implicit_write_refused_when_current_book_unknown(capsys, home):
    with responses.RequestsMock(assert_all_requests_are_fired=False) as r:
        r.get(
            f"{WWW}/report_index.do", body='<ul><li data-bookid="1001" title="A"></li></ul>', content_type="text/html"
        )
        r.get(f"{WWW}/tally/new.do", body=(FIX / "tally_new.html").read_text(), content_type="text/html")
        code, _, err = run(capsys, "tx", "add", "payout", "1", "-c", "早午晚餐", "-a", "现金")
        assert code == 5 and "当前账本" in err["error"]["message"]
        assert not [c for c in r.calls if c.request.method == "POST"]


def test_delete_preview_uses_live_current_book(mock, capsys, home):
    (home / "session.json").write_text(json.dumps({"server_book_id": 1002, "cookies": []}))  # 本地记录已过期
    code, out, _ = run(capsys, "tx", "delete", "5001", "--dry-run")
    assert code == 0 and out["book_id"] == 1001  # report_index 中 .cur 的才是服务端当前账本
    assert not [c for c in mock.calls if "switchId" in c.request.url or c.request.method == "POST"]


def test_api_malformed_url_is_structured(mock, capsys):
    code, _, err = run(capsys, "api", "-X", "GET", "https://[")
    assert code == 2 and err["error"]["code"] == "INVALID_ARGUMENT"
