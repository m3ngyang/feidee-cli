"""账单对账：用内存里的假账本测试比对、计划、应用与安全重跑（不联网）。"""

import json
from datetime import date

import pytest

from feidee_cli import models
from feidee_cli import reconcile as rec
from feidee_cli.cli import main
from feidee_cli.errors import InvalidArgument, NetworkError, NotFound

CARD = {"id": "acc-card", "name": "招行信用卡", "currency": "CNY"}
DEBIT = {"id": "acc-debit", "name": "工资卡", "currency": "CNY"}
USD_CARD = {"id": "acc-usd", "name": "美元卡", "currency": "USD"}


def tx(tx_id, day, amount, *, type_="payout", account=CARD, to_account=None, memo="", hhmm="12:00", currency=None):
    return {
        "id": tx_id,
        "type": type_,
        "time": f"{day}T{hhmm}:00+08:00",
        "amount": amount,
        "currency": currency or account.get("currency"),
        "account": {"id": account["id"], "name": account["name"]},
        "to_account": {"id": to_account["id"], "name": to_account["name"]} if to_account else None,
        "category": None,
        "memo": memo,
    }


class FakeApp:
    """只实现对账用到的 App 接口；流水存在内存里。"""

    def __init__(self, txs=(), book_id="book-1"):
        self.txs = [dict(t) for t in txs]
        self.accounts = [CARD, DEBIT, USD_CARD]
        self.categories = [{"id": "c-food", "name": "餐饮"}, {"id": "c-traffic", "name": "交通"}]
        self.book_id = book_id
        self.submitted = []
        self.updated = []
        self.fail_after_submit = False
        self.built_specs = []
        self._next = 900

    def ensure_book(self, for_write=False):
        return self.book_id

    def selected_book(self):
        return {"id": self.book_id, "name": "Travel", "kind": "cloud"}

    def books(self):
        return [self.selected_book()]

    def lookup(self, kind, query, **kw):
        items = {"account": self.accounts, "category": self.categories}[kind]
        for it in items:
            if str(it["id"]) == str(query) or it["name"] == query:
                return it
        raise NotFound(f"找不到{kind}: {query}")

    def list_tx(self, begin, end, accounts=(), **kw):
        ids = {str(self.lookup("account", a)["id"]) for a in accounts}

        def touches(t):
            return t["account"]["id"] in ids or (t.get("to_account") or {}).get("id") in ids

        out = [t for t in self.txs if begin <= date.fromisoformat(t["time"][:10]) <= end and touches(t)]
        return {"transactions": sorted(out, key=lambda t: t["time"])}

    def build_tx(self, spec):
        self.built_specs.append(dict(spec))
        kind = models.norm_type(spec["type"])
        acc = self.lookup("account", spec["account"])
        preview = {
            "type": kind,
            "amount": round(float(spec["amount"]), 2),
            "time": models.iso(models.parse_time(spec.get("time"))),
            "account": {"id": acc["id"], "name": acc["name"]},
            "memo": spec.get("memo", ""),
        }
        if kind == "transfer":
            to = self.lookup("account", spec["to_account"])
            preview["to_account"] = {"id": to["id"], "name": to["name"]}
        else:
            if not spec.get("category"):
                raise InvalidArgument("需要 --category")
            cat = self.lookup("category", spec["category"])
            preview["category"] = {"id": cat["id"], "name": cat["name"]}
        return kind, dict(spec), preview

    def submit_tx(self, kind, payload, preview):
        tx_id = f"new-{self._next}"
        self._next += 1
        acc = self.lookup("account", preview["account"]["id"])
        t = {
            "id": tx_id,
            "type": kind,
            "time": preview["time"],
            "amount": preview["amount"],
            "currency": acc["currency"],
            "account": preview["account"],
            "to_account": preview.get("to_account"),
            "category": preview.get("category"),
            "memo": preview.get("memo", ""),
        }
        self.txs.append(t)
        self.submitted.append(t)
        if self.fail_after_submit:
            raise NetworkError("连接超时")  # 服务端其实已经记上了
        return {"id": tx_id, "transaction": preview}

    def get_tx(self, tx_id, on=None, days_back=90):
        for t in self.txs:
            if str(t["id"]) == str(tx_id) and (on is None or t["time"][:10] == on.isoformat()):
                return dict(t)
        raise NotFound(f"找不到流水 {tx_id}")

    def update_tx(self, tx_id, changes, on=None, days_back=90, dry_run=False):
        t = next(t for t in self.txs if str(t["id"]) == str(tx_id))
        if "amount" in changes:
            t["amount"] = round(float(changes["amount"]), 2)
        if "time" in changes:
            t["time"] = models.iso(models.parse_time(changes["time"]))
        if "memo" in changes:
            t["memo"] = changes["memo"]
        if "to_amount" in changes:
            t["to_amount"] = round(float(changes["to_amount"]), 2)
        self.updated.append((tx_id, dict(changes)))
        return {"updated": True, "id": tx_id}


def plan_of(app, rows, **kw):
    return rec.build_plan(app, rows, default_account=kw.pop("account", "招行信用卡"), **kw)


def statuses(plan):
    return [r["status"] for r in plan["rows"]]


def apply(app, plan, path, accept=(), dry_run=False):
    rec.save_plan(path, plan) if not path.exists() else None
    loaded = rec.load_plan(path)
    return rec.apply_plan(app, loaded, path, accept=set(accept), dry_run=dry_run)


# 验收示例：一条已记、两条同日同额的独立新消费、一条有多个候选
ACCEPTANCE_BILL = [
    {"id": "T1", "date": "2026-12-03", "amount": "35.00", "description": "星巴克咖啡"},
    {"id": "T2", "date": "2026-12-05", "amount": "50.00", "description": "地铁充值", "category": "交通"},
    {"id": "T3", "date": "2026-12-05", "amount": "50.00", "description": "地铁充值", "category": "交通"},
    {"id": "T4", "date": "2026-12-08", "post_date": "2026-12-09", "amount": "88.00", "description": "超市"},
]
ACCEPTANCE_LEDGER = [
    tx("a", "2026-12-03", 35.0, memo="咖啡"),
    tx("b", "2026-12-07", 88.0),
    tx("c", "2026-12-09", 88.0),
    tx("x", "2026-12-04", 12.0, account=DEBIT),  # 其他账户的流水不参与
]


def test_acceptance_preview_apply_and_rerun(tmp_path):
    app = FakeApp(ACCEPTANCE_LEDGER)
    plan = plan_of(app, ACCEPTANCE_BILL)
    assert statuses(plan) == ["matched", "to_add", "to_add", "ambiguous"]
    assert plan["rows"][0]["match"]["id"] == "a"
    assert {c["id"] for c in plan["rows"][3]["candidates"]} == {"b", "c"}
    assert plan["summary"] == {
        "rows": 4,
        "matched": 1,
        "to_add": 2,
        "mismatch": 0,
        "ambiguous": 1,
        "ledger_only": 0,  # 两笔 88 元已作为第 4 行的候选列出
    }
    assert [r["key"] for r in plan["rows"]] == ["id:T1", "id:T2", "id:T3", "id:T4"]

    path = tmp_path / "plan.json"
    preview = apply(app, plan, path, accept={"add"}, dry_run=True)
    assert [a["row"] for a in preview["actions"]] == [2, 3] and not app.submitted
    assert [u["row"] for u in preview["undecided"]] == [4]

    out = apply(app, plan, path, accept={"add"})
    assert out["counts"] == {"added": 2} and len(app.submitted) == 2
    assert [t["amount"] for t in app.submitted] == [50.0, 50.0]
    saved = rec.load_plan(path)
    assert [r["result"]["status"] for r in saved["rows"][1:3]] == ["added", "added"]
    assert saved["rows"][1]["result"]["tx_id"] != saved["rows"][2]["result"]["tx_id"]

    again = rec.apply_plan(app, rec.load_plan(path), path, accept={"add"})
    assert again["applied"] == 0 and again["already_done"] == 2 and len(app.submitted) == 2

    # 对同一份账单重新生成计划：补记的两笔各自对应一行，新增为零
    replan = plan_of(app, ACCEPTANCE_BILL)
    assert statuses(replan) == ["matched", "matched", "matched", "ambiguous"]
    assert replan["summary"]["to_add"] == 0


