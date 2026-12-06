## 1. 定位、优点与边界

Kafka 是分布式、分区、多副本的发布订阅消息系统。它最初为日志聚合设计，现在常见于：

- 日志、埋点、指标采集
- 流处理（Kafka Streams / Flink）
- CDC、数据同步、数据湖入湖
- 削峰填谷、系统解耦
- 事件驱动架构

### 1.1 优点

| 能力 | 原因 |
|---|---|
| 高吞吐 | 分区并行、顺序写、Page Cache、零拷贝、批量 + 压缩 |
| 低延迟 | 批量参数可调、Page Cache、sendfile零拷贝，端到端可做到毫秒级 |
| 高伸缩 | Topic 拆成多个 Partition，分散到多 Broker，可水平扩容 |
| 高可靠 | 多副本 + ISR + `acks=all`；生产建议 RF=3、`min.insync.replicas=2` |
| 可回溯 | 消息按 offset 持久化，消费者可以重置位点重放 |
| 生态完整 | Connect、Streams、ksqlDB、各类监控和 Connector |

### 1.2 边界与缺点

- **没有原生延迟消息**：不像 RocketMQ 有 18 个延迟等级。需要外部调度、多级 Topic 等方案
- **没有 Broker 端消费重试和死信队列**：Producer 有发送重试，但消费失败后的重投、重试队列、DLQ 要应用层自己实现。
- **没有复杂路由**：不像 RabbitMQ 有 direct/fanout/topic/headers 交换机和 binding。
- **分区数不是无限扩**：分区过多会带来文件句柄、内存、元数据、Leader 选举、Rebalance 和故障恢复成本。
- **不适合超大消息**：默认单条 1MB 左右，大消息要走压缩、拆包或「消息体外置 + 传引用」。
- **运维有门槛**：副本重分配、分区扩容、监控 lag、KRaft/ZooKeeper 迁移都需要经验。


Kafka 适合高吞吐、可回溯、分区内有序的流式场景，比如日志、埋点、CDC、流处理。如果业务强依赖延迟消息、事务消息回查、复杂路由或逐条 ACK，RocketMQ / RabbitMQ 更合适

---

## 2. 架构全景

### 2.1 组件

```
                        ┌──────────────────────────────┐
                        │   Controller / KRaft Quorum  │
                        │   （ZK 模式或 3/5 控制器）    │
                        └──────────────┬───────────────┘
                                       │ 元数据、选举、ISR 变更
        ┌───────────────┬──────────────┼──────────────┬───────────────┐
        ▼               ▼              ▼              ▼               ▼
   ┌─────────┐    ┌─────────┐    ┌─────────┐    ┌─────────┐
   │ Broker0 │    │ Broker1 │    │ Broker2 │    │ Broker3 │  ...
   │ P0(L)   │    │ P0(F)   │    │ P1(L)   │    │ P1(F)   │
   │ P1(F)   │    │ P1(L)   │    │ P0(F)   │    │ P0(L)   │
   └─────────┘    └─────────┘    └─────────┘    └─────────┘
        ▲               ▲
        │ produce/fetch │
   ┌────┴────┐     ┌────┴─────┐
   │Producer │     │Consumer  │
   └─────────┘     └──────────┘
```

| 组件 | 职责 |
|---|---|
| Producer | 序列化、选分区、攒批、发送、重试、幂等/事务 |
| Broker | 存储消息、维护副本、处理 Produce/Fetch 请求 |
| Controller | 集群元数据、Topic 增删、分区 Leader 选举、ISR 变更、副本重分配 |
| ZooKeeper / KRaft | 元数据存储与 Controller 选举；4.0 起只支持 KRaft |
| Consumer | 拉取消息、维护消费位点、消费组与 Rebalance |
| Group Coordinator | 某个 Broker，负责消费组成员管理、位移提交、Rebalance 协调 |

### 2.2 核心概念

| 概念 | 说明 |
|---|---|
| Topic | 消息的逻辑分类，类似表 |
| Partition | Topic 的物理分片，是并行、有序、副本的最小单位 |
| Replica | 分区的副本；一主多从 |
| Leader | 对外提供读写的主副本 |
| Follower | 从 Leader 拉取数据，保持同步；Leader 挂了可参与选举 |
| ISR | In-Sync Replicas，与 Leader 保持同步的副本集合（含 Leader） |
| Offset | 分区内消息的唯一递增编号 |
| Consumer Group | 消费组；同组内一个分区只能被一个消费者消费 |
| Coordinator | 负责该消费组的成员管理和 offset 提交的 Broker |
| Rebalance | 消费组成员或订阅变化后，重新分配分区的过程 |

### 2.3 一条消息的完整链路

1. Producer 向任意 Broker 发 `MetadataRequest`，拿到 Topic 各分区的 Leader。
2. 消息序列化，按 key 选分区。
3. 写入 `RecordAccumulator`，按分区攒成 Batch。
4. Sender 线程把 Batch 发给对应 Leader Broker。
5. Leader 追加到分区日志的 Page Cache，分配 offset。
6. Follower 主动向 Leader 发 Fetch 请求拉取，追加到本地日志。
7. Leader 根据 ISR 中所有副本的 LEO 推进 HW。
8. 根据 `acks` 决定何时给 Producer 响应。
9. Consumer 向 Leader 发 Fetch 请求（KIP-392 后也支持就近读 Follower）。
10. Consumer 处理消息，向 Coordinator 提交 offset 到 `__consumer_offsets`。


### 2.4 Controller

**ZooKeeper 模式（≤3.x）**

- 每个 Broker 启动时在 ZK 创建临时节点 `/controller`，第一个成功的成为 Controller。
- Controller 监听 ZK 中的 Broker 上下线、Topic 变化，并向其他 Broker 推送元数据。
- Controller 与 ZK 的会话过期会触发重新选举。

**KRaft 模式（3.3 生产可用，4.0 唯一模式）**

- 一组 Controller 节点组成 Raft 仲裁（通常 3 或 5 个），选举出 Active Controller。
- 元数据写入内部 Topic `__cluster_metadata`，Broker 从 Controller 拉取元数据。
- 不再依赖 ZooKeeper，Controller 故障切换更快，支持更多分区。

**Controller 的职责**

- 分区 Leader 选举
- ISR 变更
- Topic 创建/删除
- 分区副本重分配
- Broker 上下线处理
- 集群级配置和 ACL 变更

> 面试追问：「为什么只能有一个 Controller？」——避免脑裂。ZK 模式靠临时节点和 epoch  fencing，KRaft 靠 Raft 任期和元数据日志。

### 2.5 元数据请求

- Producer / Consumer 先向「负载最小的节点」发 `MetadataRequest`。
- 返回 Topic → Partition → Leader → Broker 地址。
- `metadata.max.age.ms` 默认 5 分钟强制刷新；遇到 `LeaderNotAvailable`、`NotLeaderForPartition` 等错误也会刷新。

---

## 3. 存储模型

### 3.1 目录结构

```
kafka-logs/
└── topic-order-0/
    ├── 00000000000000000000.log        ← 消息本体，按 offset 顺序追加
    ├── 00000000000000000000.index      ← offset → 物理位置（稀疏索引）
    ├── 00000000000000000000.timeindex  ← timestamp → offset
    ├── 00000000000000000000.snapshot
    ├── leader-epoch-checkpoint         ← Leader Epoch 与起始 offset
    └── partition.metadata
```

- 一个 Partition 对应一个目录。
- 目录内按 Segment 切分，文件名是 Segment 的起始 offset（20 位补零）。
- 只有最后一个 Segment 是 Active Segment，可写；其余只读。

### 3.2 写路径

