# -*- coding: utf-8 -*-
"""
智能数据助手 (AI2SQL) —— 工具调用 + 只读 + 参数化 + 白名单 版本

核心安全架构（与"正则拦截 SQL"的本质差异）:
1. 模型【不生成 SQL 文本】，只做「选工具 + 填结构化参数」。
2. 表名 / 字段名全部硬编码在受控的工具实现里，模型无权指定任意表或列。
3. 模型提供的所有值都以「绑定参数 (?)」方式传给 SQLite，从根上杜绝注入。
4. 数据库连接以只读模式打开 (mode=ro)，写操作在连接层就被 SQLite 拒绝。
5. 写类工具 (INSERT/UPDATE/DELETE) 根本不注册 —— 权限 = 不存在。
6. 末尾的 SELECT 关键字断言只是「纵深防御」，不是主要安全手段。

关于 temperature=0:
    temperature 控制的是采样随机性，不是事实对错。这里设为 0 是为了让
    「工具选择 + 参数抽取」确定、可复现、可审计；降低幻觉靠的是：
    工具只返回真实查询结果（外部依据）+ 系统提示词约束（拒绝编造数据）。
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import streamlit as st
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
DB_PATH = os.getenv("DB_PATH", "newenergy.db")
MODEL = os.getenv("MODEL_NAME", "qwen-plus")
MAX_RESULT_ROWS = int(os.getenv("MAX_RESULT_ROWS", "100"))
AUDIT_PATH = os.getenv("AUDIT_PATH", "audit.jsonl")


def _get_client() -> OpenAI:
    """阿里云百炼 OpenAI 兼容模式客户端。"""
    key = os.getenv("DASHSCOPE_API_KEY")
    if not key:
        raise RuntimeError("缺少 DASHSCOPE_API_KEY，请在 .env 中配置（见 .env.example）")
    return OpenAI(
        api_key=key,
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )


# ---------------------------------------------------------------------------
# 数据库：建表 + 可复现的种子数据（电源场景：设备故障 / 发电量）
# ---------------------------------------------------------------------------
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS device_fault_logs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id      TEXT NOT NULL,
    inverter_model TEXT NOT NULL,
    fault_type     TEXT NOT NULL,
    fault_time     TEXT NOT NULL,      -- ISO-8601 日期
    resolved       INTEGER NOT NULL    -- 0/1
);
CREATE TABLE IF NOT EXISTS energy_output_daily (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id     TEXT NOT NULL,
    date           TEXT NOT NULL,
    energy_kwh     REAL NOT NULL,
    inverter_model TEXT NOT NULL
);
"""

INVERTER_MODELS = ["SG50CX", "SG110CX", "SG125HV", "SG250HX", "SG320HX", "SG350HX"]
FAULT_TYPES = ["过温保护", "直流过压", "绝缘阻抗低", "通信故障", "风扇故障", "交流过流"]


def seed_db(force: bool = False) -> None:
    """幂等地写入种子数据（固定随机种子，结果可复现）。"""
    if os.path.exists(DB_PATH) and not force:
        return
    import random
    rng = random.Random(42)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA_SQL)

    for i in range(200):
        model = rng.choice(INVERTER_MODELS)
        conn.execute(
            "INSERT INTO device_fault_logs (device_id, inverter_model, fault_type, fault_time, resolved)"
            " VALUES (?,?,?,?,?)",
            (
                f"DEV-{i:04d}",
                model,
                rng.choice(FAULT_TYPES),
                (date(2024, 1, 1) + timedelta(days=rng.randint(0, 400))).isoformat(),
                rng.choice([0, 1]),
            ),
        )

    for station in ["PS001", "PS002", "PS003", "PS004", "PS005"]:
        for d in range(90):
            conn.execute(
                "INSERT INTO energy_output_daily (station_id, date, energy_kwh, inverter_model)"
                " VALUES (?,?,?,?)",
                (
                    station,
                    (date(2024, 6, 1) + timedelta(days=d)).isoformat(),
                    round(rng.uniform(800, 5000), 2),
                    rng.choice(INVERTER_MODELS),
                ),
            )

    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# 安全层：只读断言（纵深防御，非主要防线）+ 参数化查询
# ---------------------------------------------------------------------------
_WRITE_KEYWORDS = (
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE",
    "GRANT", "ATTACH", "DETACH", "REPLACE",
)


def _assert_select_only(sql: str) -> None:
    """纵深防御：只允许 SELECT。主要安全由「只读连接 + 硬编码表名/列名 + 绑定参数」保证。"""
    if not re.match(r"(?is)^\s*SELECT\b", sql):
        raise PermissionError("只允许 SELECT 查询")
    upper = sql.upper()
    for kw in _WRITE_KEYWORDS:
        if re.search(rf"\b{kw}\b", upper):
            raise PermissionError(f"检测到危险关键字 {kw}")