def test_same_day_same_amount_rows_stay_separate(tmp_path):
    app = FakeApp([tx("a", "2026-12-05", 50.0)])
    plan = plan_of(app, ACCEPTANCE_BILL[1:3])
    assert statuses(plan) == ["matched", "to_add"]
    assert "第 1 行" in plan["rows"][1]["basis"]
    out = apply(app, plan, tmp_path / "p.json", accept={"add"})
    assert out["counts"] == {"added": 1}


def test_ledger_only_lists_unrelated_transactions_in_the_bill_period():
    app = FakeApp(ACCEPTANCE_LEDGER + [tx("extra", "2026-12-06", 9.9), tx("before", "2026-11-20", 5.0)])
    plan = plan_of(app, ACCEPTANCE_BILL)
    assert [t["id"] for t in plan["ledger_only"]] == ["extra"]


def test_identical_rows_pair_with_identical_transactions_in_order():
    app = FakeApp([tx("a", "2026-12-05", 50.0, hhmm="08:00"), tx("b", "2026-12-05", 50.0, hhmm="18:00")])
    plan = plan_of(app, ACCEPTANCE_BILL[1:3])
    assert statuses(plan) == ["matched", "matched"]
    assert [r["match"]["id"] for r in plan["rows"]] == ["a", "b"]


def test_crash_after_submit_is_recovered_without_duplicates(tmp_path):
    app = FakeApp()
    bill = [{"id": "T9", "date": "2026-12-05", "amount": 50, "category": "交通", "description": "地铁"}]
    plan = plan_of(app, bill)
    path = tmp_path / "plan.json"
    app.fail_after_submit = True
    with pytest.raises(NetworkError) as e:
        apply(app, plan, path, accept={"add"})
    assert "第 1 行" in e.value.message
    assert rec.load_plan(path)["rows"][0]["result"]["status"] == "failed"
    assert len(app.submitted) == 1  # 服务端已记上，但结果没写回

    app.fail_after_submit = False
    out = rec.apply_plan(app, rec.load_plan(path), path, accept={"add"})
    assert out["counts"] == {"already_present": 1} and len(app.submitted) == 1
    assert rec.load_plan(path)["rows"][0]["result"]["tx_id"] == app.submitted[0]["id"]


def test_mismatches_are_reported_and_need_a_decision(tmp_path):
    app = FakeApp(
        [
            tx("amt", "2026-12-10", 140.0),
            tx("orig", "2026-12-12", 20.0),
            tx("late", "2026-12-21", 66.0),
        ]
    )
    bill = [
        {"date": "2026-12-10", "amount": 145.32, "description": "加油"},
        {"date": "2026-12-12", "amount": 145.0, "original_amount": 20, "original_currency": "USD"},
        {"date": "2026-12-15", "amount": 66.0},
    ]
    plan = plan_of(app, bill)
    assert statuses(plan) == ["mismatch", "mismatch", "mismatch"]
    assert plan["rows"][0]["candidates"][0]["diffs"]["amount"] == {"bill": 145.32, "ledger": 140.0}
    assert "原币" in plan["rows"][1]["candidates"][0]["diffs"]["amount"]["note"]
    assert plan["rows"][2]["candidates"][0]["diffs"]["date"]["days"] == 6

    path = tmp_path / "plan.json"
    out = apply(app, plan, path, accept={"add", "memo"})
    assert out["applied"] == 0 and not app.updated and not app.submitted  # --accept 不处理有差异的行

    saved = rec.load_plan(path)
    saved["rows"][0]["decision"] = {"update": "amt", "fields": ["amount", "memo"]}
    saved["rows"][2]["decision"] = {"update": "late", "fields": ["time"]}
    saved["rows"][1]["decision"] = "skip"
    rec.save_plan(path, saved)
    out = rec.apply_plan(app, rec.load_plan(path), path, accept=set())
    assert out["counts"] == {"updated": 2, "skipped": 1}
    assert app.updated[0] == ("amt", {"amount": 145.32, "memo": "加油"})
    assert app.updated[1] == ("late", {"time": "2026-12-15 12:00"})  # 保留原来的时分


def test_memo_is_appended_once_and_original_memo_is_kept(tmp_path):
    app = FakeApp([tx("a", "2026-12-03", 35.0, memo="咖啡")])
    plan = plan_of(app, ACCEPTANCE_BILL[:1])
    assert plan["rows"][0]["suggested"]["memo"] == "咖啡 | 星巴克咖啡"
    path = tmp_path / "plan.json"
    out = apply(app, plan, path, accept={"memo"})
    assert out["counts"] == {"memo_appended": 1} and app.txs[0]["memo"] == "咖啡 | 星巴克咖啡"
    again = rec.apply_plan(app, rec.load_plan(path), path, accept={"memo"})
    assert again["applied"] == 0 and len(app.updated) == 1
    assert plan_of(app, ACCEPTANCE_BILL[:1])["rows"][0]["suggested"] is None  # 备注里已有描述


def test_ambiguous_row_decisions(tmp_path):
    app = FakeApp(ACCEPTANCE_LEDGER)
    plan = plan_of(app, ACCEPTANCE_BILL[3:])
    path = tmp_path / "plan.json"
    rec.save_plan(path, plan)

    bad = rec.load_plan(path)
    bad["rows"][0]["decision"] = {"match": "zzz"}
    with pytest.raises(InvalidArgument) as e:
        rec.apply_plan(app, bad, path, accept=set())
    assert e.value.details["errors"][0]["row"] == 1

    ok = rec.load_plan(path)
    ok["rows"][0]["decision"] = {"match": "c", "append_memo": True}
    out = rec.apply_plan(app, ok, path, accept=set())
    assert out["results"][0] == {
        "row": 1,
        "key": "id:T4",
        "action": "match",
        "status": "matched",
        "tx_id": "c",
        "memo": "超市",
    }
    assert rec.load_plan(path)["rows"][0]["result"]["tx_id"] == "c"


def test_two_rows_cannot_claim_the_same_transaction(tmp_path):
    app = FakeApp([tx("a", "2026-12-10", 140.0)])
    bill = [{"date": "2026-12-10", "amount": 145}, {"date": "2026-12-11", "amount": 143}]
    plan = plan_of(app, bill)
    assert statuses(plan) == ["mismatch", "mismatch"]
    for r in plan["rows"]:
        r["decision"] = {"match": "a"}
    path = tmp_path / "plan.json"
    with pytest.raises(InvalidArgument) as e:
        apply(app, plan, path)
    assert "已对应到第 1 行" in e.value.details["errors"][0]["message"]
    assert all(r["result"] is None for r in rec.load_plan(path)["rows"])


def test_add_needs_complete_fields_and_validates_before_writing(tmp_path):
    app = FakeApp()
    bill = [
        {"date": "2026-12-05", "amount": 50, "category": "交通"},
        {"date": "2026-12-06", "amount": 30},  # 缺科目
        {"date": "2026-12-07", "amount": -20},  # 存入：不知道是退款还是还款
        {"date": "2026-12-08", "amount": 9, "category": "不存在"},
    ]
    plan = plan_of(app, bill)
    assert [r["suggested"].get("missing") for r in plan["rows"]] == [
        None,
        ["category"],
        ["type"],
        ["valid_transaction"],
    ]
    path = tmp_path / "plan.json"
    out = apply(app, plan, path, accept={"add"})
    assert out["counts"] == {"added": 1} and [u["row"] for u in out["undecided"]] == [2, 3, 4]

    saved = rec.load_plan(path)
    saved["rows"][1]["decision"] = {"add": {"category": "餐饮"}}
    saved["rows"][2]["decision"] = {"add": {"type": "income", "category": "不存在"}}
    with pytest.raises(InvalidArgument):  # 任何一行补记参数无效都不提交
        rec.apply_plan(app, saved, path, accept=set())
    assert len(app.submitted) == 1
    saved["rows"][2]["decision"] = "skip"
    out = rec.apply_plan(app, saved, path, accept=set())
    assert out["counts"] == {"added": 1, "skipped": 1} and app.submitted[-1]["amount"] == 30