1. Producer 的 Batch 到达 Leader。
2. 追加到 Active Segment 的 `.log` 文件末尾。
3. 分配 offset（单调递增）。
4. 每隔 `index.interval.bytes`（默认 4KB）写一条稀疏索引到 `.index`。
5. 数据先落在 OS Page Cache，由内核刷盘；Kafka 默认不每条 `fsync`。
6. 达到 `log.segment.bytes`（默认 1GB）或 `log.roll.ms` 后滚动新 Segment。

> 关键点：Kafka 的持久化主要靠「多副本 + Page Cache + 顺序写」，不是靠每条 fsync。单副本 + 断电仍可能丢 Page Cache 中的数据。

### 3.3 读路径

1. Consumer 发 `FetchRequest`，带上每个分区的 fetch offset。
2. Broker 在 `.index` 中二分查找，定位到不大于目标 offset 的最近索引项。
3. 从该物理位置开始顺序扫描 `.log`，直到凑够数据或到达 HW。
4. 通过零拷贝把数据从 Page Cache 直接送到 Socket。

相关参数：

| 参数 | 默认值 | 作用 |
|---|---|---|
| `fetch.min.bytes` | 1 | 至少攒够多少字节才返回，太小会增加请求数 |
| `fetch.max.wait.ms` | 500 | 数据不够时最多等多久（长轮询） |
| `max.partition.fetch.bytes` | 1MB | 单分区单次最多返回多少 |
| `fetch.max.bytes` | 50MB | 单次 Fetch 响应总上限 |
| `max.poll.records` | 500 | 一次 `poll()` 最多返回多少条 |

### 3.4 索引

| 文件 | 结构 | 作用 |
|---|---|---|
| `.index` | 相对 offset（4B）+ 物理位置（4B） | 按 offset 快速定位 |
| `.timeindex` | timestamp（8B）+ 相对 offset（4B） | 按时间查找 offset |
| `.txnindex` | 事务索引（使用事务时） | 定位 aborted 事务 |

- 索引是**稀疏**的，不是每条消息都记。
- 查找过程：二分索引 → 得到近似位置 → 顺序扫描日志。
- `index.interval.bytes` 控制稀疏程度，默认 4096。

### 3.5 日志清理

| 策略 | 行为 | 适用 |
|---|---|---|
| `delete` | 按时间/大小删除旧 Segment | 普通消息、日志 |
| `compact` | 按 key 保留每个 key 的最新 value | CDC、状态变更、KTable |
| `compact,delete` | 两者同时 | 既要保留最新状态又要过期清理 |

**Compact 细节**

- 只对同一 key 保留最后一条 value。
- 删除标记（tombstone，value=null）会保留 `delete.retention.ms`（默认 24h）后再清理。
- 后台 Cleaner 线程按 `min.cleanable.dirty.ratio`（默认 0.5）触发。
- Compact 不改变 offset，只删除旧记录，所以消费位点仍然有效。

相关参数：`log.retention.hours=168`（7 天）、`log.retention.bytes=-1`、`log.segment.bytes=1GB`、`log.retention.check.interval.ms=300000`。

### 3.6 消息格式（RecordBatch v2）

Kafka 0.11 之后使用 RecordBatch v2，一个 Batch 包含：

| 字段 | 作用 |
|---|---|
| BaseOffset | 批次第一条消息的 offset |
| BatchLength | 批次长度 |
| PartitionLeaderEpoch | Leader 任期，用于故障恢复 |
| Magic | 格式版本 |
| CRC | 校验 |
| Attributes | 压缩类型、时间戳类型、事务标记、控制标记 |
| LastOffsetDelta | 批次内最后一条相对 offset |
| FirstTimestamp / MaxTimestamp | 时间戳 |
| ProducerId / ProducerEpoch | 幂等/事务使用 |
| BaseSequence | 批次内第一条消息的序列号 |
| Records | 实际消息，变长编码 |

- 压缩以 Batch 为单位，Broker 通常直接透传压缩数据，不解压。
- 批量越大，压缩比越高，网络和磁盘越省。

### 3.7 磁盘可靠性

- Kafka 默认 `flush.messages=Long.MAX_VALUE`、`flush.ms=Long.MAX_VALUE`，即不主动 fsync。
- 可靠性靠副本：RF=3 + `acks=all` + `min.insync.replicas=2`。
- 单副本场景下，OS 崩溃或断电可能丢失 Page Cache 中未刷盘的数据。
- 可以调小 `flush.messages` 强制刷盘，但吞吐会明显下降。

---

## 4. 副本与高可用

### 4.1 AR、ISR、OSR

| 概念 | 含义 |
|---|---|
| AR（Assigned Replicas） | 分区分配到的所有副本 |
| ISR（In-Sync Replicas） | 与 Leader 保持同步的副本集合，**包含 Leader** |
| OSR（Out-of-Sync Replicas） | AR - ISR，落后太多的副本 |

ISR 维护规则：

- Follower 的 LEO 落后 Leader 不超过 `replica.lag.time.max.ms`（默认 30s），就在 ISR 中。
- 落后超过阈值 → 被移出 ISR（ISR 收缩）。
- 追上来后 → 重新加入 ISR（ISR 扩张）。
- ISR 变更由 Leader 上报 Controller，写入元数据。

> 旧版本还有 `replica.lag.max.messages`（按消息条数判断），0.10 之后移除了，只保留时间维度。

### 4.2 LEO、HW、LSO

| 概念 | 含义 |
|---|---|
| LEO（Log End Offset） | 下一条要写入的位置，即日志末尾 |
| HW（High Watermark） | ISR 中所有副本 LEO 的最小值；消费者最多读到 HW |
| LSO（Last Stable Offset） | `read_committed` 消费者能读到的最远位置；等于最小未提交事务的起始 offset |

```
Leader   : [0][1][2][3][4][5]     LEO=6
Follower : [0][1][2][3]           LEO=4
                        ▲
                       HW=4
消费者最多读到 offset 3
```

Follower 追上后：

```
Leader   : [0][1][2][3][4][5]     LEO=6
Follower : [0][1][2][3][4][5]     LEO=6
                        ▲
                       HW=6
消费者可以读到 offset 5
```

> 面试高频：「为什么消费者只能读到 HW？」
>
> 因为 HW 之前的消息已经被 ISR 中所有副本确认，即使 Leader 挂了，新 Leader 也一定持有这些数据。HW 之后的消息可能只存在于 Leader，未完成复制，读了可能在故障后消失。

### 4.3 副本同步流程

1. Follower 向 Leader 发 `FetchRequest`，带上自己的 LEO。
2. Leader 返回从该 LEO 开始的消息。
3. Follower 追加到本地日志，LEO 前进。
4. Follower 下一次 Fetch 带上新的 LEO。
5. Leader 更新该 Follower 的 LEO，重新计算 `HW = min(ISR 中所有 LEO)`。
6. Follower 从 Fetch 响应中得知新的 HW。

相关参数：

| 参数 | 默认值 | 作用 |
|---|---|---|
| `replica.lag.time.max.ms` | 30000 | 超过多久没跟上就踢出 ISR |
| `replica.fetch.max.bytes` | 1MB | 单次副本 Fetch 上限 |
| `replica.fetch.wait.max.ms` | 500 | 副本 Fetch 最长等待 |
| `num.replica.fetchers` | 1 | 每个 Broker 的副本拉取线程数 |
| `replica.fetch.min.bytes` | 1 | 副本 Fetch 最小字节 |

### 4.4 Leader 选举

