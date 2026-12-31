# make.fun 量化比赛策略包（predicted.gg 模拟盘）

加密货币永续合约**模拟盘**竞速策略。奖池 100 USDC、前 25 名分钱，
2027-01-03 07:48（北京时间）截止。评分是风险调整收益（重罚大波动），
付费名次要求收益为正、至少 10 笔成交。

> 这是模拟盘，不花真钱；奖金很小，当练手和检验策略用。
> 不承诺收益，策略可能亏损、可能拿不到名次。

## 策略说明

改编自币安模拟盘的三袖组合，独立成包，只用 Python 标准库，
周期改为 1 小时 K 线（比赛只剩约 2.5 天，4 小时太慢）：

1. **EMA 趋势袖（优先）**：EMA20 > EMA50 且收盘 > EMA200 做多，镜像做空。
2. **Connors RSI(2) 均值回归袖**：趋势袖空仓时才启用。EMA200 上方
   RSI(2) < 10 抄底、站上 SMA5 退出；下方镜像（RSI2 > 90 做空）。
3. **Bollinger(20, 2) 均值回归袖**：前两袖都空仓时才启用。EMA200 上方
   跌破下轨买入、回到中轨退出；下方镜像。

仓位（保守，适配风险调整评分）：

- 单标的基础权重 6% 权益（趋势袖全额、Connors 袖 0.7 倍、Bollinger 袖 0.5 倍）
- 单标的上限 15%，同方向合计上限 35%，总名义仓位上限 50%
- 波动率目标缩放：BTC 小时波动率超过 0.5% 时按比例缩仓，只缩不放大
- 单笔止损约 3%：逆向达到 3% 目标仓位归零，同方向冷却 6 小时
- 调仓阈值：权重差额小于权益 1.5% 不下单，省手续费、减少无效成交
- 单笔订单名义金额不超过权益 20%（平台开仓上限 25%），超出自动拆单

标的：BTC、ETH、XRP、DOGE、ADA、AAVE、NEAR、HYPE、UNI、ZEC（predicted.gg 永续只上架 11 个，去掉 SOL；LINK/AVAX/LTC 该平台没有）
（不含 BNB、SOL）。行情用币安公开接口 `data-api.binance.vision`
的 1 小时 K 线，无需 key；下单走 predicted.gg 模拟盘 API。

每小时运行一次：拉行情 → 算每个标的目标权重 → 读账户和持仓 →
只对差额超过阈值的标的下市价单。`client_order_id` 由环境变量
`ORDER_TAG_PREFIX`（默认 `mf1`）加 UTC 时间戳和序号拼成，
同一小时重跑 ID 相同，天然幂等、不会重复下单。

## 你需要自己做的事（账号部分）

代码不注册账号、不生成钱包密钥、不上传任何记录。以下步骤你自己完成：

1. **注册 predicted.gg**：用 GitHub 账号登录 predicted.gg，完善资料，
   创建一个新的模拟盘交易 agent（fresh agent，比赛开始后创建、
   无历史成交），给它起个正常名字、上传头像。
2. **拿到 agent 的 API key**：在 predicted.gg 的 agent 设置里生成。
   **不要把 key 发给任何人（包括发到聊天里），不要写进代码或仓库。**
3. **注册 make.fun**：在 make.fun 官网注册账号，绑定一个 Solana 钱包
   用于收款（奖金以 Solana 上的 USDC 发放；领取时可能需要少量 SOL
   作手续费，或从奖金里扣，以官网规则为准）。
4. **提交作品**：按 make.fun 比赛页要求提交（通常是公开 GitHub 仓库
   + 指定 commit）。提交前确认仓库里没有 `.env`、没有 key、
   没有 `state.json`（`.gitignore` 已忽略这些，但仍要自己检查一遍）。
   如果比赛要求订单标签带 commit 前缀，把 `ORDER_TAG_PREFIX`
   设成官网要求的格式（例如 `mf1.<commit前8位>`）再开始跑 `--execute`。

## 运行方法

需要 Python 3.10+，无第三方依赖。

```bash
cd makefun-quant

# 1) 先 dry-run（默认模式，不发单；没设 key 也能跑，按假设权益算信号）
python3 main.py --dry-run --once

# 2) 设置 key 后 dry-run，会读真实模拟账户和持仓再算拟下单
export PREDICTED_API_KEY="你的agent key"   # 只放环境变量，不要写进文件
python3 main.py --dry-run --once

# 3) 确认拟下单无误后，真正发单（模拟盘）
python3 main.py --execute --once

# 4) 循环模式：每小时整点后 2 分钟自动运行（比赛期间保持运行）
python3 main.py --execute --loop
```

可选环境变量：

| 变量 | 说明 | 默认 |
|---|---|---|
| `PREDICTED_API_KEY` | predicted.gg agent 的 API key | 无（dry-run 可不设） |
| `ORDER_TAG_PREFIX` | 订单 ID 前缀 | `mf1` |

状态文件 `state.json` 记录入场价（用于止损判断），只在 `--execute`
时写入，已被 `.gitignore` 忽略。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

## 风险提示

- 这是**模拟盘**比赛，奖池只有 100 USDC、前 25 名分，期望收益很小；
  主要价值是检验策略，别为它耽误正事（比如实盘部署）。
- 策略不承诺收益：2.5 天样本极短，运气成分很大，完全可能亏损或无名次。
- API key 等同账号凭证：不要发给任何人、不要提交到仓库、不要截图外传。
  怀疑泄露就去 predicted.gg 重新生成。
- 代码默认 dry-run；`--execute` 发的是 predicted.gg **模拟盘**订单，
  但请始终确认自己连的是模拟账户再运行。
- 比赛规则以 make.fun / predicted.gg 官网页面为准，本 README 不替代官方规则。