def test_credits_match_refunds_and_repayments():
    app = FakeApp(
        [
            tx("refund", "2026-12-06", 20.0, type_="income"),
            tx("repay", "2026-12-20", 1000.0, type_="transfer", account=DEBIT, to_account=CARD),
        ]
    )
    bill = [
        {"date": "2026-12-06", "amount": -20, "description": "退款"},
        {"date": "2026-12-20", "amount": "-1,000.00", "description": "还款"},
        {"date": "2026-12-21", "amount": -500, "type": "transfer", "counter_account": "工资卡"},
    ]
    plan = plan_of(app, bill)
    assert statuses(plan) == ["matched", "matched", "to_add"]
    assert plan["rows"][1]["match"]["id"] == "repay"
    spec = plan["rows"][2]["suggested"]["transaction"]
    assert spec["account"] == "工资卡" and spec["to_account"] == "acc-card" and spec["amount"] == 500


def test_currency_must_match_the_account():
    app = FakeApp([tx("u", "2026-12-05", 20.0, account=USD_CARD)])
    plan = plan_of(app, [{"date": "2026-12-05", "amount": 20, "currency": "USD"}])
    assert statuses(plan) == ["mismatch"] and "currency" in plan["rows"][0]["diffs"]
    plan = plan_of(app, [{"date": "2026-12-05", "amount": 20, "currency": "usd"}], account="美元卡")
    assert statuses(plan) == ["matched"]


def test_bill_parsing_csv_with_chinese_headers():
    text = '\ufeff交易日,入账日,摘要,金额,币种,备注列\n2026/12/03,2026/12/04,星巴克,"¥1,035.50",cny,x\n'
    raw, warnings = rec.read_bill(text, "bill.csv")
    rows = rec.normalize_rows(raw, "招行信用卡")
    assert rows[0]["date"] == "2026-12-03" and rows[0]["post_date"] == "2026-12-04"
    assert rows[0]["amount"] == 1035.5 and rows[0]["currency"] == "CNY" and rows[0]["description"] == "星巴克"
    assert warnings == ["忽略未识别的列: 备注列"]


def test_bill_errors_are_reported_together():
    raw = [
        {"date": "2026-13-01", "amount": 1},
        {"date": "2026-12-01", "amount": "abc"},
        {"id": "A", "date": "2026-12-01", "amount": 1},
        {"id": "A", "date": "2026-12-02", "amount": 0},
        {"id": "B", "date": "2026-12-02", "amount": 5},
    ]
    with pytest.raises(InvalidArgument) as e:
        rec.normalize_rows(raw, "招行信用卡")
    assert [x["row"] for x in e.value.details["errors"]] == [1, 2, 4]
    with pytest.raises(InvalidArgument):
        rec.normalize_rows([{"date": "2026-12-01", "amount": 1}], None)  # 缺账户
    with pytest.raises(InvalidArgument) as e:
        plan_of(FakeApp(), [{"date": "2026-12-01", "amount": 1}], account="没有这个账户")
    assert "账户" in e.value.message


# ---------------- CLI ----------------


def run(capsys, *args):
    with pytest.raises(SystemExit) as e:
        main(list(args))
    out, err = capsys.readouterr()
    return e.value.code, out, err


@pytest.fixture
def cli_app(monkeypatch, tmp_path):
    monkeypatch.setenv("FEIDEE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FEIDEE_BOOK", raising=False)
    app = FakeApp(ACCEPTANCE_LEDGER)
    books = []

    def factory(book=None):
        books.append(book)
        app.book_query = book
        return app

    monkeypatch.setattr("feidee_cli.cli.App", factory)
    app.requested_books = books
    return app


def test_cli_plan_and_apply(capsys, cli_app, tmp_path):
    bill = tmp_path / "bill.json"
    bill.write_text(json.dumps(ACCEPTANCE_BILL, ensure_ascii=False), encoding="utf-8")
    plan_path = tmp_path / "plan.json"
    code, out, err = run(capsys, "reconcile", "plan", str(bill), "-a", "招行信用卡", "--save", str(plan_path))
    assert code == 0, err
    data = json.loads(out)
    assert data["saved_to"] == str(plan_path) and data["summary"]["to_add"] == 2
    assert json.loads(plan_path.read_text(encoding="utf-8"))["source"] == str(bill)

    code, out, _ = run(capsys, "reconcile", "plan", str(bill), "-a", "招行信用卡", "-o", "table")
    assert code == 0 and "ambiguous" in out and "to_add" in out

    code, out, _ = run(capsys, "reconcile", "apply", str(plan_path), "--accept", "add", "--dry-run")
    assert code == 0 and len(json.loads(out)["actions"]) == 2 and not cli_app.submitted
    code, out, _ = run(capsys, "reconcile", "apply", str(plan_path), "--accept", "add")
    assert code == 0 and json.loads(out)["counts"] == {"added": 2}
    assert cli_app.requested_books[-1] == "book-1"  # 未指定 -b 时使用计划里的账本
    code, out, _ = run(capsys, "reconcile", "apply", str(plan_path), "--accept", "all")
    assert code == 0 and json.loads(out)["counts"] == {"memo_appended": 1}


def test_cli_apply_refuses_a_plan_for_another_book(capsys, cli_app, tmp_path):
    plan = rec.build_plan(cli_app, ACCEPTANCE_BILL, default_account="招行信用卡")
    path = tmp_path / "plan.json"
    rec.save_plan(path, plan)
    cli_app.book_id = "book-2"
    code, _, err = run(capsys, "reconcile", "apply", str(path), "--accept", "add")
    assert code == 2 and "生成的" in json.loads(err)["error"]["message"] and not cli_app.submitted


def test_cli_rejects_files_that_are_not_plans(capsys, cli_app, tmp_path):
    path = tmp_path / "x.json"
    path.write_text("[]", encoding="utf-8")
    code, _, err = run(capsys, "reconcile", "apply", str(path))
    assert code == 2 and "不是" in json.loads(err)["error"]["message"]


def test_bill_times_are_zero_padded_and_validated():
    raw = [
        {"date": "2026-12-05", "time": "8:30:00", "amount": 1},
        {"date": "2026-12-05 9:05", "amount": 1},
        {"date": "2026-12-05", "time": "12:00", "amount": 1},
    ]
    rows = rec.normalize_rows(raw, "招行信用卡")
    assert [r["time"] for r in rows] == ["08:30", "09:05", "12:00"]
    spec, missing = rec.base_add_spec({**rows[0], "category": "餐饮"}, CARD)
    assert spec["time"] == "2026-12-05 08:30" and not missing
    with pytest.raises(InvalidArgument) as e:
        rec.normalize_rows([{"date": "2026-12-05", "time": "25:00", "amount": 1}], "招行信用卡")
    assert e.value.details["errors"][0]["row"] == 1


def test_a_manual_entry_made_after_the_plan_is_not_claimed(tmp_path):
    app = FakeApp()
    bill = [{"date": "2026-12-05", "amount": 50, "category": "交通", "description": "地铁"}]
    plan = plan_of(app, bill)
    app.txs.append(tx("manual", "2026-12-05", 50.0, memo="打车"))  # 用户在两步之间手动记的另一笔
    app.txs[-1]["category"] = {"id": "c-traffic", "name": "交通"}
    out = apply(app, plan, tmp_path / "plan.json", accept={"add"})
    assert out["counts"] == {"added": 1} and len(app.submitted) == 1


def test_plan_write_errors_are_structured(capsys, cli_app, tmp_path):
    bill = tmp_path / "bill.json"
    bill.write_text(json.dumps(ACCEPTANCE_BILL, ensure_ascii=False), encoding="utf-8")
    target = tmp_path / "missing-dir" / "plan.json"
    code, _, err = run(capsys, "reconcile", "plan", str(bill), "-a", "招行信用卡", "--save", str(target))
    error = json.loads(err)["error"]
    assert code == 1 and "写入计划文件" in error["message"] and error["details"]["path"] == str(target)


def test_retry_lookup_covers_an_overridden_account(tmp_path):
    app = FakeApp()
    plan = plan_of(app, [{"date": "2026-12-05", "amount": 50, "category": "交通", "description": "地铁"}])
    plan["rows"][0]["decision"] = {"add": {"account": "工资卡"}}  # 实际记在另一个账户上
    path = tmp_path / "plan.json"
    app.fail_after_submit = True
    with pytest.raises(NetworkError):
        apply(app, plan, path)
    app.fail_after_submit = False
    out = rec.apply_plan(app, rec.load_plan(path), path, accept=set())
    assert out["counts"] == {"already_present": 1} and len(app.submitted) == 1


def cross_currency_repayment():
    t = tx("fx", "2026-12-20", 100.0, type_="transfer", account=USD_CARD, to_account=CARD)
    t.update(to_amount=720.0, to_currency="CNY")
    return t


