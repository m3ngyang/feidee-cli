"""账单对账：把整理好的账单（CSV / JSON）和账本流水比对，先生成可预览的计划，确认后再写入，可安全重跑。

流程：

1. ``plan``：读账单、按账户查出对应日期范围内的流水，逐行比对，给每行标出状态：

   - ``matched``：已记（同账户、同币种、结算金额相同、日期在窗口内），附对应的流水；
   - ``to_add``：账本里没有，建议补记（附补记用的记账参数）；
   - ``mismatch``：有差异 —— 附近有金额或日期对不上的流水；金额、日期相符，但流水的科目或备注与账单
     明显不同（可能是另一笔消费）；转账的对方账户与账单不同；或账单币种与账户币种不同。交给用户判断；
   - ``ambiguous``：有多个候选流水，交给用户选择。

   一笔流水最多对应账单的一行：同日同额的两行是两笔独立的消费，不会都算作同一笔已记流水。

2. ``apply``：只执行用户确认过的操作（``--accept`` 批量接受建议，或在计划文件里逐行写 ``decision``）。
   每处理一行就把结果（流水 ID、状态）写回计划文件；再次运行时跳过已成功的行。
   补记前先检查生成计划之后账本里新出现的流水，已有完全相同的一笔（例如上次提交成功、但没来得及写回结果）
   就直接认领，不重复提交。补备注前重新读取流水、复核科目和备注，有冲突时不写入（结果为 ``needs_review``）。
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import tempfile
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from . import models
from .errors import Ambiguous, FeideeError, InvalidArgument, NotFound

PLAN_FORMAT = "feidee-cli/reconcile-plan"
PLAN_VERSION = 1
NEAR_EXTRA_DAYS = 7  # 金额相同、日期超出窗口但在「窗口 + 7 天」内的流水，列为日期有差异
MEMO_SEPARATOR = " | "
DONE_STATUSES = {"added", "already_present", "memo_appended", "memo_unchanged", "updated", "matched"}
NEEDS_REVIEW = "needs_review"  # 补备注前复核发现冲突，没有写入；这一行仍待确认

# 账单字段及可接受的列名（英文字段名，或常见的中文列名）
FIELDS: dict[str, tuple[str, ...]] = {
    "id": ("id", "交易标识", "交易流水号", "参考号", "reference"),
    "date": ("date", "交易日", "交易日期", "trade_date"),
    "post_date": ("post_date", "入账日", "入账日期", "记账日期", "posting_date"),
    "time": ("time", "交易时间"),
    "amount": ("amount", "金额", "结算金额", "入账金额", "settlement_amount"),
    "currency": ("currency", "币种", "结算币种"),
    "original_amount": ("original_amount", "原币金额"),
    "original_currency": ("original_currency", "原币币种", "交易币种"),
    "description": ("description", "描述", "摘要", "交易描述", "商户", "merchant"),
    "account": ("account", "账户"),
    "type": ("type", "类型"),
    "category": ("category", "科目", "分类"),
    "counter_account": ("counter_account", "对方账户"),
    "memo": ("memo", "备注"),
    "member": ("member", "成员"),
    "project": ("project", "项目"),
    "store": ("store", "商家"),
}
_ALIASES = {alias.lower(): field for field, names in FIELDS.items() for alias in names}
ADD_OVERRIDES = {
    "counter_account",
    "type",
    "amount",
    "category",
    "account",
    "to_account",
    "to_amount",
    "time",
    "memo",
    "member",
    "project",
    "store",
}
UPDATE_FIELDS = ("amount", "time", "memo")


# ================= 读账单 =================


def read_bill(text: str, name: str = "") -> tuple[list[dict[str, Any]], list[str]]:
    """解析账单文本（CSV 带表头，或 JSON 数组 / JSONL），返回 (原始行, 警告)。"""
    text = text.lstrip("\ufeff").strip()
    if not text:
        raise InvalidArgument("账单为空")
    if name.lower().endswith(".csv") or not text.startswith(("[", "{")):
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise InvalidArgument("CSV 缺少表头")
        rows = [dict(r) for r in reader]
    else:
        try:
            rows = (
                json.loads(text)
                if text.startswith("[")
                else [json.loads(line) for line in text.splitlines() if line.strip()]
            )
        except ValueError as e:
            raise InvalidArgument(f"账单 JSON 解析失败: {e}") from None
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise InvalidArgument("账单 JSON 应为对象数组或每行一个对象")
    if not rows:
        raise InvalidArgument("账单里没有记录")
    unknown = sorted({str(k) for r in rows for k in r if str(k).strip().lower() not in _ALIASES})
    warnings = [f"忽略未识别的列: {', '.join(unknown)}"] if unknown else []
    return rows, warnings


def _clean(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _bill_amount(v: Any) -> float:
    s = _clean(v)
    if s is None:
        raise InvalidArgument("缺少金额")
    # 去掉货币符号（含 HK$、S$ 等前缀）、独立的三字母币种代码和空白；CR/DR 等其他标记保留，交给下面报错
    t = re.sub(r"[A-Za-z]{0,3}[$¥￥€£₩₹฿]|(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])|\s", "", s)
    negative = t.startswith("-") or t.endswith("-") or (t.startswith("(") and t.endswith(")"))
    t = t.strip("-+()")
    if "," in t:
        # 只接受千分位（1,234.50）；35,00、1.234,56 这类逗号小数格式含义不明确，直接报错，避免读错金额
        if not re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", t):
            raise InvalidArgument(f"金额格式无法识别: {s}", hint="使用 1234.50 或 1,234.50 这种格式（小数点为 .）")
        t = t.replace(",", "")
    try:
        amount = round(float(t), 2)
    except ValueError:
        raise InvalidArgument(f"金额无效: {s}") from None
    if not math.isfinite(amount):
        raise InvalidArgument(f"金额无效: {s}")
    if amount == 0:
        raise InvalidArgument("金额不能为 0")
    return -amount if negative else amount


def _original_amount(v: str | None) -> float | None:
    """原币金额：空或 0 表示没有外币金额（境内交易常这样导出）；其他无效值单独报错。"""
    if v is None:
        return None
    try:
        amount = _bill_amount(v)
    except InvalidArgument as e:
        if "不能为 0" in e.message:
            return None
        raise InvalidArgument(f"原币金额无效: {v}") from None
    return abs(amount)


def _bill_date(v: Any, label: str) -> tuple[date, str | None]:
    s = _clean(v)
    if s is None:
        raise InvalidArgument(f"缺少{label}")
    m = re.fullmatch(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::\d{2})?)?", s)
    try:
        if m:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            hhmm = _bill_time(f"{m.group(4)}:{m.group(5)}") if m.group(4) else None
            return d, hhmm
        if re.fullmatch(r"\d{8}", s):
            return date(int(s[:4]), int(s[4:6]), int(s[6:])), None
    except ValueError:
        pass
    raise InvalidArgument(f"{label}无效: {s}", hint="格式 YYYY-MM-DD")


def _bill_time(v: str | None) -> str | None:
    """交易时间 → 补零的 HH:MM（接受 8:30、08:30、8:30:00）；无效时报错。"""
    if v is None:
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", v)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise InvalidArgument(f"交易时间无效: {v}", hint="格式 HH:MM")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def normalize_rows(raw_rows: list[dict[str, Any]], default_account: str | None) -> list[dict[str, Any]]:
    """把原始行整理成统一字段；任何一行有误时整体报错（列出所有出错的行），不生成计划。"""
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen_ids: dict[str, int] = {}
    for i, raw in enumerate(raw_rows, start=1):
        f = {_ALIASES[str(k).strip().lower()]: v for k, v in raw.items() if str(k).strip().lower() in _ALIASES}
        try:
            d, hhmm = _bill_date(f.get("date"), "交易日")
            post = _bill_date(f["post_date"], "入账日")[0] if _clean(f.get("post_date")) else None
            t = _bill_time(_clean(f.get("time"))) or hhmm
            amount = _bill_amount(f.get("amount"))
            ttype = _clean(f.get("type"))
            if ttype:
                ttype = models.norm_type(ttype)
                if ttype not in ("payout", "income", "transfer"):
                    raise InvalidArgument(f"类型无效: {ttype}", hint="payout / income / transfer")
            account = _clean(f.get("account")) or default_account
            if not account:
                raise InvalidArgument("缺少账户", hint="在账单里给出 account 列，或用 --account 指定")
            orig = _clean(f.get("original_amount"))
            row = {
                "row": i,
                "id": _clean(f.get("id")),
                "date": d.isoformat(),
                "post_date": post.isoformat() if post else None,
                "time": t,
                "amount": amount,
                "currency": (_clean(f.get("currency")) or "").upper() or None,
                "original_amount": _original_amount(orig),
                "original_currency": (_clean(f.get("original_currency")) or "").upper() or None,
                "description": _clean(f.get("description")),
                "account": account,
                "type": ttype,
                "category": _clean(f.get("category")),
                "counter_account": _clean(f.get("counter_account")),
                "memo": _clean(f.get("memo")),
                "member": _clean(f.get("member")),
                "project": _clean(f.get("project")),
                "store": _clean(f.get("store")),
            }
            if row["id"]:
                if row["id"] in seen_ids:
                    raise InvalidArgument(f"交易标识 {row['id']} 与第 {seen_ids[row['id']]} 行重复")
                seen_ids[row["id"]] = i
            rows.append(row)
        except InvalidArgument as e:
            errors.append({"row": i, **e.to_dict()})
    if errors:
        raise InvalidArgument(f"账单有 {len(errors)} 行无效，未生成计划", errors=errors)
    return rows


def row_key(row: dict[str, Any]) -> str:
    """计划里每行的稳定标识：优先用账单交易标识；没有时用行号（同日同额的独立行各自保留）。"""
    return f"id:{row['id']}" if row.get("id") else f"row:{row['row']}"


def direction(row: dict[str, Any]) -> str:
    """debit：从账户扣款（消费、转出）；credit：存入账户（退款、还款）。"""
    if row.get("type") == "payout":
        return "debit"
    if row.get("type") == "income":
        return "credit"
    return "debit" if row["amount"] > 0 else "credit"


# ================= 比对 =================


def _tx_date(tx: dict[str, Any]) -> date | None:
    t = tx.get("time")
    try:
        return date.fromisoformat(str(t)[:10]) if t else None
    except ValueError:
        return None


def _ref_id(ref: Any) -> str | None:
    return str(ref["id"]) if isinstance(ref, dict) and ref.get("id") is not None else None


def _side(row: dict[str, Any], tx: dict[str, Any], account_id: str) -> tuple[float, str | None] | None:
    """流水在账单账户这一侧的 (金额, 币种)；类型或方向对不上时返回 None。"""
    d = direction(row)
    allowed = {row["type"]} if row.get("type") else ({"payout", "transfer"} if d == "debit" else {"income", "transfer"})
    t = tx.get("type")
    if t not in allowed:
        return None
    if t == "transfer":
        if d == "debit" and _ref_id(tx.get("account")) == account_id:
            return models.money(tx.get("amount")), tx.get("currency")
        if d == "credit" and _ref_id(tx.get("to_account")) == account_id:
            amount = tx.get("to_amount") or tx.get("currency_amount") or tx.get("amount")
            return models.money(amount), tx.get("to_currency") or tx.get("currency")
        return None
    if (t == "payout") != (d == "debit"):
        return None
    if _ref_id(tx.get("account")) != account_id:
        return None
    return models.money(tx.get("amount")), tx.get("currency")


def _offset(row: dict[str, Any], tx: dict[str, Any]) -> int | None:
    """流水日期与交易日 / 入账日中较近者的天数差（带符号，相对交易日）。"""
    td = _tx_date(tx)
    if td is None:
        return None
    days = [(td - date.fromisoformat(row["date"])).days]
    if row.get("post_date"):
        days.append((td - date.fromisoformat(row["post_date"])).days)
    return min(days, key=abs)


def _cur(code: Any) -> str | None:
    """币种代码统一大写比较（账单里已统一；账户、流水的币种也按大写对待）。"""
    return str(code).strip().upper() or None if code else None


def _same_money(a: float, b: float) -> bool:
    return abs(a - b) < 0.005


def _brief(tx: dict[str, Any], **extra: Any) -> dict[str, Any]:
    out = {
        "id": tx.get("id"),
        "time": tx.get("time"),
        "type": tx.get("type"),
        "amount": tx.get("amount"),
        "currency": tx.get("currency"),
        "account": (tx.get("account") or {}).get("name"),
        "to_account": (tx.get("to_account") or {}).get("name") if tx.get("to_account") else None,
        "category": (tx.get("category") or {}).get("name") if tx.get("category") else None,
        "memo": tx.get("memo"),
    }
    if tx.get("to_amount"):
        out["to_amount"] = tx["to_amount"]
    return {k: v for k, v in out.items() if v is not None} | extra


def new_memo(old: str | None, text: str | None) -> str | None:
    """在原备注后追加账单描述；原备注里已有这段文字时返回 None（无需修改）。"""
    text = (text or "").strip()
    old = (old or "").strip()
    if not text or text in old:
        return None
    return f"{old}{MEMO_SEPARATOR}{text}" if old else text


# ---- 账单描述与流水备注是否指向同一笔消费 ----
# 描述里常见、却不指向具体商户的文字（支付渠道、交易方式、公司后缀），比较前去掉。长的在前，避免「支付宝」只去掉「支付」
_GENERIC_TERMS = (
    "支付宝",
    "财付通",
    "微信支付",
    "微信",
    "云闪付",
    "银联在线",
    "银联",
    "京东支付",
    "美团支付",
    "抖音支付",
    "快捷支付",
    "网上支付",
    "网银支付",
    "扫码支付",
    "二维码支付",
    "在线支付",
    "无卡支付",
    "消费",
    "支付",
    "付款",
    "收款",
    "交易",
    "刷卡",
    "退款",
    "还款",
    "转账",
    "转入",
    "转出",
    "特约商户",
    "商户",
    "股份有限公司",
    "有限责任公司",
    "有限公司",
    "公司",
)
_GENERIC_RE = re.compile(
    "|".join(map(re.escape, sorted(_GENERIC_TERMS, key=len, reverse=True)))
    + r"|\b(?:apple|google|samsung|wechat|union|ali)\s*pay\b"
)
_GENERIC_WORDS = {
    "pos",
    "alipay",
    "tenpay",
    "pay",
    "payment",
    "purchase",
    "online",
    "visa",
    "mastercard",
    "card",
    "co",
    "ltd",
    "inc",
    "llc",
    "limited",
    "company",
    "corp",
    "the",
    "www",
    "com",
}
# 行业词、用途词：只说明是哪类商户、买了什么，不能区分商户。「纸飞机书店」和「蓝鲸书店」只有「书店」相同，仍是两家店；
# 备注只写了「咖啡」「午饭」，说明不了是哪一家，不算与账单上的商户冲突
_KIND_TERMS = (
    "早餐",
    "早饭",
    "午餐",
    "午饭",
    "晚餐",
    "晚饭",
    "夜宵",
    "宵夜",
    "零食",
    "饮料",
    "买菜",
    "书店",
    "书城",
    "书局",
    "超市",
    "便利店",
    "商店",
    "商场",
    "商城",
    "百货",
    "专卖店",
    "旗舰店",
    "门店",
    "分店",
    "小店",
    "餐厅",
    "餐馆",
    "饭店",
    "饭馆",
    "酒楼",
    "酒店",
    "宾馆",
    "咖啡馆",
    "咖啡店",
    "咖啡",
    "奶茶",
    "面包",
    "烘焙",
    "快餐",
    "小吃",
    "面馆",
    "外卖",
    "水果",
    "生鲜",
    "大药房",
    "药房",
    "药店",
    "医院",
    "诊所",
    "加油站",
    "停车场",
    "出租车",
    "打车",
    "出行",
    "电影院",
    "影城",
    "影院",
)
# 公司名里常见、但不能区分商户的词，以及地名：「深圳某某科技」和「北京另一家科技」只有「科技」相同
_NAME_FILLERS = (
    "电子商务",
    "科技",
    "信息",
    "技术",
    "网络",
    "电子",
    "商务",
    "贸易",
    "实业",
    "发展",
    "文化",
    "传媒",
    "服务",
    "管理",
    "咨询",
    "集团",
    "控股",
    "投资",
    "企业",
    "国际",
    "工作室",
    "餐饮",
    "中心",
)
_PLACES = (
    "中国 北京 上海 天津 重庆 香港 澳门 台湾 河北 山西 辽宁 吉林 黑龙江 江苏 浙江 安徽 福建 江西 山东 河南 湖北 湖南 广东 海南 "
    "四川 贵州 云南 陕西 甘肃 青海 内蒙古 广西 西藏 宁夏 新疆 广州 深圳 杭州 南京 苏州 成都 武汉 西安 长沙 郑州 青岛 厦门 宁波 "
    "合肥 济南 福州 昆明 大连 沈阳 哈尔滨 长春 石家庄 太原 南昌 南宁 贵阳 海口 三亚 兰州 银川 西宁 乌鲁木齐 拉萨 呼和浩特 东莞 "
    "佛山 珠海 无锡 台北"
).split()
_KIND_RE = re.compile(
    "(?:"
    + "|".join(map(re.escape, sorted(_PLACES, key=len, reverse=True)))
    + ")(?:特别行政区|自治区|省|市|区|县)?|"
    + "|".join(map(re.escape, sorted(_KIND_TERMS + _NAME_FILLERS, key=len, reverse=True)))
)
_KIND_WORDS = {
    "store",
    "shop",
    "mall",
    "market",
    "supermarket",
    "cafe",
    "coffee",
    "restaurant",
    "bakery",
    "hotel",
    "pharmacy",
    "taxi",
    "cab",
    "ride",
    "trip",
    "station",
}
_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
_RUN_RE = re.compile(f"[{_CJK}]+|[^\\W_{_CJK}]+")


def _text_sig(text: Any, *, drop_kinds: bool = False) -> tuple[set[str], set[str]] | None:
    """文字里可比较的部分：(外文词, 中日韩文字的相邻两字)；只剩通用词、数字或单个字时返回 None。

    单个汉字不参与比较（「飞」说明不了是「纸飞机书店」）。两字以上的一段文字包含在另一段里时，二者必有相同的相邻两字。

    drop_kinds 时再去掉行业词、用途词、公司名里的常见词和地名，只留能区分商户的部分。
    """
    if not text:
        return None
    s = _GENERIC_RE.sub(" ", unicodedata.normalize("NFKC", str(text)).lower())
    if drop_kinds:
        s = _KIND_RE.sub(" ", s)
    words: set[str] = set()
    grams: set[str] = set()
    for run in _RUN_RE.findall(s):
        if re.match(f"[{_CJK}]", run):
            grams |= {run[i : i + 2] for i in range(len(run) - 1)}
        elif len(run) >= 2 and not run.isdigit() and run not in _GENERIC_WORDS:
            if not (drop_kinds and run in _KIND_WORDS):
                words.add(run)
    if not words and not grams:
        return None
    return words, grams


def _same_text(a: tuple[set[str], set[str]], b: tuple[set[str], set[str]]) -> bool:
    """两段文字有共同的外文词（或一个是另一个的前缀，至少 4 个字母），或有相同的相邻两字：可能说的是同一家商户。"""
    if a[0] & b[0] or a[1] & b[1]:
        return True
    return any(x.startswith(y) or y.startswith(x) for x in a[0] for y in b[0] if min(len(x), len(y)) >= 4)


def _text_relation(a: Any, b: Any) -> str | None:
    """两段商户文字的关系："same"（名称有共同部分）、"differ"（明显不同）或 None（无法判断）。

    只比较能区分商户的部分：一方为空，或只有通用词、行业词、用途词（「书店」「咖啡」「午饭」）时无法判断。
    只有结尾相同、前面的名称不同（「纸飞机书屋」和「蓝鲸书屋」，「纸飞机亲子书屋」和「蓝鲸亲子书屋」）也算不同：
    相同的结尾多半是店名后缀，不能指望词表收全所有后缀。
    """
    da, db = _text_sig(a, drop_kinds=True), _text_sig(b, drop_kinds=True)
    if da is None or db is None:
        return None
    if not _same_text(da, db):
        return "differ"
    ra, rb = _drop_shared_suffix(_text_runs(a), _text_runs(b))
    if ra is not None:
        sa, sb = _text_sig(" ".join(ra), drop_kinds=True), _text_sig(" ".join(rb), drop_kinds=True)
        if sa is not None and sb is not None and not _same_text(sa, sb):
            return "differ"
    return "same"


def _text_runs(text: Any) -> list[str]:
    """去掉通用词、行业词等之后剩下的各段文字（中日韩文字段和外文词）。"""
    s = _KIND_RE.sub(" ", _GENERIC_RE.sub(" ", unicodedata.normalize("NFKC", str(text)).lower()))
    return _RUN_RE.findall(s)


def _drop_shared_suffix(ra: list[str], rb: list[str]) -> tuple[list[str] | None, list[str]]:
    """两边的中日韩文字段有相同的结尾（至少两个字），且结尾前面各自还有至少两个字时，去掉最长的相同结尾。

    没有这样的结尾时返回 (None, rb)。
    """
    cut_a, cut_b = [0] * len(ra), [0] * len(rb)
    for i, x in enumerate(ra):
        for j, y in enumerate(rb):
            if not (re.match(f"[{_CJK}]", x) and re.match(f"[{_CJK}]", y)):
                continue
            n = len(os.path.commonprefix([x[::-1], y[::-1]]))
            if n >= 2 and len(x) - n >= 2 and len(y) - n >= 2:
                cut_a[i], cut_b[j] = max(cut_a[i], n), max(cut_b[j], n)
    if not any(cut_a):
        return None, rb
    return [x[: len(x) - c] for x, c in zip(ra, cut_a)], [y[: len(y) - c] for y, c in zip(rb, cut_b)]


def _memo_relations(row: dict[str, Any], tx: dict[str, Any]) -> list[tuple[str, str | None]]:
    return [(t, _text_relation(t, tx.get("memo"))) for t in (row.get("description"), row.get("memo")) if t]


def _memo_conflict(row: dict[str, Any], tx: dict[str, Any]) -> dict[str, Any] | None:
    """流水备注与账单描述（或账单备注）明显指向不同商户时返回差异；任一方为空、只有通用词或行业词时不算冲突。"""
    rel = _memo_relations(row, tx)
    if any(r == "same" for _, r in rel):
        return None
    differ = [t for t, r in rel if r == "differ"]
    return {"bill": differ[0], "ledger": tx.get("memo")} if differ else None


def memo_supports(row: dict[str, Any], tx: dict[str, Any]) -> bool:
    """流水备注能对上账单的商户名称（不只是行业词相同）。"""
    return any(r == "same" for _, r in _memo_relations(row, tx))


CONFLICT_LABELS = {"category": "科目", "counter_account": "对方账户", "memo": "备注"}
REVIEW_LABELS = {
    "missing": "流水",
    "side": "账户或收支类型",
    "amount": "金额",
    "currency": "币种",
    "date": "日期",
    **CONFLICT_LABELS,
}


class Conflicts:
    """账单行和一笔金额、日期都相符的流水，科目、对方账户或备注是否明显指向另一笔。"""

    def __init__(self, app: Any):
        self.app = app
        self._found: dict[tuple[str, str, str | None], dict[str, Any] | None] = {}

    def _lookup(self, kind: str, query: str, ctype: str | None = None) -> dict[str, Any] | None:
        key = (kind, query, ctype)
        if key not in self._found:
            try:
                kw = {"cat_type": ctype} if ctype else {}
                self._found[key] = self.app.lookup(kind, query, **kw)
            except (NotFound, Ambiguous):
                self._found[key] = None  # 账本里找不到或有重名：无法判断，不算冲突
            # 网络、登录等其他错误照常抛出：查询失败不能当作「没有冲突」
        return self._found[key]

    def category(self, row: dict[str, Any], tx: dict[str, Any]) -> dict[str, Any] | None:
        want, have, ctype = row.get("category"), tx.get("category") or {}, tx.get("type")
        have_id = _ref_id(have)
        if not want or ctype not in ("payout", "income") or have_id in (None, "", "0"):
            return None
        if have.get("name") and str(have["name"]).strip() == str(want).strip():
            return None
        cat = self._lookup("category", str(want), ctype)
        if cat is None or str(cat.get("id")) == have_id:
            return None
        if not cat.get("is_leaf", True):  # 账单写的是一级科目：流水记在它的子科目下也算相符
            own = self._lookup("category", have_id, ctype)
            if own is None:  # 查不到流水的科目，无法确认它属于这个一级科目：交给用户确认，不默认相符
                return {
                    "bill": want,
                    "ledger": have.get("name") or have_id,
                    "note": f"账本里查不到这笔流水的科目，无法确认它是否属于「{want}」",
                }
            if str(own.get("parent_id")) == str(cat.get("id")):
                return None
        return {"bill": want, "ledger": have.get("name") or have_id}

    def counter_account(self, row: dict[str, Any], tx: dict[str, Any], account_id: str) -> dict[str, Any] | None:
        """转账的另一侧账户与账单的 counter_account 不同。"""
        want = row.get("counter_account")
        if not want or tx.get("type") != "transfer":
            return None
        other = tx.get("to_account") if _ref_id(tx.get("account")) == account_id else tx.get("account")
        other_id = _ref_id(other)
        acc = self._lookup("account", str(want))
        if other_id is None or acc is None or str(acc.get("id")) == other_id:
            return None
        return {"bill": want, "ledger": other.get("name") or other_id}

    def __call__(self, row: dict[str, Any], tx: dict[str, Any], account_id: str) -> dict[str, Any]:
        diffs: dict[str, Any] = {}
        if c := self.category(row, tx):
            diffs["category"] = c
        if c := self.counter_account(row, tx, account_id):
            diffs["counter_account"] = c
        # 转账（还款、账户间转钱）由两侧账户确定，账单摘要和备注常常各写各的，不比较文字
        if tx.get("type") != "transfer" and (m := _memo_conflict(row, tx)):
            diffs["memo"] = m
        return diffs


class Ledger:
    """计划用到的账本数据：账户、按账户查出的流水。"""

    def __init__(self, app: Any):
        self.app = app
        self._accounts: dict[str, dict[str, Any]] = {}

    def account(self, query: str) -> dict[str, Any]:
        if query not in self._accounts:
            self._accounts[query] = self.app.lookup("account", query)
        return self._accounts[query]

    def transactions(self, account_ids: list[str], begin: date, end: date) -> list[dict[str, Any]]:
        if not account_ids:
            return []
        data = self.app.list_tx(begin, end, accounts=tuple(account_ids), sort="time", ascending=True)
        return list(data.get("transactions") or [])


def build_plan(
    app: Any,
    raw_rows: list[dict[str, Any]],
    *,
    default_account: str | None = None,
    window: int = 3,
    tolerance: float = 0.05,
    source: str | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    if window < 0:
        raise InvalidArgument("--window 不能为负数")
    if not 0 <= tolerance <= 1:
        raise InvalidArgument("--tolerance 应在 0 到 100 之间（百分比）")
    rows = normalize_rows(raw_rows, default_account)
    # 锁定账本，计划只能用在生成它的账本上。for_write=True 不写任何账本数据：未指定经典账本时，
    # 它读取服务端当前账本并切换到同一个账本；只读模式会用本地缓存的账本 ID（可能过期或缺失）。
    book_id = app.ensure_book(for_write=True)
    ledger = Ledger(app)

    # 账户：解析失败（不存在、重名）与账单格式错误一样，整体报错
    errors = []
    accounts: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            acc = ledger.account(row["account"])
            accounts[row_key(row)] = acc
        except (NotFound, Ambiguous, InvalidArgument) as e:
            errors.append({"row": row["row"], **e.to_dict()})
    if errors:
        raise InvalidArgument(f"账单有 {len(errors)} 行的账户无法确定，未生成计划", errors=errors)

    days = [date.fromisoformat(r["date"]) for r in rows] + [
        date.fromisoformat(r["post_date"]) for r in rows if r.get("post_date")
    ]
    reach = window + NEAR_EXTRA_DAYS
    begin, end = min(days) - timedelta(days=reach), max(days) + timedelta(days=reach)
    account_ids = sorted({str(a["id"]) for a in accounts.values()})
    txs = ledger.transactions(account_ids, begin, end)
    by_id = {str(t["id"]): t for t in txs}

    # 每行的精确候选：同账户、方向/类型相符、同币种、结算金额相同、日期在窗口内。
    # 候选以 (流水 ID, 账户 ID) 表示：一笔转账的转出、转入两侧可以分别对应账单里不同账户的一行。
    # 科目、对方账户或备注与账单明显不同的流水（例如备注是另一家商户）不算完全相符，单独记下，留给用户确认
    conflicts = Conflicts(app)
    exact: dict[str, list[tuple[str, str]]] = {}
    clashing: dict[str, list[tuple[tuple[str, str], dict[str, Any]]]] = {}
    for row in rows:
        acc = accounts[row_key(row)]
        acc_id = str(acc["id"])
        cur = row["currency"] or _cur(acc.get("currency"))
        found, clash = [], []
        for tx in txs:
            side = _side(row, tx, acc_id)
            off = _offset(row, tx)
            if side is None or off is None or abs(off) > window:
                continue
            amount, tx_cur = side
            if _same_money(amount, abs(row["amount"])) and (not cur or not tx_cur or cur == _cur(tx_cur)):
                slot = (str(tx["id"]), acc_id)
                if diffs := conflicts(row, tx, acc_id):
                    clash.append((slot, diffs))
                else:
                    found.append(slot)

        def nearest(slot: tuple[str, str], row: dict[str, Any] = row) -> tuple[int, str]:
            return abs(_offset(row, by_id[slot[0]]) or 0), by_id[slot[0]].get("time") or ""

        exact[row_key(row)] = sorted(found, key=nearest)
        clashing[row_key(row)] = sorted(clash, key=lambda c: nearest(c[0]))

    # 一对一分配：只有一个候选的行先认领；多行共享同一组候选且行数不少于候选数时按时间顺序对应
    assigned: dict[str, tuple[str, str]] = {}  # row key -> (tx id, 依据)
    claimed: set[tuple[str, str]] = set()  # 已被认领的 (流水 ID, 账户 ID)
    keyed = {row_key(r): r for r in rows}

    def free(key: str) -> list[tuple[str, str]]:
        return [slot for slot in exact[key] if slot not in claimed]

    def held(key: str) -> bool:
        """这一行不自动匹配、交给用户确认。

        备注只按字面比较，可能误判（「小说」也可能就是这家书店）。还有只因备注冲突被排除、尚未被别的行认领的流水时，
        不能让没有文字佐证（备注为空或只有行业词）的流水成为这一行的候选。按当前尚未认领的候选判断：
        有佐证的流水被别的行认领之后，剩下的空备注流水不能接替它。
        """
        weak = [slot for slot, diffs in clashing[key] if set(diffs) == {"memo"} and slot not in claimed]
        return bool(weak) and not any(memo_supports(keyed[key], by_id[i]) for i, _ in free(key))

    support_cache: dict[tuple[str, str], bool] = {}

    def supported(key: str) -> list[tuple[str, str]]:
        """这一行尚未被认领的候选里，备注能对上账单商户名称的。"""
        out = []
        for slot in free(key):
            if (key, slot[0]) not in support_cache:
                support_cache[(key, slot[0])] = memo_supports(keyed[key], by_id[slot[0]])
            if support_cache[(key, slot[0])]:
                out.append(slot)
        return out

    progress = True
    while progress:
        progress = False
        # 先按商户佐证分配：备注能对上账单商户名称的流水，只有这一行指向它时归这一行，不按行序或时间猜
        backers: dict[tuple[str, str], list[str]] = defaultdict(list)
        for key in keyed:
            if key not in assigned:
                for slot in supported(key):
                    backers[slot].append(key)
        for key in keyed:
            if key in assigned:
                continue
            sup = supported(key)
            if len(sup) == 1 and backers[sup[0]] == [key]:
                assigned[key] = (sup[0][0], "金额、日期相符，且备注能对上账单商户名称的流水")
                claimed.add(sup[0])
                progress = True
        if progress:
            continue
        for key in keyed:
            if key not in assigned and len(free(key)) == 1 and not held(key):
                slot = free(key)[0]
                assigned[key] = (slot[0], "同账户、同币种、金额相同、日期在窗口内的唯一流水")
                claimed.add(slot)
                progress = True
        if progress:
            continue
        groups: dict[frozenset[tuple[str, str]], list[str]] = defaultdict(list)
        for key in keyed:
            if key not in assigned and len(free(key)) >= 2 and not held(key):
                groups[frozenset(free(key))].append(key)
        for ids, keys in groups.items():
            if len(keys) >= len(ids):
                ordered_rows = sorted(keys, key=lambda k: (keyed[k]["date"], keyed[k]["time"] or "", keyed[k]["row"]))
                ordered_txs = sorted(ids, key=lambda slot: by_id[slot[0]].get("time") or "")
                for key, slot in zip(ordered_rows, ordered_txs):
                    assigned[key] = (
                        slot[0],
                        f"账单中有 {len(keys)} 行同日同额，与 {len(ids)} 笔流水按时间顺序一一对应",
                    )
                    claimed.add(slot)
                progress = True
                break

    plan_rows = []
    for row in rows:
        key = row_key(row)
        acc = accounts[key]
        acc_id = str(acc["id"])
        acc_cur = _cur(acc.get("currency"))
        cur = row["currency"] or acc_cur
        entry: dict[str, Any] = {
            "key": key,
            "bill": {k: v for k, v in row.items() if v is not None},
            "account": {"id": acc["id"], "name": acc.get("name"), **({"currency": acc_cur} if acc_cur else {})},
        }
        if key in assigned:
            tx_id, basis = assigned[key]
            tx = by_id[tx_id]
            entry.update(status="matched", basis=basis, match=_brief(tx, date_offset=_offset(row, tx)))
            text = row.get("description")
            memo = new_memo(tx.get("memo"), text)
            entry["suggested"] = (
                {"action": "append_memo", "tx_id": tx["id"], "text": text, "memo": memo} if memo else None
            )
        elif len(free(key)) >= 2 or (free(key) and held(key)):
            cands = [_brief(by_id[i], date_offset=_offset(row, by_id[i])) for i, _ in free(key)]
            basis = f"有 {len(cands)} 笔流水的账户、币种、金额都相符，无法确定是哪一笔"
            if held(key):
                clash = [
                    _brief(by_id[i], date_offset=_offset(row, by_id[i]), diffs=diffs)
                    for (i, a), diffs in clashing[key]
                    if (i, a) not in claimed
                ]
                basis = (
                    f"有 {len(cands) + len(clash)} 笔流水金额、日期都相符：{len(clash)} 笔的备注与账单不同，"
                    "其余的备注里没有能对上账单的商户名称，无法确定是哪一笔"
                )
                cands += clash
            entry.update(status="ambiguous", basis=basis, candidates=cands, suggested=None)
        else:
            clash = [
                _brief(by_id[i], date_offset=_offset(row, by_id[i]), diffs=diffs)
                for (i, a), diffs in clashing[key]
                if (i, a) not in claimed
            ]
            near = clash + _near_candidates(row, txs, acc_id, cur, window, tolerance, claimed, conflicts)
            if row["currency"] and acc_cur and row["currency"] != acc_cur:
                entry.update(
                    status="mismatch",
                    basis=f"账单币种 {row['currency']} 与账户「{acc.get('name')}」的币种 {acc_cur} 不同",
                    diffs={"currency": {"bill": row["currency"], "account": acc_cur}},
                    candidates=near,
                    suggested=None,
                )
            elif clash:
                fields = {f for c in clash for f in c["diffs"]}
                what = "和".join(label for f, label in CONFLICT_LABELS.items() if f in fields)
                entry.update(
                    status="mismatch",
                    basis=(
                        f"有 {len(clash)} 笔流水金额、日期都相符，但{what}与账单不同，可能是另一笔消费，"
                        "需要确认是不是同一笔"
                    ),
                    candidates=near,
                    suggested=None,
                )
            elif near:
                entry.update(
                    status="mismatch",
                    basis="没有完全相符的流水，但附近有金额或日期对不上的流水，需要确认",
                    candidates=near,
                    suggested=None,
                )
            else:
                taken = {i for i, a in exact[key] + [c[0] for c in clashing[key]] if (i, a) in claimed}
                basis = "账本里没有对应的流水"
                if taken:
                    rows_of = [
                        str(keyed[k]["row"])
                        for k, (i, _) in assigned.items()
                        if i in taken and str(accounts[k]["id"]) == acc_id
                    ]
                    basis = f"相符的流水已对应到第 {', '.join(rows_of)} 行，这一行是另一笔"
                entry.update(status="to_add", basis=basis, suggested=_suggest_add(app, row, acc))
        entry["decision"] = None
        entry["result"] = None
        plan_rows.append(entry)

    _pair_transfer_sides(plan_rows, ledger, window)

    # 账本里有、账单里没有的流水（只列账单日期范围内、涉及这些账户的）
    span_begin = min(date.fromisoformat(r["date"]) for r in rows)
    span_end = max(date.fromisoformat(r.get("post_date") or r["date"]) for r in rows)
    listed = {str(c["id"]) for r in plan_rows for c in r.get("candidates") or []}  # 已作为某行的候选列出
    claimed_ids = {i for i, _ in claimed}
    ledger_only = []
    for tx in txs:
        td = _tx_date(tx)
        if str(tx["id"]) in claimed_ids | listed or td is None or not span_begin <= td <= span_end:
            continue
        if tx.get("type") not in ("payout", "income", "transfer"):
            continue
        ledger_only.append(_brief(tx))

    summary = {"rows": len(plan_rows)}
    for status in ("matched", "to_add", "mismatch", "ambiguous"):
        summary[status] = sum(1 for r in plan_rows if r["status"] == status)
    summary["ledger_only"] = len(ledger_only)
    book = _book_info(app, book_id)
    return {
        "format": PLAN_FORMAT,
        "version": PLAN_VERSION,
        "created_at": models.iso(models.now_cn().replace(microsecond=0)),
        "source": source,
        "book": book,
        "options": {"window": window, "tolerance": tolerance},
        "range": {"from": begin.isoformat(), "to": end.isoformat()},
        "summary": summary,
        "warnings": warnings or [],
        "rows": plan_rows,
        "ledger_only": ledger_only,
        "scanned_accounts": account_ids,
        "known_tx_ids": sorted(by_id),
    }


def _pair_transfer_sides(plan_rows: list[dict[str, Any]], ledger: Ledger, window: int) -> None:
    """账单同时包含一笔转账的两侧（例如储蓄卡转出、信用卡还款入账）且都待补记时，只建议补记前一行。"""

    def ends(entry: dict[str, Any]) -> tuple[str, str, float, date] | None:
        sug = entry.get("suggested") or {}
        spec = sug.get("transaction") or {}
        if entry["status"] != "to_add" or sug.get("action") != "add" or spec.get("type") != "transfer":
            return None
        try:
            src = str(ledger.account(str(spec["account"]))["id"])
            dst = str(ledger.account(str(spec["to_account"]))["id"])
        except (KeyError, FeideeError):
            return None
        amount = spec.get("amount", spec.get("to_amount"))
        return src, dst, round(float(amount), 2), date.fromisoformat(entry["bill"]["date"])

    seen: list[tuple[dict[str, Any], tuple[str, str, float, date]]] = []
    for entry in plan_rows:
        e = ends(entry)
        if e is None:
            continue
        twin = next(
            (
                first
                for first, f in seen
                if f[:3] == e[:3] and abs((f[3] - e[3]).days) <= window and not first.get("paired_with")
            ),
            None,
        )
        if twin is None:
            seen.append((entry, e))
            continue
        entry["suggested"] = None
        entry["paired_with"] = twin["bill"]["row"]
        entry["basis"] = f"与第 {twin['bill']['row']} 行是同一笔转账的两侧，补记第 {twin['bill']['row']} 行即可"


def _book_info(app: Any, book_id: Any) -> dict[str, Any]:
    sel = app.selected_book()
    if sel and str(sel.get("id")) == str(book_id):
        return {"id": sel["id"], "name": sel.get("name"), "kind": sel.get("kind")}
    try:
        b = next((b for b in app.books() if str(b.get("id")) == str(book_id)), None)
    except FeideeError:
        b = None
    return {"id": book_id, "name": (b or {}).get("name"), "kind": (b or {}).get("kind", "classic")}


def _near_candidates(
    row: dict[str, Any],
    txs: list[dict[str, Any]],
    acc_id: str,
    cur: str | None,
    window: int,
    tolerance: float,
    claimed: set[tuple[str, str]],
    conflicts: Conflicts | None = None,
) -> list[dict[str, Any]]:
    """有差异的候选：金额接近（或等于原币金额）且日期在窗口内，或金额相同但日期稍远。

    同时列出这些候选的科目、对方账户、备注与账单的差异，方便判断是不是同一笔。
    """
    target = abs(row["amount"])
    out = []
    for tx in txs:
        if (str(tx["id"]), acc_id) in claimed:
            continue
        side = _side(row, tx, acc_id)
        off = _offset(row, tx)
        if side is None or off is None:
            continue
        amount, tx_cur = side
        same_cur = not cur or not tx_cur or cur == _cur(tx_cur)
        diffs: dict[str, Any] = {}
        if abs(off) <= window and same_cur and not _same_money(amount, target):
            orig = row.get("original_amount")
            if orig and _same_money(amount, orig):
                diffs["amount"] = {
                    "bill": target,
                    "ledger": amount,
                    "note": f"账本金额等于原币金额 {orig} {row.get('original_currency') or ''}".strip()
                    + "，可能按原币记了账",
                }
            elif abs(amount - target) <= target * tolerance:
                diffs["amount"] = {"bill": target, "ledger": amount}
        elif window < abs(off) <= window + NEAR_EXTRA_DAYS and same_cur and _same_money(amount, target):
            diffs["date"] = {
                "bill": row["date"],
                **({"post_date": row["post_date"]} if row.get("post_date") else {}),
                "ledger": str(tx.get("time"))[:10],
                "days": off,  # 相对交易日与入账日中较近的那一天
            }
        if diffs:
            if conflicts is not None:
                diffs.update(conflicts(row, tx, acc_id))
            out.append(_brief(tx, date_offset=off, diffs=diffs))
    out.sort(key=lambda c: (abs(c["date_offset"]), c.get("time") or ""))
    return out


def base_add_spec(row: dict[str, Any], acc: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """由账单行生成补记参数（字段同 `tx add`），以及还缺的字段。"""
    d = direction(row)
    ttype = row.get("type") or ("payout" if d == "debit" else None)
    missing: list[str] = []
    when = f"{row['date']} {row['time']}" if row.get("time") else row["date"]
    spec: dict[str, Any] = {"amount": abs(row["amount"]), "time": when}
    memo = row.get("memo") or row.get("description")
    if memo:
        spec["memo"] = memo
    if ttype is None:
        missing.append("type")
    else:
        spec["type"] = ttype
    if ttype == "transfer":
        # 账单账户这一侧是已知的；对方账户缺失时只需在 decision 里补 counter_account
        spec.update(_transfer_sides(d, str(acc["id"]), row.get("counter_account")))
        if not row.get("counter_account"):
            missing.append("counter_account")
    else:
        spec["account"] = str(acc["id"])
        if ttype is not None and not row.get("category"):
            missing.append("category")
        if row.get("category"):
            spec["category"] = row["category"]
    for k in ("member", "project", "store"):
        if row.get(k):
            spec[k] = row[k]
    return spec, missing


def _transfer_sides(d: str, account_id: str, counter: str | None) -> dict[str, str]:
    """转账两侧：扣款（debit）时账单账户转出，存入（credit）时账单账户转入。"""
    if d == "debit":
        return {"account": account_id, **({"to_account": counter} if counter else {})}
    return {"to_account": account_id, **({"account": counter} if counter else {})}


def _account_currency(app: Any, query: Any) -> str | None:
    if not query:
        return None
    try:
        return _cur(app.lookup("account", str(query)).get("currency"))
    except FeideeError:
        return None  # 账户解析的问题由 build_tx 报告


def _incoming_cross_currency(app: Any, spec: dict[str, Any], bill: dict[str, Any]) -> tuple[str, str] | None:
    """补记的是转入账单侧账户（存入方向的转账）、且两侧币种不同时，返回 (转出币种, 转入币种)。

    这时账单上的金额是转入金额（to_amount），转出账户的金额（amount）账单里没有，需要另外给出。
    """
    if models.norm_type(str(spec.get("type") or "")) != "transfer" or not spec.get("account"):
        return None
    if direction({**bill, "type": "transfer"}) != "credit":
        return None
    a, b = _account_currency(app, spec.get("account")), _account_currency(app, spec.get("to_account"))
    return (a, b) if a and b and a != b else None


def _bill_side(spec: dict[str, Any], bill: dict[str, Any], incoming_cross: bool) -> tuple[Any, str]:
    """账单金额落在哪个账户、哪个字段上：(账户, "amount" 或 "to_amount")。"""
    if (
        models.norm_type(str(spec.get("type") or "")) == "transfer"
        and direction({**bill, "type": "transfer"}) == "credit"
    ):
        return spec.get("to_account"), "to_amount" if incoming_cross else "amount"
    return spec.get("account"), "amount"


def _suggest_add(app: Any, row: dict[str, Any], acc: dict[str, Any]) -> dict[str, Any]:
    spec, missing = base_add_spec(row, acc)
    sug: dict[str, Any] = {"action": "add", "transaction": spec}
    if not missing and (cross := _incoming_cross_currency(app, spec, row)):
        spec["to_amount"] = spec.pop("amount")
        missing = ["amount"]
        sug["note"] = f"跨币种转入：账单金额是转入金额（{cross[1]}），还需要转出账户的金额 amount（{cross[0]}）"
    if missing:
        sug["missing"] = missing
        return sug
    try:
        app.build_tx(spec)  # 校验科目、账户等能解析（不提交）
    except (InvalidArgument, NotFound, Ambiguous) as e:
        sug["missing"] = ["valid_transaction"]
        sug["error"] = e.to_dict()
    return sug


# ================= 应用计划 =================


def load_plan(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    try:
        plan = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise NotFound(f"找不到计划文件 {p}") from None
    except (OSError, ValueError) as e:
        raise InvalidArgument(f"无法读取计划文件 {p}: {e}") from None
    if not isinstance(plan, dict) or plan.get("format") != PLAN_FORMAT or not isinstance(plan.get("rows"), list):
        raise InvalidArgument(f"{p} 不是 `feidee-cli reconcile plan` 生成的计划")
    if plan.get("version") != PLAN_VERSION:
        raise InvalidArgument(f"计划版本 {plan.get('version')} 不受支持，请重新生成计划")
    regen = "重新运行 `feidee-cli reconcile plan` 生成计划"
    if not isinstance(plan.get("book"), dict) or plan["book"].get("id") in (None, ""):
        raise InvalidArgument(f"计划文件 {p} 缺少账本信息", hint=regen)
    rng = plan.get("range")
    try:
        date.fromisoformat(rng["from"]), date.fromisoformat(rng["to"])
    except (TypeError, KeyError, ValueError):
        raise InvalidArgument(f"计划文件 {p} 的日期范围无效", hint=regen) from None
    for field in ("known_tx_ids", "scanned_accounts"):
        if not isinstance(plan.get(field), list) or not all(isinstance(i, (str, int)) for i in plan[field]):
            raise InvalidArgument(f"计划文件 {p} 的 {field} 无效", hint=regen)
    seen_keys: set[str] = set()
    seen_rows: set[int] = set()
    for i, entry in enumerate(plan["rows"], start=1):
        bill = entry.get("bill") if isinstance(entry, dict) else None
        try:
            date.fromisoformat(bill["date"])
            valid_bill = (
                isinstance(bill["row"], int)
                and isinstance(bill["amount"], (int, float))
                and not isinstance(bill["amount"], bool)
                and bill["amount"] != 0
            )
        except (TypeError, KeyError, ValueError):
            valid_bill = False
        if not isinstance(entry, dict):
            raise InvalidArgument(f"计划文件 {p} 的第 {i} 条记录格式不正确", hint=regen)
        match, result = entry.get("match"), entry.get("result")
        cands = entry.get("candidates") or []
        ok = (
            valid_bill
            and isinstance(entry.get("key"), str)
            and isinstance(entry.get("account"), dict)
            and entry["account"].get("id") is not None
            and entry.get("status") in ("matched", "to_add", "mismatch", "ambiguous")
            and (match is None or isinstance(match, dict))
            and (entry["status"] != "matched" or (isinstance(match, dict) and "id" in match))
            and (result is None or isinstance(result, dict))
            and bill.get("type") in (None, "payout", "income", "transfer")
            and _valid_suggestion(entry.get("suggested"))
            and _memo_targets_own_match(entry)
            and isinstance(cands, list)
            and all(isinstance(c, dict) and c.get("id") is not None for c in cands)
            and all(_valid_time(c.get("time")) for c in [*cands, match or {}])
        )
        if not ok:
            raise InvalidArgument(f"计划文件 {p} 的第 {i} 条记录格式不正确", hint=regen)
        if entry["key"] in seen_keys or bill["row"] in seen_rows:
            # 重复的行会各自提交一次补记，也会绕过「一笔流水只对应一行」的检查
            raise InvalidArgument(f"计划文件 {p} 的第 {i} 条记录与其他行重复", hint=regen)
        seen_keys.add(entry["key"])
        seen_rows.add(bill["row"])
    return plan


def _valid_suggestion(sug: Any) -> bool:
    if sug is None:
        return True
    if not isinstance(sug, dict):
        return False
    if sug.get("action") == "add":
        return isinstance(sug.get("transaction"), dict)
    return sug.get("action") == "append_memo" and sug.get("tx_id") is not None


def _valid_time(t: Any) -> bool:
    if t in (None, ""):
        return True
    try:
        date.fromisoformat(str(t)[:10])
        return True
    except ValueError:
        return False


def _memo_targets_own_match(entry: dict[str, Any]) -> bool:
    """补备注的建议只能指向这一行自己匹配到的流水。"""
    sug = entry.get("suggested")
    if not isinstance(sug, dict) or sug.get("action") != "append_memo":
        return True
    return entry.get("status") == "matched" and str(sug.get("tx_id")) == str((entry.get("match") or {}).get("id"))


def save_plan(path: str | Path, plan: dict[str, Any]) -> None:
    """原子写入：先写临时文件再替换，中途出错不会留下半个计划文件。"""
    p = Path(path)
    data = json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    tmp: str | None = None
    try:
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, p)
    except BaseException as e:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        if isinstance(e, OSError):
            raise FeideeError(
                f"写入计划文件 {p} 失败: {e.strerror or e}",
                hint="检查计划文件所在目录是否存在、可写，以及磁盘空间",
                path=str(p),
            ) from e
        raise


def _done(entry: dict[str, Any]) -> bool:
    return (entry.get("result") or {}).get("status") in DONE_STATUSES


def _candidate_ids(entry: dict[str, Any]) -> set[str]:
    ids = {str(c["id"]) for c in entry.get("candidates") or []}
    if entry.get("match"):
        ids.add(str(entry["match"]["id"]))
    return ids


def resolve_action(entry: dict[str, Any], accept: set[str]) -> dict[str, Any] | None:
    """这一行要执行的操作：逐行 decision 优先，其次是 --accept 接受的建议；都没有时返回 None（不处理）。"""
    sug = entry.get("suggested")
    d = entry.get("decision")
    where = f"第 {entry['bill']['row']} 行"
    if d is None or d == "":
        if sug and not sug.get("missing"):
            kind = {"add": "add", "append_memo": "memo"}[sug["action"]]
            if kind in accept:
                return dict(sug)
        return None
    if d == "skip":
        return {"action": "skip"}
    if d == "accept":
        if not sug:
            raise InvalidArgument(f"{where}没有建议的操作，不能 accept", hint="改用 add / match / update / skip")
        if sug.get("missing"):
            raise InvalidArgument(
                f"{where}的建议还缺 {', '.join(sug['missing'])}",
                hint='在 decision 里用 {"add": {...}} 补齐，例如 {"add": {"category": "餐饮"}}',
            )
        return dict(sug)
    if not isinstance(d, dict):
        raise InvalidArgument(f"{where}的 decision 无效: {d!r}", hint="可选 accept / skip / {add|match|update: ...}")
    ops = {"add", "match", "update"} & set(d)
    if len(ops) != 1:
        raise InvalidArgument(
            f"{where}的 decision 必须且只能包含一个操作（add / match / update）",
            hint='例如 {"add": {...}}、{"match": "流水ID"} 或 {"update": "流水ID", "fields": [...]}',
        )
    if "add" in d:
        overrides = d["add"] or {}
        if not isinstance(overrides, dict) or set(overrides) - ADD_OVERRIDES:
            raise InvalidArgument(f"{where}的 add 覆盖字段无效", hint=f"可用字段: {', '.join(sorted(ADD_OVERRIDES))}")
        base = dict(sug["transaction"]) if sug and sug.get("action") == "add" else None
        if base is None:
            base, _ = base_add_spec(entry["bill"], entry["account"])
        overrides = dict(overrides)
        counter = overrides.pop("counter_account", None)
        spec = {**base, **overrides}
        if counter:
            if not spec.get("type") or models.norm_type(str(spec["type"])) != "transfer":
                raise InvalidArgument(f"{where}的 counter_account 只用于转账", hint='同时给出 "type": "transfer"')
            # 对方账户按方向放到转出或转入一侧，账单账户留在另一侧；显式给出的 account / to_account 优先
            d = direction({**entry["bill"], "type": "transfer"})
            sides = _transfer_sides(d, str(entry["account"]["id"]), str(counter))
            spec.update({k: v for k, v in sides.items() if k not in overrides})
        return {
            "action": "add",
            "transaction": spec,
            "overrides": sorted(overrides) + (["counter_account"] if counter else []),
        }
    if "match" in d or "update" in d:
        op = "match" if "match" in d else "update"
        tx_id = str(d[op])
        if tx_id not in _candidate_ids(entry):
            raise InvalidArgument(f"{where}的流水 {tx_id} 不在候选里", hint="只能选择计划中列出的候选流水")
        if op == "match":
            return {"action": "match", "tx_id": tx_id, "append_memo": bool(d.get("append_memo"))}
        fields = d.get("fields")
        if (
            not isinstance(fields, list)
            or not fields
            or not all(isinstance(f, str) for f in fields)
            or set(fields) - set(UPDATE_FIELDS)
        ):
            raise InvalidArgument(
                f"{where}的 update 需要明确的 fields", hint='从 amount / time / memo 中选，例如 ["amount"]'
            )
        return {"action": "update", "tx_id": tx_id, "fields": fields}
    raise InvalidArgument(f"{where}的 decision 无效: {d!r}", hint="可选 accept / skip / {add|match|update: ...}")


def _candidate(entry: dict[str, Any], tx_id: str) -> dict[str, Any] | None:
    if entry.get("match") and str(entry["match"]["id"]) == tx_id:
        return entry["match"]
    return next((c for c in entry.get("candidates") or [] if str(c["id"]) == tx_id), None)


def apply_plan(
    app: Any,
    plan: dict[str, Any],
    path: str | Path,
    *,
    accept: set[str],
    dry_run: bool = False,
) -> dict[str, Any]:
    rows = plan["rows"]
    done_before = sum(1 for e in rows if _done(e))
    actions: list[tuple[dict[str, Any], dict[str, Any]]] = []
    errors: list[dict[str, Any]] = []
    for entry in rows:
        if _done(entry):
            continue
        try:
            action = resolve_action(entry, accept)
        except InvalidArgument as e:
            errors.append({"row": entry["bill"]["row"], **e.to_dict()})
            continue
        if action:
            actions.append((entry, action))
    if errors:
        raise InvalidArgument(f"{len(errors)} 行的处理方式无效，未做任何修改", errors=errors)

    # 同一笔流水不能对应两行（已匹配的行、已处理的行、本次要 match / update / 补备注的行）
    # 以 (流水 ID, 账户 ID) 为单位：一笔转账的两侧可以分别对应不同账户的一行
    owner: dict[tuple[str, str], int] = {}
    for entry in rows:
        tx_id = None
        res = entry.get("result") or {}
        if res.get("status") in DONE_STATUSES and res.get("tx_id"):
            tx_id = str(res["tx_id"])
        elif entry["status"] == "matched" and not (
            isinstance(entry.get("decision"), dict) and "add" in entry["decision"]
        ):
            # 已匹配的流水归这一行（skip 也一样）；只有明确判定这一行是另一笔新消费（add）时才释放
            tx_id = str(entry["match"]["id"])
        if tx_id:
            owner.setdefault((tx_id, str(entry["account"]["id"])), entry["bill"]["row"])
    for entry, action in actions:
        tx_id = action.get("tx_id")
        if tx_id and action["action"] in ("match", "update", "append_memo"):
            slot = (str(tx_id), str(entry["account"]["id"]))
            prev = owner.get(slot)
            if prev is not None and prev != entry["bill"]["row"]:
                errors.append(
                    {
                        "row": entry["bill"]["row"],
                        "code": "INVALID_ARGUMENT",
                        "message": f"流水 {tx_id} 已对应到第 {prev} 行",
                    }
                )
            owner[slot] = entry["bill"]["row"]
    if errors:
        raise InvalidArgument(f"{len(errors)} 行与其他行冲突，未做任何修改", errors=errors)

    # 补记的参数先全部校验（解析科目、账户等），任何一行有误都不提交
    built: dict[str, tuple[str, Any, dict[str, Any]]] = {}
    for entry, action in actions:
        if action["action"] == "add":
            spec = action["transaction"]
            overrides = action.get("overrides", ())
            cross = _incoming_cross_currency(app, spec, entry["bill"])
            # 账单金额记在实际写入的账单侧账户上：它的币种与账单币种不同时，必须显式给出换算后的金额
            side_acc, field = _bill_side(spec, entry["bill"], cross is not None)
            bill_cur = _cur(entry["bill"].get("currency")) or _cur(entry["account"].get("currency"))
            side_cur = _account_currency(app, side_acc)
            if bill_cur and side_cur and bill_cur != side_cur and field not in overrides:
                errors.append(
                    {
                        "row": entry["bill"]["row"],
                        "code": "INVALID_ARGUMENT",
                        "message": f"账单币种 {bill_cur} 与写入账户的币种 {side_cur} 不同，补记需要给出 {side_cur} 金额",
                        "hint": f'decision 里写 {{"add": {{"{field}": {side_cur} 金额, ...}}}}',
                    }
                )
                continue
            if cross and "amount" not in action.get("overrides", ()):
                errors.append(
                    {
                        "row": entry["bill"]["row"],
                        "code": "INVALID_ARGUMENT",
                        "message": f"跨币种转入：账单金额是转入金额（{cross[1]}），需要给出转出账户的金额（{cross[0]}）",
                        "hint": 'decision 里写 {"add": {"amount": 转出金额}}',
                    }
                )
                continue
            if cross:
                spec.setdefault("to_amount", abs(entry["bill"]["amount"]))
            if cross and "amount" not in spec:
                errors.append(
                    {
                        "row": entry["bill"]["row"],
                        "code": "INVALID_ARGUMENT",
                        "message": f"跨币种转入还缺转出账户的金额（{cross[0]}）",
                        "hint": 'decision 里写 {"add": {"amount": 转出金额}}',
                    }
                )
                continue
            try:
                built[entry["key"]] = app.build_tx(spec)
            except (InvalidArgument, NotFound, Ambiguous) as e:
                errors.append({"row": entry["bill"]["row"], **e.to_dict()})
    if errors:
        raise InvalidArgument(f"{len(errors)} 行补记参数无效，未做任何修改", errors=errors)

    pending = [
        {"row": e["bill"]["row"], "key": e["key"], "status": e["status"]}
        for e in rows
        if not _done(e) and e["status"] != "matched" and not any(e is a for a, _ in actions)
    ]
    conflicts = Conflicts(app)
    window = int((plan.get("options") or {}).get("window", 3))
    if dry_run:
        described = []
        for entry, action in actions:
            out = _describe(entry, action, built.get(entry["key"]))
            if action["action"] == "append_memo":
                try:
                    _, diffs = _recheck_memo(app, conflicts, entry, action, window)
                except FeideeError as e:  # 例如网络出错：预览里标出这一行，其余照常预览
                    out.update(status="error", error=e.to_dict())
                else:
                    if diffs:
                        out.update(status=NEEDS_REVIEW, diffs=diffs)
            described.append(out)
        return {
            "dry_run": True,
            "actions": described,
            "already_done": done_before,
            "undecided": pending,
        }

    # 补记要写入的账户里现有的流水：用来认领上次已提交、但没来得及记下结果的补记
    known = {str(i) for i in plan.get("known_tx_ids") or []}
    scanned = {str(i) for i in plan.get("scanned_accounts") or []}
    snapshot: list[dict[str, Any]] = []
    add_targets = {e["key"]: _targets(built[e["key"]][2]) for e, a in actions if a["action"] == "add"}
    if add_targets:
        rng = plan["range"]
        # 覆盖计划范围和每笔补记实际的日期（decision 可能改了 time）；不延伸到今天，以免对旧账单扫描大量流水
        days = [date.fromisoformat(rng["from"]), date.fromisoformat(rng["to"])]
        for key in add_targets:
            try:
                days.append(date.fromisoformat(str(built[key][2].get("time") or "")[:10]))
            except ValueError:
                pass
        all_targets = sorted(set().union(*add_targets.values()))
        snapshot = Ledger(app).transactions(all_targets, min(days), max(days))
    claimed = {tx_id for tx_id, _ in owner}

    results = []
    for entry, action in actions:
        row_no = entry["bill"]["row"]
        if action["action"] == "skip":
            results.append({"row": row_no, "key": entry["key"], "action": "skip", "status": "skipped"})
            continue
        fresh: list[dict[str, Any]] = []
        trace: dict[str, Any] = {}
        if action["action"] == "add":
            fresh, trace = _fresh_for(entry, add_targets[entry["key"]], snapshot, known, scanned, plan["range"])
        entry["result"] = {"status": "pending", "action": action["action"], "at": _now(), **trace}
        save_plan(path, plan)
        try:
            result = _execute(app, entry, action, built.get(entry["key"]), fresh, claimed, conflicts, window)
        except FeideeError as e:
            entry["result"] = {
                "status": "failed",
                "action": action["action"],
                "at": _now(),
                "error": e.to_dict(),
                **trace,
            }
            save_plan(path, plan)
            raise type(e)(
                f"第 {row_no} 行处理失败: {e.message}",
                hint="之前的行已处理并记录在计划文件中；修正后重新运行 apply 会从这一行继续",
                plan=str(path),
                applied=results,
            ) from e
        entry["result"] = {**result, "action": action["action"], "at": _now()}
        save_plan(path, plan)
        if result.get("tx_id"):
            claimed.add(str(result["tx_id"]))
        results.append({"row": row_no, "key": entry["key"], "action": action["action"], **result})

    counts: dict[str, int] = defaultdict(int)
    for r in results:
        counts[r["status"]] += 1
    return {
        "plan": str(path),
        "applied": sum(v for k, v in counts.items() if k not in ("skipped", NEEDS_REVIEW)),
        "counts": dict(counts),
        "results": results,
        "already_done": done_before,
        "undecided": pending,
    }


def _targets(preview: dict[str, Any]) -> set[str]:
    return {r for r in (_ref_id(preview.get("account")), _ref_id(preview.get("to_account"))) if r}


def _touches(tx: dict[str, Any], accounts: set[str]) -> bool:
    return _ref_id(tx.get("account")) in accounts or _ref_id(tx.get("to_account")) in accounts


def _fresh_for(
    entry: dict[str, Any],
    targets: set[str],
    snapshot: list[dict[str, Any]],
    known: set[str],
    scanned: set[str],
    plan_range: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """这一行补记可以认领的「新出现」流水，以及要记在结果里、供下次重试使用的基准。

    - 上次尝试过（结果里有 seen）：上次提交前这些账户里已有的流水都不算新的；
    - 首次尝试、写入的账户都在计划扫描过的范围内：计划日期范围内、生成计划时没有的流水算新的
      （范围之外的流水计划没有记录，无从判断）；
    - 首次尝试、写入计划没扫描过的账户（例如 decision 改了账户）：无从判断哪些是新的，不认领。
    """
    prev = entry.get("result") or {}
    in_targets = [t for t in snapshot if _touches(t, targets)]
    if prev.get("seen") is not None and targets <= set(prev.get("seen_accounts") or []):
        baseline = {str(i) for i in prev["seen"]}
        fresh = [t for t in in_targets if str(t["id"]) not in baseline]
        trace = {"seen": prev["seen"], "seen_accounts": prev["seen_accounts"]}
    else:
        lo, hi = plan_range["from"], plan_range["to"]
        fresh = (
            [t for t in in_targets if str(t["id"]) not in known and lo <= str(t.get("time"))[:10] <= hi]
            if targets <= scanned
            else []
        )
        trace = {"seen": sorted(str(t["id"]) for t in in_targets), "seen_accounts": sorted(targets)}
    return fresh, trace


def _now() -> str:
    return models.iso(models.now_cn().replace(microsecond=0))


def _describe(entry: dict[str, Any], action: dict[str, Any], built: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "row": entry["bill"]["row"],
        "key": entry["key"],
        "action": action["action"],
        "status": "planned",
    }
    if action["action"] == "add" and built:
        out["transaction"] = built[2]
    for k in ("tx_id", "text", "memo", "fields", "append_memo"):
        if k in action:
            out[k] = action[k]
    return out


def _matches_spec(tx: dict[str, Any], preview: dict[str, Any]) -> bool:
    """新出现的流水与这次要补记的完全相同（类型、账户、金额、日期、科目、备注）。

    比较得足够严格，避免把用户在生成计划后手动记的另一笔同日同额流水误当成上次已提交的补记。
    """
    if tx.get("type") != preview.get("type") or not _same_money(models.money(tx.get("amount")), preview["amount"]):
        return False
    if str(tx.get("time"))[:10] != str(preview.get("time"))[:10]:
        return False
    if _ref_id(tx.get("account")) != _ref_id(preview.get("account")):
        return False
    if preview.get("type") == "transfer":
        if _ref_id(tx.get("to_account")) != _ref_id(preview.get("to_account")):
            return False
    elif _ref_id(tx.get("category")) != _ref_id(preview.get("category")):
        return False
    return (tx.get("memo") or "").strip() == (preview.get("memo") or "").strip()


def _amount_changes(bill: dict[str, Any], tx: dict[str, Any], target: float) -> dict[str, Any]:
    """把账单账户那一侧的金额改成 target。

    普通收支和同币种转账直接改金额（两侧一起变）。跨币种转账：账单账户是转入方时只改转入金额；
    是转出方时改转出金额并保留原来的转入金额（否则会按实时汇率重算另一侧）。
    """
    cross = tx.get("to_amount") or tx.get("currency_amount")
    if tx.get("type") != "transfer" or not cross:
        return {"amount": target}
    if tx.get("currency_amount") and not tx.get("to_amount"):
        raise InvalidArgument(
            "经典账本的跨币种转账不支持修改金额，请在随手记里手动修改",
            hint='把这一行的 decision 改成 "skip" 或 {"match": ...}',
        )
    if direction(bill) == "credit":
        return {"to_amount": target}
    return {"amount": target, "to_amount": tx["to_amount"]}


def _find_tx(app: Any, tx_id: str, days: list[str]) -> dict[str, Any]:
    last: FeideeError | None = None
    for d in dict.fromkeys(x for x in days if x):
        try:
            return app.get_tx(tx_id, on=date.fromisoformat(d[:10]))
        except NotFound as e:
            last = e
    raise last or NotFound(f"找不到流水 {tx_id}")


def _recheck_memo(
    app: Any, conflicts: Conflicts, entry: dict[str, Any], action: dict[str, Any], window: int
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """补备注前读出流水的当前状态，重新检查它是否仍与账单相符。

    计划生成之后流水可能被改过，旧版本生成的计划也没有做过科目、备注的检查。检查生成计划时的匹配条件
    （账户与收支类型、结算金额、币种、日期窗口），以及科目、对方账户、备注。返回 (流水, 差异)；
    在计划里的日期上找不到这笔流水（已删除或改了日期）时返回 (None, 差异)。
    """
    tx_id = str(action["tx_id"])
    cand = _candidate(entry, tx_id) or {}
    bill, acc_id = entry["bill"], str(entry["account"]["id"])
    try:
        tx = _find_tx(app, tx_id, [str(cand.get("time") or ""), bill["date"]])
    except NotFound:
        return None, {"missing": {"note": f"在计划里的日期上找不到流水 {tx_id}，可能已被删除或改了日期"}}
    diffs: dict[str, Any] = {}
    side = _side(bill, tx, acc_id)
    if side is None:
        diffs["side"] = {"note": "流水的账户或收支类型已和账单对不上"}
    else:
        amount, tx_cur = side
        target = abs(bill["amount"])
        if not _same_money(amount, target):
            diffs["amount"] = {"bill": target, "ledger": amount}
        cur = _cur(bill.get("currency")) or _cur(entry["account"].get("currency"))
        if cur and tx_cur and cur != _cur(tx_cur):
            diffs["currency"] = {"bill": cur, "ledger": _cur(tx_cur)}
    off = _offset(bill, tx)
    if off is None or abs(off) > window:
        diffs["date"] = {"bill": bill["date"], "ledger": str(tx.get("time"))[:10], "days": off}
    return tx, {**diffs, **conflicts(bill, tx, acc_id)}


def _execute(
    app: Any,
    entry: dict[str, Any],
    action: dict[str, Any],
    built: tuple[str, Any, dict[str, Any]] | None,
    fresh: list[dict[str, Any]],
    claimed: set[str],
    conflicts: Conflicts,
    window: int,
) -> dict[str, Any]:
    bill = entry["bill"]
    kind = action["action"]
    if kind == "add":
        assert built is not None
        ttype, payload, preview = built
        existing = next((t for t in fresh if str(t["id"]) not in claimed and _matches_spec(t, preview)), None)
        if existing:
            return {"status": "already_present", "tx_id": existing["id"]}
        r = app.submit_tx(ttype, payload, preview)
        return {"status": "added", "tx_id": r["id"]}

    tx_id = str(action["tx_id"])
    cand = _candidate(entry, tx_id) or {}
    if kind == "match" and not action.get("append_memo"):
        return {"status": "matched", "tx_id": cand.get("id", tx_id)}
    if kind == "append_memo":
        # 接受的是计划里的建议：写入前复核。用户逐行写的 match / update 是明确的决定，照做
        found, diffs = _recheck_memo(app, conflicts, entry, action, window)
        if found is None or diffs:
            message = (
                diffs["missing"]["note"] + "，没有补备注"
                if found is None
                else "流水的"
                + "、".join(REVIEW_LABELS[f] for f in REVIEW_LABELS if f in diffs)
                + "与账单不同，没有补备注"
            )
            return {
                "status": NEEDS_REVIEW,
                "tx_id": tx_id,
                "diffs": diffs,
                "message": message,
                "hint": '确认是同一笔后在 decision 里写 {"match": "<流水ID>", "append_memo": true}',
            }
        tx = found
    else:
        tx = _find_tx(app, tx_id, [str(cand.get("time") or ""), bill["date"]])
    if kind in ("append_memo", "match"):
        memo = new_memo(tx.get("memo"), bill.get("description"))
        if memo is None:
            return {"status": "memo_unchanged" if kind == "append_memo" else "matched", "tx_id": tx["id"]}
        app.update_tx(tx["id"], {"memo": memo}, on=_tx_date(tx))
        return {"status": "memo_appended" if kind == "append_memo" else "matched", "tx_id": tx["id"], "memo": memo}

    # update：把流水改成账单上的金额 / 日期（保留原来的时分），可同时补备注
    changes: dict[str, Any] = {}
    target = abs(bill["amount"])
    side = _side(bill, tx, str(entry["account"]["id"]))
    current = side[0] if side else models.money(tx.get("amount"))
    if "amount" in action["fields"] and not _same_money(current, target):
        changes.update(_amount_changes(bill, tx, target))
    if "time" in action["fields"] and str(tx.get("time"))[:10] != bill["date"]:
        hhmm = str(tx.get("time"))[11:16] or "12:00"
        changes["time"] = f"{bill['date']} {hhmm}"
    if "memo" in action["fields"]:
        memo = new_memo(tx.get("memo"), bill.get("description"))
        if memo is not None:
            changes["memo"] = memo
    if changes:
        app.update_tx(tx["id"], changes, on=_tx_date(tx))
    return {"status": "updated", "tx_id": tx["id"], "changes": changes}