1. Controller 感知 Broker 下线（ZK 临时节点消失 / KRaft 心跳超时）。
2. 对该 Broker 上的所有 Leader 分区，从 ISR 中选一个新 Leader。
3. 优先选 `preferred replica`（AR 列表中的第一个），便于负载均衡。
4. 通过元数据把新 Leader 推给所有 Broker。
5. Producer / Consumer 收到 `NotLeaderForPartition` 后刷新元数据并重试。

**ISR 为空时**

- `unclean.leader.election.enable=false`（默认）：分区不可用，等 ISR 副本恢复。
- `unclean.leader.election.enable=true`：从 OSR 中选一个副本当 Leader，**可能丢消息**。

> 生产务必 `false`。这是「可用性 vs 一致性」的取舍：宁可分区短暂不可用，也不要选一个落后副本导致数据丢失。

### 4.5 HW 截断与 Leader Epoch

**旧机制（仅靠 HW）的问题**

- Follower 重启后，会把自己截断到 HW。
- 如果 Leader 切换，新 Leader 的 HW 可能比旧 Leader 小，导致已提交数据被截断或重复。
- 极端情况下会出现数据丢失或副本间数据不一致。

**Leader Epoch（KIP-320）**

- 每个 Leader 任期有一个递增的 epoch。
- Follower 记录每个 epoch 的起始 offset 到 `leader-epoch-checkpoint`。
- 重启后向 Leader 询问各 epoch 的起始 offset，找到第一个分歧点，只截断分歧之后的数据。
- 避免「一刀切截断到 HW」造成的数据丢失。

### 4.6 `acks` × `min.insync.replicas`

| `acks` | 行为 | 丢消息风险 | 适用 |
|---|---|---|---|
| `0` | 发出即认为成功，不等待 Broker | 最高 | 日志、可丢场景 |
| `1` | Leader 写入本地日志即 ACK | Leader 挂且未复制 → 丢 | 一般场景 |
| `all` / `-1` | ISR 中所有副本都写入才 ACK | 低（需配合 `min.insync.replicas`） | 生产 |

**`min.insync.replicas` 的作用**

- 只有 ISR 大小 ≥ `min.insync.replicas` 时，`acks=all` 的写入才被接受。
- 否则 Producer 收到 `NotEnoughReplicasException` 或 `NotEnoughReplicasAfterAppendException`。
- 典型配置：RF=3、`min.insync.replicas=2`、`acks=all` → 允许挂 1 台，仍不丢消息。
- 如果 `min.insync.replicas=1`，ISR 可能只剩 Leader，`acks=all` 退化成 `acks=1`。

> 面试高频：「`acks=all` 就一定不丢吗？」
>
> 不一定。还要看 `min.insync.replicas`、副本数、是否允许 unclean 选举。`acks=all` + `min.insync.replicas=2` + RF=3 + `unclean.leader.election.enable=false` 才是完整的生产配置。

### 4.7 故障场景推演

| 场景 | 影响 | Kafka 的行为 |
|---|---|---|
| 一个 Follower 挂了 | 无 | 移出 ISR，Leader 继续读写；恢复后追平重新加入 |
| Leader 挂了，ISR 还有其他副本 | 短暂不可用 | Controller 从 ISR 选新 Leader；客户端刷新元数据重试 |
| Leader 和部分 Follower 挂了，ISR 为空 | 分区不可用 | `unclean=false` 时等待；`unclean=true` 时可能丢数据 |
| 整个 Broker 挂了 | 该 Broker 上的分区受影响 | 其他副本接管；副本不足时写入可能失败 |
| 磁盘损坏 | 该副本数据丢失 | 从其他副本重新同步；若 RF=1 则数据丢失 |
| 机架断电 | 同机架副本全挂 | 需要 `broker.rack` 做机架感知，副本跨机架分布 |

### 4.8 为什么 Kafka 不用多数派（Raft）

- 多数派要求超过半数副本确认，写入延迟和副本数成本更高。
- Kafka 用 ISR：只要 ISR 中所有副本确认即可，ISR 可以只剩 2 个副本，吞吐更好。
- 代价是：必须正确配置 `min.insync.replicas` 和 `unclean.leader.election.enable`，否则可能丢数据。
- 可以理解为「Kafka 把一致性的一部分责任交给了配置」。

---

## 5. 生产者

### 5.1 发送流程

```
KafkaProducer.send()
  → Interceptor（拦截器）
  → Serializer（序列化）
  → Partitioner（选分区）
  → RecordAccumulator（每个分区一个 Batch 队列）
  → Sender 线程
  → NetworkClient
  → Broker Leader
```

关键点：

- `send()` 是异步的，返回 `Future<RecordMetadata>`；`flush()` 等待全部完成。
- `RecordAccumulator` 按分区维护批次，Batch 满了或 `linger.ms` 到了才发送。
- `max.block.ms` 控制元数据拉取或缓冲区满时的阻塞上限，超时抛 `TimeoutException` / `BufferExhaustedException`。

### 5.2 分区策略

| key | 策略 |
|---|---|
| key != null | `murmur2(key) % numPartitions`，同一 key 固定同一分区 |
| key == null | 2.4 之前随机/轮询；2.4 之后 Sticky Partitioner，攒满一个 Batch 再换分区 |
| 自定义 | 实现 `Partitioner` 接口，按业务字段路由 |

> 顺序性的基础：同一业务 key（orderId、userId）进同一分区。

### 5.3 批处理与缓冲

| 参数 | 默认值 | 作用 |
|---|---|---|
| `batch.size` | 16KB | 单分区 Batch 大小；太小浪费，太大增加延迟 |
| `linger.ms` | 0 | 最多等多久再发送；调大提高吞吐，增加延迟 |
| `buffer.memory` | 32MB | Producer 总缓冲区 |
| `max.block.ms` | 60s | 缓冲区满/元数据不可用时的阻塞上限 |
| `compression.type` | none | 压缩算法：gzip/snappy/lz4/zstd |

**权衡**：`batch.size` 和 `linger.ms` 是吞吐 vs 延迟的旋钮。日志场景可以调大，交易场景保持较小。

### 5.4 `acks`、重试与超时

| 参数 | 默认值 | 说明 |
|---|---|---|
| `acks` | `all`（3.0+） | 0/1/all |
| `retries` | `2147483647`（幂等开启时） | 可重试错误的最大重试次数 |
| `retry.backoff.ms` | 100 | 重试间隔 |
| `delivery.timeout.ms` | 120s | 从 `send()` 到最终成功的总时限，包含重试 |
| `request.timeout.ms` | 30s | 单次请求超时 |
| `max.in.flight.requests.per.connection` | 5 | 单连接未确认请求数 |

约束：`delivery.timeout.ms >= linger.ms + request.timeout.ms`。

### 5.5 幂等生产者

**解决什么问题**：Producer 重试导致 Broker 收到重复消息。

**原理**

- Broker 为每个 Producer 分配 `PID`（Producer ID）。
- 每个分区维护一个单调递增的 `sequence number`。
- Broker 缓存每个 `(PID, partition)` 的最近序列号，重复批次直接丢弃。
- 每个 Batch 带 `ProducerId`、`ProducerEpoch`、`BaseSequence`。

**限制**

- 只保证**单个 Producer 会话、单个分区**内的幂等。
- Producer 重启后 PID 变化，无法跨会话去重。
- 需要 `acks=all`、`retries>0`、`max.in.flight<=5`。

**配置**

```properties
enable.idempotence=true      # 3.0+ 默认 true
acks=all
max.in.flight.requests.per.connection=5
```

> 面试追问：「幂等生产者能保证不重复吗？」
>
> 只能保证 Producer 重试不产生重复，不能保证业务层不重复。Consumer 崩溃后重新消费、跨 Producer 会话、跨分区都不在幂等范围内。端到端不重复仍然要靠业务幂等。

### 5.6 事务