def test_update_changes_the_bill_side_of_a_cross_currency_transfer(tmp_path):
    app = FakeApp([cross_currency_repayment()])
    plan = plan_of(app, [{"date": "2026-12-20", "amount": -725}])  # 账单账户（招行）是转入方
    assert statuses(plan) == ["mismatch"]
    plan["rows"][0]["decision"] = {"update": "fx", "fields": ["amount"]}
    apply(app, plan, tmp_path / "a.json")
    assert app.updated[-1] == ("fx", {"to_amount": 725.0}) and app.txs[0]["amount"] == 100.0

    app = FakeApp([cross_currency_repayment()])
    plan = plan_of(app, [{"date": "2026-12-20", "amount": 105}], account="美元卡")  # 美元卡是转出方
    plan["rows"][0]["decision"] = {"update": "fx", "fields": ["amount"]}
    apply(app, plan, tmp_path / "b.json")
    assert app.updated[-1] == ("fx", {"amount": 105.0, "to_amount": 720.0})  # 保留转入金额，不按汇率重算


def test_counter_account_can_be_supplied_in_an_add_decision(tmp_path):
    app = FakeApp()
    plan = plan_of(app, [{"date": "2026-12-21", "amount": -500, "type": "transfer"}])
    sug = plan["rows"][0]["suggested"]
    assert sug["missing"] == ["counter_account"] and sug["transaction"]["to_account"] == "acc-card"
    plan["rows"][0]["decision"] = {"add": {"counter_account": "工资卡"}}
    out = apply(app, plan, tmp_path / "plan.json")
    assert out["counts"] == {"added": 1}
    t = app.submitted[0]
    assert t["type"] == "transfer" and t["account"]["id"] == "acc-debit" and t["to_account"]["id"] == "acc-card"

    bad = plan_of(app, [{"date": "2026-12-22", "amount": 30}])
    bad["rows"][0]["decision"] = {"add": {"category": "餐饮", "counter_account": "工资卡"}}
    with pytest.raises(InvalidArgument) as e:
        apply(app, bad, tmp_path / "bad.json")
    assert "只用于转账" in e.value.details["errors"][0]["message"]


@pytest.mark.parametrize(
    "text, amount",
    [("100.00 AUD", 100.0), ("TWD 1,000", 1000.0), ("HK$88.5", 88.5), ("S$ 12", 12.0), ("(35.00)", -35.0)],
)
def test_amounts_tolerate_currency_codes_and_symbols(text, amount):
    assert rec._bill_amount(text) == amount


@pytest.mark.parametrize("text", ["12.00 CR", "12.00 DR", "abc", "--", "Infinity", "-Infinity", "1e400"])
def test_unknown_amount_markers_are_rejected(text):
    with pytest.raises(InvalidArgument):
        rec._bill_amount(text)


def test_a_skipped_matched_row_keeps_its_transaction(tmp_path):
    app = FakeApp([tx("a", "2026-12-10", 140.0)])
    bill = [{"date": "2026-12-10", "amount": 140}, {"date": "2026-12-11", "amount": 143}]
    plan = plan_of(app, bill)
    assert statuses(plan) == ["matched", "to_add"]
    # 计划文件可以手动编辑：把第 1 行已匹配的流水也列为第 2 行的候选
    plan["rows"][1].update(status="mismatch", candidates=[plan["rows"][0]["match"]], suggested=None)
    plan["rows"][0]["decision"] = "skip"
    plan["rows"][1]["decision"] = {"match": "a"}
    with pytest.raises(InvalidArgument) as e:
        apply(app, plan, tmp_path / "plan.json")
    assert "已对应到第 1 行" in e.value.details["errors"][0]["message"]
    # 明确判定第 1 行是另一笔新消费时，流水可以交给第 2 行
    plan = rec.load_plan(tmp_path / "plan.json")
    plan["rows"][0]["decision"] = {"add": {"category": "餐饮"}}
    out = rec.apply_plan(app, plan, tmp_path / "plan.json", accept=set())
    assert out["counts"] == {"added": 1, "matched": 1}


def test_currency_codes_compare_case_insensitively():
    lower = {**USD_CARD, "currency": "usd"}
    app = FakeApp([tx("u", "2026-12-05", 20.0, account=lower)])
    app.accounts = [CARD, DEBIT, lower]
    plan = plan_of(app, [{"date": "2026-12-05", "amount": 20, "currency": "USD"}], account="美元卡")
    assert statuses(plan) == ["matched"]


def test_existing_transactions_in_an_unscanned_account_are_never_claimed(tmp_path):
    # decision 把补记改到计划没扫描过的账户；那里早就有一笔完全相同的流水，不能被当成上次的补记
    old = tx("old", "2026-12-05", 50.0, account=DEBIT, memo="地铁")
    old["category"] = {"id": "c-traffic", "name": "交通"}
    app = FakeApp([old])
    plan = plan_of(app, [{"date": "2026-12-05", "amount": 50, "category": "交通", "description": "地铁"}])
    assert plan["scanned_accounts"] == ["acc-card"]
    plan["rows"][0]["decision"] = {"add": {"account": "工资卡"}}
    out = apply(app, plan, tmp_path / "plan.json")
    assert out["counts"] == {"added": 1} and len(app.submitted) == 1


def test_explicit_transfer_side_overrides_win_over_counter_account(tmp_path):
    app = FakeApp()
    plan = plan_of(app, [{"date": "2026-12-21", "amount": 500, "type": "transfer"}])  # 从信用卡转出
    plan["rows"][0]["decision"] = {"add": {"counter_account": "工资卡", "to_account": "美元卡"}}
    apply(app, plan, tmp_path / "plan.json")
    t = app.submitted[0]
    assert t["account"]["id"] == "acc-card" and t["to_account"]["id"] == "acc-usd"


def test_plans_without_a_book_are_rejected(tmp_path):
    plan = plan_of(FakeApp(), ACCEPTANCE_BILL)
    plan["book"] = {}
    path = tmp_path / "plan.json"
    rec.save_plan(path, plan)
    with pytest.raises(InvalidArgument) as e:
        rec.load_plan(path)
    assert "账本" in e.value.message


def test_cli_apply_table_shows_actions_and_results(capsys, cli_app, tmp_path):
    plan = rec.build_plan(cli_app, ACCEPTANCE_BILL, default_account="招行信用卡")
    path = tmp_path / "plan.json"
    rec.save_plan(path, plan)
    code, out, _ = run(capsys, "reconcile", "apply", str(path), "--accept", "add", "--dry-run", "-o", "table")
    assert code == 0 and out.count("planned") == 2 and out.count("add") >= 2
    code, out, _ = run(capsys, "reconcile", "apply", str(path), "--accept", "add", "-o", "table")
    assert code == 0 and out.count("added") == 2 and "new-" in out


def test_date_differences_include_the_posting_date():
    app = FakeApp([tx("late", "2026-12-21", 66.0)])
    plan = plan_of(app, [{"date": "2026-12-12", "post_date": "2026-12-14", "amount": 66.0}])
    diff = plan["rows"][0]["candidates"][0]["diffs"]["date"]
    assert diff == {"bill": "2026-12-12", "post_date": "2026-12-14", "ledger": "2026-12-21", "days": 7}


def test_incoming_cross_currency_transfer_needs_the_outgoing_amount(tmp_path):
    app = FakeApp()
    bill = [{"date": "2026-12-20", "amount": -720, "type": "transfer", "counter_account": "美元卡"}]
    plan = plan_of(app, bill)
    sug = plan["rows"][0]["suggested"]
    assert sug["missing"] == ["amount"] and sug["transaction"]["to_amount"] == 720
    assert "amount" not in sug["transaction"] and "USD" in sug["note"]
    out = apply(app, plan, tmp_path / "a.json", accept={"add"})
    assert out["applied"] == 0 and not app.submitted  # 缺转出金额时 --accept 不会补记

    plan = rec.load_plan(tmp_path / "a.json")
    plan["rows"][0]["decision"] = {"add": {"amount": 100}}
    out = rec.apply_plan(app, plan, tmp_path / "a.json", accept=set())
    assert out["counts"] == {"added": 1}
    spec = app.built_specs[-1]
    assert spec["amount"] == 100 and spec["to_amount"] == 720 and spec["account"] == "美元卡"


