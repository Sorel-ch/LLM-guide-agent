"""外部工具执行：并发 2 的线程池 + CUQPS 限流重试。

并发只能是 2：高德个人 key 的并发上限是 3，实测 6 并发一波挂 5 条、
3 并发挂 2 条（CUQPS_HAS_EXCEEDED_THE_LIMIT，是限流不是没数据），2 并发才 0 挂。
"""

from __future__ import annotations

import asyncio
import concurrent.futures as cf
import inspect
import json
import sys
import time

from .runtime import travel_mcp, unwrap


def run_calls(calls: list[tuple[str, dict]], quiet: bool) -> list:
    out = []
    if not calls:
        return out
    # 并发 2：个人 key 的高德并发上限是 3。实测 6 并发一轮挂 5 条，3 并发一轮挂 2 条
    # （限流是突发起不来的那种，重发也常撞上同一波），所以宁可多花约 1 秒也别烧配额。
    with cf.ThreadPoolExecutor(max_workers=min(2, len(calls))) as pool:
        futures = [pool.submit(run_one, name, args, quiet) for name, args in calls]
        for f in futures:
            out.append(f.result())
    return out


def run_one(tool_name: str, args: dict, quiet: bool):
    # 网页搜索 UPSTREAM_NO_RESULT 不再原参数重发，失败即返回。
    # 例外是限流——那不是数据没有，是请求被挤掉了：
    # 高德的 CUQPS（个人 key 并发上限）与千帆的 RATE_LIMIT_SEARCH_QPS
    # （HTTP 429，2026-12-19 武汉真跑在并发 2 下撞上一次，东湖磨山因此丢了票价）。
    # 并发压到 2 之后实测仍会撞（2026-10-18 一跑撞两次），所以退避着重试到第 3 次：0.6s、1.2s。
    attempts = 0
    t0 = time.perf_counter()
    while True:
        attempts += 1
        payload = _run_once(tool_name, args)
        msg = str(payload.get("error_msg") or "")
        limited = ("CUQPS" in msg or "RATE_LIMIT_SEARCH_QPS" in msg
                   or str(payload.get("error_code") or "") == "RATE_LIMIT_SEARCH_QPS")
        if attempts < 3 and not payload.get("ok") and limited:
            time.sleep(0.6 * attempts)
            continue
        break
    if not quiet:
        err = "" if payload.get("ok") else \
            f" err={payload.get('error_code')}:{msg[:80]}"
        retry = "" if attempts == 1 else " (限流重发)"
        print(f"    · {tool_name} {json.dumps(args, ensure_ascii=False)[:70]} "
              f"ok={payload.get('ok')} {time.perf_counter() - t0:.1f}s{retry}{err}", file=sys.stderr)
    return tool_name, args, payload


def _run_once(tool_name: str, args: dict):
    fn = getattr(travel_mcp, tool_name)
    try:
        res = fn(**args)
        # qianfan_web_search 是 async：线程池工作线程里没有运行中的 loop，直接 asyncio.run
        if inspect.isawaitable(res):
            res = asyncio.run(res)
        payload = unwrap(res)
    except Exception as exc:  # 清单不再校验参数，坏参数只折这一条，别让整跑崩掉
        payload = {"ok": False, "error_code": "LOCAL_BAD_CALL",
                   "error_msg": f"{type(exc).__name__}: {exc}"[:150], "data": {}}
    return payload