**解决什么问题**：跨分区、跨会话的原子写入，以及「消费-处理-生产」的 Exactly-Once。

**核心角色**

- `transactional.id`：应用级事务 ID，跨 Producer 重启保持不变。
- Transaction Coordinator：`__transaction_state` 某个分区的 Leader，按 `transactional.id` 哈希选择。
- `__transaction_state`：内部 Topic，存储事务状态。
- Control Batch：事务的 COMMIT/ABORT 标记，写入涉及的分区。

**流程**

```
1. initTransactions()
   → InitProducerId
   → Coordinator 分配 PID + epoch（同一 transactional.id 的新 Producer 会 fence 旧的）

2. beginTransaction()

3. send()
   → 第一次写某个分区时，AddPartitionsToTxn

4. 写数据（Batch 带事务标记）

5. sendOffsetsToTransaction()   // 消费-转换-生产场景
   → 把消费 offset 也纳入事务

6. commitTransaction() / abortTransaction()
   → Coordinator 写 PREPARE/COMMIT/ABORT 到 __transaction_state
   → 向各分区写 Control Batch
```

**消费端可见性**

- `isolation.level=read_uncommitted`（默认）：能读到未提交事务的数据。
- `isolation.level=read_committed`：只能读到 LSO 之前、已提交的数据；aborted 数据被过滤。

**Fencing**

- 同一个 `transactional.id` 启动新 Producer 时，epoch 增加。
- 旧 Producer 再写入会收到 `ProducerFencedException`，防止脑裂。

**EOS 的边界**

- Kafka 事务保证的是「Kafka 内部」的 Exactly-Once。
- 如果下游是 MySQL、ES、对象存储，要么下游支持幂等写入，要么用支持两阶段提交的 Connector。
- 工程上更常见的是「at-least-once + 幂等消费 = effectively once」。

### 5.7 压缩

| 算法 | 特点 |
|---|---|
| gzip | 压缩比高，CPU 开销大 |
| snappy | 速度快，压缩比一般 |
| lz4 | 速度快，常用 |
| zstd | 压缩比和 CPU 平衡好，推荐 |

- Producer 端压缩，Broker 默认 `compression.type=producer` 直接透传。
- 压缩以 Batch 为单位，Batch 越大压缩比越高。
- 解压发生在 Consumer 端。

### 5.8 常见异常

| 异常 | 原因 | 处理 |
|---|---|---|
| `TimeoutException` | `delivery.timeout.ms` 内未完成 | 检查 Broker、网络、重试配置 |
| `RecordTooLargeException` | 超过 `max.request.size` / `message.max.bytes` | 压缩、拆包、外置消息体 |
| `NotEnoughReplicasException` | ISR 小于 `min.insync.replicas` | 等副本恢复或调整副本数 |
| `BufferExhaustedException` | `buffer.memory` 满且阻塞超时 | 调大缓冲区、降低发送速率 |
| `ProducerFencedException` | 同一 `transactional.id` 有新实例 | 确认旧实例已停止 |
| `OutOfOrderSequenceException` | 幂等序列号异常 | 通常是 Producer 状态损坏，重启 |
| `UnknownTopicOrPartitionException` | 元数据过期/Topic 不存在 | 刷新元数据、检查 Topic |

### 5.9 生产者参数速查

```properties
bootstrap.servers=broker1:9092,broker2:9092
acks=all
enable.idempotence=true
retries=2147483647
max.in.flight.requests.per.connection=5
batch.size=32768
linger.ms=5
buffer.memory=67108864
compression.type=lz4
delivery.timeout.ms=120000
request.timeout.ms=30000
```

---

## 6. 消费者与消费组

### 6.1 Pull 模型

Kafka Consumer 是**拉模式**：

- Consumer 主动发 `FetchRequest`，自己控制消费速率。
- 通过 `fetch.min.bytes` + `fetch.max.wait.ms` 实现长轮询：数据不够时 Broker 把请求挂起（Purgatory），最多等 `fetch.max.wait.ms`。
- 好处：消费者不会被压垮，支持批量、回溯、按需消费。
- 坏处：没有数据时会空转；长轮询缓解了这个问题。

> 面试追问：「为什么 Kafka 不用推模式？」
>
> 推模式由 Broker 决定速率，容易压垮慢消费者，也不太支持批量拉取和回溯。拉模式把节奏交给消费者，更适合流式处理和离线回放。

### 6.2 Offset 管理

| 概念 | 含义 |
|---|---|
| Position | Consumer 下一条要拉取的 offset（内存中） |
| Committed Offset | 已提交的消费位点，存在 `__consumer_offsets` |
| `__consumer_offsets` | 内部 Topic，默认 50 分区，compact 清理 |
| `auto.offset.reset` | 没有已提交 offset 或 offset 越界时的策略：earliest/latest/none |

**提交方式**

| 方式 | 行为 | 语义 |
|---|---|---|
| 自动提交 | `enable.auto.commit=true`，每 `auto.commit.interval.ms`（5s）在 poll 中提交 | 可能 at-most-once（先提交后处理） |
| 手动同步 | `commitSync()` | 处理完再提交，at-least-once |
| 手动异步 | `commitAsync()` | 性能好，但失败不会自动重试；通常在 revoke 时配合 `commitSync()` |

**自动提交的坑**

- 自动提交发生在 `poll()` 里，提交的是「已经拉取到的位置」，不是「已经处理完的位置」。
- 如果处理是异步的，提交后处理失败 → 消息丢失。
- Rebalance 前自动提交也可能把未处理的消息提交掉。

**offset 过期**

- `offsets.retention.minutes` 默认 10080（7 天）；消费组长期无成员，offset 会被清理。
- 清理后重新消费，`auto.offset.reset` 决定从 earliest 还是 latest 开始 → 可能大量重复或漏读。

### 6.3 消费组与分区分配

- 同一个 Consumer Group 内，**一个分区只能被一个消费者消费**。
- 消费者数 > 分区数时，多出来的消费者空闲。
- 不同 Consumer Group 之间互不影响，各自维护 offset。

**分配策略**

| 策略 | 特点 |
|---|---|
| Range | 按 Topic 分配，每个 Topic 的前几个消费者多分一个；多 Topic 时可能不均 |
| RoundRobin | 所有 Topic-Partition 一起轮询，较均匀 |
| Sticky | 尽量均衡，同时减少分区迁移 |
| CooperativeSticky | 增量式 Rebalance，只迁移必要的分区 |

默认 `partition.assignment.strategy=RangeAssignor,CooperativeStickyAssignor`（3.x）。要启用协作式 Rebalance，通常需要移除 RangeAssignor。

### 6.4 Rebalance

**触发条件**

- 消费者加入或离开
- 消费者订阅的 Topic 变化
- Topic 分区数变化
- Coordinator 变更
- 消费者心跳超时 / `max.poll.interval.ms` 超时

**流程（Eager）**

```
1. Consumer 发 FindCoordinator，找到 Group Coordinator
2. 所有成员发 JoinGroup
   → Coordinator 选一个 Leader Consumer
   → 等待所有成员加入或超时
3. Leader 计算分配方案，发 SyncGroup
   → Coordinator 把方案下发给所有成员
4. 成员开始 Heartbeat，按分配到的分区拉取
```

**Eager vs Cooperative**

| 模式 | 行为 | 影响 |
|---|---|---|
| Eager | 所有消费者先撤销全部分区，再重新加入 | Stop-the-world，期间不能消费 |
| Cooperative | 只撤销需要迁移的分区，增量式 | 减少停顿，但可能需要第二轮 Rebalance |

**Rebalance 的问题**

- 期间整个消费组暂停消费 → lag 上涨。
- 未提交的 offset 可能被重复消费。
- 频繁 Rebalance 会导致消费抖动。