def _safe_select(sql: str, params: tuple) -> Dict[str, Any]:
    """用只读连接 + 绑定参数执行查询。"""
    _assert_select_only(sql)
    # mode=ro：即使 SQL 被篡改成写语句，SQLite 也会在连接层拒绝。
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(sql, params)
        all_rows = [dict(r) for r in cur.fetchall()]
        columns = [c[0] for c in cur.description] if cur.description else []
        total = len(all_rows)
        rows = all_rows[:MAX_RESULT_ROWS]
        return {
            "ok": True,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "total_rows": total,
            "truncated": total > MAX_RESULT_ROWS,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 参数校验（类型 / 范围 / 日期）——模型给的参数是不可信输入，必须校验
# ---------------------------------------------------------------------------
def _bounded_int(args: Dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    v = args.get(key, default)
    if v is None:
        v = default
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"参数 {key} 必须是整数")
    if not (lo <= v <= hi):
        raise ValueError(f"参数 {key} 必须在 [{lo}, {hi}] 内")
    return v


def _validate_date(s: Any) -> Optional[str]:
    if s is None or s == "":
        return None
    s = str(s)
    try:
        date.fromisoformat(s)
        return s
    except ValueError:
        raise ValueError(f"非法日期: {s}（应为 YYYY-MM-DD）")


# ---------------------------------------------------------------------------
# 工具实现：表名 / 列名硬编码，模型只提供「值」，值以绑定参数传入
# ---------------------------------------------------------------------------
def tool_query_fault_rate_by_model(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """故障率最高的前 N 个逆变器型号。"""
    limit = _bounded_int(arguments, "limit", 5, 1, 100)
    sql = """
        SELECT inverter_model, COUNT(*) AS fault_count
        FROM device_fault_logs
        GROUP BY inverter_model
        ORDER BY fault_count DESC
        LIMIT ?"""
    return _safe_select(sql, (limit,))


def tool_query_faults_by_model(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """指定逆变器型号的故障明细（可按故障类型过滤）。"""
    model = str(arguments.get("inverter_model", "")).strip()
    if not model:
        raise ValueError("inverter_model 不能为空")
    fault_type = arguments.get("fault_type") or None
    limit = _bounded_int(arguments, "limit", 20, 1, 200)

    sql = (
        "SELECT device_id, inverter_model, fault_type, fault_time, resolved "
        "FROM device_fault_logs WHERE inverter_model = ?"
    )
    params: List[Any] = [model]
    if fault_type:
        sql += " AND fault_type = ?"
        params.append(str(fault_type))
    sql += " ORDER BY fault_time DESC LIMIT ?"
    params.append(limit)
    return _safe_select(sql, tuple(params))


def tool_query_energy_output(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """某电站在时间范围内的日发电量合计。"""
    station = str(arguments.get("station_id", "")).strip()
    if not station:
        raise ValueError("station_id 不能为空")
    start = _validate_date(arguments.get("start_date"))
    end = _validate_date(arguments.get("end_date"))

    sql = (
        "SELECT SUM(energy_kwh) AS total_kwh, COUNT(*) AS days "
        "FROM energy_output_daily WHERE station_id = ?"
    )
    params: List[Any] = [station]
    if start:
        sql += " AND date >= ?"
        params.append(start)
    if end:
        sql += " AND date <= ?"
        params.append(end)
    return _safe_select(sql, tuple(params))


# ---------------------------------------------------------------------------
# 工具注册表（白名单）：模型只能调用这里注册的工具
# ---------------------------------------------------------------------------
TOOL_HANDLERS = {
    "query_fault_rate_by_model": tool_query_fault_rate_by_model,
    "query_faults_by_model": tool_query_faults_by_model,
    "query_energy_output": tool_query_energy_output,
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "query_fault_rate_by_model",
            "description": "统计各逆变器型号的故障次数，按故障次数降序返回前 N 名。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "返回前几名，默认 5",
                        "minimum": 1,
                        "maximum": 100,
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_faults_by_model",
            "description": "查询指定逆变器型号的故障明细，可按故障类型过滤。",
            "parameters": {
                "type": "object",
                "properties": {
                    "inverter_model": {"type": "string", "description": "逆变器型号，如 SG250HX"},
                    "fault_type": {"type": "string", "description": "可选，故障类型，如 过温保护"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                },
                "required": ["inverter_model"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_energy_output",
            "description": "查询某电站在指定时间范围内的日发电量合计。",
            "parameters": {
                "type": "object",
                "properties": {
                    "station_id": {"type": "string", "description": "电站编号，如 PS001"},
                    "start_date": {"type": "string", "description": "可选，开始日期 YYYY-MM-DD"},
                    "end_date": {"type": "string", "description": "可选，结束日期 YYYY-MM-DD"},
                },
                "required": ["station_id"],
            },
        },
    },
]


def execute_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """工具分发层：权限 + 白名单在这里强制执行，模型无权决定「是否允许」。

    - 未注册的工具（含任何写工具）直接拒绝；
    - 参数校验在 handler 内部完成（类型 / 范围 / 日期）。
    """
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        raise PermissionError(f"未注册的工具被拒绝: {name}")
    return handler(arguments or {})


def _audit(entry: Dict[str, Any]) -> None:
    """追加一行审计日志（一行一条 JSON；写失败不影响主流程）。"""
    try:
        with open(AUDIT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# LLM 调用（带重试）与 Agent 循环
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """你是企业数据助手，用户用自然语言提出查询需求。
你只能通过给定的工具(tools)查询数据，绝不能自行构造 SQL，也不能凭空编造数据。

规则：
1. 只调用已注册的只读查询工具。
2. 参数必须严格符合工具的 JSON Schema（类型、范围、日期格式）。
3. 若用户需求无法用现有工具完成，明确说明并拒绝编造。
4. 最终回答用中文，给出结论，并说明依据（调用了哪个工具、什么参数）。"""


def call_llm(messages: List[Dict[str, Any]], tools: Optional[List[Dict]] = None, max_retries: int = 2):
    client = _get_client()
    last_err = None
    for attempt in range(max_retries + 1):
        try:
            kwargs: Dict[str, Any] = {"model": MODEL, "messages": messages, "temperature": 0.0}
            if tools:
                kwargs["tools"] = tools
            return client.chat.completions.create(**kwargs)
        except Exception as e:  # 网络/限流等，重试
            last_err = e
            if attempt < max_retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def run_agent(nl_query: str) -> Tuple[str, List[Dict[str, Any]]]:
    """一轮「选工具 -> 执行 -> 回填结果 -> 总结」的 Agent 循环。"""
    today = date.today()
    # 注入「今天」：模型训练数据可能停在过去，不注入会把 2026 误当成 2024，进而错判未来/历史
    system_prompt = (
        f"今天是 {today.isoformat()}（当前年份 {today.year}）。"
        "凡涉及「今天/今年/本月/最近」等相对时间，一律以该日期换算；"
        "用户提到的年份早于今天视为历史数据、晚于今天视为未来（尚未发生）。\n"
        f"{SYSTEM_PROMPT}"
    )
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": nl_query},
    ]
    resp = call_llm(messages, tools=TOOLS)
    msg = resp.choices[0].message

    trace: List[Dict[str, Any]] = []

    if msg.tool_calls:
        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in msg.tool_calls
            ],
        })
        for tc in msg.tool_calls:
            name = tc.function.name
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError as e:
                raise ValueError(f"模型输出的参数不是合法 JSON: {e}")

            ts = datetime.now().isoformat(timespec="seconds")
            try:
                result = execute_tool(name, args)
                trace.append({"tool": name, "arguments": args, "result": result, "error": None})
                _audit({"ts": ts, "tool": name, "arguments": args, "ok": True,
                        "row_count": result.get("row_count", 0), "error": None})
            except (PermissionError, ValueError, sqlite3.Error) as e:
                # 权限 / 参数错误回填给模型，让它自我修正，而不是静默吞掉
                result = {"ok": False, "error": str(e)}
                trace.append({"tool": name, "arguments": args, "result": None, "error": str(e)})
                _audit({"ts": ts, "tool": name, "arguments": args, "ok": False,
                        "row_count": 0, "error": str(e)})

            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps(result, ensure_ascii=False),
            })

        final = call_llm(messages)
        return final.choices[0].message.content or "", trace

    return msg.content or "", trace


