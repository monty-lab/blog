import json
import os
import time
from collections import defaultdict
from typing import Any, Callable
from confluent_kafka import Consumer, KafkaError, KafkaException, Producer
from confluent_kafka.admin import AdminClient, NewTopic

BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP", "localhost:9092")  # broker 地址；默认本机，可用环境变量覆盖
TOPIC = "topic-test"  # 统一使用的 topic 名


def json_bytes(value: Any) -> bytes:  # 把 Python 对象编码成 Kafka 消息体
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def json_loads(raw: bytes) -> Any:  # 把 Kafka 消息体解码回 Python 对象
    return json.loads(raw.decode("utf-8"))  # 明确按 UTF-8 解码，避免平台默认编码差异


def make_admin() -> AdminClient:  # 创建管理客户端
    return AdminClient({
        "bootstrap.servers": BOOTSTRAP,  # broker 地址
        "client.id": f"lab-admin-{run_id()}",  # 客户端标识，便于在 broker 日志里定位
    })


# 创建本次运行专属 topic；已存在则直接复用
def ensure_topic(admin: AdminClient, name: str, partitions: int, config: dict | None = None) -> None:
    metadata = admin.list_topics(timeout=10)  # 先看 topic 是否已经存在
    if name in metadata.topics:
        return  # 无需重复创建
    new_topic = NewTopic(
        topic=name,
        num_partitions=partitions,
        replication_factor=1,  # 单机实验用 1 副本；生产至少 3
        config=config or {},  # 额外配置，例如 cleanup.policy
    )
    futures = admin.create_topics([new_topic], operation_timeout=15)  # 异步创建 topic
    for future in futures.values():  # 等待创建结果
        future.result(timeout=20)  # 创建失败会抛异常


def make_producer(**overrides: Any) -> Producer:
    config: dict[str, Any] = {
        "bootstrap.servers": BOOTSTRAP,  # broker 地址
        "client.id": f"lab-producer-{run_id()}",  # 客户端标识
        "acks": "all",  # 等 ISR 全部写入才认为成功，防止 broker 端丢消息
        "enable.idempotence": True,  # 开启幂等生产，重试不会产生重复消息
        "retries": 5,  # 可重试错误最多重试 5 次
        "linger.ms": 0,  # 不额外攒批
        "message.timeout.ms": 15000,  # 单条消息 15 秒还没投递成功就失败
    }
    config.update(overrides)  # 允许实验覆盖个别参数
    return Producer(config)


def make_consumer(group_id: str, **overrides: Any) -> Consumer:
    config: dict[str, Any] = {
        "bootstrap.servers": BOOTSTRAP,  # broker 地址
        "group.id": group_id,  # 消费组 ID
        "client.id": f"{group_id}-{os.getpid()}",  # 客户端标识带上进程号，便于区分多消费者
        "auto.offset.reset": "earliest",  # 没有已提交 offset 时从最早开始，保证能读到数据
        "enable.auto.commit": False,  # 关闭自动提交，由实验代码决定“处理完再提交”
        "enable.partition.eof": False,  # 不把分区末尾当成错误事件
        "fetch.wait.max.ms": 100,  # 降低拉取等待
        "session.timeout.ms": 6000,  # 6 秒没心跳就认为消费者挂了，加快故障后的 rebalance
        "heartbeat.interval.ms": 1000,  # 每秒心跳一次
        "max.poll.interval.ms": 30000,  # 两次 poll 间隔超过 30 秒会被踢出组
    }
    config.update(overrides)  # 允许覆盖 isolation.level 等参数
    return Consumer(config)


def produce_json(
    producer: Producer,
    topic: str,
    key: str | bytes | None,
    value: Any,
    headers: list[tuple[str, bytes]] | None = None,
    partition: int | None = None,
) -> None:
    key_bytes = key.encode("utf-8") if isinstance(key, str) else key  # None/bytes 原样传入
    producer.produce(  # 调用 librdkafka 的异步发送
        topic=topic,
        key=key_bytes,
        value=json_bytes(value),
        headers=headers,
        partition=partition
    )
    producer.poll(0)  # 立即poll一次，触发回调并释放队列空间