**如何减少**

- 使用 `group.instance.id` 静态成员，重启不触发 Rebalance。
- 使用 CooperativeStickyAssignor。
- 调大 `session.timeout.ms`、`max.poll.interval.ms`，避免误判。
- 避免在 `poll()` 里做长时间同步处理；用 `max.poll.records` 控制单次处理量。
- 减少 GC 停顿和网络抖动。
- 合理设置 `group.initial.rebalance.delay.ms`（默认 3s），让成员批量加入。

### 6.5 心跳与超时

| 参数 | 默认值 | 作用 |
|---|---|---|
| `session.timeout.ms` | 45s | 超过多久没心跳，Coordinator 认为消费者死亡 |
| `heartbeat.interval.ms` | 3s | 心跳间隔，通常 < session/3 |
| `max.poll.interval.ms` | 5min | 两次 `poll()` 的最大间隔；处理太久会被踢出组 |
| `group.min.session.timeout.ms` | 6s | Broker 允许的最小 session timeout |
| `group.max.session.timeout.ms` | 30min | Broker 允许的最大 session timeout |

> 面试高频：「`session.timeout.ms` 和 `max.poll.interval.ms` 有什么区别？」
>
> `session.timeout.ms` 管的是**心跳线程**：消费者进程还活着、心跳还在发，就不会被踢。
> `max.poll.interval.ms` 管的是**业务线程**：两次 poll 之间处理太久，即使心跳正常，也会被踢出组，因为 Kafka 认为你已经卡死。
>
> 大消息处理/批量写库导致 Rebalance，通常是 `max.poll.interval.ms` 太小或单次 `max.poll.records` 太大。

### 6.6 消费语义

| 语义 | 做法 | 风险 |
|---|---|---|
| At-Most-Once | 先提交 offset，再处理 | 处理失败 → 消息丢失 |
| At-Least-Once | 先处理，再提交 offset | 处理成功但提交失败 → 重复 |
| Exactly-Once | 事务 + `read_committed`；或业务幂等 | 复杂、性能有代价 |

### 6.7 多线程消费

**推荐：一个线程一个 Consumer**

- Kafka Consumer 不是线程安全的。
- 分区分配、offset 提交都绑定在 Consumer 实例上。

**需要多线程处理时**

- 方案 A：每个线程独立 Consumer，靠分区数扩展。
- 方案 B：一个 Consumer 拉取，交给线程池处理，注意：
  - 处理完成后再按顺序提交 offset（不能提交未完成消息之后的 offset）。
  - Rebalance 时暂停拉取、处理完在途消息、提交 offset。
  - 用 `pause()` / `resume()` 控制拉取速度。
  - 同一分区要保持顺序，不能简单地把消息丢进无序线程池。

### 6.8 消费者参数速查

```properties
bootstrap.servers=broker1:9092,broker2:9092
group.id=order-consumer
group.instance.id=order-consumer-1
auto.offset.reset=earliest
enable.auto.commit=false
max.poll.records=500
max.poll.interval.ms=300000
session.timeout.ms=45000
heartbeat.interval.ms=3000
fetch.min.bytes=1
fetch.max.wait.ms=500
partition.assignment.strategy=org.apache.kafka.clients.consumer.CooperativeStickyAssignor
isolation.level=read_committed
```

---

## 7. 高性能原理

这是 Kafka 面试的必考题，建议按「六个原因 + 一个总结」来答。

### 7.1 分区并行

- 一个 Topic 拆成多个 Partition，分散到多个 Broker。
- Producer 可以并行写多个分区，Consumer 可以并行消费多个分区。
- 吞吐随分区数水平扩展。

### 7.2 顺序写

- Kafka 只追加，不随机改文件。
- 顺序写磁盘的吞吐远高于随机写，机械盘尤其明显。
- Segment 滚动而不是原地更新。

### 7.3 Page Cache

- Kafka 不自己维护堆内缓存，依赖 OS Page Cache。
- 写入先落 Page Cache，由内核异步刷盘。
- 消费者读最近数据时，很可能直接命中 Page Cache，不碰磁盘。
- JVM 堆内存可以保持较小，减少 GC 压力。

### 7.4 零拷贝（Zero-Copy）

- 传统读文件发网络：磁盘 → 内核缓冲区 → 用户缓冲区 → Socket 缓冲区 → 网卡，多次拷贝和上下文切换。
- Kafka 使用 `sendfile`：数据从 Page Cache 直接送到 Socket，不经过用户态。
- 主要优化**消费读取**和**副本同步**路径。
- 注意：开启 TLS 后，数据需要加密，零拷贝会退化。

### 7.5 批量 + 压缩

- Producer 按分区攒 Batch，减少网络请求次数。
- Broker 按 Batch 写盘，减少小 IO。
- Consumer 按 Batch 拉取，减少请求次数。
- 压缩以 Batch 为单位，Batch 越大压缩比越高。

### 7.6 网络模型

- Kafka 使用 NIO：Acceptor 线程 + 多个 Processor 线程 + 多个 RequestHandler 线程。
- 请求先入队，再由 RequestHandler 处理，避免每个连接一个线程。
- Purgatory 组件挂起暂时无法完成的请求（如 `acks=all` 等 ISR、Fetch 等 `fetch.min.bytes`），不占用线程。

### 7.7 面试答题模板

> 「Kafka 快不是单点魔法，是组合拳：
> 1）分区并行，把吞吐分散到多 Broker；
> 2）顺序追加写，避免随机 IO；
> 3）依赖 OS Page Cache，读写都走内存；
> 4）零拷贝 sendfile，消费路径不经过用户态；
> 5）批量发送 + 压缩，减少网络和磁盘 IO；
> 6）NIO + 多线程请求处理，支撑高并发连接。
> 其中零拷贝主要优化读路径，写路径靠 Page Cache 和顺序写。」

---

## 8. 可靠性：丢失、重复与 Exactly-Once

### 8.1 消息丢失的三个环节

| 环节 | 丢失原因 | 解决 |
|---|---|---|
| Producer | `acks=0/1`、`retries=0`、缓冲区满、`delivery.timeout` 太短、发送失败未处理 | `acks=all`、`retries>0`、`enable.idempotence=true`、处理回调异常、合理 `delivery.timeout.ms` |
| Broker | RF=1、`acks=1` 时 Leader 挂、unclean 选举、磁盘损坏、单副本未 fsync | RF=3、`min.insync.replicas=2`、`unclean.leader.election.enable=false`、机架感知、磁盘监控 |
| Consumer | 自动提交先于处理、处理失败但 offset 已提交、Rebalance 丢位点、offset 过期、`auto.offset.reset=latest` | 手动提交、处理完再提交、幂等处理、Rebalance 回调提交、监控 lag |

### 8.2 消息重复的场景

| 场景 | 原因 |
|---|---|
| Producer 重试 | 未开幂等，Broker 已写入但 ACK 丢失，Producer 重发 |
| Consumer 处理成功但提交失败 | 重启后从旧 offset 重新消费 |
| Rebalance | 分区转移动，未提交的 offset 被新消费者重新消费 |
| 事务回滚后重试 | 应用层重试导致重复 |
| 跨系统同步 | 上游重复推送 |

**解决**

- Producer 幂等 + 事务。
- Consumer 业务幂等：唯一键 + 唯一索引、去重表、状态机、Redis SETNX、版本号乐观锁。
- 消费逻辑设计成可重复执行（upsert、幂等接口）。

### 8.3 Exactly-Once

**Kafka 内部 EOS**

```
幂等生产者（PID + Sequence）
+ 事务（transactional.id + Transaction Coordinator）
+ 消费端 read_committed
+ sendOffsetsToTransaction（消费-转换-生产）
```

