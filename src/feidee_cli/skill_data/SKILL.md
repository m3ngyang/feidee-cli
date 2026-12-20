---
name: feidee-cli
description: 用 feidee-cli 命令行操作用户的随手记 (sui.com) 账本：记账（支出/收入/转账）、查询和修改流水、按月或按科目统计、查看账户余额、拿信用卡等账单对账补记。当用户提到随手记、记一笔、记账、花了多少钱、本月支出、账户余额、对账、账单漏记等时使用。
---

# 随手记 CLI（feidee-cli）

`feidee-cli` 通过随手记网页版接口读写用户账本。所有命令默认把结果以 JSON 写到 stdout；出错时把
`{"error": {"code", "message", "hint", "details"}}` 写到 stderr，并以非 0 退出码结束。

## 基本流程

1. **确认登录**：`feidee-cli auth status`。`logged_in: false` 或任意命令返回 `AUTH_REQUIRED`（退出码 3）时，
   请用户执行 `feidee-cli auth login --open`（会弹出二维码，用户用随手记 App 扫码确认）。不要尝试替用户输入密码。
2. **确认账本**：`feidee-cli books list`。账本分两类：`kind=classic`（经典账本）和 `kind=cloud`（神象云账本，
   随手记较新的云端账本，用户当前在用的通常是这类）。用户有多个账本时，用 `-b 账本名` 指定，
   或先 `feidee-cli books use 账本名` 设为默认。两类账本命令完全一样。
3. **查基础数据**（有缓存，便宜）：`feidee-cli categories --type payout --tree`、`feidee-cli accounts`。
   记账时科目必须用**二级科目**；同名科目要写成 `一级/二级`，或直接用 ID。
4. **写操作先预演**：`feidee-cli tx add ... --dry-run` 检查解析出的科目、账户、时间是否正确，再去掉 `--dry-run` 正式提交。
5. 提交后把返回的 `id` 告诉用户，便于之后修改或删除。

## 常用命令

```bash
# 记账（TYPE: payout 支出 / income 收入 / transfer 转账；AMOUNT 永远为正数）
feidee-cli tx add payout 32.5 -c 早午晚餐 -a 微信钱包 -m "牛肉面" -t "2026-12-19 12:30"
feidee-cli tx add income 8000 -c 工资收入 -a 招商银行 -t 2026-12-10
feidee-cli tx add transfer 500 -a 招商银行 --to-account 微信钱包
#   可选：--member 成员 --project 项目 --store 商家；-t 缺省为当前时间，只给日期时取 12:00

# 批量记账（JSON 数组或 JSONL，字段同 tx add；全部校验通过才会提交）
echo '[{"type":"payout","amount":12,"category":"早午晚餐","account":"现金","memo":"包子"}]' | feidee-cli tx batch --dry-run

# 查询流水（默认本月；结果含 totals 汇总）
feidee-cli tx list --month this
feidee-cli tx list --from 2026-12-01 --to 2026-12-19 --type payout -c 食品酒水 -k 外卖 --limit 50
feidee-cli tx get 123456 --date 2026-12-19

# 修改（只改给出的字段；--date 为该流水原来的日期，用于快速定位）
feidee-cli tx update 123456 --amount 40 -m "牛肉面加蛋" --date 2026-12-19 --dry-run

# 删除（必须 --yes；删除前先 tx get 确认并征得用户同意；--dry-run 可预览）
feidee-cli tx delete 123456 --dry-run
feidee-cli tx delete 123456 --yes

# 报表
feidee-cli report monthly --year 2026          # 每月收入/支出/结余
feidee-cli report category --month last --type payout   # 按科目汇总
feidee-cli report assets                       # 各账户余额、净资产
feidee-cli report account 招商银行 --month this  # 单账户每日对账
```

需要给用户看表格时加 `-o table`；自己解析时保持默认 JSON。

## 账单对账

用户给出信用卡等账单、想知道哪些记了哪些漏了时：