def flush_producer(producer: Producer, timeout: float = 15.0) -> None:  # 等待所有消息真正投递完成
    remaining = producer.flush(timeout)  # flush 返回仍未投递的消息数
    if remaining != 0:  # 还有残留说明投递失败或超时
        raise RuntimeError(f"仍有 {remaining} 条消息未投递成功")


def consume_until_idle(  # 通用消费循环：无消息一段时间后退出
    consumer: Consumer,  # 已 subscribe 的消费者
    handler: Callable[[Any], None],  # 每条消息的处理函数
    idle_seconds: float = 5.0,  # 处理过消息后，空闲多久退出
    initial_idle_seconds: float | None = None,  # 还没分到分区时，最多等多久（给 rebalance 留时间）
    max_messages: int | None = None,  # 可选：最多处理多少条
    should_stop: Callable[[], bool] | None = None,  # 可选：空闲时再确认一次“是否真的可以退出”
) -> int:  # 返回本次处理的条数
    idle_limit = initial_idle_seconds
    processed = 0  # 已处理消息计数
    last_activity = time.time()  # 最近一次收到消息的时间
    while True:  # 持续拉取
        msg = consumer.poll(0.5)  # 最多阻塞 0.5 秒
        if msg is None:  # 本轮没拉到消息
            limit = idle_seconds if processed > 0 else (idle_limit or idle_seconds)  # 已处理过就用尾部空闲阈值
            if time.time() - last_activity >= limit:  # 空闲超过阈值
                if should_stop is not None and not should_stop():  # 还有没消费完的分区
                    last_activity = time.time()  # 重置计时，再等一轮
                    continue  # 继续拉取
                break  # 真正可以退出
            continue  # 继续拉取
        if msg.error():  # 消息级错误
            if msg.error().code() == KafkaError._PARTITION_EOF:  # 分区末尾不是错误
                continue  # 忽略
            raise KafkaException(msg.error())  # 其他错误直接抛出
        handler(msg)  # 交给实验处理
        processed += 1  # 计数加一
        last_activity = time.time()  # 刷新活跃时间
        if max_messages is not None and processed >= max_messages:  # 达到上限
            break  # 提前退出
    return processed  # 返回处理条数


def main() -> None:
    admin = make_admin()
    ensure_topic(admin, TOPIC, 3)
    producer = make_producer()
    key_seq: dict[str, int] = defaultdict(int)  # 每个 key 自己的递增序号
    global_seq = 0  # 全局发送序号，用来观察跨分区交错

    for index in range(10):  # 发送 10 条带 key 的消息
        key = f"user-{index % 5}"  # 5 个 key 各出现两次
        key_seq[key] += 1  # 该 key 的序号加一
        global_seq += 1  # 全局序号加一
        value = {"kind": "keyed", "key": key, "seq": key_seq[key], "global_seq": global_seq}  # 消息体
        produce_json(producer, TOPIC, key, value)  # 相同 key 交给 Kafka 分区器

    flush_producer(producer)  # 消息全部真正写入 broker

    consumer = make_consumer("consumer")
    consumer.subscribe([TOPIC])  # 订阅实验 topic
    received: list[dict] = []  # 保存消费到的消息

    def handle(msg) -> None:
        data = json_loads(msg.value())  # 反序列化消息体
        data["_partition"] = msg.partition()  # 记录实际分区号
        data["_offset"] = msg.offset()  # 记录分区内 offset
        received.append(data)  # 保存到结果列表

    consume_until_idle(consumer, handle, idle_seconds=5, initial_idle_seconds=15)  # 读到连续 5 秒没有新消息为止
    consumer.close()  # 关闭消费者，释放连接


if __name__ == "__main__":
    main()