**端到端 EOS**

- Kafka → Kafka：Kafka Streams / 事务 Producer 可以做到。
- Kafka → 外部系统：
  - 下游支持幂等写入（如 MySQL upsert、ES 按 _id 覆盖）。
  - 下游支持事务/两阶段提交（如 Flink 的 TwoPhaseCommitSinkFunction）。
  - 否则只能做到 at-least-once + 业务幂等。

> 面试话术：
>
> 「Kafka 的 Exactly-Once 是分层的。Producer 幂等解决重试重复，事务解决跨分区原子写和消费位点原子提交，`read_committed` 保证消费者只读已提交数据。但端到端 EOS 还取决于下游是否幂等或支持事务，工程上更常见的是 at-least-once + 幂等消费。」

### 8.4 可靠性答题模板

> 「我按生产、Broker、消费三段答：
> 生产端 `acks=all` + 重试 + 幂等，确保消息到达 Leader 且不被重试写重；
> Broker 端 RF=3 + `min.insync.replicas=2` + 关闭 unclean 选举，确保 Leader 挂了数据还在；
> 消费端关闭自动提交，处理完再手动提交，业务做幂等，确保不丢也不重复。
> 最后用 lag 监控和端到端对账兜底。」

---

## 9. 顺序性

### 9.1 Kafka 保证的范围

- **只保证分区内有序**。
- 不保证 Topic 全局有序。
- 不保证跨分区有序。

### 9.2 如何保证局部有序

1. 消息带业务 key（orderId、userId）。
2. Producer 默认分区器按 `murmur2(key) % numPartitions` 路由，同一 key 进同一分区。
3. 消费端一个分区由一个消费者消费，单线程处理。
4. 处理完再提交 offset。
5. Producer 开启幂等，`max.in.flight<=5`，避免重试乱序。

### 9.3 哪些操作会破坏顺序

| 操作 | 后果 |
|---|---|
| 增加分区数 | key 的 hash 取模结果变化，同一 key 可能进新分区，跨变更点的顺序断裂 |
| `max.in.flight>1` 且未开幂等 + 重试 | 批次可能乱序到达 |
| 消费端多线程处理同一分区 | 处理完成顺序不确定 |
| 自定义分区器按随机/轮询 | 同一业务 key 分散到不同分区 |
| 生产者重试 + 未开幂等 | 重发批次可能插到新批次后面 |

> 分区扩容前要评估：如果有按 key 的顺序要求，扩容会导致部分 key 迁移分区，需要在低峰期做，或双写过渡、等旧数据消费完再切。

### 9.4 全局有序

- 方案：Topic 只设 1 个分区，消费端单线程。
- 代价：吞吐受限，无法水平扩展。
- 替代：分区内有序 + 下游按业务 key 做重排/状态机。

---

## 10. 延迟消息

Kafka **原生不支持**按消息设置延迟时间。不要在面试里回答「Consumer sleep 一下」——会阻塞分区、offset 不提交、重启丢消息。

### 10.1 常见方案

| 方案 | 做法 | 优点 | 缺点 |
|---|---|---|---|
| 外部调度 | DB/Redis ZSET 存到期时间，定时任务扫描后发 Kafka | 简单、可控 | 依赖外部存储，量大时扫描压力大 |
| 多级延迟 Topic | 按延迟等级分 Topic（1s/5s/30s/1m/5m/1h），到期后转发到下一级或目标 Topic | 吞吐好、实现成熟 | 等级固定，精度受限于等级 |
| 单延迟 Topic + 时间轮 | 消费端按时间戳排序，未到期 `pause()` / `seek()` | 灵活 | 实现复杂，分区内有序要求高 |
| 借力 RocketMQ/Pulsar | 延迟消息交给支持的原生 MQ | 开箱即用 | 多一套中间件 |
| Kafka Streams 定时器 | `ProcessorContext.schedule()` 做拓扑内定时 | 无需外部组件 | 只适合流处理内部，不是通用延迟消息 |

### 10.2 选型建议

- 延迟精度要求不高、量不大：外部调度（Redis ZSET / DB）。
- 量大、等级固定：多级延迟 Topic。
- 延迟是核心业务能力：直接用 RocketMQ（18 级 / 5.x 任意时间）或 Pulsar（delayed delivery）。

> 面试话术：
>
> 「Kafka 没有原生延迟消息。业务上一般用外部调度或者多级延迟 Topic；如果延迟消息是核心需求，我会在选型阶段就选 RocketMQ，而不是在 Kafka 上硬做。」

---

## 11. 分区数设计

### 11.1 怎么估算

- 目标吞吐 ÷ 单分区可承载吞吐（压测得出）。
- 消费者并行度：分区数 ≥ 期望的消费者数。
- 预留未来 1~2 年的增长。
- 考虑 Broker 数量：分区均匀分布到 Broker。

### 11.2 只能增不能减

- Kafka 不支持减少分区，因为会破坏 offset 映射和已有数据。
- 增加分区会改变 key 的 hash 取模结果，可能破坏按 key 的顺序。
- 增加分区后，旧数据的 key 可能留在旧分区，新数据进新分区。

### 11.3 分区过多的代价

| 代价 | 说明 |
|---|---|
| 文件句柄 | 每个分区每个 Segment 一组文件 |
| 内存 | 每个分区的索引、缓存、副本状态 |
| 元数据 | Controller 和 Broker 的元数据量增大 |
| Leader 选举 | Broker 故障时要选举的分区更多，恢复变慢 |
| Rebalance | 分区多，分配和迁移更慢 |
| 端到端延迟 | 批次更小、请求更多，可能增加延迟 |
| 故障恢复 | 副本同步和日志恢复时间变长 |

### 11.4 与消费者数的关系

- 消费者数 ≤ 分区数时，每个消费者至少分到一个分区。
- 消费者数 > 分区数时，多出的消费者空闲。
- 想提高消费并行度，先看分区数够不够；不够就扩分区（注意顺序影响）。

### 11.5 实践建议

- Topic 创建时显式指定分区数和副本数，不要依赖默认值。
- `auto.create.topics.enable=false`，避免误创建 1 分区 1 副本的 Topic。
- 生产环境 RF=3。
- 单 Broker 分区数控制在数千以内（视版本、硬件、磁盘而定），不要盲目堆分区。

---

## 12. 消息积压

### 12.1 如何发现

- `kafka-consumer-groups.sh --describe --group <group>` 查看 `LAG`。
- `LAG = LOG-END-OFFSET - CURRENT-OFFSET`。
- JMX 指标：`records-lag-max`、`records-consumed-rate`。
- 监控工具：Burrow、Kafka Exporter + Prometheus + Grafana。

### 12.2 常见原因

| 原因 | 表现 |
|---|---|
| 生产突增 | 入口流量上涨，消费能力不变 |
| 消费变慢 | 下游 RT 升高、数据库慢、GC、锁竞争 |
| Rebalance 频繁 | 消费反复暂停 |
| 毒消息 | 某条消息一直处理失败，阻塞分区 |
| 分区倾斜 | 某个 key 过热，单分区成为瓶颈 |
| 消费者不足 | 消费者数 < 分区数 |
| 线程模型差 | 单线程处理、同步 IO |

### 12.3 处理方案

**短期**

1. 先定位瓶颈：是消费线程、下游、网络还是磁盘。
2. 扩容消费者，上限是分区数。
3. 提高单消费者吞吐：批量处理、异步化、线程池（注意 offset 提交顺序）。
4. 处理毒消息：跳过、重试到死信、人工修复。
5. 分区倾斜：调整 key 或自定义分区器。

