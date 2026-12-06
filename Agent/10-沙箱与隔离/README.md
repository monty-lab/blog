# 10 沙箱与隔离

> **一句话**：沙箱按隔离强度和启动速度分档。轻量沙箱毫秒级、一两百兆；重型 Docker + Android SDK；本地预编译镜像 + 热启动 + 资源限制 + 网络隔离 + 只挂用户工作区。

---

## 1. 解决什么问题

- Agent 要执行命令 / 编译，不能碰宿主机。
- 每个用户的工作区要隔离，不能互相读。
- 启动要快，不能每次等镜像拉取。
- CPU / 内存 / 网络 / 磁盘要限制。
- 密钥、共享配置不能泄露；共享配置不能被改。

---

## 2. 我们的实现

沙箱机制分轻型沙箱和重型沙箱，并对沙箱做了本地预编译镜像部署服务、热启动、CPU / 内存上限、网络默认隔离、只挂载用户工作目录。

| 类型 | 挂载 | 技术 | 启动 / 体积 | 用途 |
|---|---|---|---|---|
| 轻量沙箱 | 用户工作区 + 基础文件系统 | 组件少，本地启动 | 一两百兆、毫秒级 | 轻量命令 / 查询 |
| 重型沙箱 | 用户工作区 + Android 编译环境（SDK） | Docker 容器，本地预编译镜像 | 热启动 | 编译 / 构建 |

关键设计：

- **本地预编译镜像**：把 Android 编译环境提前构建好，避免每次冷启动拉依赖。
- **热启动**：常用环境预热，减少等待。
- **资源上限**：CPU / 内存限制，防止单任务拖垮宿主机。
- **网络默认隔离**：默认断网，按需放行。
- **只挂载用户工作目录**：最小挂载，避免读到别人或宿主机的数据。

---

## 3. 其他实现调研

### 3.1 隔离光谱

| 方案 | 隔离强度 | 启动 | 密度 | 代表 | 适合 |
|---|---|---|---|---|---|
| 进程 + seccomp / AppArmor | 弱 | 极快 | 高 | 本地工具 | 可信代码 |
| 容器（runc） | 中 | 快 | 高 | Docker / K8s | 一般隔离 |
| gVisor | 中强 | 较快 | 中 | GKE Sandbox | 不可信代码 |
| Kata Containers | 强 | 较慢 | 中低 | 安全容器 | 多租户 |
| Firecracker microVM | 强 | ~125ms | 高 | AWS Lambda / E2B | 函数 / 沙箱 |
| 完整 VM | 最强 | 慢 | 低 | 传统云主机 | 强隔离 |
| WASM / WASI | 中 | 极快 | 很高 | 插件 / 边缘 | 受限代码 |

### 3.2 托管沙箱

| 产品 | 技术 | 特点 |
|---|---|---|
| E2B | Firecracker microVM | 代码解释器、SDK |
| Daytona | 容器 / 开发环境 | 快照、workspace |
| Modal | 托管沙箱 | GPU / 弹性 |
| Runloop | 托管 devbox | 开发环境 |
| OpenAI / Anthropic Code Interpreter | 托管 | 简单、绑定 API |

### 3.3 Agent 运行时

| 系统 | 做法 |
|---|---|
| OpenHands | Docker runtime，action 执行服务 |
| Claude Code | bubblewrap / Seatbelt 沙箱，网络审批 |
| Devin | VM / 容器 |
| 我们的 | 轻 / 重两档 + 本地预编译 |

### 3.4 隔离手段

| 维度 | 手段 |
|---|---|
| 文件系统 | overlayfs、bind mount、CoW、快照 |
| 网络 | 默认断网、egress 白名单、代理、DNS 过滤 |
| 资源 | cgroups v2：CPU / 内存 / 磁盘 / PID |
| 系统调用 | seccomp、AppArmor / SELinux |
| 用户 | 非 root、user namespace、rootless |
| 密钥 | 短期 token、vault 注入、不落盘 |
| 生命周期 | 超时、空闲回收、快照 / 恢复 |
| 预热 | 预热池、快照恢复 |

---

## 4. 取舍

| 决策 | 得到 | 付出 | 适用条件 / 反例 |
|---|---|---|---|
| 轻 / 重两档 | 快 / 强按需 | 两套维护 | 场景差异大 |
| Docker vs microVM | 简单 / 强隔离 | 逃逸风险 / 启动慢 | 可信代码 Docker，不可信 microVM |
| 本地预编译镜像 | 启动快 | 镜像新鲜度 / 体积 | 高频固定环境 |
| 热启动 | 低延迟 | 内存占用 | 有预热池 |
| 网络隔离 vs 可用性 | 安全 | 装包 / 访问受限 | 默认断网 + 白名单 |
| 只挂工作区 | 防泄露 | 工具可能不够 | 最小挂载 |
| 快照恢复 | 快 | 存储 / 一致性 | 长任务 |

---

## 5. 面试问答

**Q：为什么分轻 / 重两档？**

A：场景差异大。轻量命令只需要用户工作区 + 基础文件系统，组件少，一两百兆、毫秒级；Android 编译要完整 SDK，环境重，用 Docker + 本地预编译镜像 + 热启动。两档各自优化启动和隔离。

**Q：为什么用 Docker 不用 microVM？**

A：我们的代码是内部研发的构建任务，可信度相对高；Docker 启动快、生态成熟、本地预编译镜像方便。如果执行不可信代码，应该上 gVisor / Firecracker 这类更强隔离。

**Q：怎么防止逃逸？**

A：最小挂载、非 root、资源限制、网络隔离；宿主和容器边界靠 Docker 的 namespace / cgroups / seccomp。更强隔离就换 microVM。没有绝对安全，按代码可信度选档。

**Q：网络怎么隔离？**

A：默认隔离，按需放行；需要装包或访问内部服务时走白名单 / 代理。这样即使 Agent 被诱导，也不能随便外联。

**Q：冷启动怎么优化？**

A：本地预编译镜像、热启动、预热池、快照恢复。重型环境提前构建好，避免每次拉依赖。

**Q：沙箱里怎么保护密钥？**

A：密钥不落盘，短期 token / vault 注入；只挂用户工作区；网络隔离；所有调用留痕。签名平台的经验是私钥不出云端。

**Q：gVisor / Firecracker 区别？**

A：gVisor 是用户态内核，拦截系统调用，隔离比容器强、比 VM 轻；Firecracker 是 KVM microVM，硬件虚拟化，启动约 125ms，隔离接近 VM。选哪个看不可信程度和启动要求。

**Q：沙箱和权限的关系？**

A：权限管“能不能调这个工具”，沙箱管“调了之后能碰什么”。两个都要：权限在工具层，沙箱在执行层。

---

## 6. 参考

- Firecracker: <https://firecracker-microvm.github.io/>
- gVisor: <https://gvisor.dev/>
- Kata Containers: <https://katacontainers.io/>
- E2B: <https://e2b.dev/docs>
- Daytona: <https://www.daytona.io/docs>
- OpenHands runtime: <https://docs.all-hands.dev/>
- Docker security: <https://docs.docker.com/engine/security/>