# ---------------------------------------------------------------------------
# 错误分类提示：把底层异常翻译成用户可读文案
# ---------------------------------------------------------------------------
def _describe_error(e: Exception) -> str:
    """按错误类别给出中文提示（用异常类名判断，兼容不同 SDK 版本）。"""
    name = type(e).__name__
    msg = str(e)
    if "DASHSCOPE_API_KEY" in msg:
        return "配置错误：未找到 DASHSCOPE_API_KEY，请在 .env 中配置（见 .env.example）。"
    if name == "AuthenticationError":
        return "鉴权失败：API Key 无效或已过期，请检查 .env 中的 DASHSCOPE_API_KEY。"
    if name == "RateLimitError":
        return "请求被限流：请稍后重试，或检查百炼账户额度。"
    if name in ("APIConnectionError", "ConnectionError"):
        return "网络异常：无法连接百炼服务，请检查网络后重试。"
    if name == "APITimeoutError":
        return "请求超时：请稍后重试。"
    if name == "PermissionError":
        return "安全拦截：该操作被只读策略拒绝。"
    if "JSON" in msg:
        return "模型输出异常：工具参数解析失败，请重试。"
    if name in ("OperationalError", "DatabaseError"):
        return "数据库异常：数据文件可能损坏，可运行 --reseed 重建示例库。"
    return f"出错了：{msg}"