**紧急（积压量很大）**

1. 新建一个临时 Topic，分区数为原来的 10 倍。
2. 写一个临时转发程序，只做「读旧 Topic → 写新 Topic」，不做业务处理。
3. 临时扩容 10 倍消费者消费新 Topic。
4. 积压清完后，恢复原架构，把新 Topic 的数据转回或直接切换。

**长期**

- 增加分区数（评估 key 顺序影响）。
- 优化消费逻辑和下游。
- 容量规划、压测、告警。
- 非核心消息降级或丢弃。

### 12.4 顺序约束

- 不能简单地把一个分区的消息丢进线程池并发处理，会乱序。
- 按 key 分流到不同线程，保证同一 key 串行。
- 或者先保证不丢，再在下游做重排。

### 12.5 答题模板

> 「先看 lag 和消费速率，定位是生产突增、消费变慢、Rebalance 还是毒消息。能扩容就先把消费者加到分区数上限；同时优化消费逻辑和下游。如果积压特别大，用临时 Topic 扩 10 倍分区 + 转发程序 + 临时消费者，先清积压再恢复。最后补监控和容量规划，避免复发。」

---

## 13. 常见故障与调优

### 13.1 故障排查表

| 现象 | 可能原因 | 排查 | 处理 |
|---|---|---|---|
| Consumer Lag 持续上涨 | 消费慢、生产突增、Rebalance | 看消费速率、下游 RT、Rebalance 日志 | 扩容、优化、处理毒消息 |
| 频繁 Rebalance | `max.poll.interval` 太小、GC、网络 | Coordinator 日志、GC 日志 | 调参数、静态成员、减少单次处理量 |
| UnderReplicatedPartitions > 0 | Broker 宕机、副本同步慢、磁盘慢 | `kafka-topics --describe`、Broker 日志 | 恢复 Broker、排查磁盘/网络 |
| Producer 超时 | Broker 压力大、网络、`acks=all` 等副本 | 看 Broker 指标、ISR | 扩容、调超时、检查副本 |
| 磁盘满 | 保留时间太长、流量上涨 | 磁盘使用率 | 调 retention、扩容、清理 |
| Controller 频繁切换 | ZK 会话超时、KRaft 网络问题 | Controller 日志 | 排查网络、GC、ZK |
| 消息重复 | 重试、Rebalance、提交失败 | 消费日志、offset | 幂等、事务、调提交 |
| 消息丢失 | `acks` 配置、自动提交、unclean | 生产/消费配置 | 按第 8 章三段排查 |

### 13.2 Broker 关键参数

```properties
num.partitions=3
default.replication.factor=3
min.insync.replicas=2
unclean.leader.election.enable=false
auto.create.topics.enable=false
log.retention.hours=168
log.segment.bytes=1073741824
replica.lag.time.max.ms=30000
num.network.threads=3
num.io.threads=8
message.max.bytes=1048588
```

### 13.3 监控指标

**Broker**

- `BytesInPerSec` / `BytesOutPerSec`
- `MessagesInPerSec`
- `UnderReplicatedPartitions`
- `IsrShrinksPerSec` / `IsrExpandsPerSec`
- `ActiveControllerCount`（应为 1）
- `LeaderElectionRateAndTimeMs`
- `RequestHandlerAvgIdlePercent`
- 磁盘使用率、网络、GC

**Producer**

- `record-send-rate`
- `record-error-rate`
- `request-latency-avg`
- `batch-size-avg`
- `buffer-available-bytes`

**Consumer**

- `records-lag-max`
- `records-consumed-rate`
- `commit-latency-avg`
- `rebalance-rate-per-hour`
- `fetch-latency-avg`

### 13.4 容量规划

- 磁盘 = 每日写入量 × 保留天数 × 副本数 ÷ 压缩比。
- 网络：生产 + 副本同步 + 消费，副本同步会放大出流量。
- 分区数：按吞吐和消费者并行度估算，预留增长。
- 消费者：按单消费者处理能力和分区数规划。

---

## 14. 版本演进与新特性

| 版本 | 重要变化 |
|---|---|
| 0.8 | 引入副本机制 |
| 0.9 | 新 Consumer API、Consumer Group |
| 0.10 | Kafka Streams、消息时间戳 |
| 0.11 | 幂等生产者、事务、RecordBatch v2、EOS |
| 1.0 | 稳定性提升 |
| 2.0 | 更小的网络开销、KIP-112 等 |
| 2.4 | Sticky Partitioner、CooperativeStickyAssignor、KIP-392 就近读 |
| 2.8 | KRaft 预览 |
| 3.0 | `acks=all` / `enable.idempotence=true` 成为默认 |
| 3.3 | KRaft 生产可用 |
| 3.9 | 分层存储（Tiered Storage）GA |
| 4.0 | 移除 ZooKeeper、KIP-848 新消费组协议 GA、Share Group 早期访问 |

### 14.1 KRaft

- 用 Raft 仲裁替代 ZooKeeper。
- 元数据存 `__cluster_metadata`，Controller 和 Broker 分离或合并部署。
- 优点：部署简单、Controller 故障切换快、支持更多分区、元数据一致性更好。
- 4.0 起只支持 KRaft。

### 14.2 KIP-848 新消费组协议

- 分区分配从客户端 Leader 移到 Coordinator（服务端）。
- 增量式 reconciliation，不再全局 stop-the-world。
- 配置 `group.protocol=consumer`。
- 4.0 GA，老协议逐步淘汰。

### 14.3 Tiered Storage

- 热数据留在本地 Broker，冷数据卸载到对象存储（S3/HDFS）。
- 本地保留时间/大小可单独配置（`local.retention.ms` / `local.retention.bytes`）。
- 支持更长的保留时间，降低存储成本。

### 14.4 Share Group（KIP-932）

- 队列语义：多个消费者可以共享同一个分区，逐条 ACK。
- 适合任务队列场景，和传统 Consumer Group 的「分区独占」不同。
- 4.0 早期访问，后续版本逐步成熟。

---

## 15. 对比选型

| 维度 | Kafka | RocketMQ | RabbitMQ | Pulsar |
|---|---|---|---|---|
| 协议/模型 | 自定义协议、分区日志 | 自定义协议、Topic/Queue | AMQP、Exchange/Queue | 自定义协议、存算分离 |
| 吞吐 | 极高 | 高 | 中 | 高 |
| 延迟 | ms | ms | 微秒~ms | ms |
| 顺序 | 分区内有序 | 队列内有序 | 队列内有序 | 分区内有序 |
| 延迟消息 | 原生不支持 | 4.x 18 级，5.x 任意时间 | TTL+DLX / 插件 | 原生 delayed delivery |
| 事务消息 | 事务用于 EOS，不是业务分布式事务 | 半消息 + 本地事务 + 回查 | AMQP 本地事务，无事务消息 | 支持事务 |
| 消息过滤 | Header/客户端 | Tag / SQL92 | RoutingKey / Header | 支持 |
| 重试/死信 | 应用层实现 | 16 次重试 + DLQ | DLX / 重试队列 | 支持 |
| 抗堆积 | 强（磁盘） | 强（CommitLog） | 较弱（classic 内存） | 强 |
| 生态 | Connect/Streams/ksqlDB | 国内电商生态 | 路由灵活、插件多 | 云原生、多租户 |
| 典型场景 | 日志、埋点、CDC、流处理 | 电商、订单、支付 | 业务解耦、复杂路由 | 多租户、流+队列 |

**选型话术**

- 日志/埋点/流处理/CDC → Kafka。
- 电商订单、支付、需要事务消息/延迟消息/重试死信 → RocketMQ。
- 复杂路由、低延迟、轻量业务解耦 → RabbitMQ。
- 多租户、存算分离、云原生 → Pulsar。

