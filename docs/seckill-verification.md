# 秒杀链路验证

## 单机并发建单

1. 按 [README 的本地启动步骤](../README.md#6-本地启动) 启动独立测试环境。从仓库根目录打开 MySQL 客户端，在一个新库中执行以下语句，再启动应用预热库存。基础 SQL 含旧版的零日期默认值，因此只在当前导入会话里调整 SQL 模式。演示券 ID 为 `100`，库存为 `100`。

   ```sql
   CREATE DATABASE hmdp DEFAULT CHARACTER SET utf8mb4;
   USE hmdp;
   SET SESSION sql_mode = 'NO_ENGINE_SUBSTITUTION';
   source src/main/resources/db/hmdp.sql;
   source src/main/resources/db/migration/V2__seckill_consistency.sql;
   source src/main/resources/db/demo/V3__demo_seckill.sql;
   ```
2. 准备 Python 3.8+ 和 `redis-cli`。Redis 开了密码时，在本地设置 `REDISCLI_AUTH`。脚本连接本机应用和 Redis，默认端口为 `8081` 和 `6379`。
3. 运行以下命令。若 `redis-cli` 未加入 PATH，可通过 `--redis-cli` 传入其可执行文件路径。

   ```sh
   python scripts/seckill_check.py --voucher 100 --users 200
   ```

脚本在测试 Redis 中写入短期验证码，通过登录 API 建立独立测试会话，然后让 200 个账号各提交一次请求。预期 100 个受理、100 个返回库存不足，所有受理订单都能通过结果接口查到。脚本还会检查订单 ID 是否重复、Redis 剩余库存、已购用户数和扣减流水数。断言失败会以非零状态退出。

每轮使用一张没有历史订单和 Redis 流水的券。重复运行时创建新的测试券，重启应用预热库存，再将新 ID 传给 `--voucher`。测试账号和订单会留在测试库中。

订单全部创建后，可用 MySQL 和 Redis 再核一次落库结果与待确认消息。

```sql
SELECT v.stock AS db_stock,
       COUNT(o.id) AS orders,
       COUNT(DISTINCT o.user_id) AS distinct_buyers
FROM tb_seckill_voucher v
LEFT JOIN tb_voucher_order o ON o.voucher_id = v.voucher_id
WHERE v.voucher_id = 100
GROUP BY v.voucher_id, v.stock;
```

```sh
redis-cli XPENDING seckill:outbox seckill-outbox-cg
```

演示券预期 `db_stock=0`、`orders=100`、`distinct_buyers=100`，转发完毕后 outbox 的待确认条数为 `0`。

## 验证 Broker 短暂中断后的重投

1. 在独立测试环境中准备一张新券。保持 CityLife 和 Redis 运行，停止 RocketMQ Broker。
2. 用一个测试账号触发秒杀，并给结果轮询留出恢复时间，例如 `python scripts/seckill_check.py --voucher 101 --users 1 --wait-seconds 150`，其中 `101` 替换为新券 ID。
3. 在另一个终端观察 `XPENDING seckill:outbox seckill-outbox-cg`。看到待确认消息后恢复 Broker。转发器默认在消息空闲至少 60 秒后认领重投。
4. 等待脚本确认订单创建，核对 MySQL 有且仅有一条订单，Redis 与 MySQL 库存各减一，待确认消息最终归零。可用 Relay 的转发失败和成功日志确认走过重投路径。

这两组检查覆盖并发建单和 outbox 重投。取消订单后的库存回补跨 Redis 与 MySQL，属于独立的故障场景。

## 复跑记录

2026-12-07 使用 JDK 21、MySQL 8.0.44、Redis 5.0.14.1 和 RocketMQ 4.9.8 在独立本机环境复跑。

- 200 个账号请求 100 张券。100 个请求受理并落库，100 个返回库存不足，MySQL 和 Redis 库存均为 `0`，待确认消息为 `0`。
- Broker 停止时，outbox 有 1 条待确认消息。Broker 恢复后，Relay 认领消息并转发，MySQL 新增 1 条订单，MySQL 和 Redis 库存均从 `100` 降到 `99`，待确认消息归零。
