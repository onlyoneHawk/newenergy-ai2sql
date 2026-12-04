<div align="center">

# 🔍 企业级智能数据助手 · AI2SQL

**让业务人员用自然语言安全地查询企业内部数据**

[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)]()
[![UI](https://img.shields.io/badge/UI-Streamlit-FF4B4B?logo=streamlit&logoColor=white)]()
[![LLM](https://img.shields.io/badge/LLM-Qwen%20Plus-615ced)]()
[![License](https://img.shields.io/badge/License-MIT-green)]()

</div>

> 场景：光伏 / 储能设备运维 —— 设备故障日志、电站日发电量。
> 面向岗位：企业内部 AI 应用落地（数据协同、知识管理、文档处理）。

## 一句话原理

用户用自然语言提问，大模型**不直接生成 SQL**，而是把需求解析成一次**结构化工具调用（Function Calling）**，由受控代码在 **只读 · 参数化 · 白名单** 三重约束下完成查询，再把真实结果回填给模型生成中文总结。

```mermaid
flowchart LR
    A[自然语言提问] --> B[Qwen 模型]
    B -- "① 意图路由 + 参数抽取" --> C{工具分发层}
    C -- "② 权限 / 白名单校验" --> D[SELECT 工具]
    D -- "③ 参数化 SQL（? 占位符）" --> E[(只读 SQLite)]
    E -- "④ 真实查询结果" --> D
    D --> B
    B -- "⑤ 中文总结" --> F[Streamlit UI]
```

## ✨ 功能特性

- **自然语言查数据**：非技术业务人员零 SQL 门槛
- **工具调用架构**：模型只做"意图路由"，不生成可执行 SQL 文本
- **四层安全防线**：不生成 SQL / 白名单 schema / 参数绑定 / 只读连接
- **可审计**：UI 实时展示调用了哪个工具、传了什么参数、返回多少行
- **审计日志**：每次工具调用写入 `audit.jsonl`，可回溯
- **结果保护**：单次返回行数硬上限，超限自动截断并提示
- **错误分类提示**：配置 / 鉴权 / 限流 / 网络 / 模型输出 / 数据库 分别给出可读提示

## 🛡️ 安全设计（核心卖点）

> **为什么不用"正则拦截危险 SQL"？** 正则拦截是伪安全——`WITH ... DELETE`、大小写、注释、换行都能绕过，而且 `SELECT` 本身也可能拖库。

本项目安全由**结构性保证**（而非解析字符串）构成：

| 层级 | 机制 | 防御目标 |
| :--- | :--- | :--- |
| 1️⃣ 不生成 SQL | 模型只输出「工具名 + 结构化参数」 | 从源头消除任意 SQL |
| 2️⃣ 白名单 | 表名 / 字段名硬编码在工具代码里 | 模型无权触碰 schema |
| 3️⃣ 绑定参数 | 所有值用 `?` 占位符传入 | 杜绝 SQL 注入 |
| 4️⃣ 只读连接 | SQLite `mode=ro` + 只注册 SELECT 工具 | 写操作在连接层被拒 |

> 末尾的 `SELECT` 关键字断言是**纵深防御（defense in depth）**，不是主要防线——面试时主动讲出这句是加分项。

## 🚀 快速开始

```bash
# 1. 安装依赖（建议 Python 3.9+）
pip install -r requirements.txt

# 2. 配置密钥（Windows 用 copy）
cp .env.example .env
#    然后打开 .env，把 DASHSCOPE_API_KEY 换成你的真实 Key
#    ⚠️ 真实密钥只写进 .env（已加入 .gitignore），绝不要写进 .env.example

# 3. 启动网页界面
streamlit run db_query.py
```

启动后浏览器自动打开 `http://localhost:8501`。

> **示例数据说明**：首次启动会自动生成带固定随机种子的示例库（`newenergy.db`），结果可复现、便于演示；生产环境接真实库见下文「接入真实数据库」。

密钥获取：阿里云百炼控制台 `bailian.console.aliyun.com` → 开通 DashScope →「API-KEY 管理」创建。

## 🧪 无界面自检（不调大模型，离线可用）

```bash
python db_query.py --selftest
```

验证三项安全能力：

- ✅ 未注册的写工具（如 `delete_everything`）被拒绝
- ✅ 只读查询正常返回真实结果
- ✅ 非法日期参数（非 `YYYY-MM-DD`）被拦截

## 💬 示例问题

- 查出故障次数最多的前 5 个逆变器型号
- `SG250HX` 最近有哪些故障记录？
- 电站 `PS001` 在 2024 年 6 月的总发电量是多少？

## 📁 项目结构

```
newenergy-ai2sql/
├── db_query.py        # 主程序：工具定义 + 分发层 + Streamlit UI + --selftest
├── requirements.txt   # Python 依赖
├── .env.example       # 环境变量模板（占位符，不含真实密钥）
├── .gitignore         # 忽略 .env / *.db / audit.jsonl / .venv 等
├── audit.jsonl        # 审计日志（运行时生成，每次工具调用追加一条）
└── README.md
```

## 🧠 技术要点（面试可展开）

- **`temperature=0` 是"稳"不是"防幻觉"**：它让工具选择与参数抽取确定、可复现、可审计；真正降低幻觉靠的是"只返回真实查询结果"（外部依据）+ 系统提示词约束（拒绝编造）。
- **权限模型不信任模型**：模型只做意图路由，永远不做"是否允许"的判断；权限在工具分发层由运行时强制执行。
- **错误回填**：工具执行报错（权限 / 参数）会回填给模型让它自我修正，而不是静默吞掉。
- **可审计**：完整工具调用链路（工具名、参数、返回行数）全程可回溯到真实数据；每次调用（含被拦截的）追加写入 `audit.jsonl`。
- **错误分类**：网络 / 限流 / 鉴权 / 模型输出 / 数据库分别给出可读提示，不让用户看 traceback。

## 🔌 接入真实数据库

本项目把「工具 / 权限 / 连接」三层解耦，**接入生产库只改连接层**：

1. 连接层（`_safe_select`、`seed_db`）从 `sqlite3` 换成 SQLAlchemy 或对应数据库驱动；
2. 工具函数里的 SQL 模板与表名 / 字段白名单**保持不变**；
3. 权限模型（只读、白名单、参数化、写工具不注册）**原样保留**。

关键思路：模型永远只拿到「工具名 + 结构化参数」，接触不到 SQL 和数据库连接细节，所以换库不影响安全模型。

补充生产项（当前为示例，未实现）：
- 行级权限 / 多租户：在工具层按用户注入 `WHERE tenant_id = ?`
- 人工兜底：低置信度或无结果时显式提示「转人工」，不编造
- 超时 / 限流 / 告警：查询超时、调用限流、异常告警

## 📄 License

MIT