# ---------------------------------------------------------------------------
# Streamlit 界面
# ---------------------------------------------------------------------------
def main() -> None:
    st.set_page_config(page_title="智能数据助手", layout="wide")
    st.title("智能数据助手 (AI2SQL)")
    st.caption("模型不生成 SQL —— 意图识别 + 工具调用 + 只读参数化查询")

    with st.sidebar:
        st.markdown("### 安全架构")
        st.markdown(
            "- 模型只选工具、填参数，**不拼 SQL**\n"
            "- 表 / 字段名硬编码，模型无权指定\n"
            "- 参数化查询（`?` 绑定）防注入\n"
            "- 只读连接（`mode=ro`）\n"
            "- 写工具不注册 = 权限不存在"
        )
        st.markdown("### 数据表")
        st.markdown("`device_fault_logs` 设备故障日志\n\n`energy_output_daily` 发电量")
        st.markdown("### 运行")
        st.markdown("审计日志：`audit.jsonl`（每次工具调用一条）")

    seed_db()

    with st.expander("查看底层数据（前 5 行）"):
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            for table in ("device_fault_logs", "energy_output_daily"):
                st.markdown(f"**{table}**")
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table} LIMIT 5")]
                if rows:
                    st.dataframe(rows)
        finally:
            conn.close()

    st.markdown("#### 示例问题")
    st.markdown(
        "- 查出故障次数最多的前 5 个逆变器型号\n"
        "- SG250HX 最近有哪些故障记录？\n"
        "- 电站 PS001 在 2024 年 6 月的总发电量是多少？"
    )

    query = st.text_input("输入你的查询需求：", placeholder="例如：故障率最高的前 5 个逆变器型号")

    if st.button("查询", type="primary") and query.strip():
        with st.spinner("正在调用模型并查询数据……"):
            try:
                answer, trace = run_agent(query.strip())
            except Exception as e:
                st.error(_describe_error(e))
                return

        st.markdown("### 回答")
        st.markdown(answer)

        if trace:
            st.markdown("### 工具调用链路（可审计）")
            for t in trace:
                st.markdown(f"**工具**: `{t['tool']}`")
                st.markdown(f"**参数**: `{json.dumps(t['arguments'], ensure_ascii=False)}`")
                if t["error"]:
                    st.error(f"执行被拦截：{t['error']}")
                elif t["result"]:
                    total = t["result"].get("total_rows", t["result"]["row_count"])
                    note = f"（共 {total} 行，已截断）" if t["result"].get("truncated") else ""
                    st.markdown(f"返回 {t['result']['row_count']} 行{note}")
                    if t["result"]["rows"]:
                        st.dataframe(t["result"]["rows"])


# ---------------------------------------------------------------------------
# 命令行自检（无 Streamlit 也能验证安全层）
# ---------------------------------------------------------------------------
def selftest() -> None:
    seed_db()
    print("== 安全层自检 ==")

    # 1. 写/未知工具被拒绝
    try:
        execute_tool("delete_everything", {})
        print("[FAIL] 未注册工具未被拒绝")
    except PermissionError as e:
        print(f"[PASS] 未知/写工具被拒绝: {e}")

    # 2. 只读查询正常
    r = tool_query_fault_rate_by_model({"limit": 3})
    print(f"[PASS] 只读查询正常，返回 {r['row_count']} 行: {r['rows']}")

    # 3. 参数校验拦截非法日期
    try:
        tool_query_energy_output({"station_id": "PS001", "start_date": "bad-date"})
        print("[FAIL] 非法日期未被拦截")
    except ValueError as e:
        print(f"[PASS] 参数校验拦截: {e}")

    print("自检完成")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--selftest", action="store_true", help="运行安全层自检后退出")
    parser.add_argument("--reseed", action="store_true", help="重建种子数据库")
    args = parser.parse_args()

    if args.selftest:
        selftest()
        sys.exit(0)

    if args.reseed:
        seed_db(force=True)
        print("数据库已重建")
        sys.exit(0)

    main()
