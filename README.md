# feidee-cli

随手记（[sui.com](https://www.sui.com)，飞德 Feidee）的非官方命令行工具，**为 AI Agent 设计**：

- 默认输出 JSON，错误也是结构化 JSON + 稳定的退出码；
- 用名称而不是 ID 操作（`-c 晚餐 -a 招商银行`），解析不到或有歧义时返回候选，不会瞎猜；
- 所有写操作支持 `--dry-run` 预演，删除必须 `--yes`；
- 随手记 App 扫码登录，CLI 不需要也不保存你的密码。

> ⚠️ 随手记没有开放 API。本工具调用的是网页版（www.sui.com）内部接口，随手记改版后可能失效。
> 请只用于自己的账号。

## 安装

需要 Python ≥ 3.10。

```bash
git clone <this repo> feidee-cli && cd feidee-cli
python3 -m venv .venv && .venv/bin/pip install -e '.[png]'
ln -s "$PWD/.venv/bin/feidee" ~/.local/bin/feidee   # 或其他在 PATH 里的目录
```

也可以用 `pipx install '.[png]'`。`[png]` 用于生成二维码 PNG（Pillow）；不装时二维码保存为 SVG。

## 登录

```bash
feidee auth login --open     # 弹出二维码，用随手记 App 扫码并确认
feidee auth status           # 检查登录状态
```

- 二维码 60 秒过期，CLI 会自动换新码（`--open` 时会重新弹出）。
- 进度以 JSON 行写到 stderr（`{"event":"qr","file":...}` → `scanned` → `confirmed`），方便 Agent 转告用户。
- 会话保存在 `~/.config/feidee-cli/session.json`（权限 600），可用 `FEIDEE_HOME` 改位置。网页会话过期后会自动
  通过 SSO 续期；续不上时命令返回 `AUTH_REQUIRED`，重新扫码即可。
- 备选：`feidee auth login --method password`（读取 `FEIDEE_USERNAME` / `FEIDEE_PASSWORD` 或交互输入），
  或 `feidee auth import-cookies`（粘贴浏览器里 www.sui.com 的 Cookie 头）。

## 用法

```bash
feidee books list                       # 账本列表
feidee books use 家庭账本                # 设为默认账本；单次可用 -b 账本名 覆盖
feidee categories --type payout --tree  # 支出科目（记账用二级科目）
feidee accounts                         # 账户

# 记账：TYPE 为 payout / income / transfer（也接受 支出 / 收入 / 转账），金额为正数
feidee tx add payout 32.5 -c 晚餐 -a 招商银行 -m 牛肉面 -t "2026-12-19 12:30"
feidee tx add income 8000 -c 工资收入 -a 招商银行 -t 2026-12-10
feidee tx add transfer 500 -a 招商银行 --to-account 微信钱包
feidee tx add payout 18 -c 日常饮食/晚餐 -a 现金 --dry-run   # 同名科目用 一级/二级

# 批量记账：JSON 数组或 JSONL；先全部校验，有任何错误则一条都不提交
feidee tx batch items.jsonl --dry-run

# 查询 / 修改 / 删除
feidee tx list --month this -o table
feidee tx list --from 2026-01-01 --to 2026-06-30 --type payout -c 日常饮食 -k 外卖 --limit 20
feidee tx get 1234567890123456 --date 2026-12-12
feidee tx update 1234567890123456 --amount 40 -m 加了个蛋 --date 2026-12-12
feidee tx delete 1234567890123456 --yes

# 报表
feidee report monthly --year 2026            # 每月收入 / 支出 / 结余
feidee report category --month last          # 按科目汇总
feidee report assets                         # 资产负债（各账户余额）
feidee report account 招商银行 --month this   # 单账户每日流入 / 流出 / 余额

# 导出 Excel
feidee export                                # 当前账本全部流水
feidee export --from 2026-01-01 --to 2026-12-31 --type payout

# 现有命令不够用时，直接调网页版接口
feidee api /tally/new.rmi -d opt=someYearSum -d beginYear=2026 -d endYear=2026
```

`-o table` 输出给人看的表格；`-b/--book` 和 `-o` 写在子命令前后都可以。

### 日期与时间

- 日期：`2026-12-19`、`2026.12.19`、`20261219`、`today`、`yesterday`、`-7`（7 天前）
- 月份：`2026-12`、`this`、`last`
- 记账时间 `-t`：`"2026-12-19 08:30"`、`2026-12-19`（取 12:00）、`08:30`（今天），缺省为现在；时区固定为北京时间

### 输出与错误

成功时 JSON 写到 stdout，退出码 0。失败时写到 stderr：

```json
{"error": {"code": "AMBIGUOUS", "message": "科目「其他」有 2 个匹配", "hint": "用 ID 或 `父类/子类` 写法指定",
           "details": {"candidates": [{"id": 202, "name": "其他", "parent_name": "行车交通"}, ...]}}}
```

| code | 退出码 | 含义 |
|---|---|---|
| `INVALID_ARGUMENT` | 2 | 参数错误（含命令行用法错误） |
| `AUTH_REQUIRED` | 3 | 未登录或会话失效，需要 `feidee auth login` |
| `NOT_FOUND` / `AMBIGUOUS` | 4 | 名称解析失败，`details.candidates` 给出候选 |
| `API_ERROR` | 5 | 随手记接口返回异常，`details.body` 为原始响应 |
| `ERROR` | 1 | 其他错误 |

流水对象：

```json
{"id": 1234567890123456, "type": "payout", "type_name": "支出", "time": "2026-12-12T19:20:00+08:00",
 "amount": 32.5, "category": {"id": 101, "name": "晚餐"}, "account": {"id": 11, "name": "现金"},
 "to_account": null, "member": null, "project": null, "store": null, "memo": "牛肉面"}
```

## 给 Agent 用

[`skills/feidee/SKILL.md`](skills/feidee/SKILL.md) 是写给 Agent 的使用说明（流程、常用命令、错误处理）。
在 Claude Code 中安装为个人 skill：

```bash
mkdir -p ~/.claude/skills && ln -s "$PWD/skills/feidee" ~/.claude/skills/feidee
```

其他 Agent 框架可以把该文件内容放进系统提示，或直接让 Agent 读 `feidee --help`。

## 设计

```
cli.py       click 命令、参数、输出格式
app.py       业务层：账本切换、元数据缓存、名称解析、流水增删改查
client.py    HTTP：登录（扫码/密码/SSO 续期）、网页版接口调用、错误识别
parsing.py   HTML 解析：账本、科目/账户/商家/成员/项目、导出链接
models.py    把原始数据整理成稳定的 JSON 结构；日期时间处理
resolver.py  名称 → ID（精确匹配、一级/二级、歧义与候选）
jsonish.py   解析随手记返回的 JS 字面量（如 {result:'ok'}）
store.py     ~/.config/feidee-cli 下的会话、配置、缓存
```

用到的网页版接口（均已用真实账号验证读路径）：

| 功能 | 接口 |
|---|---|
| 扫码登录 | `login.sui.com/login.do?opt=vccode` → `api/qrcode_generate.do` → `api/qrcode_query.do` → `qr_login.do` → `auth.do`（SSO 自动提交表单） |
| 账本列表 / 切换 | `GET /report_index.do`（`li[data-bookid]`，`.current` 为当前）/ `GET /systemSet/book.do?opt=switch&switchId=` |
| 科目、账户等 | `GET /tally/new.do` 中的 `#panel-category` / `#panel-account` / `#panel-store` / `#panel-member` / `#panel-project` |
| 流水查询 | `POST /tally/new.rmi opt=list2`（`cids/bids/sids/pids/memids/mids` 过滤，`mids` 为类型 1/2/5） |
| 记账 / 修改 | `POST /tally/{payout,income,transfer}.rmi`（`id=0` 为新增） |
| 删除 | `POST /tally/new.rmi opt=batchDel ids=` |
| 月度汇总 | `POST /tally/new.rmi opt=someYearSum` |
| 报表 | `POST /report.rmi m=daily / asset / compare` |
| 导出 | `/data/index.jsp` 中 `m=exportAll` 链接；按条件导出 `/data/standard.do?m=exportAll&…&token=` |

实测得到、和早期第三方实现不同的几点：

- 流水 ID 以 `sId` 为准（网页版加载后用 `sId` 覆盖 `tranId`）；
- 支出/收入的商家在 `sellerAcountId`，转账的商家在 `transferStoreId`；
- 服务端关键字参数 `note` 不生效，`-k` 在本地匹配备注和各名称；
- 对账报表中账户当日流入 / 流出在 `money.in` / `money.out`。

缓存：账本列表 6 小时、元数据 12 小时（名称解析失败时会自动刷新一次）。`--refresh` 可强制刷新。

## 开发

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q          # 离线测试，用 responses 模拟 sui.com
feidee -v tx list            # -v 打印 HTTP 调试日志
```

参考：[go-http/feidee](https://github.com/go-http/feidee)（Go 版随手记 API 的早期实现）。

## License

MIT
