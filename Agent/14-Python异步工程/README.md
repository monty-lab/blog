# 14 Python 异步工程

> **一句话**：只看一件事——等待是 IO 还是 CPU。IO + 整条链路有 async 支持 → asyncio；阻塞库改不动 → 线程池；CPU 密集 → 进程池。

---

## 1. 解决什么问题

- Agent 系统大量时间在等模型、等工具，是 IO 密集，不是 CPU 密集。
- 一个阻塞调用会卡住整个事件循环，并发退化成串行。
- 并发限制、取消、超时、异常传播。
- GIL 对 CPU 密集任务的影响。

---

## 2. 选择规则

| 场景 | 选择 | 原因 |
|---|---|---|
| 等待 IO（网络 / DB / 文件 / LLM）且整条调用链有 async 支持 | asyncio | 单线程万级并发，成本最低 |
| 等待是阻塞库（requests、旧 SDK）改不动 | 线程池 `asyncio.to_thread` / `ThreadPoolExecutor` | 几十到几百任务够用 |
| CPU 密集 | `multiprocessing` / `ProcessPoolExecutor` | 线程只会被 GIL 拖慢 |

Agent 系统：

- LLM 调用、工具编排、流式处理 → asyncio
- 阻塞遗留代码 → `asyncio.to_thread()`
- 纯 Python CPU 计算 → `ProcessPoolExecutor`

---

## 3. 代码骨架

```python
import asyncio

async def fetch(sess, url):          # async def 定义协程函数，调用只得到 coroutine，不执行
    async with sess.get(url) as r:   # async with / async for 用于异步上下文和迭代
        return await r.text()

async def main():
    sem = asyncio.Semaphore(10)      # 限流别用 sleep，用信号量

    async def work(u):
        async with sem:
            return await fetch(sess, u)

    tasks = [asyncio.create_task(work(u)) for u in urls]   # create_task 立刻排入事件循环
    results = await asyncio.gather(*tasks, return_exceptions=True)  # gather 等一批，异常不吞

    # 3.11+ 更推荐：
    # async with asyncio.TaskGroup() as tg:
    #     tg.create_task(work(u))

    data = await asyncio.to_thread(blocking_lib_call, arg)  # 阻塞函数丢线程，不卡循环

asyncio.run(main())                  # 唯一入口
```

三个最常见的坑：

1. `async def` 里写了 `time.sleep` / `requests.get`，会阻塞整个循环，并发退化为串行。
2. 只 `await f()` 不 `create_task`，还是顺序执行。
3. `asyncio.run()` 不能嵌套；Jupyter / 已有事件循环里要改用 `await`。

---

## 4. 其他实现调研

### 4.1 并发模型

| 模型 | 代表 | 优点 | 代价 |
|---|---|---|---|
| 多进程 | multiprocessing | 真并行、绕 GIL | 内存 / IPC |
| 多线程 | threading | 共享内存、简单 | GIL、竞态 |
| 协程 | asyncio / trio | 高并发、低开销 | 全链路 async |
| 绿线程 | gevent | 改写少 | monkey patch |
| Actor | Ray | 分布式 | 框架重 |

### 4.2 异步生态

| 库 | 用途 |
|---|---|
| asyncio | 标准库事件循环 |
| anyio | asyncio / trio 兼容、结构化并发 |
| trio | nursery |
| uvloop | libuv 事件循环，更快 |
| httpx / aiohttp | 异步 HTTP |
| asyncpg | 异步 Postgres |
| FastAPI | 异步 Web |

### 4.3 任务队列

| 工具 | 特点 |
|---|---|
| Celery | 成熟、broker、worker |
| Dramatiq | 轻、简单 |
| RQ | Redis 队列 |
| Arq | asyncio、Redis |
| Taskiq | 异步、类型友好 |
| FastAPI BackgroundTasks | 简单、进程内 |

### 4.4 结构化并发

| 方式 | 特点 |
|---|---|
| `asyncio.gather` | 一批等待，`return_exceptions` 决定是否吞异常 |
| `asyncio.TaskGroup`（3.11+） | 结构化，子任务失败取消兄弟 |
| anyio task group | 跨 asyncio / trio |
| Trio nursery | 结构化并发先驱 |

### 4.5 GIL

- CPython 默认有 GIL；CPU 密集用进程。
- 3.13+ 有可选 free-threaded 构建（PEP 703），生态兼容仍在推进，不能默认依赖。
- IO 密集不受 GIL 影响，因为等待时会释放。

---

## 5. 取舍

| 决策 | 得到 | 付出 | 适用条件 / 反例 |
|---|---|---|---|
| asyncio vs 线程 | 高并发 / 简单 | 全链路 async / 阻塞风险 | IO 密集选 asyncio |
| 线程 vs 进程 | 轻 / 真并行 | GIL / 隔离 | CPU 密集选进程 |
| gather vs TaskGroup | 兼容 / 结构化 | 异常语义 | 新代码用 TaskGroup |
| 信号量 vs 队列 | 简单 / 背压 | 排队策略 | 限并发用信号量 |
| Celery vs asyncio | 持久 / 轻 | 运维 / 进程内 | 长任务用队列 |
| uvloop vs 默认 | 快 | 兼容 | 高吞吐 |

---

## 6. 面试问答

**Q：asyncio 和线程池怎么选？**

A：看等待是 IO 还是 CPU。IO 且整条链路有 async 支持，用 asyncio；阻塞库改不动，用线程池；CPU 密集用进程池。

**Q：async def 里调 requests 会怎样？**

A：会阻塞整个事件循环，所有协程都停下来，并发退化成串行。改用 httpx / aiohttp，或者 `asyncio.to_thread()`。

**Q：gather 和 TaskGroup 区别？**

A：`gather` 是等一批任务，`return_exceptions` 决定异常是抛出还是收集；`TaskGroup` 是结构化并发，子任务失败会取消兄弟任务，异常用 `ExceptionGroup` 抛。新代码优先 TaskGroup。

**Q：怎么限制并发？**

A：用 `asyncio.Semaphore` 限制并发数，或者有界队列做背压。不要用 sleep 限流。

**Q：GIL 对 Agent 系统有影响吗？**

A：Agent 主要是等模型和工具，IO 密集，GIL 影响小；纯 Python CPU 计算才需要进程池。3.13+ 的 free-threaded 构建还不适合默认依赖。

**Q：Celery 和 asyncio 什么关系？**

A：Celery 是任务队列，负责持久化、分发、重试，worker 内部可以用 asyncio；asyncio 是单进程并发模型。长任务、要跨进程持久化用 Celery / Arq，进程内轻量并发用 asyncio。

**Q：怎么处理取消 / 超时？**

A：`asyncio.timeout()`（3.11+）包住 await；取消用 `Task.cancel()`，注意 `CancelledError` 要向上抛；需要保护的关键段用 `asyncio.shield()`。

**Q：怎么排查事件循环阻塞？**

A：开 asyncio debug 模式看慢回调；用 py-spy 看栈；检查 `time.sleep`、同步 requests、同步文件 IO、CPU 计算有没有混进协程。

---

## 7. 参考

- Python asyncio: <https://docs.python.org/3/library/asyncio.html>
- anyio: <https://anyio.readthedocs.io/>
- Trio: <https://trio.readthedocs.io/>
- uvloop: <https://github.com/MagicStack/uvloop>
- PEP 703 (free-threaded CPython): <https://peps.python.org/pep-0703/>
- Celery: <https://docs.celeryq.dev/>
- Arq: <https://arq-docs.helpmanual.io/>