1. 把账单整理成 CSV 或 JSON：每行 `date`（交易日）、`amount`（结算金额，扣款为正、退款/还款为负），
   有的话再带 `post_date`、`id`（账单交易标识）、`description`、`currency`、`original_amount`/`original_currency`；
   能判断科目时填 `category`（二级科目），退款填 `type: income`，还款填 `type: transfer` 和 `counter_account`。
2. `feidee-cli reconcile plan bill.json -a 信用卡账户 --save plan.json`，把 `summary` 和需要确认的行告诉用户：
   `to_add`（建议补记）、`mismatch`（金额/日期/币种对不上，或科目/对方账户/备注冲突）、`ambiguous`（多个候选）、
   `ledger_only`（账本有账单没有）。
3. 用户同意后：`feidee-cli reconcile apply plan.json --accept add --dry-run` 预览，再去掉 `--dry-run` 执行
   （已匹配的流水要补上账单描述作备注时加 `--accept memo`）。
   `mismatch` / `ambiguous` 的行要问用户，再在计划文件里写该行的 `decision`
   （`"accept"`、`"skip"`、`{"add": {...}}`、`{"match": "流水ID"}`、`{"update": "流水ID", "fields": ["amount"]}`）。
   跨币种转入（如美元账户还人民币信用卡）时还要问用户转出了多少，写进 `{"add": {"amount": 转出金额}}`。
   候选的 `diffs` 里没有 `amount` / `date`、只有 `memo` / `category` / `counter_account` 时，金额和日期是相符的：
   先判断像不像同一笔（备注「拿铁」与账单「星巴克」多半是同一笔，「蓝鲸出租车」与「纸飞机书店」不是），
   把判断一并列给用户确认；是同一笔写 `{"match": "流水ID"}`，不是就写 `{"add": {...}}` 补记。
4. `apply` 结果里状态为 `needs_review` 的行没有写入：补备注前复核发现流水已和账单对不上（金额、日期、科目、备注等被改过，或流水被删除，见 `diffs`），
   要告诉用户，确认是同一笔后写 `{"match": "流水ID", "append_memo": true}`。
5. `apply` 可以安全重跑：已成功的行会跳过，中途失败从失败的那一行继续。不要为了重试而重新 `tx add`。

## 神象云账本的差异

- ID 是字符串，原样传回即可。
- 多币种：每笔流水有 `currency`（账户币种）；外币流水另有 `book_amount`（按账本本位币折算）。
  `tx list` 的 `totals` 按本位币汇总，多币种时附 `by_currency`。向用户报告金额时带上币种。
- 跨币种转账：默认按实时汇率换算转入金额；用户说了到账金额时用 `--to-amount` 指定。
- 修改时不能清空成员 / 项目 / 商家；`export` 生成 .xlsx，会在随手记网页端「数据导出」记录里留下一条。

## 错误处理

| code | 退出码 | 处理方式 |
|---|---|---|
| `ERROR` | 1 | 其他错误，看 `message`/`hint` |
| `INVALID_ARGUMENT` | 2 | 参数问题，看 `message`/`hint` |
| `AUTH_REQUIRED` | 3 | 请用户运行 `feidee-cli auth login --open` 扫码 |
| `NOT_FOUND` | 4 | `details.candidates` 是近似候选；**不要自行猜测**，确认后用准确名称或 ID 重试 |
| `AMBIGUOUS` | 4 | `details.candidates` 中有多个匹配；按上下文选一个，用 ID 或 `一级/二级` 重试，拿不准就问用户 |
| `API_ERROR` | 5 | 随手记接口异常，`details.body` 是原始响应 |
| `NETWORK_ERROR` | 6 | 网络问题，稍后重试；写操作失败时先 `tx list` 确认没有写入再重试，避免重复记账 |

## 注意

- 金额最多两位小数，必须为正；方向由 TYPE 决定。
- 用户说"昨天午饭 30"这类话时，自己换算成具体日期时间传给 `-t`，并根据已有科目选择最贴切的二级科目；
  不确定科目或账户时先列出候选问用户。
- 删除和大批量修改属于不可逆操作，执行前向用户确认。
- `feidee-cli api PATH -d k=v` 可直接调用网页版接口，仅在现有命令不够用时用于探索。
