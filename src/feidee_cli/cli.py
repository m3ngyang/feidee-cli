"""feidee-cli 命令行入口。

约定（面向 Agent）：
- 成功：结果以 JSON 写到 stdout，退出码 0；
- 失败：``{"error": {"code", "message", "hint", "details"}}`` 写到 stderr，退出码见 errors.py；
- 写操作都支持 --dry-run，删除必须带 --yes。
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

import click

from . import __version__, models, output
from . import skill as skill_mod
from .app import App, date_range, parse_kv
from .errors import Ambiguous, FeideeError, InvalidArgument, NotFound

CTX = {"help_option_names": ["-h", "--help"], "max_content_width": 100}


class State:
    def __init__(self, book: str | None, fmt: str):
        self.book = book
        self.fmt = fmt
        self._app: App | None = None

    @property
    def app(self) -> App:
        if self._app is None:
            self._app = App(book=self.book)
        return self._app


pass_state = click.make_pass_decorator(State)


def show(state: State, data: Any, table: tuple[list[dict[str, Any]], list[tuple[str, str]]] | None = None) -> None:
    if state.fmt == "table" and table is not None:
        output.emit_table(*table)
    else:
        output.emit_json(data)


@click.group(context_settings=CTX)
@click.option("--book", "-b", envvar="FEIDEE_BOOK", help="账本名称或 ID（默认用 `feidee-cli books use` 设置的账本）")
@click.option(
    "--output", "-o", "fmt", type=click.Choice(["json", "table"]), default="json", show_default=True, help="输出格式"
)
@click.option("--verbose", "-v", is_flag=True, help="打印 HTTP 调试日志到 stderr")
@click.version_option(__version__, prog_name="feidee-cli")
@click.pass_context
def cli(ctx: click.Context, book: str | None, fmt: str, verbose: bool) -> None:
    """随手记 (sui.com) 命令行工具。默认输出 JSON，适合 AI Agent 调用。

    \b
    快速开始:
      feidee-cli auth login                 # 用随手记 App 扫码登录
      feidee-cli books list                 # 查看账本
      feidee-cli categories --type payout   # 查看支出科目
      feidee-cli tx add payout 25 -c 早餐 -a 微信钱包 -m "豆浆油条"
      feidee-cli tx list --month this -o table
    """
    if verbose:
        logging.basicConfig(level=logging.DEBUG, stream=sys.stderr, format="%(name)s: %(message)s")
        # urllib3 会把完整 URL（含登录参数）打到 DEBUG 日志里；我们自己的日志已脱敏
        logging.getLogger("urllib3").setLevel(logging.WARNING)
    ctx.obj = State(book, fmt)
    if ctx.invoked_subcommand != "skill":
        _refresh_skill()


def _refresh_skill() -> None:
    """CLI 升级后第一次运行：自动更新 feidee-cli 装的、未被改动的 Agent Skill（每个版本只检查一次）。

    刷新本身和事件输出都不能影响接下来的正常命令，所以整体包在 try/except 里。
    """
    try:
        result = skill_mod.auto_refresh()
        if result["updated"]:
            output.event("skill_updated", version=__version__, paths=result["updated"])
        if result["modified"]:
            output.event(
                "warning",
                message="这些位置的 feidee-cli skill 被本地修改过，未自动更新到新版本；"
                "`feidee-cli skill status` 查看，`feidee-cli skill install --force` 覆盖"
                "（装在项目或自定义目录的，加上安装时的 --project / --dir）",
                paths=result["modified"],
            )
        if result.get("failed"):
            output.event(
                "warning",
                message="这些位置的 feidee-cli skill 自动更新失败（读写出错）；检查权限后运行 `feidee-cli skill install` 重试"
                "（装在项目或自定义目录的，加上安装时的 --project / --dir）",
                paths=result["failed"],
            )
    except Exception as e:  # 自动更新或输出失败都不能影响正常命令
        logging.getLogger("feidee").debug("skill auto refresh failed: %s", e)


# ======================= auth =======================


@cli.group(context_settings=CTX)
def auth() -> None:
    """登录、登录状态、退出。"""


@auth.command("login", context_settings=CTX)
@click.option(
    "--method",
    type=click.Choice(["qr", "password"]),
    default="qr",
    show_default=True,
    help="qr: 随手记 App 扫码（推荐）；password: 账号密码（读取 FEIDEE_USERNAME / FEIDEE_PASSWORD 或交互输入）",
)
@click.option(
    "--qr-file",
    type=click.Path(dir_okay=False, path_type=Path),
    help="二维码图片保存路径（.png/.svg），默认保存在配置目录",
)
@click.option("--open/--no-open", "open_image", default=False, help="用系统看图程序打开二维码图片")
@click.option(
    "--ascii/--no-ascii", "ascii_qr", default=None, help="在终端 (stderr) 打印字符二维码，默认仅在终端交互时打印"
)
@click.option("--timeout", default=180, show_default=True, help="等待扫码的秒数")
@pass_state
def auth_login(
    state: State, method: str, qr_file: Path | None, open_image: bool, ascii_qr: bool | None, timeout: int
) -> None:
    """登录随手记，会话保存在 ~/.config/feidee-cli/session.json。"""
    import os

    app = state.app
    if method == "password":
        email = os.environ.get("FEIDEE_USERNAME") or click.prompt("随手记账号", err=True)
        password = os.environ.get("FEIDEE_PASSWORD") or click.prompt("密码", hide_input=True, err=True)
        app.client.password_login(email.strip(), password)
    else:
        if ascii_qr is None:
            ascii_qr = sys.stderr.isatty()
        target = qr_file or (app.store.root / "login-qr.png")

        def on_qr(qr: dict[str, Any]) -> None:
            path = _write_qr(qr["content"], target)
            output.event(
                "qr",
                file=str(path),
                content=qr["content"],
                expires_in=qr["valid_seconds"],
                message="请用随手记 App 扫描二维码并确认登录",
            )
            if ascii_qr:
                _print_ascii_qr(qr["content"])
            if open_image:
                click.launch(str(path))

        try:
            app.client.qr_login(on_qr, lambda s: output.event("qr_state", state=s), timeout=timeout)
        finally:
            if qr_file is None:  # 默认位置的二维码用完即删
                for p in (target, target.with_suffix(".svg")):
                    p.unlink(missing_ok=True)
    app.store.clear_cache()
    books = app.books(refresh=True)
    output.emit_json({"logged_in": True, "books": books})


def _write_qr(content: str, path: Path) -> Path:
    import qrcode

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.suffix.lower() == ".svg":
        import qrcode.image.svg

        qrcode.make(content, image_factory=qrcode.image.svg.SvgPathImage, box_size=10).save(str(path))
        return path
    try:
        img = qrcode.make(content, box_size=8, border=3)
        img.save(str(path))
    except ImportError:  # 没装 Pillow 时退回 SVG
        import qrcode.image.svg

        path = path.with_suffix(".svg")
        qrcode.make(content, image_factory=qrcode.image.svg.SvgPathImage, box_size=10).save(str(path))
    return path


def render_terminal_qr(content: str, color: bool) -> str:
    """用半块字符画二维码：每个字符表示上下两个模块，比较紧凑。亮模块画实心，暗模块留空。

    color=True：每行用 ANSI 颜色固定为白色前景、黑色背景，与终端主题无关，
    深色、浅色背景下都是正确的黑白极性，手机可以直接扫。
    color=False：纯字符，没有颜色控制，适合深色背景（浅色背景下会黑白颠倒）。
    只依赖 qrcode 的 get_matrix()，兼容 qrcode>=7.4。
    """
    import qrcode

    qr = qrcode.QRCode(border=2)
    qr.add_data(content)
    qr.make(fit=True)
    m = [list(row) for row in qr.get_matrix()]  # True = 暗模块，含四周静区
    if len(m) % 2:
        m.append([False] * len(m[0]))  # 补一行亮模块凑成偶数行
    glyph = {(False, False): "\u2588", (True, False): "\u2584", (False, True): "\u2580", (True, True): " "}
    start, end = ("\x1b[38;5;255m\x1b[48;5;232m", "\x1b[0m") if color else ("", "")
    lines = [
        start + "".join(glyph[(top, bottom)] for top, bottom in zip(m[y], m[y + 1])) + end for y in range(0, len(m), 2)
    ]
    return "\n".join(lines) + "\n"


def _print_ascii_qr(content: str) -> None:
    import os

    # 交互式终端默认用固定颜色；遵循 NO_COLOR 约定（https://no-color.org）
    color = sys.stderr.isatty() and not os.environ.get("NO_COLOR")
    sys.stderr.write(render_terminal_qr(content, color))
    sys.stderr.flush()


@auth.command("status", context_settings=CTX)
@pass_state
def auth_status(state: State) -> None:
    """检查登录是否有效（会访问一次服务器）。"""
    from .errors import AuthRequired

    app = state.app
    sess = app.store.load_session()
    try:
        books = app.books(refresh=True)
    except AuthRequired as e:
        output.emit_json({"logged_in": False, "reason": e.message, "hint": e.hint})
        return
    cfg = app.store.load_config()
    output.emit_json(
        {
            "logged_in": True,
            "logged_in_at": sess.get("logged_in_at"),
            "default_book": {"id": cfg.get("book_id"), "name": cfg.get("book_name")} if cfg.get("book_id") else None,
            "books": books,
        }
    )


@auth.command("logout", context_settings=CTX)
@pass_state
def auth_logout(state: State) -> None:
    """删除本地会话和缓存（不影响 App 和网页端登录）。"""
    state.app.store.clear_session()
    output.emit_json({"logged_in": False})


@auth.command("import-cookies", context_settings=CTX)
@click.argument("cookie", required=False)
@pass_state
def auth_import_cookies(state: State, cookie: str | None) -> None:
    """从浏览器复制的 Cookie 头导入会话（扫码登录不可用时的备选）。COOKIE 省略时从 stdin 读取。"""
    raw = cookie if cookie is not None else sys.stdin.read()
    raw = raw.strip()
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()
    if not raw:
        raise InvalidArgument("Cookie 为空")
    n = state.app.client.import_cookies(raw)
    output.emit_json({"imported": n})


# ======================= books =======================


@cli.group(context_settings=CTX)
def books() -> None:
    """账本列表与切换。"""


@books.command("list", context_settings=CTX)
@click.option("--refresh", is_flag=True, help="忽略缓存")
@pass_state
def books_list(state: State, refresh: bool) -> None:
    """列出所有账本：kind=classic 为经典账本，kind=cloud 为神象云账本。"""
    data = state.app.books(refresh=refresh)
    cfg = state.app.store.load_config()
    for b in data:
        b["default"] = str(b["id"]) == str(cfg.get("book_id"))
    rows = [dict(b, kind_name="神象云" if b.get("kind") == "cloud" else "经典") for b in data]
    show(
        state,
        data,
        (rows, [("id", "ID"), ("name", "账本"), ("kind_name", "类型"), ("currency", "币种"), ("default", "默认")]),
    )


@books.command("use", context_settings=CTX)
@click.argument("book")
@pass_state
def books_use(state: State, book: str) -> None:
    """设置默认账本（名称或 ID），之后的命令都在该账本上操作。"""
    output.emit_json({"default_book": state.app.use_book(book)})


# ======================= 基础数据 =======================


@cli.command("meta", context_settings=CTX)
@click.option("--refresh", is_flag=True, help="忽略缓存重新拉取")
@pass_state
def meta_cmd(state: State, refresh: bool) -> None:
    """当前账本的全部基础数据：科目、账户、成员、项目、商家。"""
    app = state.app
    m = app.meta(refresh=refresh)
    book = app.selected_book()
    output.emit_json({"book_id": app.ensure_book(), "book_kind": (book or {}).get("kind", "classic"), **m})


@cli.command("categories", context_settings=CTX)
@click.option("--type", "ctype", type=click.Choice(["payout", "income"]), help="只看支出或收入科目")
@click.option("--tree", is_flag=True, help="按 一级 → 二级 的树形输出")
@click.option("--refresh", is_flag=True)
@pass_state
def categories_cmd(state: State, ctype: str | None, tree: bool, refresh: bool) -> None:
    """科目（分类）列表。记账时用二级科目（is_leaf=true）。"""
    cats = state.app.meta(refresh=refresh)["categories"]
    if ctype:
        cats = [c for c in cats if c["type"] == ctype]
    if tree:
        roots = [dict(c, children=[]) for c in cats if not c["is_leaf"]]
        idx = {(r["type"], r["id"]): r for r in roots}
        orphans = []
        for c in cats:
            if c["is_leaf"]:
                parent = idx.get((c["type"], c["parent_id"]))
                (parent["children"] if parent else orphans).append({"id": c["id"], "name": c["name"]})
        data: Any = [{"id": r["id"], "name": r["name"], "type": r["type"], "children": r["children"]} for r in roots]
        if orphans:
            data.append({"id": None, "name": "(未归类)", "children": orphans})
        output.emit_json(data)
        return
    show(
        state,
        cats,
        (cats, [("id", "ID"), ("type", "类型"), ("parent_name", "一级科目"), ("name", "名称"), ("is_leaf", "可记账")]),
    )


def _simple_list(kind: str, label: str):
    @click.option("--refresh", is_flag=True)
    @pass_state
    def cmd(state: State, refresh: bool) -> None:
        items = state.app.meta(refresh=refresh)[kind]
        cols = [("id", "ID"), ("name", label)]
        if kind == "accounts":
            cols += [("group", "分组"), ("currency", "币种"), ("balance", "余额")]
        show(state, items, (items, cols))

    cmd.__doc__ = f"{label}列表。"
    return cmd


for _kind, _label in (("accounts", "账户"), ("members", "成员"), ("projects", "项目"), ("stores", "商家")):
    cli.command(_kind, context_settings=CTX)(_simple_list(_kind, _label))


# ======================= 流水 =======================


@cli.group(context_settings=CTX)
def tx() -> None:
    """流水（记账记录）：查询、记一笔、批量记账、修改、删除。"""


TX_COLUMNS = [
    ("id", "ID"),
    ("time", "时间"),
    ("type_name", "类型"),
    ("amount", "金额"),
    ("currency", "币种"),
    ("category", "科目"),
    ("account", "账户"),
    ("to_account", "转入"),
    ("memo", "备注"),
]


@tx.command("list", context_settings=CTX)
@click.option("--from", "from_", help="开始日期 YYYY-MM-DD（默认本月 1 日）")
@click.option("--to", help="结束日期（默认今天）")
@click.option("--month", help="整月：YYYY-MM / this / last")
@click.option("--type", "types", multiple=True, help="payout / income / transfer，可多次指定")
@click.option("--category", "-c", "categories", multiple=True, help="科目名或 ID；一级科目包含其全部子科目")
@click.option("--account", "-a", "accounts", multiple=True, help="账户名或 ID")
@click.option("--member", "members", multiple=True)
@click.option("--project", "projects", multiple=True)
@click.option("--store", "stores", multiple=True)
@click.option("--keyword", "-k", help="在备注/科目/账户/商家等名称中搜索")
@click.option("--limit", "-n", type=int, help="最多返回条数")
@click.option("--sort", type=click.Choice(["time", "amount"]), default="time", show_default=True)
@click.option("--asc", is_flag=True, help="升序（默认降序）")
@click.option("--param", "params", multiple=True, help="直接附加到接口的参数 key=value（调试用）")
@pass_state
def tx_list(
    state: State,
    from_,
    to,
    month,
    types,
    categories,
    accounts,
    members,
    projects,
    stores,
    keyword,
    limit,
    sort,
    asc,
    params,
) -> None:
    """查询流水。"""
    begin, end = date_range(from_, to, month)
    data = state.app.list_tx(
        begin,
        end,
        types=types,
        categories=categories,
        accounts=accounts,
        members=members,
        projects=projects,
        stores=stores,
        keyword=keyword,
        limit=limit,
        sort=sort,
        ascending=asc,
        extra=parse_kv(params),
    )
    show(state, data, (data["transactions"], TX_COLUMNS))


@tx.command("get", context_settings=CTX)
@click.argument("tx_id")
@click.option("--date", "on", help="该流水的日期，可大幅加快查找")
@click.option("--days", default=90, show_default=True, help="未给 --date 时向前搜索的天数")
@pass_state
def tx_get(state: State, tx_id: str, on: str | None, days: int) -> None:
    """按 ID 查看一条流水。"""
    output.emit_json(state.app.get_tx(tx_id, models.parse_day(on) if on else None, days))


def _tx_fields(f, time_default: str = "默认现在"):
    f = click.option("--memo", "-m", help="备注")(f)
    f = click.option("--time", "-t", "time_", help=f"时间：'YYYY-MM-DD HH:MM' / YYYY-MM-DD / HH:MM，{time_default}")(f)
    f = click.option("--store", help="商家")(f)
    f = click.option("--project", help="项目")(f)
    f = click.option("--member", help="成员")(f)
    f = click.option("--to-amount", help="转入金额（仅神象云账本跨币种转账；默认按实时汇率换算）")(f)
    f = click.option("--to-account", help="转入账户（仅转账）")(f)
    f = click.option("--account", "-a", help="账户（转账时为转出账户）")(f)
    f = click.option("--category", "-c", help="科目，二级科目名、`一级/二级` 或 ID")(f)
    return f


@tx.command("add", context_settings=CTX)
@click.argument("tx_type", metavar="TYPE")
@click.argument("amount")
@_tx_fields
@click.option("--dry-run", is_flag=True, help="只解析校验并显示将提交的内容，不真正记账")
@pass_state
def tx_add(
    state: State,
    tx_type,
    amount,
    category,
    account,
    to_account,
    to_amount,
    member,
    project,
    store,
    time_,
    memo,
    dry_run,
) -> None:
    """记一笔。TYPE: payout(支出) / income(收入) / transfer(转账)；AMOUNT 为正数。

    \b
    例:
      feidee-cli tx add payout 32.5 -c 午餐 -a 招商银行 -m 牛肉面
      feidee-cli tx add income 8000 -c 工资收入 -a 招商银行 -t 2026-12-10
      feidee-cli tx add transfer 500 -a 招商银行 --to-account 微信钱包
    """
    spec = dict(
        type=tx_type,
        amount=amount,
        category=category,
        account=account,
        to_account=to_account,
        to_amount=to_amount,
        member=member,
        project=project,
        store=store,
        time=time_,
        memo=memo,
    )
    output.emit_json(state.app.add_tx(spec, dry_run=dry_run))


@tx.command("batch", context_settings=CTX)
@click.argument("file", type=click.File("r", encoding="utf-8"), default="-")
@click.option("--dry-run", is_flag=True, help="只校验不提交")
@pass_state
def tx_batch(state: State, file, dry_run: bool) -> None:
    """批量记账。FILE 为 JSON 数组或 JSONL（默认读 stdin），每项字段同 `tx add`:

    \b
      {"type":"payout","amount":12,"category":"早餐","account":"现金","time":"2026-12-19 08:00","memo":"包子"}

    先全部校验，任何一项有误则一条都不提交；提交中途失败会报告已成功的条目。
    """
    text = file.read().strip()
    if not text:
        raise InvalidArgument("输入为空")
    try:
        items = (
            json.loads(text)
            if text.startswith("[")
            else [json.loads(line) for line in text.splitlines() if line.strip()]
        )
    except ValueError as e:
        raise InvalidArgument(f"JSON 解析失败: {e}") from None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise InvalidArgument("输入应为对象数组或每行一个对象")
    from .app import prevalidate_tx

    static_errors = []
    for i, spec in enumerate(items):
        try:
            prevalidate_tx(spec)
        except InvalidArgument as e:
            static_errors.append({"index": i, **e.to_dict()})
    if static_errors:
        raise InvalidArgument(f"{len(static_errors)} 条记录校验失败，未提交任何记录", errors=static_errors)
    app = state.app
    app.ensure_book(for_write=not dry_run)  # 先锁定账本，再解析每条记录
    prepared, errors = [], []
    for i, spec in enumerate(items):
        try:
            prepared.append(app.build_tx(spec))
        except (InvalidArgument, NotFound, Ambiguous) as e:
            # 只收集记录本身的问题；登录失效、网络错误等原样抛出，保留其错误码
            errors.append({"index": i, **e.to_dict()})
    if errors:
        raise InvalidArgument(f"{len(errors)} 条记录校验失败，未提交任何记录", errors=errors)
    if dry_run:
        output.emit_json({"dry_run": True, "count": len(prepared), "transactions": [p[2] for p in prepared]})
        return
    results = []
    for i, (kind, payload, preview) in enumerate(prepared):
        try:
            # 提交预检时生成的同一份请求，不重新解析（例如跨币种转账不会再查一次汇率）
            r = app.submit_tx(kind, payload, preview)
            results.append({"index": i, "id": r["id"], "transaction": r["transaction"]})
        except FeideeError as e:
            raise type(e)(
                f"第 {i} 条提交失败: {e.message}", hint="此前的条目已成功提交，见 details.created", created=results
            ) from e
    output.emit_json({"created": len(results), "results": results})


def _tx_update_fields(f):
    return _tx_fields(f, time_default="不给则不改")


@tx.command("update", context_settings=CTX)
@click.argument("tx_id")
@click.option("--amount", help="新金额")
@_tx_update_fields
@click.option("--date", "on", help="该流水【原来】的日期，用于定位")
@click.option("--days", default=90, show_default=True, help="未给 --date 时向前搜索的天数")
@click.option("--dry-run", is_flag=True)
@pass_state
def tx_update(
    state: State,
    tx_id,
    amount,
    category,
    account,
    to_account,
    to_amount,
    member,
    project,
    store,
    time_,
    memo,
    on,
    days,
    dry_run,
) -> None:
    """修改一条流水，只改动给出的字段。不能改交易类型。

    经典账本中 member/project/store 传 none 可清空（神象云账本暂不支持清空）。
    """
    changes = dict(
        amount=amount,
        category=category,
        account=account,
        to_account=to_account,
        to_amount=to_amount,
        member=member,
        project=project,
        store=store,
        time=time_,
        memo=memo,
    )
    output.emit_json(state.app.update_tx(tx_id, changes, models.parse_day(on) if on else None, days, dry_run=dry_run))


@tx.command("delete", context_settings=CTX)
@click.argument("tx_ids", nargs=-1, required=True)
@click.option("--yes", is_flag=True, help="确认删除（真正删除时必填，防误删）")
@click.option("--dry-run", is_flag=True, help="只显示将删除的账本和 ID，不发送删除请求")
@pass_state
def tx_delete(state: State, tx_ids: tuple[str, ...], yes: bool, dry_run: bool) -> None:
    """删除流水（可多个 ID）。删除后无法通过本工具恢复。"""
    if not yes and not dry_run:
        raise InvalidArgument(
            "删除需要 --yes 确认", hint="先用 `feidee-cli tx get ID` 或 `--dry-run` 确认是要删除的记录"
        )
    output.emit_json(state.app.delete_tx(list(tx_ids), dry_run=dry_run))


# ======================= 报表 =======================


@cli.group(context_settings=CTX)
def report() -> None:
    """统计报表。"""


@report.command("monthly", context_settings=CTX)
@click.option("--year", type=int, help="年份，默认今年")
@click.option("--from-year", type=int)
@click.option("--to-year", type=int)
@pass_state
def report_monthly(state: State, year, from_year, to_year) -> None:
    """按月汇总收入、支出、结余。"""
    y = models.now_cn().year
    begin = from_year or year or y
    end = to_year or year or (y if not from_year else max(from_year, y))
    data = state.app.report_monthly(begin, end)
    show(
        state, data, (data["months"], [("month", "月份"), ("income", "收入"), ("payout", "支出"), ("balance", "结余")])
    )


@report.command("category", context_settings=CTX)
@click.option("--from", "from_")
@click.option("--to")
@click.option("--month", help="YYYY-MM / this / last")
@click.option("--type", "ctype", type=click.Choice(["payout", "income", "all"]), default="all", show_default=True)
@click.option("--param", "params", multiple=True, help="附加接口参数 key=value（仅经典账本）")
@pass_state
def report_category(state: State, from_, to, month, ctype, params) -> None:
    """按科目汇总收支（一级科目 + 子科目明细）。"""
    begin, end = date_range(from_, to, month)
    data = state.app.report_category(begin, end, ctype, parse_kv(params))
    rows = [dict(r, kind=k) for k in ("payout", "income") if k in data for r in data[k]]
    show(state, data, (rows, [("kind", "类型"), ("name", "科目"), ("total", "金额")]))


@report.command("assets", context_settings=CTX)
@pass_state
def report_assets(state: State) -> None:
    """资产负债：各账户余额。"""
    data = state.app.report_assets()
    rows = [dict(r, kind="资产") for r in data["assets"]] + [dict(r, kind="负债") for r in data["liabilities"]]
    show(state, data, (rows, [("kind", "类型"), ("name", "账户"), ("amount", "金额"), ("currency", "币种")]))


@report.command("account", context_settings=CTX)
@click.argument("account")
@click.option("--from", "from_")
@click.option("--to")
@click.option("--month")
@pass_state
def report_account(state: State, account, from_, to, month) -> None:
    """账户对账：某账户每日流入、流出（经典账本另有当日余额），只列出有发生额的日期。"""
    begin, end = date_range(from_, to, month)
    data = state.app.report_account(account, begin, end)
    show(
        state,
        data,
        (
            data["days"],
            [
                ("date", "日期"),
                ("inflow", "流入"),
                ("outflow", "流出"),
                ("day_change", "当日变动"),
                ("balance", "余额"),
            ],
        ),
    )


# ======================= Agent Skill =======================


@cli.group(context_settings=CTX)
def skill() -> None:
    """安装给 AI Agent 用的使用说明（Agent Skill），支持 Claude Code、Codex、Cursor、Gemini CLI、Copilot 等。

    \b
    默认装到两个位置，覆盖绝大多数 agent：
      ~/.claude/skills/feidee-cli   Claude Code
      ~/.agents/skills/feidee-cli   Agent Skills 通用目录（Codex、Cursor、Gemini CLI、GitHub Copilot、OpenCode 等）
    不支持 skill 的 agent：用 `feidee-cli skill show` 把说明放进它的系统提示词或 AGENTS.md。
    """


def _skill_target_options(f):
    f = click.option(
        "--dir",
        "directory",
        type=click.Path(file_okay=False, path_type=Path),
        help="装到指定的 skills 目录（skill 放在其下的 feidee-cli/），忽略 --agent / --project",
    )(f)
    f = click.option("--project", is_flag=True, help="装到当前目录（项目级）的 .claude/skills 和 .agents/skills")(f)
    f = click.option(
        "--agent",
        type=click.Choice(skill_mod.AGENT_CHOICES),
        default="all",
        show_default=True,
        help="claude: 只装 Claude Code；agents: 只装通用目录；all: 两处都装",
    )(f)
    return f


@skill.command("install", context_settings=CTX)
@_skill_target_options
@click.option(
    "--force",
    is_flag=True,
    help="覆盖被修改过或不是 feidee-cli 装的内容；skill 目录本身是符号链接时替换为独立副本",
)
def skill_install(agent: str, project: bool, directory: Path | None, force: bool) -> None:
    """安装或更新 skill。

    升级 feidee-cli 后，由 feidee-cli 安装且未被改动的副本会在下次运行任意 feidee-cli 命令时自动更新；
    被修改过、不是 feidee-cli 装的、或经由符号链接的已有内容不会被覆盖，需要时加 --force。
    """
    results = skill_mod.install(agent, project, directory, force)
    output.emit_json(
        {
            "skill": skill_mod.NAME,
            "version": __version__,
            "results": results,
            "note": "新开一个 agent 会话后生效",
        }
    )


@skill.command("uninstall", context_settings=CTX)
@_skill_target_options
@click.option("--force", is_flag=True, help="也删除符号链接（只删链接本身）、被修改过的、不是 feidee-cli 装的内容")
def skill_uninstall(agent: str, project: bool, directory: Path | None, force: bool) -> None:
    """卸载 skill。只删除 feidee-cli 装的、未被改动的副本：符号链接、被修改过的、不是 feidee-cli 装的（即使内容相同）
    默认保留，--force 才删除（符号链接只删除链接本身）；目录里有其他文件时保留不动。"""
    output.emit_json({"skill": skill_mod.NAME, "results": skill_mod.uninstall(agent, project, directory, force)})


@skill.command("status", context_settings=CTX)
@_skill_target_options
def skill_status(agent: str, project: bool, directory: Path | None) -> None:
    """查看各位置的安装状态。

    \b
    up_to_date     与当前 CLI 自带的说明一致
    outdated       feidee-cli 装的旧版本、未被改动（升级 CLI 后下次运行任意命令会自动更新）
    modified       feidee-cli 装的，但之后被修改过（不会自动覆盖，install --force 覆盖）
    unmanaged      不是 feidee-cli 装的（如 npx skills、手动复制），内容不同
    not_installed  未安装；symlink  skill 目录本身是符号链接
    """
    output.emit_json(
        {"skill": skill_mod.NAME, "version": __version__, "results": skill_mod.status(agent, project, directory)}
    )


@skill.command("show", context_settings=CTX)
def skill_show() -> None:
    """把 SKILL.md 原文打印到 stdout（Markdown，不是 JSON），可重定向到文件或贴进系统提示词。"""
    click.echo(skill_mod.skill_text(), nl=False)


# ======================= 导出 / 原始接口 =======================


@cli.command("export", context_settings=CTX)
@click.option(
    "--out",
    "out",
    type=click.Path(dir_okay=False, path_type=Path),
    help="保存路径，默认 ./feidee-<账本ID>-<范围>.xls(x)",
)
@click.option("--from", "from_", help="开始日期；不给日期范围时导出全部")
@click.option("--to", help="结束日期")
@click.option("--month", help="YYYY-MM / this / last")
@click.option(
    "--type", "ctype", type=click.Choice(["payout", "income", "transfer"]), help="只导出某类交易（需配合日期范围）"
)
@pass_state
def export_cmd(state: State, out: Path | None, from_, to, month, ctype) -> None:
    """导出流水为 Excel，格式同随手记网页端导出。

    经典账本导出 .xls；神象云账本导出 .xlsx（服务端异步生成，并会在网页端「数据导出」记录中留下一条）。
    """
    app = state.app
    book_id = app.ensure_book()
    begin = end = None
    if from_ or to or month:
        begin, end = date_range(from_, to, month)
    elif ctype and not app.cloud_book():
        raise InvalidArgument("--type 需要配合日期范围使用")
    content, ext, scope = app.export(begin, end, ctype)
    path = out or Path(f"feidee-{book_id or 'book'}-{scope}.{ext}")
    path.write_bytes(content)
    output.emit_json({"file": str(path.resolve()), "bytes": len(content), "scope": scope})


@cli.command("api", context_settings=CTX, short_help="直接调用随手记接口（探索/调试用）")
@click.argument("path")
@click.option(
    "--method",
    "-X",
    type=click.Choice(["GET", "POST", "PATCH", "DELETE"], case_sensitive=False),
    default=None,
    help="默认：经典接口 POST；--cloud 时有 --json 为 POST，否则 GET",
)
@click.option(
    "--data", "-d", "pairs", multiple=True, help="经典接口为表单参数，--cloud 时为查询参数；key=value，可多次"
)
@click.option("--json", "json_body", help="--cloud 时的 JSON 请求体")
@click.option("--cloud", is_flag=True, help="调用神象云接口 yun.feidee.net（自动签名，并带上当前神象云账本）")
@click.option("--full", is_flag=True, help="非 JSON 响应时输出全文（默认截断到 4000 字符）")
@pass_state
def api_cmd(
    state: State, path: str, method: str | None, pairs: tuple[str, ...], json_body: str | None, cloud: bool, full: bool
) -> None:
    """直接调用随手记接口（探索/调试用），例如:

    \b
      feidee-cli api /tally/new.rmi -d opt=someYearSum -d beginYear=2026 -d endYear=2026
      feidee-cli -b 我的云账本 api --cloud /cab-config-ws/v2/account-book/accounts -d scene=Common
    """
    from . import jsonish

    app = state.app
    if cloud:
        cb = app.cloud_book()
        body = None
        if json_body:
            try:
                body = json.loads(json_body)
            except ValueError as e:
                raise InvalidArgument(f"--json 不是合法 JSON: {e}") from None
        m = (method or ("POST" if body is not None else "GET")).upper()
        data = app.cloud.call(m, path, book=cb.id if cb else None, params=parse_kv(pairs) or None, body=body)
        output.emit_json({"data": data})
        return
    if json_body:
        raise InvalidArgument("--json 只用于 --cloud")
    method = method or "POST"
    app.ensure_book()
    data = parse_kv(pairs)
    method = method.upper()
    resp = app.client.request(
        method, path, data=data if method == "POST" else None, params=data if method == "GET" else None
    )
    text = resp.text
    try:
        parsed = jsonish.loads(text)
        output.emit_json({"status": resp.status_code, "url": resp.url, "data": parsed})
    except ValueError:
        output.emit_json(
            {
                "status": resp.status_code,
                "url": resp.url,
                "content_type": resp.headers.get("Content-Type"),
                "length": len(text),
                "text": text if full else text[:4000],
            }
        )


# ======================= reconcile =======================


@cli.group(context_settings=CTX)
def reconcile() -> None:
    """账单对账：拿信用卡等账单和账本比对，先出计划，确认后再补记 / 修改，可安全重跑。

    \b
      feidee-cli reconcile plan bill.csv -a 招行信用卡 --save plan.json   # 只比对，不写账本
      feidee-cli reconcile apply plan.json --accept add --dry-run        # 预览将要执行的操作
      feidee-cli reconcile apply plan.json --accept add                  # 补记账本里缺的流水
    """


@reconcile.command("plan", context_settings=CTX)
@click.argument("file", type=click.File("r", encoding="utf-8-sig"), default="-")
@click.option("--account", "-a", help="账单对应的账户（账单里没有 account 列时必填）")
@click.option("--window", default=3, show_default=True, help="日期窗口：流水日期与交易日或入账日相差不超过这么多天")
@click.option(
    "--tolerance",
    default=5.0,
    show_default=True,
    help="金额差在这个百分比以内、日期在窗口内的流水列为「有差异」的候选",
)
@click.option("--save", "save_to", type=click.Path(dir_okay=False, path_type=Path), help="把计划写入这个文件")
@pass_state
def reconcile_plan(
    state: State, file, account: str | None, window: int, tolerance: float, save_to: Path | None
) -> None:
    """比对账单与账本，生成对账计划（不写账本）。

    FILE 为 CSV（带表头）或 JSON 数组 / JSONL（默认读 stdin）。每行字段：

    \b
      date             交易日（必填）          post_date        入账日
      amount           结算金额（必填）：正数为扣款（消费、转出），负数为存入（退款、还款）
      account          账户（或用 --account）  currency         结算币种（默认账户币种）
      id               账单交易标识            description      商户 / 摘要（补记时作为备注）
      original_amount / original_currency     境外消费的原币金额与币种
      type / category / counter_account / memo / member / project / store   补记时使用

    每行状态：matched 已记、to_add 建议补记、mismatch 有差异、ambiguous 有多个候选。
    一笔流水最多对应一行，同日同额的两行视为两笔独立的消费。
    """
    from . import reconcile as rec

    raw, warnings = rec.read_bill(file.read(), getattr(file, "name", "") or "")
    plan = rec.build_plan(
        state.app,
        raw,
        default_account=account,
        window=window,
        tolerance=tolerance / 100,
        source=None if getattr(file, "name", "-") in ("-", "<stdin>") else str(file.name),
        warnings=warnings,
    )
    if save_to:
        rec.save_plan(save_to, plan)
        plan = {"saved_to": str(save_to), **plan}
    rows = [
        {
            "row": r["bill"]["row"],
            "date": r["bill"]["date"],
            "amount": r["bill"]["amount"],
            "description": r["bill"].get("description"),
            "status": r["status"],
            "tx": (r.get("match") or {}).get("id") or (f"{len(r['candidates'])} 个候选" if r.get("candidates") else ""),
            "suggested": (r.get("suggested") or {}).get("action"),
        }
        for r in plan["rows"]
    ]
    cols = [
        ("row", "行"),
        ("date", "交易日"),
        ("amount", "金额"),
        ("description", "描述"),
        ("status", "状态"),
        ("tx", "流水"),
        ("suggested", "建议"),
    ]
    show(state, plan, (rows, cols))


@reconcile.command("apply", context_settings=CTX)
@click.argument("plan_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--accept",
    multiple=True,
    type=click.Choice(["add", "memo", "all"]),
    help="接受这类建议：add 补记 to_add 行；memo 给已匹配的流水补备注；all 两者都接受。可多次指定",
)
@click.option("--dry-run", is_flag=True, help="只列出将要执行的操作，不写账本、不改计划文件")
@pass_state
def reconcile_apply(state: State, plan_file: Path, accept: tuple[str, ...], dry_run: bool) -> None:
    """执行对账计划中已确认的操作，结果逐行写回计划文件；再次运行会跳过已成功的行。

    \b
    确认方式（二选一，可混用）：
      --accept add / memo / all          批量接受建议
      在计划文件里给某行写 "decision"：
        "accept"                         接受这一行的建议
        "skip"                           不处理
        {"add": {"category": "餐饮"}}     补记（可覆盖 type/amount/category/account/time/memo 等字段）
        {"match": "<流水ID>", "append_memo": true}   认定为某个候选流水（可顺便补备注）
        {"update": "<流水ID>", "fields": ["amount", "time"]}   把候选流水改成账单上的金额 / 日期

    有差异的行（mismatch）和多候选的行（ambiguous）只按 decision 处理，--accept 不会动它们。
    """
    from . import reconcile as rec

    plan = rec.load_plan(plan_file)
    book = plan["book"]  # load_plan 已确认有账本 ID
    if state.book is None:
        state.book = str(book["id"])
    app = state.app
    # dry-run 也要在计划绑定的账本上解析科目、账户；for_write=True 只切换账本，不写数据
    book_id = app.ensure_book(for_write=True)
    if str(book_id) != str(book.get("id")):
        raise InvalidArgument(
            f"计划是为账本「{book.get('name') or book.get('id')}」生成的，与当前选择的账本不同",
            hint="去掉 -b，或用生成计划时的账本",
        )
    accepted = set(accept)
    if "all" in accepted:
        accepted |= {"add", "memo"}
    result = rec.apply_plan(app, plan, plan_file, accept=accepted, dry_run=dry_run)
    rows = result.get("results") or result.get("actions") or []
    show(state, result, (rows, [("row", "行"), ("action", "操作"), ("status", "结果"), ("tx_id", "流水")]))


# ======================= 通用选项 =======================
# -o / -b 既可写在子命令前，也可写在子命令后（Agent 往往把它们放在末尾）


def _set_fmt(ctx: click.Context, _param: click.Parameter, value: str | None) -> None:
    if value:
        ctx.find_object(State).fmt = value


def _set_book(ctx: click.Context, _param: click.Parameter, value: str | None) -> None:
    if value:
        ctx.find_object(State).book = value


def _add_common_options(cmd: click.Command) -> None:
    if isinstance(cmd, click.Group):
        for sub in cmd.commands.values():
            _add_common_options(sub)
        return
    cmd.params.append(
        click.Option(
            ["--output", "-o", "common_output"],
            type=click.Choice(["json", "table"]),
            expose_value=False,
            callback=_set_fmt,
            help="输出格式 json / table",
        )
    )
    cmd.params.append(
        click.Option(["--book", "-b", "common_book"], expose_value=False, callback=_set_book, help="账本名称或 ID")
    )


for _cmd in cli.commands.values():
    if _cmd.name != "skill":  # skill 子命令与账本、输出格式无关
        _add_common_options(_cmd)


# ======================= 入口 =======================


def main(argv: list[str] | None = None) -> None:
    try:
        rv = cli.main(args=argv, prog_name="feidee-cli", standalone_mode=False)
        sys.exit(rv if isinstance(rv, int) else 0)
    except FeideeError as e:
        output.emit_error(e)
        sys.exit(e.exit_code)
    except click.exceptions.Abort:
        sys.stderr.write("已取消\n")
        sys.exit(130)
    except click.ClickException as e:
        # 参数错误也用 JSON 报告，便于 Agent 统一处理
        hint = None
        if isinstance(e, click.UsageError) and e.ctx is not None:
            hint = f"运行 `{e.ctx.command_path} --help` 查看用法"
        output.emit_error(InvalidArgument(e.format_message(), hint=hint))
        sys.exit(e.exit_code)
    except KeyboardInterrupt:
        sys.exit(130)