---

## 16. 高频面试题速查（40 题）

### 基础与架构

**1. Kafka 为什么快？**
分区并行 + 顺序写 + Page Cache + 零拷贝 + 批量压缩 + NIO 多线程。

**2. Kafka 为什么用拉模式？**
消费者控制速率，支持批量、回溯，避免推模式压垮慢消费者；长轮询解决空转。

**3. Kafka 的 Topic 和 Partition 是什么关系？**
Topic 是逻辑分类，Partition 是物理分片，是并行、有序、副本的最小单位。

**4. Controller 的作用？**
管理集群元数据、Topic 增删、分区 Leader 选举、ISR 变更、副本重分配。

**5. ZooKeeper 和 KRaft 的区别？**
ZK 存元数据并选 Controller；KRaft 用 Raft 仲裁和 `__cluster_metadata` 日志，4.0 起移除 ZK。

### 存储与性能

**6. Kafka 的存储结构？**
Partition 目录 → Segment（`.log` + `.index` + `.timeindex`），顺序追加，稀疏索引。

**7. 零拷贝是什么？**
`sendfile` 让数据从 Page Cache 直接到 Socket，不经过用户态；主要优化消费和副本同步。

**8. Page Cache 的作用？**
OS 缓存读写数据，减少磁盘 IO，JVM 堆可以保持较小。

**9. 日志清理策略？**
`delete` 按时间/大小删，`compact` 按 key 保留最新值，`compact,delete` 两者结合。

**10. 消息格式 RecordBatch v2 有什么特点？**
批量存储、压缩、CRC、ProducerId/Sequence、事务标记，支持幂等和事务。

### 副本与高可用

**11. ISR 是什么？怎么维护？**
与 Leader 保持同步的副本集合；Follower 落后超过 `replica.lag.time.max.ms` 被移出，追平后重新加入。

**12. HW 和 LEO 的区别？**
LEO 是日志末尾（下一条写入位置），HW 是 ISR 中最小 LEO，消费者最多读到 HW。

**13. 为什么消费者只能读到 HW？**
HW 之前的消息已被 ISR 全部确认，Leader 挂了也不会丢；HW 之后可能未复制完成。

**14. Leader 选举流程？会丢消息吗？**
Controller 从 ISR 选新 Leader；`unclean=false` 不丢，ISR 为空时分区不可用；`unclean=true` 可能丢。

**15. `acks=all` 就一定不丢吗？**
不一定，还要看 `min.insync.replicas`、RF、是否允许 unclean 选举。

**16. `min.insync.replicas` 的作用？**
ISR 小于该值时，`acks=all` 写入被拒绝，防止写入副本不足。

**17. 为什么 Kafka 不用多数派？**
ISR 更灵活、吞吐更好；代价是依赖配置保证一致性。

**18. `unclean.leader.election.enable` 是什么？**
ISR 为空时是否允许从 OSR 选 Leader；true 可能丢数据，生产应 false。

**19. Leader Epoch 解决什么问题？**
避免仅靠 HW 截断导致的数据丢失/重复，精确找到副本分歧点。

### 生产者

**20. 幂等生产者原理？**
PID + 每分区 Sequence，Broker 去重；只保证单会话、单分区。

**21. 事务消息原理？**
`transactional.id` + Transaction Coordinator + `__transaction_state` + Control Batch + `read_committed`。

**22. `max.in.flight` 和顺序的关系？**
未开幂等时，多个在途请求 + 重试可能乱序；开幂等后最多 5 个仍保序。

**23. 分区策略？**
key 用 `murmur2 % partitions`；无 key 用 Sticky Partitioner；可自定义。

**24. 消息发送失败怎么处理？**
重试、回调处理、`delivery.timeout`、`acks=all`、幂等；业务侧补偿/对账。

### 消费者

**25. 消费组是什么？**
一组消费者共同消费 Topic，同组内一个分区只给一个消费者。

**26. Rebalance 触发条件？**
成员加入/离开、订阅变化、分区数变化、Coordinator 变更、心跳/处理超时。

**27. Rebalance 流程？**
FindCoordinator → JoinGroup（选 Leader）→ SyncGroup（下发分配）→ Heartbeat。

**28. 如何减少 Rebalance？**
静态成员、CooperativeSticky、调大超时、减少单次处理量、避免 GC/网络抖动。

**29. `session.timeout.ms` 和 `max.poll.interval.ms` 区别？**
前者管心跳线程，后者管业务线程两次 poll 的间隔。

**30. offset 存在哪？**
`__consumer_offsets` 内部 Topic，默认 50 分区，compact。

**31. 自动提交和手动提交的区别？**
自动提交可能先提交后处理导致丢失；手动提交在处理完后提交，保证 at-least-once。

**32. 消费者多线程怎么做？**
一个线程一个 Consumer；或单 Consumer + 线程池，但要注意 offset 提交顺序和分区顺序。

### 可靠性与顺序

**33. 如何保证消息不丢？**
生产 `acks=all` + 重试 + 幂等；Broker RF=3 + `min.insync.replicas=2` + unclean=false；消费手动提交 + 幂等。

**34. 如何保证消息不重复？**
Producer 幂等/事务；Consumer 业务幂等（唯一键、去重表、状态机、Redis、乐观锁）。

**35. 如何保证消息顺序？**
按业务 key 进同一分区，单分区单消费者单线程，处理完再提交；扩分区会破坏 key 映射。

**36. 如何实现 Exactly-Once？**
幂等生产者 + 事务 + `read_committed` + `sendOffsetsToTransaction`；端到端还要下游幂等/事务。

**37. 延迟消息怎么做？**
Kafka 原生不支持；外部调度、多级延迟 Topic、时间轮，或改用 RocketMQ/Pulsar。

### 运维与场景

**38. 消息积压怎么处理？**
定位瓶颈 → 扩容消费者（上限分区数）→ 优化消费 → 临时 Topic 扩 10 倍 + 转发 → 长期扩分区/容量规划。

**39. 分区数怎么定？能减少吗？**
按吞吐和消费者并行度估算，预留增长；只能增不能减，增加会改变 key 映射。

**40. Kafka 和 RocketMQ 怎么选？**
Kafka 适合日志/流/高吞吐；RocketMQ 适合电商业务、事务消息、延迟消息、重试死信。

---

## 17. 自测清单

能独立完成以下 6 项，Kafka 这块基本过关：

- [ ] 不看笔记画出 Kafka 架构图，标出 Producer、Broker、Controller、Consumer Group、Partition Leader/Follower。
- [ ] 画出 ISR、LEO、HW 的关系，解释消费者为什么只能读到 HW。
- [ ] 讲清一条消息从 `send()` 到 `commit offset` 的完整链路，指出每个环节丢/重/乱的风险。
- [ ] 写出事务消息的完整流程（InitProducerId → AddPartitionsToTxn → 写数据 → sendOffsetsToTransaction → EndTxn）。
- [ ] 给出「订单消息有序 + 高并发」的完整方案，包括 key 设计、分区数、消费线程模型、扩容影响。
- [ ] 面对「100 万消息积压」能在 3 分钟内给出短期 + 长期方案。

---

## 附：配套代码

`kafka.py` 是 confluent-kafka 的示例，覆盖 Topic 创建、生产、消费、手动提交。建议配合本文第 5、6 章阅读：

- `acks=all`、`enable.idempotence=True`
- `enable.auto.commit=False`
- `session.timeout.ms` / `max.poll.interval.ms`
- 按 key 分区、消费后提交

> 注意：示例是单机实验配置（RF=1），生产环境要改成 RF=3、`min.insync.replicas=2`。