def test_counter_account_decision_into_another_currency_needs_an_amount(tmp_path):
    app = FakeApp()
    plan = plan_of(app, [{"date": "2026-12-20", "amount": -720, "type": "transfer"}])
    plan["rows"][0]["decision"] = {"add": {"counter_account": "美元卡"}}
    with pytest.raises(InvalidArgument) as e:
        apply(app, plan, tmp_path / "p.json")
    assert "跨币种转入" in e.value.details["errors"][0]["message"] and not app.submitted
    plan = rec.load_plan(tmp_path / "p.json")
    plan["rows"][0]["decision"] = {"add": {"counter_account": "美元卡", "amount": 100}}
    rec.apply_plan(app, plan, tmp_path / "p.json", accept=set())
    assert app.built_specs[-1]["to_amount"] == 720 and app.built_specs[-1]["amount"] == 100


def test_a_decision_must_have_exactly_one_operation(tmp_path):
    app = FakeApp(ACCEPTANCE_LEDGER)
    plan = plan_of(app, ACCEPTANCE_BILL[3:])
    plan["rows"][0]["decision"] = {"match": "b", "add": {"category": "餐饮"}}
    with pytest.raises(InvalidArgument) as e:
        apply(app, plan, tmp_path / "p.json")
    assert "只能包含一个操作" in e.value.details["errors"][0]["message"]


@pytest.mark.parametrize(
    "breakage",
    [
        lambda p: p.pop("range"),
        lambda p: p["range"].update({"to": "soon"}),
        lambda p: p["rows"][0].pop("key"),
        lambda p: p["rows"][0]["bill"].pop("row"),
        lambda p: p["rows"].append("junk"),
        lambda p: p["rows"][0]["bill"].pop("date"),
        lambda p: p["rows"][0]["bill"].update({"amount": "35"}),
        lambda p: p["rows"][0].pop("match"),
        lambda p: p["rows"].append(dict(p["rows"][1])),  # 手工复制出的重复行
        lambda p: p["rows"][1]["suggested"].update({"action": "delete"}),
        lambda p: p["rows"][1].update({"suggested": "add"}),
        lambda p: p["rows"][0]["suggested"].update({"tx_id": "b"}),  # 补备注指向别的流水
        lambda p: p["rows"][3].update({"candidates": [{"time": "x"}]}),
        lambda p: p["rows"][3].update({"candidates": "b,c"}),
        lambda p: p["rows"][3]["candidates"][0].update({"time": "yesterday"}),
        lambda p: p.update({"known_tx_ids": "a,b"}),
        lambda p: p.pop("scanned_accounts"),
        lambda p: p["rows"][1].update({"match": "abc"}),
        lambda p: p["rows"][1].update({"result": "done"}),
        lambda p: p["rows"][1]["bill"].update({"type": ["payout"]}),
        lambda p: p["rows"][0].update({"key": 1}),  # 其余字段完好时，单个错误也要被发现
    ],
)
def test_malformed_plans_are_rejected(tmp_path, breakage):
    plan = plan_of(FakeApp(ACCEPTANCE_LEDGER), ACCEPTANCE_BILL)
    breakage(plan)
    path = tmp_path / "plan.json"
    rec.save_plan(path, plan)
    with pytest.raises(InvalidArgument):
        rec.load_plan(path)


def test_retry_finds_an_add_whose_date_was_moved_outside_the_plan_range(tmp_path):
    app = FakeApp()
    plan = plan_of(app, [{"date": "2026-12-05", "amount": 50, "category": "交通", "description": "地铁"}])
    plan["rows"][0]["decision"] = {"add": {"time": "2026-10-01 09:00"}}  # 远在计划范围之外
    path = tmp_path / "plan.json"
    app.fail_after_submit = True
    with pytest.raises(NetworkError):
        apply(app, plan, path)
    app.fail_after_submit = False
    out = rec.apply_plan(app, rec.load_plan(path), path, accept=set())
    assert out["counts"] == {"already_present": 1} and len(app.submitted) == 1


def test_first_attempt_does_not_claim_old_transactions_outside_the_plan_range(tmp_path):
    # decision 把补记日期改到计划范围之外，那天早就有一笔完全相同的流水：不能当成上次的补记
    old = tx("old", "2026-10-01", 50.0, memo="地铁", hhmm="09:00")
    old["category"] = {"id": "c-traffic", "name": "交通"}
    app = FakeApp([old])
    plan = plan_of(app, [{"date": "2026-12-05", "amount": 50, "category": "交通", "description": "地铁"}])
    plan["rows"][0]["decision"] = {"add": {"time": "2026-10-01 09:00"}}
    out = apply(app, plan, tmp_path / "plan.json")
    assert out["counts"] == {"added": 1} and len(app.submitted) == 1


def test_update_requires_explicit_fields(tmp_path):
    app = FakeApp([tx("amt", "2026-12-10", 140.0)])
    plan = plan_of(app, [{"date": "2026-12-10", "amount": 145.32}])
    plan["rows"][0]["decision"] = {"update": "amt"}
    with pytest.raises(InvalidArgument) as e:
        apply(app, plan, tmp_path / "plan.json")
    assert "fields" in e.value.details["errors"][0]["message"] and not app.updated


def test_adding_a_row_in_another_currency_needs_an_explicit_amount(tmp_path):
    app = FakeApp()
    plan = plan_of(app, [{"date": "2026-12-05", "amount": 20, "currency": "USD", "description": "App Store"}])
    assert statuses(plan) == ["mismatch"]  # 账单 USD，账户（招行）CNY
    plan["rows"][0]["decision"] = {"add": {"category": "餐饮"}}
    with pytest.raises(InvalidArgument) as e:
        apply(app, plan, tmp_path / "p.json")
    assert "CNY" in e.value.details["errors"][0]["message"] and not app.submitted
    plan = rec.load_plan(tmp_path / "p.json")
    plan["rows"][0]["decision"] = {"add": {"category": "餐饮", "amount": 145.2}}
    out = rec.apply_plan(app, plan, tmp_path / "p.json", accept=set())
    assert out["counts"] == {"added": 1} and app.submitted[0]["amount"] == 145.2


@pytest.mark.parametrize("fields", [[["amount"]], [{"a": 1}], [1], "amount"])
def test_update_fields_must_be_a_list_of_names(tmp_path, fields):
    app = FakeApp([tx("amt", "2026-12-10", 140.0)])
    plan = plan_of(app, [{"date": "2026-12-10", "amount": 145.32}])
    plan["rows"][0]["decision"] = {"update": "amt", "fields": fields}
    with pytest.raises(InvalidArgument):
        apply(app, plan, tmp_path / "plan.json")
    assert not app.updated


def test_zero_original_amount_means_none():
    rows = rec.normalize_rows(
        [
            {"date": "2026-12-05", "amount": 10, "original_amount": "0.00"},
            {"date": "2026-12-05", "amount": 10, "original_amount": 0},
            {"date": "2026-12-05", "amount": 145, "original_amount": "20", "original_currency": "usd"},
        ],
        "招行信用卡",
    )
    assert [r["original_amount"] for r in rows] == [None, None, 20.0]
    with pytest.raises(InvalidArgument) as e:
        rec.normalize_rows([{"date": "2026-12-05", "amount": 10, "original_amount": "abc"}], "招行信用卡")
    assert "原币金额" in e.value.details["errors"][0]["message"]


def test_cross_currency_transfer_in_needs_amount_even_with_to_amount(tmp_path):
    app = FakeApp()
    plan = plan_of(app, [{"date": "2026-12-20", "amount": -720, "type": "transfer"}])
    plan["rows"][0]["decision"] = {"add": {"counter_account": "美元卡", "to_amount": 720}}
    with pytest.raises(InvalidArgument) as e:
        apply(app, plan, tmp_path / "p.json")
    assert "跨币种转入" in e.value.details["errors"][0]["message"] and not app.submitted


def test_recovery_snapshot_does_not_reach_today(tmp_path, monkeypatch):
    app = FakeApp()
    calls = []
    real = app.list_tx

    def spy(begin, end, **kw):
        calls.append((begin, end))
        return real(begin, end, **kw)

    app.list_tx = spy
    plan = plan_of(app, [{"date": "2024-03-05", "amount": 50, "category": "交通"}])
    apply(app, plan, tmp_path / "p.json", accept={"add"})
    assert max(end for _, end in calls) <= date(2024, 3, 20)  # 只扫计划范围，不扫到今天


