# feidee-cli

[![CI](https://github.com/m3ngyang/feidee-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/m3ngyang/feidee-cli/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/feidee-cli)](https://pypi.org/project/feidee-cli/)

随手记（[sui.com](https://www.sui.com)，飞德 Feidee）的非官方命令行工具，**为 AI Agent 设计**：

- 默认输出 JSON，错误也是结构化 JSON + 稳定的退出码；
- 用名称而不是 ID 操作（`-c 晚餐 -a 招商银行`），解析不到或有歧义时返回候选，不会瞎猜；
- 记账、批量记账、修改、删除、对账都支持 `--dry-run` 预演，真正删除必须 `--yes`；
- 随手记 App 扫码登录，CLI 不需要也不保存你的密码；
- 同时支持**经典账本**和**神象云账本**，命令完全一样，按所选账本自动走对应接口。

> ⚠️ 随手记没有开放 API。本工具调用的是网页端内部接口（经典账本：www.sui.com；神象云账本：yun.feidee.net），
> 随手记改版后可能失效。请只用于自己的账号。

## 两类账本

| | 经典账本 | 神象云账本 |
|---|---|---|
| 是什么 | 老的同步账本，老网页版 www.sui.com 能看到 | 随手记较新的云端账本（模板「神象云账本」），老网页版**看不到** |
| 接口 | www.sui.com 的 `.do` / `.rmi` | yun.feidee.net 的 `cab-*-ws`（签名请求，Bearer token） |
| ID | 数字 | **字符串**（18～19 位数字，超出 JSON 数字精度） |
| 币种 | 单币种 | 多币种：每笔流水带 `currency`，外币流水带 `book_amount`（按账本本位币折算） |
| 导出 | `.xls`，同步返回 | `.xlsx`，服务端异步生成，会在网页端「数据导出」记录中留下一条 |

`feidee-cli books list` 会同时列出两类账本（`kind` 为 `classic` / `cloud`）。两类账本共用同一次扫码登录：
神象云的 token 用 login.sui.com 的登录会话自动换取并刷新。

某一类账本暂时获取失败（如云端登录失效）时，`books list` 仍会返回另一类并给出警告；但此时**按名称**选择账本
会被拒绝（避免选中另一类里的同名账本），需要修复后重试或用账本 ID 指定。

## 安装

需要 Python ≥ 3.10。

### 从 PyPI 安装

```bash
pip install feidee-cli
```

或用 [pipx](https://pipx.pypa.io/) 安装到独立环境（推荐，`feidee-cli` 命令直接进入 PATH，不影响其他 Python 项目）：

```bash
pipx install feidee-cli
```

想让登录二维码同时保存为 PNG 图片时，加上 `[png]` 安装 Pillow：`pip install 'feidee-cli[png]'`
（或 `pipx install 'feidee-cli[png]'`）；不装时二维码图片保存为 SVG，终端里的字符二维码不受影响。

升级：`pip install -U feidee-cli` 或 `pipx upgrade feidee-cli`。

> 从 0.2.0 起命令名为 `feidee-cli`（0.1.0 中是 `feidee`），与 PyPI 包名一致。

### 从源码安装

```bash
git clone https://github.com/m3ngyang/feidee-cli.git && cd feidee-cli
pipx install '.[png]'              # 或 python3 -m venv .venv && .venv/bin/pip install -e '.[png]'
```

## 登录

```bash
feidee-cli auth login            # 在终端里直接显示二维码，用随手记 App 扫码并确认
feidee-cli auth login --open     # 另外用系统看图程序弹出二维码图片
feidee-cli auth status           # 检查登录状态
```

- 在交互式终端里运行时，二维码直接以字符画显示，颜色固定为白底黑码，深色、浅色主题都能扫；
  设置 `NO_COLOR` 时改为不带颜色的纯字符（适合深色背景）。Agent 等非交互环境默认不打印字符二维码，
  可用 `--ascii` 强制打印，或用 `--open` 弹出图片；二维码图片的路径也会出现在 `qr` 事件里。
- 二维码 60 秒过期，CLI 会自动换新码（字符二维码会重新打印，`--open` 时会重新弹出）。
- 进度以 JSON 行写到 stderr（`{"event":"qr","file":...}` → `scanned` → `confirmed`），方便 Agent 转告用户。
- 会话保存在 `~/.config/feidee-cli/session.json`（权限 600），可用 `FEIDEE_HOME` 改位置。网页会话过期后会自动
  通过 SSO 续期；续不上时命令返回 `AUTH_REQUIRED`，重新扫码即可。
- 备选：`feidee-cli auth login --method password`（读取 `FEIDEE_USERNAME` / `FEIDEE_PASSWORD` 或交互输入），
  或 `feidee-cli auth import-cookies`（粘贴浏览器里 www.sui.com 的 Cookie 头）。

## 用法

```bash
feidee-cli books list -o table              # 账本列表（经典 + 神象云）
feidee-cli books use 我的云账本                # 设为默认账本；单次可用 -b 账本名 覆盖
feidee-cli categories --type payout --tree  # 支出科目（记账用二级科目）
feidee-cli accounts                         # 账户

# 记账：TYPE 为 payout / income / transfer（也接受 支出 / 收入 / 转账），金额为正数
feidee-cli tx add payout 32.5 -c 晚餐 -a 招商银行 -m 牛肉面 -t "2026-12-19 12:30"
feidee-cli tx add income 8000 -c 工资收入 -a 招商银行 -t 2026-12-10
feidee-cli tx add transfer 500 -a 招商银行 --to-account 微信钱包
feidee-cli tx add payout 18 -c 日常饮食/晚餐 -a 现金 --dry-run   # 同名科目用 一级/二级
feidee-cli tx add transfer 100 -a DBS --to-account 招行 --to-amount 530   # 神象云跨币种转账；不给 --to-amount 时按实时汇率换算

# 批量记账：JSON 数组或 JSONL；先全部校验，有任何错误则一条都不提交
feidee-cli tx batch items.jsonl --dry-run

# 查询 / 修改 / 删除
feidee-cli tx list --month this -o table
feidee-cli tx list --from 2026-01-01 --to 2026-06-30 --type payout -c 日常饮食 -k 外卖 --limit 20
feidee-cli tx get 1234567890123456 --date 2026-12-12
feidee-cli tx update 1234567890123456 --amount 40 -m 加了个蛋 --date 2026-12-12
feidee-cli tx delete 1234567890123456 --dry-run   # 预览将删除的账本和 ID
feidee-cli tx delete 1234567890123456 --yes

# 报表
feidee-cli report monthly --year 2026            # 每月收入 / 支出 / 结余
feidee-cli report category --month last          # 按科目汇总
feidee-cli report assets                         # 资产负债（各账户余额）
feidee-cli report account 招商银行 --month this   # 单账户每日流入 / 流出 / 余额

# 导出 Excel
feidee-cli export                                # 当前账本全部流水
feidee-cli export --from 2026-01-01 --to 2026-12-31 --type payout

# 现有命令不够用时，直接调接口
feidee-cli api /tally/new.rmi -d opt=someYearSum -d beginYear=2026 -d endYear=2026             # 经典
feidee-cli -b 我的云账本 api --cloud /cab-config-ws/v2/account-book/accounts -d scene=Common      # 神象云（自动签名）
```

`-o table` 输出给人看的表格；`-b/--book` 和 `-o` 写在子命令前后都可以。

`api` 只会把登录凭据发给随手记自己的接口：经典接口限定 `https://*.sui.com`，`--cloud` 限定 `https://yun.feidee.net`。
`--param` 不能覆盖 CLI 自己决定的字段（如 `opt`、`page`、`ids`），避免把查询变成写操作。

经典账本的「当前账本」是服务端会话状态，可能被其他进程改掉，所以指定了经典账本时，每条命令在读取元数据、
查询或写入前都会先切换一次。不要同时在不同的经典账本上并发运行命令（神象云账本没有这个限制）。

### 账单对账

拿信用卡等账单和账本比对：先生成计划（不写账本），确认后只补记 / 修改确认过的行，重跑不会重复记账。

```bash
feidee-cli reconcile plan bill.csv -a 招行信用卡 --save plan.json -o table   # 比对，不写账本
feidee-cli reconcile apply plan.json --accept add --dry-run               # 预览将要执行的操作
feidee-cli reconcile apply plan.json --accept add                         # 补记账本里缺的流水
```

账单是整理好的 CSV（带表头）或 JSON 数组 / JSONL，每行一笔：

```csv
id,date,post_date,amount,description,category
T1,2026-12-03,2026-12-04,35.00,星巴克,
T2,2026-12-05,2026-12-06,50.00,地铁充值,交通
T3,2026-12-06,2026-12-07,-20.00,退款,
```

- 必填 `date`（交易日）和 `amount`（结算金额：正数为扣款，负数为存入，如退款、还款）；账户用 `account` 列或 `--account`。
  金额以 `.` 为小数点，可带千分位逗号（`1,234.50`）和币种符号；`35,00` 这类逗号小数会报错而不是被读错。
- 可选 `post_date`（入账日）、`currency`（默认账户币种）、`id`（账单交易标识）、`description`（补记时作为备注）、
  `original_amount` / `original_currency`（境外消费的原币），以及补记用的 `type` / `category` / `counter_account`（转账对方账户）/ `memo` /
  `member` / `project` / `store`。
  也接受「交易日、入账日、金额、币种、摘要」等中文列名。

计划给每行标出状态，并附匹配依据和候选流水：

| 状态 | 含义 |
|---|---|
| `matched` | 已记：同账户、同币种、结算金额相同，日期与交易日或入账日相差不超过 `--window`（默认 3 天），且科目、对方账户、备注与账单不冲突 |
| `to_add` | 账本里没有，建议补记（附补记参数；缺科目等字段时标在 `missing`） |
| `mismatch` | 有差异：附近有金额相近（`--tolerance`，默认 5%）或等于原币金额、或金额相同但日期稍远的流水；金额、日期相符但科目、对方账户或备注与账单冲突；或账单币种与账户币种不同 |
| `ambiguous` | 有多个相符的候选，无法确定是哪一笔 |

金额、日期相符的流水，如果科目、对方账户或备注与账单明显不同，就不算已记，
而是作为候选列出，并在 `diffs` 里写明哪里不同：

- 科目：账单写了 `category`，流水的科目既不是它，也不是它的子科目。账本里找不到账单上的科目时不比较；
  账单写的是一级科目、而流水的科目在账本里查不到时，无法确认，也算冲突。
- 对方账户：转账行写了 `counter_account`，流水的另一侧不是这个账户。
- 备注：流水备注和账单 `description` / `memo` 都不为空，却没有共同的词或相邻的两个字；
  或者只有「书店」「超市」「出租车」这类行业词，或只有结尾（「书屋」「亲子书屋」这类店名后缀）相同，
  商户名称的其余部分不同（「纸飞机书店」和「蓝鲸书店」，「纸飞机亲子书屋」和「蓝鲸亲子书屋」）。
  比较前会去掉「支付宝-」「财付通-」「消费」「有限公司」这类通用文字；备注为空，或只写了行业词、用途词
  （「咖啡」「午饭」「打车」，说明不了是哪一家）时不比较；转账不比较备注。

这样，备注写着另一家商户的流水不会被当成这一行，也不会被追加备注；账单里另一行与它相符时归那一行，这一行建议补记。
备注只按字面比较：「拿铁」和「星巴克」也会被列为待确认，确认是同一笔后写 `{"match": "<流水ID>"}`。
也因为如此，只因备注对不上而被排除的流水，不会让剩下一笔备注为空（或只有行业词）的流水成为唯一候选：
这时这一行标为 `ambiguous`，几笔都列出来让用户选；科目或对方账户不同的流水仍会被直接排除。

一笔流水最多对应账单的一行：同日同额的两行是两笔独立的消费，账本里只有一笔时，另一行会被列为 `to_add`。
几行共享同一组候选时，备注能对上某一行商户名称的流水先归那一行，其余的再按时间顺序对应。
账单同时包含两个账户时，一笔转账的转出、转入两侧可以分别对应各自账户的一行；两侧都没记过时只建议补记一次。
计划还列出 `ledger_only`：账单期间内账本里有、账单里没有的流水。

`apply` 只执行确认过的操作：`--accept add` 补记 `to_add` 行，`--accept memo` 给已匹配的流水补备注（追加在原备注后面），
`--accept all` 两者都做。补备注前会重新读取流水，再检查一遍生成计划时的匹配条件（账户与收支类型、金额、币种、
日期窗口）以及科目、对方账户和备注：流水在生成计划之后被改过、删掉（或计划是不做这些检查的 0.3.0 生成的）时，
不写入，这一行的结果记为 `needs_review`，不算完成，其余的行照常处理。
有差异和多候选的行只按计划文件里逐行写的 `decision` 处理：

```json
"decision": "accept"
"decision": "skip"
"decision": {"add": {"category": "餐饮"}}
"decision": {"match": "<流水ID>", "append_memo": true}
"decision": {"update": "<流水ID>", "fields": ["amount", "time"]}
```

跨币种转入账单账户（例如用美元账户还人民币信用卡）时，账单金额是转入金额，补记还需要在 decision 里给出转出账户的金额：
`{"add": {"counter_account": "美元账户", "amount": 100}}`。

每处理一行就把结果（流水 ID、状态）写回计划文件，再次 `apply` 跳过已成功的行；中途失败修正后重跑会从失败的那一行继续。
补记前会检查生成计划之后账本里新出现的流水，已有完全相同的一笔（例如上次提交成功但没来得及写回结果）就直接认领，不重复提交。
计划绑定生成它的账本，用在其他账本上会报错。

### 日期与时间

- 日期：`2026-12-19`、`2026.12.19`、`20261219`、`today` / `今天`、`yesterday` / `昨天`、`-7`（7 天前）
- 月份：`2026-12`、`this`、`last`
- 记账时间 `-t`：`"2026-12-19 08:30"`、`2026-12-19`（取 12:00）、`08:30`（今天），缺省为现在；时区固定为 UTC+8（北京/新加坡时间）

### 输出与错误

成功时 JSON 写到 stdout，退出码 0。失败时写到 stderr：

```json
{
  "error": {
    "code": "AMBIGUOUS",
    "message": "科目「其他」有 2 个匹配",
    "hint": "用 ID 或 `父类/子类` 写法指定",
    "details": {
      "candidates": [
        {
          "id": 202,
          "name": "其他",
          "type": "payout",
          "parent_name": "行车交通"
        },
        {
          "id": 501,
          "name": "其他",
          "type": "payout",
          "parent_name": "其他杂项"
        }
      ]
    }
  }
}
```

| code | 退出码 | 含义 |
|---|---|---|
| `ERROR` | 1 | 其他错误 |
| `INVALID_ARGUMENT` | 2 | 参数错误（含命令行用法错误） |
| `AUTH_REQUIRED` | 3 | 未登录或会话失效，需要 `feidee-cli auth login` |
| `NOT_FOUND` / `AMBIGUOUS` | 4 | 名称解析失败，`details.candidates` 给出候选 |
| `API_ERROR` | 5 | 随手记接口返回异常，`details.body` 为原始响应 |
| `NETWORK_ERROR` | 6 | 连不上随手记（DNS / 连接 / 超时），可稍后重试；只读请求已自动重试过一次，写请求不自动重试 |

结果超过分页上限时会报 `API_ERROR`「未完整读取」，而不是返回不完整的数据：流水列表在经典账本最多读 500 页
（每页条数由服务端决定），神象云账本最多 2 万条；`report` 的分页统计（经典账本的单账户对账、神象云账本的统计）
也有类似上限。缩小日期范围或加筛选条件后重试。

流水对象（经典账本）：

```json
{
  "id": 1234567890123456,
  "type": "payout",
  "type_name": "支出",
  "time": "2026-12-15T19:20:00+08:00",
  "amount": 32.5,
  "category": {
    "id": 101,
    "name": "晚餐"
  },
  "account": {
    "id": 11,
    "name": "现金"
  },
  "to_account": null,
  "member": null,
  "project": null,
  "store": null,
  "memo": "牛肉面"
}
```

神象云账本结构相同，另有币种字段，ID 为字符串：

```json
{
  "id": "1220000000000000001",
  "type": "payout",
  "type_name": "支出",
  "time": "2026-12-15T12:20:00+08:00",
  "amount": 20.0,
  "currency": "USD",
  "category": {
    "id": "1200000000000000101",
    "name": "餐饮"
  },
  "account": {
    "id": "1200000000000000201",
    "name": "信用卡"
  },
  "to_account": null,
  "member": null,
  "project": null,
  "store": null,
  "memo": "午餐",
  "book_amount": 26.8
}
```

`tx list` 的 `totals` 在神象云账本中按账本本位币汇总（外币用 `book_amount`，与随手记自己的统计一致），
包含多种币种时另附 `by_currency`。

神象云账本目前的限制：修改时不能清空成员 / 项目 / 商家（网页端也不支持）；`report account` 没有逐日余额
（结果里给出账户当前余额）；`export --type` 不可用。

## 给 Agent 用

feidee-cli 自带一份给 AI Agent 的使用说明（[Agent Skill](https://agentskills.io)，原稿在
[`skills/feidee-cli/SKILL.md`](https://github.com/m3ngyang/feidee-cli/blob/main/skills/feidee-cli/SKILL.md)）：
流程、常用命令、错误处理。装好 feidee-cli 后一条命令即可安装：

```bash
feidee-cli skill install
```

默认装到两个位置，覆盖绝大多数 agent：

| 位置 | 读取它的 agent |
|---|---|
| `~/.claude/skills/feidee-cli/` | Claude Code |
| `~/.agents/skills/feidee-cli/` | Agent Skills 通用目录：Codex、Cursor、Gemini CLI、GitHub Copilot、OpenCode 等 |

```bash
feidee-cli skill install --agent claude      # 只装 Claude Code（--agent agents 只装通用目录）
feidee-cli skill install --project           # 装到当前项目的 .claude/skills/ 和 .agents/skills/
feidee-cli skill install --dir ~/my-skills   # 装到其他 agent 的 skills 目录
feidee-cli skill status                      # 查看各位置是否已安装、是否与当前版本一致
feidee-cli skill uninstall
```

- **自动更新**：说明随 CLI 版本发布。升级 feidee-cli 后，第一次运行任意 feidee-cli 命令时，由 `feidee-cli skill install`
  安装且未被改动的副本会自动更新到新版本（stderr 输出 `skill_updated` 事件）；只升级、不降级。
- **保留你的修改**：安装后被改过的副本不会被自动更新或覆盖，只在 stderr 给出提示；`install --force` 才覆盖。
  不是 feidee-cli 装的副本（如 `npx skills` 装的、手动复制的）同样不动，`--force` 接管。
  安装记录保存在 `~/.config/feidee-cli/skill-installs.json`。
- `feidee-cli skill status` 显示每个位置是 `up_to_date`（最新）、`outdated`（旧版本，会自动更新）、`modified`（被修改过）、
  `unmanaged`（不是 feidee-cli 装的）、`symlink`（skill 目录本身是符号链接）还是 `not_installed`（未安装），以及安装时的版本。
- 经由符号链接时（skill 目录本身，或 `~/.claude/skills` 这类上级目录是链接，例如指向 dotfiles 或源码仓库）：可以新建，
  但不是 feidee-cli 装的已有内容**不覆盖、不删除**，需要时加 `--force`。
  `SKILL.md` 本身是链接时同样不会被自动更新，`--force` 只替换或删除链接本身，不改动链接指向的文件。
- 先检查所有目标，有任何一个无法安装（例如目标位置是文件）就报错，且不做任何修改。
- 新开一个 agent 会话后生效。

也可以不装 feidee-cli，直接用 [`npx skills`](https://github.com/vercel-labs/skills) 从 GitHub 安装到任意支持 skill 的 agent
（需要 Node.js，装的是 GitHub 上最新的说明）：

```bash
npx skills add m3ngyang/feidee-cli -g
```

不支持 skill 的 agent：`feidee-cli skill show` 会打印 SKILL.md 原文，可以放进它的系统提示词或项目的 `AGENTS.md`。

## 设计

```
cli.py        click 命令、参数、输出格式
output.py     JSON / 表格输出，stderr 上的事件和错误
errors.py     错误类型与退出码
app.py        业务层：账本选择与分派、元数据缓存、名称解析、经典账本的流水与报表
cloud_book.py 神象云账本的元数据、流水增删改查、报表、导出（输出与经典账本同结构）
cloud.py      神象云 HTTP：token 换取与刷新、请求签名
client.py     经典账本 HTTP：登录（扫码/密码/SSO 续期）、网页版接口调用、错误识别
parsing.py    HTML 解析：账本、科目/账户/商家/成员/项目、导出链接
models.py     把原始数据整理成稳定的 JSON 结构；日期时间处理
resolver.py   名称 → ID（精确匹配、一级/二级、歧义与候选）
jsonish.py    解析随手记返回的 JS 字面量（如 {result:'ok'}）
store.py      ~/.config/feidee-cli 下的会话、配置、缓存
skill.py      安装随包发布的 Agent Skill（feidee-cli skill install / status / uninstall）
reconcile.py  账单对账：读账单、一对一匹配、生成计划、按确认执行并写回结果
```

### 经典账本接口

均已用真实账号验证（读路径全部、写路径在测试账本上做过增改删）：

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

### 神象云账本接口

来自官方网页端 `https://yunres.sui.com/public-vue/cab-web/` 的前端代码，均已用真实账号验证
（读路径全部；支出的增改删、同币种转账的增删、导出在测试账本上做过；收入与跨币种转账仅离线测试）：

| 功能 | 接口 |
|---|---|
| 换 token | `GET login.sui.com/auth`（`Client-Key: 1FE29E…`，带登录 Cookie）→ `object.token` / `object.expires` |
| 请求签名 | 头 `Client-Key` / `Nonce-Str` / `Timestamp` / `Sign = md5(ClientKey + Nonce + Timestamp + Secret)`；账本用 `Trading-Entity` |
| 账本列表 | `GET /cab-service-ws/v2/user/account-books` |
| 科目、账户等 | `GET /cab-config-ws/v2/account-book/{categories?trade_type=Expense\|Income, accounts?scene=Common, members, merchants, projects}` |
| 流水查询 | `POST /cab-query-ws/v2/statistics/transactions`（`query.start_time/end_time/category_ids/account_ids/merchant_ids/project_ids`） |
| 记账 | `POST /cab-accounting-ws/v2/account-book/transaction/{expense,income,transfer}` |
| 修改 / 删除 | `PATCH …/transaction/{id}`（完整字段）/ `DELETE …/transactions {"ids": [...]}` |
| 汇率 | `GET /cab-config-ws/v2/account-book/currency-code/convert` |
| 报表 | `POST /cab-query-ws/v2/statistics/{groups, rollup-groups}`（`TIME_MONTH` / `CATEGORY_SECOND` / `TIME_DATE`）、`GET …/accounts/summary` |
| 导出 | `POST /cab-migration-ws/v2/account-book/export` → 轮询 `…/export/list` → 下载 `download_url` |

缓存：账本列表 6 小时、元数据 12 小时（名称解析失败时会自动刷新一次）。`--refresh` 可强制刷新。

## 开发

```bash
python3 -m venv .venv && source .venv/bin/activate
make install                 # pip install -e '.[dev]'（含 pytest、responses、black）
make test                    # 离线测试，用 responses 模拟 sui.com / yun.feidee.net
make lint                    # black --check（行宽 120，见 pyproject.toml）
make format                  # black 格式化
make build                   # 打包 sdist + wheel 到 dist/ 并 twine check
make sync-skill              # 修改 skills/feidee-cli/SKILL.md 后，同步到随包发布的副本
pre-commit install           # 可选：提交前自动跑 black
feidee-cli -v tx list            # -v 打印 HTTP 调试日志（已脱敏）
```

CI（`.github/workflows/ci.yml`）在 push 到 main 和每个 PR 上运行：

| Job | 内容 |
|---|---|
| `lint` | `black --check .`（black 24.8.0） |
| `unit-test` | Python 3.10 / 3.11 / 3.12 / 3.13 上运行 `pytest`，并冒烟测试 `feidee-cli --help` |
| `pr-agent` | 用 [PR-Agent](https://github.com/qodo-ai/pr-agent)（PyPI 上固定版本）自动 describe / review / improve PR；配置见下 |

`pr-agent` 在仓库 Settings → Secrets and variables → Actions 中配置，没有 `PR_AGENT_MODEL` 时跳过（来自 fork 的 PR 也跳过）：

- `PR_AGENT_MODEL`：带提供方前缀的模型名，如 `anthropic/claude-haiku-5-5`（secret `ANTHROPIC_KEY`）、`deepseek/deepseek-chat`
  （secret `DEEPSEEK_KEY`）、`openai/…`（secret `PR_AGENT_KEY`）；其余名称按 OpenAI 兼容接口调用，需要 `PR_AGENT_API`（接口地址）和 `PR_AGENT_KEY`。
- `PR_AGENT_MAX_TOKENS`：模型的上下文长度。
- 可选：`PR_AGENT_EFFORT`（Claude 的 effort，默认 `high`）、`PR_AGENT_MAX_OUTPUT_TOKENS`（Claude 默认 128000）。

## License

MIT