@pytest.mark.parametrize("tolerance, ok", [(0, True), (1, True), (-0.01, False), (1.01, False)])
def test_tolerance_bounds_match_the_documented_range(tolerance, ok):
    app = FakeApp([tx("amt", "2026-12-10", 140.0)])
    if ok:
        plan_of(app, [{"date": "2026-12-10", "amount": 145}], tolerance=tolerance)
    else:
        with pytest.raises(InvalidArgument):
            plan_of(app, [{"date": "2026-12-10", "amount": 145}], tolerance=tolerance)


def test_both_sides_of_a_recorded_transfer_match_the_same_transaction():
    app = FakeApp([tx("repay", "2026-12-20", 1000.0, type_="transfer", account=DEBIT, to_account=CARD)])
    bill = [
        {"account": "工资卡", "date": "2026-12-20", "amount": 1000, "type": "transfer"},  # 储蓄卡转出
        {"account": "招行信用卡", "date": "2026-12-20", "amount": -1000},  # 信用卡还款入账
    ]
    plan = rec.build_plan(app, bill)
    assert statuses(plan) == ["matched", "matched"]
    assert [r["match"]["id"] for r in plan["rows"]] == ["repay", "repay"]


def test_both_sides_of_an_unrecorded_transfer_are_added_once(tmp_path):
    app = FakeApp()
    bill = [
        {
            "account": "工资卡",
            "date": "2026-12-20",
            "amount": 1000,
            "type": "transfer",
            "counter_account": "招行信用卡",
        },
        {
            "account": "招行信用卡",
            "date": "2026-12-21",
            "amount": -1000,
            "type": "transfer",
            "counter_account": "工资卡",
        },
    ]
    plan = rec.build_plan(app, bill)
    assert statuses(plan) == ["to_add", "to_add"]
    assert plan["rows"][1]["suggested"] is None and plan["rows"][1]["paired_with"] == 1
    out = apply(app, plan, tmp_path / "p.json", accept={"add"})
    assert out["counts"] == {"added": 1} and len(app.submitted) == 1


def test_currency_check_uses_the_account_actually_written(tmp_path):
    app = FakeApp()
    plan = plan_of(app, [{"date": "2026-12-05", "amount": 20, "currency": "USD", "description": "App Store"}])
    plan["rows"][0]["decision"] = {"add": {"account": "美元卡", "category": "餐饮"}}  # 改记到美元账户：不需要换算
    out = apply(app, plan, tmp_path / "a.json")
    assert out["counts"] == {"added": 1} and app.submitted[-1]["amount"] == 20

    plan = plan_of(app, [{"date": "2026-12-06", "amount": 145, "category": "餐饮"}])  # 人民币账单
    plan["rows"][0]["decision"] = {"add": {"account": "美元卡"}}  # 改记到美元账户：必须给出美元金额
    with pytest.raises(InvalidArgument) as e:
        apply(app, plan, tmp_path / "b.json")
    assert "USD" in e.value.details["errors"][0]["message"]


@pytest.mark.parametrize("text, amount", [("1,234.50", 1234.5), ("12,345,678.9", 12345678.9), ("-1,000", -1000.0)])
def test_thousands_separators_are_accepted(text, amount):
    assert rec._bill_amount(text) == amount


@pytest.mark.parametrize("text", ["35,00", "1.234,56", "1,23", "12,3456.00"])
def test_comma_decimals_are_rejected(text):
    with pytest.raises(InvalidArgument):
        rec._bill_amount(text)


# ---- 金额、日期相符，但科目或备注明显是另一笔消费（#8） ----
TRAFFIC = {"id": "c-traffic", "name": "交通", "type": "payout", "parent_id": None, "is_leaf": False}
TAXI = {"id": "c-taxi", "name": "打车", "type": "payout", "parent_id": "c-traffic", "is_leaf": True}
BOOKS = {"id": "c-books", "name": "图书", "type": "payout", "parent_id": None, "is_leaf": True}
BOOK_ROW = {"date": "2026-01-06", "amount": "42.60", "currency": "CNY", "description": "纸飞机书店", "category": "图书"}
TAXI_ROW = {"date": "2026-01-08", "amount": "42.60", "currency": "CNY", "description": "蓝鲸出租车", "category": "打车"}


def categorized(tx_id, day, amount, category, memo):
    t = tx(tx_id, day, amount, memo=memo)
    t["category"] = {"id": category["id"], "name": category["name"]}
    return t


def conflict_app(*txs):
    app = FakeApp(txs)
    app.categories = [TRAFFIC, TAXI, BOOKS]
    return app


def test_a_different_merchant_is_neither_matched_nor_annotated(tmp_path):
    app = conflict_app(categorized("taxi", "2026-01-08", 42.6, TAXI, "蓝鲸出租车"))
    plan = plan_of(app, [BOOK_ROW])
    row = plan["rows"][0]
    assert row["status"] == "mismatch" and row["suggested"] is None and "match" not in row
    assert "科目和备注" in row["basis"]
    assert [c["id"] for c in row["candidates"]] == ["taxi"]
    assert row["candidates"][0]["diffs"] == {
        "category": {"bill": "图书", "ledger": "打车"},
        "memo": {"bill": "纸飞机书店", "ledger": "蓝鲸出租车"},
    }
    assert plan["ledger_only"] == []  # 已作为候选列出

    path = tmp_path / "plan.json"
    out = apply(app, plan, path, accept={"add", "memo"})
    assert out["applied"] == 0 and [u["row"] for u in out["undecided"]] == [1]
    assert not app.updated and not app.submitted

    # 用户确认是另一笔：按账单补记
    saved = rec.load_plan(path)
    saved["rows"][0]["decision"] = {"add": {}}
    rec.save_plan(path, saved)
    out = rec.apply_plan(app, rec.load_plan(path), path, accept=set())
    assert out["counts"] == {"added": 1} and app.submitted[0]["category"]["id"] == "c-books"
    assert app.txs[0]["memo"] == "蓝鲸出租车"


def test_a_conflicting_candidate_can_still_be_confirmed_as_the_same_one(tmp_path):
    app = conflict_app(categorized("t", "2026-01-08", 42.6, TAXI, "拿铁"))
    plan = plan_of(app, [{**BOOK_ROW, "description": "星巴克", "category": "打车"}])
    assert statuses(plan) == ["mismatch"]  # 「拿铁」和「星巴克」字面上对不上，交给用户判断
    assert set(plan["rows"][0]["candidates"][0]["diffs"]) == {"memo"} and "但备注与账单不同" in plan["rows"][0]["basis"]
    plan["rows"][0]["decision"] = {"match": "t", "append_memo": True}
    out = apply(app, plan, tmp_path / "plan.json")
    assert out["counts"] == {"matched": 1} and app.txs[0]["memo"] == "拿铁 | 星巴克"


def test_category_conflict_alone_blocks_the_match():
    app = conflict_app(categorized("taxi", "2026-01-08", 42.6, TAXI, ""))
    plan = plan_of(app, [BOOK_ROW])
    assert statuses(plan) == ["mismatch"] and "但科目与账单不同" in plan["rows"][0]["basis"]
    assert plan["rows"][0]["candidates"][0]["diffs"] == {"category": {"bill": "图书", "ledger": "打车"}}


@pytest.mark.parametrize("category", ["打车", "交通", "c-taxi", "没有这个科目", None])
def test_compatible_or_unknown_bill_categories_keep_the_match(category):
    # 同一科目、它的一级科目，或账本里找不到的科目（无法判断）都不算冲突
    app = conflict_app(categorized("taxi", "2026-01-08", 42.6, TAXI, ""))
    row = {**TAXI_ROW, "category": category} if category else {k: v for k, v in TAXI_ROW.items() if k != "category"}
    plan = plan_of(app, [row])
    assert statuses(plan) == ["matched"] and plan["rows"][0]["match"]["id"] == "taxi"


def test_the_row_that_agrees_with_the_entry_gets_it_and_the_other_row_is_added():
    app = conflict_app(categorized("taxi", "2026-01-08", 42.6, TAXI, "蓝鲸出租车"))
    plan = plan_of(app, [BOOK_ROW, TAXI_ROW])  # 书店那行在前，也不会抢走出租车那笔
    assert statuses(plan) == ["to_add", "matched"]
    assert plan["rows"][1]["match"]["id"] == "taxi"
    assert "第 2 行" in plan["rows"][0]["basis"]
    assert plan["rows"][0]["suggested"]["transaction"]["memo"] == "纸飞机书店"


def test_text_picks_the_right_entry_among_same_amount_candidates():
    app = conflict_app(
        categorized("taxi", "2026-01-06", 42.6, TAXI, "蓝鲸出租车"),
        categorized("book", "2026-01-07", 42.6, BOOKS, "纸飞机书店 小说"),
    )
    plan = plan_of(app, [BOOK_ROW])
    assert statuses(plan) == ["matched"] and plan["rows"][0]["match"]["id"] == "book"


def test_near_candidates_show_memo_and_category_differences_too():
    app = conflict_app(categorized("taxi", "2026-01-08", 41.0, TAXI, "蓝鲸出租车"))
    plan = plan_of(app, [BOOK_ROW])
    diffs = plan["rows"][0]["candidates"][0]["diffs"]
    assert statuses(plan) == ["mismatch"] and set(diffs) == {"amount", "category", "memo"}


@pytest.mark.parametrize(
    "memo, description",
    [
        ("", "纸飞机书店"),
        ("消费", "纸飞机书店"),  # 只有通用描述
        ("2026", "纸飞机书店"),
        ("滴滴出行", "支付宝-滴滴出行"),  # 去掉支付渠道后相同
        ("滴滴打车", "滴滴出行"),
        ("Uber", "UBER *TRIP"),
        ("STARBUCKS", "Starbucks Coffee"),
        ("McDonald's", "MCDONALDS 123"),
        ("蓝鲸出租车 | 纸飞机书店", "纸飞机书店"),  # 上次对账追加过
        ("ＫＦＣ", "kfc"),  # 全角
        ("书店", "纸飞机书店"),  # 只有行业词：无法判断，不算冲突
        ("咖啡", "星巴克咖啡"),
        ("咖啡", "星巴克"),  # 备注只写了买的是什么，说明不了是哪一家
        ("午饭", "支付宝-上海拉扎斯信息科技有限公司"),
        ("打车", "滴滴出行"),
        ("拉扎斯", "支付宝-上海拉扎斯信息科技有限公司"),  # 去掉地名和公司名常见词后相同
        ("中石化", "中国石化"),
        ("纸飞机书屋", "支付宝-纸飞机书屋(朝阳店)"),
        ("金拱门麦当劳", "麦当劳"),
        ("纸飞机亲子书屋", "纸飞机书屋"),
    ],
)
def test_memos_that_may_describe_the_same_purchase(memo, description):
    assert rec._memo_conflict({"description": description}, {"memo": memo}) is None


@pytest.mark.parametrize(
    "memo, description",
    [
        ("蓝鲸出租车", "纸飞机书店"),
        ("拿铁", "星巴克"),
        ("KFC", "肯德基"),
        ("Amazon", "财付通-纸飞机书店"),
        ("蓝鲸书店", "纸飞机书店"),  # 只有行业词「书店」相同
        ("Blue Whale Taxi", "Paper Plane Books"),
        ("北京另一家科技", "财付通-深圳某某科技有限公司"),  # 只有公司名里的常见词「科技」相同
        ("上海蓝鲸网络", "支付宝-上海纸飞机网络科技有限公司"),  # 地名、常见词都不算
        ("Uber 飞", "纸飞机书店"),  # 单个汉字不算相同
        ("蓝鲸书屋", "纸飞机书屋"),  # 只有结尾两字（店名后缀）相同，不依赖词表
        ("蓝鲸茶社", "纸飞机茶社"),
        ("蓝鲸亲子书屋", "纸飞机亲子书屋"),  # 相同的结尾不止两个字
    ],
)
def test_memos_that_name_something_else(memo, description):
    assert rec._memo_conflict({"description": description}, {"memo": memo}) == {"bill": description, "ledger": memo}


def test_bill_memo_column_also_counts_as_agreement():
    row = {"description": "支付宝-上海某某信息科技有限公司", "memo": "蓝鲸出租车"}
    assert rec._memo_conflict(row, {"memo": "蓝鲸出租车"}) is None


def test_transfers_are_matched_by_accounts_not_by_text():
    # 还款：账单摘要和备注各写各的，不比较文字；对方账户相同即可
    repay = tx("r", "2026-12-21", 500.0, type_="transfer", account=DEBIT, to_account=CARD, memo="还信用卡")
    app = FakeApp([repay])
    bill = [
        {
            "date": "2026-12-21",
            "amount": -500,
            "type": "transfer",
            "counter_account": "工资卡",
            "description": "网银还款",
        }
    ]
    plan = plan_of(app, bill)
    assert statuses(plan) == ["matched"] and plan["rows"][0]["match"]["id"] == "r"


def test_a_transfer_from_another_account_is_not_matched():
    repay = tx("r", "2026-12-21", 500.0, type_="transfer", account=USD_CARD, to_account=CARD, currency="CNY")
    app = FakeApp([repay])
    plan = plan_of(app, [{"date": "2026-12-21", "amount": -500, "type": "transfer", "counter_account": "工资卡"}])
    row = plan["rows"][0]
    assert row["status"] == "mismatch" and "但对方账户与账单不同" in row["basis"]
    assert row["candidates"][0]["diffs"] == {"counter_account": {"bill": "工资卡", "ledger": "美元卡"}}


def test_an_entry_without_supporting_text_is_not_matched_over_a_memo_conflict(tmp_path):
    # 「小说」与「纸飞机书店」字面上对不上，但也可能就是那笔购书；空备注的那笔不能因此成为唯一候选
    app = conflict_app(
        categorized("novel", "2026-01-06", 42.6, BOOKS, "小说"),
        categorized("blank", "2026-01-08", 42.6, BOOKS, ""),
    )
    plan = plan_of(app, [BOOK_ROW])
    row = plan["rows"][0]
    assert row["status"] == "ambiguous" and row["suggested"] is None
    assert {c["id"]: c.get("diffs") for c in row["candidates"]} == {
        "blank": None,
        "novel": {"memo": {"bill": "纸飞机书店", "ledger": "小说"}},
    }
    path = tmp_path / "plan.json"
    out = apply(app, plan, path, accept={"add", "memo"})
    assert out["applied"] == 0 and not app.updated

    saved = rec.load_plan(path)
    saved["rows"][0]["decision"] = {"match": "novel", "append_memo": True}
    rec.save_plan(path, saved)
    out = rec.apply_plan(app, rec.load_plan(path), path, accept=set())
    assert out["counts"] == {"matched": 1} and app.txs[0]["memo"] == "小说 | 纸飞机书店"


@pytest.mark.parametrize(
    "excluded, kept",
    [
        # 留下的那笔备注能对上商户名称
        (
            categorized("novel", "2026-01-06", 42.6, BOOKS, "小说"),
            categorized("named", "2026-01-08", 42.6, BOOKS, "纸飞机书店 小说"),
        ),
        # 被排除的那笔科目明确不同
        (categorized("taxi", "2026-01-06", 42.6, TAXI, ""), categorized("blank", "2026-01-08", 42.6, BOOKS, "")),
    ],
)
def test_a_sole_candidate_is_matched_when_the_other_entry_is_clearly_different(excluded, kept):
    plan = plan_of(conflict_app(excluded, kept), [BOOK_ROW])
    assert statuses(plan) == ["matched"] and plan["rows"][0]["match"]["id"] == kept["id"]


def test_a_shop_of_the_same_kind_is_not_matched():
    app = conflict_app(categorized("blue", "2026-01-06", 42.6, BOOKS, "蓝鲸书店"))
    plan = plan_of(app, [BOOK_ROW])
    assert statuses(plan) == ["mismatch"]
    assert plan["rows"][0]["candidates"][0]["diffs"] == {"memo": {"bill": "纸飞机书店", "ledger": "蓝鲸书店"}}


def test_memo_suggestions_are_rechecked_against_the_current_entry(capsys, tmp_path):
    app = conflict_app(categorized("t", "2026-01-06", 42.6, BOOKS, ""))
    plan = plan_of(app, [BOOK_ROW])
    assert statuses(plan) == ["matched"] and plan["rows"][0]["suggested"]["action"] == "append_memo"
    # 生成计划后，用户在 App 里把这笔改成了打车
    app.txs[0].update(memo="蓝鲸出租车", category={"id": TAXI["id"], "name": TAXI["name"]})
    expected = {"category": {"bill": "图书", "ledger": "打车"}, "memo": {"bill": "纸飞机书店", "ledger": "蓝鲸出租车"}}

    path = tmp_path / "plan.json"
    preview = apply(app, plan, path, accept={"memo"}, dry_run=True)
    assert preview["actions"][0]["status"] == "needs_review" and preview["actions"][0]["diffs"] == expected

    out = rec.apply_plan(app, rec.load_plan(path), path, accept={"memo"})
    assert out["counts"] == {"needs_review": 1} and out["applied"] == 0
    assert out["results"][0]["diffs"] == expected and not app.updated and app.txs[0]["memo"] == "蓝鲸出租车"
    saved = rec.load_plan(path)
    assert saved["rows"][0]["result"]["status"] == "needs_review"

    # 重跑仍然复核，不会因为上次处理过就写入
    again = rec.apply_plan(app, saved, path, accept={"memo"})
    assert again["counts"] == {"needs_review": 1} and not app.updated

    # 用户确认是同一笔：明确的 match 照做
    saved = rec.load_plan(path)
    saved["rows"][0]["decision"] = {"match": "t", "append_memo": True}
    rec.save_plan(path, saved)
    out = rec.apply_plan(app, rec.load_plan(path), path, accept={"memo"})
    assert out["counts"] == {"matched": 1} and app.txs[0]["memo"] == "蓝鲸出租车 | 纸飞机书店"


def test_an_entry_whose_subcategory_cannot_be_found_is_not_assumed_to_match():
    # 账单写的是一级科目「交通」，流水的科目在账本里查不到：无法确认属于「交通」，交给用户确认
    lost = tx("lost", "2026-01-08", 42.6)
    lost["category"] = {"id": "c-deleted", "name": "已删除的科目"}
    plan = plan_of(conflict_app(lost), [{**TAXI_ROW, "category": "交通"}])
    diffs = plan["rows"][0]["candidates"][0]["diffs"]
    assert (
        statuses(plan) == ["mismatch"] and diffs["category"]["bill"] == "交通" and "查不到" in diffs["category"]["note"]
    )


def test_a_deleted_entry_is_left_for_review_and_the_other_rows_go_on(tmp_path):
    app = conflict_app(
        categorized("gone", "2026-01-06", 42.6, BOOKS, ""), categorized("kept", "2026-01-20", 9.9, BOOKS, "")
    )
    rows = [BOOK_ROW, {**BOOK_ROW, "date": "2026-01-20", "amount": "9.90"}]
    plan = plan_of(app, rows)
    assert statuses(plan) == ["matched", "matched"]
    app.txs = [t for t in app.txs if t["id"] != "gone"]  # 生成计划后被删掉
    path = tmp_path / "plan.json"
    preview = apply(app, plan, path, accept={"memo"}, dry_run=True)
    assert [(a["row"], a["status"]) for a in preview["actions"]] == [(1, "needs_review"), (2, "planned")]
    assert "missing" in preview["actions"][0]["diffs"]

    out = rec.apply_plan(app, rec.load_plan(path), path, accept={"memo"})
    assert out["counts"] == {"needs_review": 1, "memo_appended": 1}
    assert [t["memo"] for t in app.txs] == ["纸飞机书店"]


def test_dry_run_reports_a_lookup_error_on_its_row(tmp_path):
    app = conflict_app(categorized("t", "2026-01-06", 42.6, BOOKS, ""))
    plan = plan_of(app, [BOOK_ROW])
    path = tmp_path / "plan.json"

    def offline(*a, **kw):
        raise NetworkError("连接超时")

    app.get_tx = offline
    preview = apply(app, plan, path, accept={"memo"}, dry_run=True)
    assert preview["actions"][0]["status"] == "error" and preview["actions"][0]["error"]["code"] == "NETWORK_ERROR"


def test_lookup_failures_other_than_not_found_are_not_taken_as_no_conflict():
    # 查科目时网络出错：不能当作「无法判断、没有冲突」而默默匹配
    class Flaky(FakeApp):
        def lookup(self, kind, query, **kw):
            if kind == "category":
                raise NetworkError("连接超时")
            return super().lookup(kind, query, **kw)

    app = Flaky([categorized("taxi", "2026-01-08", 42.6, TAXI, "")])
    app.categories = [TRAFFIC, TAXI, BOOKS]
    with pytest.raises(NetworkError):
        plan_of(app, [BOOK_ROW])


def test_a_supporting_entry_claimed_by_another_row_does_not_leave_a_blank_one_matched(tmp_path):
    # 两笔「纸飞机书店」：1 月 8 日那笔被第二行认领后，第一行只剩 1 月 4 日的空备注流水，不能自动匹配
    app = conflict_app(
        categorized("unrelated", "2026-01-04", 42.6, BOOKS, ""),
        categorized("novel", "2026-01-06", 42.6, BOOKS, "小说"),
        categorized("named", "2026-01-08", 42.6, BOOKS, "纸飞机书店"),
    )
    plan = plan_of(app, [BOOK_ROW, {**BOOK_ROW, "date": "2026-01-11"}])
    assert statuses(plan) == ["ambiguous", "matched"] and plan["rows"][1]["match"]["id"] == "named"
    assert {c["id"] for c in plan["rows"][0]["candidates"]} == {"unrelated", "novel"}
    apply(app, plan, tmp_path / "plan.json", accept={"add", "memo"})
    assert {t["id"]: t["memo"] for t in app.txs}["unrelated"] == ""


def test_a_shop_sharing_only_a_name_suffix_is_not_annotated(tmp_path):
    app = conflict_app(categorized("blue", "2026-01-08", 42.6, BOOKS, "蓝鲸书屋"))
    plan = plan_of(app, [{**BOOK_ROW, "description": "纸飞机书屋"}])
    assert statuses(plan) == ["mismatch"] and plan["rows"][0]["suggested"] is None
    apply(app, plan, tmp_path / "plan.json", accept={"add", "memo"})
    assert app.txs[0]["memo"] == "蓝鲸书屋" and not app.updated


@pytest.mark.parametrize(
    "change, field",
    [
        ({"amount": 75.0}, "amount"),
        ({"time": "2026-01-20T12:00:00+08:00"}, "missing"),  # 改了日期：在计划里的日期上找不到
        ({"type": "income"}, "side"),
    ],
)
def test_memo_is_not_appended_when_the_match_itself_no_longer_holds(tmp_path, change, field):
    app = conflict_app(categorized("t", "2026-01-06", 42.6, BOOKS, ""))
    plan = plan_of(app, [BOOK_ROW])
    assert statuses(plan) == ["matched"]
    app.txs[0].update(change)  # 生成计划后，流水被改了金额 / 日期 / 类型
    path = tmp_path / "plan.json"
    preview = apply(app, plan, path, accept={"memo"}, dry_run=True)
    assert preview["actions"][0]["status"] == "needs_review" and field in preview["actions"][0]["diffs"]
    out = rec.apply_plan(app, rec.load_plan(path), path, accept={"memo"})
    assert out["counts"] == {"needs_review": 1} and field in out["results"][0]["diffs"]
    assert app.txs[0]["memo"] == "" and not app.updated


@pytest.mark.parametrize("named_first", [True, False])
def test_rows_sharing_candidates_are_paired_by_merchant_evidence_before_time(tmp_path, named_first):
    # 同日同额的两行共享两笔候选：备注能对上「纸飞机书店」的流水归那一行，不按行序或时间配对
    blank = categorized("blank", "2026-01-06", 42.6, BOOKS, "")
    named = categorized("named", "2026-01-06", 42.6, BOOKS, "纸飞机书店")
    blank["time"], named["time"] = "2026-01-06T10:00:00+08:00", "2026-01-06T11:00:00+08:00"
    app = conflict_app(blank, named)
    rows = [BOOK_ROW, {**BOOK_ROW, "description": "书店"}]
    plan = plan_of(app, rows if named_first else rows[::-1])
    matches = {r["bill"]["description"]: r["match"]["id"] for r in plan["rows"]}
    assert statuses(plan) == ["matched", "matched"] and matches == {"纸飞机书店": "named", "书店": "blank"}
    apply(app, plan, tmp_path / "plan.json", accept={"add", "memo"})
    assert {t["id"]: t["memo"] for t in app.txs} == {"blank": "书店", "named": "纸飞机书店"}
