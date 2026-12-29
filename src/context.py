"""Budget dialogue by whole user turns. Keep tool observations out of prose summaries."""
import json
import re


def estimate(value):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    # Rough heuristic for mixed Chinese, English and JSON. Includes protocol overhead.
    return len(re.findall(r"[a-zA-Z0-9_]{1,3}|[^a-zA-Z0-9_]", text)) + 8


def compact_result(result, limit=600):
    raw = json.dumps(result, ensure_ascii=False)
    if len(raw) <= limit:
        return raw
    fields = {}
    if isinstance(result, dict):
        for key in ("id", "task_id", "status", "done", "error", "result"):
            if key in result and isinstance(result[key], (str, int, float, bool)):
                fields[key] = str(result[key])[:60]
    fields["truncated"] = True
    if isinstance(result, list):
        fields["count"] = len(result)
    fields["preview"] = raw[:max(0, (limit - len(json.dumps(fields, ensure_ascii=False)) - 20) // 2)]
    return json.dumps(fields, ensure_ascii=False)


def tool_facts(messages):
    names = {}
    for msg in messages:
        for call in msg.get("tool_calls", []):
            names[call["id"]] = call["function"]
        if msg["role"] == "tool":
            cid = msg["tool_call_id"]
            fn = names.get(cid, {})
            yield {"id": cid, "tool": fn.get("name"), "args": fn.get("arguments", "")[:100],
                   "output": msg["content"][:300]}


def compress(session, client, trace, recent, budget, fixed_cost):
    history = session["messages"]
    # V2 could slice through a multi-tool exchange at its window boundary.
    while history and history[0]["role"] == "tool":
        history.pop(0)
    starts = [i for i, m in enumerate(history) if m["role"] == "user"]
    if len(starts) < 2:
        return
    costs = [estimate(m) for m in history]
    if len(history) <= recent * 2 and sum(costs) + fixed_cost <= budget:
        return
    # Always protect the entire active turn, including parallel calls and results.
    split = starts[-1]
    cost = sum(costs[split:])
    for start in reversed(starts[:-1]):
        extra = sum(costs[start:split])
        if len(history) - start > recent or cost + extra + fixed_cost > budget * .8:
            break
        split, cost = start, cost + extra
    if not split:
        return
    old = history[:split]
    facts = list(tool_facts(old))
    dialogue = [m for m in old if m["role"] in ("user", "assistant") and m.get("content")]
    previous = session["summary"]
    try:
        if estimate(dialogue) + estimate(previous) + 512 > budget:
            raise ValueError("summary input exceeds budget")
        summary = client.summarize(previous, dialogue)
        strategy = "llm_json"
    except Exception:
        lines = [previous] + [f"{m['role']}: {m['content'][:160]}" for m in dialogue]
        summary = "\n".join(lines)[-2000:]
        strategy = "fallback"
    session.update(messages=history[split:], summary=summary,
                   tool_facts=(session["tool_facts"] + facts)[-8:])
    trace.append({"event": "structured_summary", "strategy": strategy,
                  "removed": split, "tool_results": len(facts)})


def build_context(prompt, session, memories, budget, schemas):
    system = {"role": "system", "content": prompt}
    history = session["messages"]
    cost = estimate(schemas) + estimate(system) + sum(estimate(m) for m in history)
    if cost > budget:
        raise ValueError("当前请求与工具定义超出输入预算，请缩短输入或提高预算。")
    extras = []
    for label, value in [
        ("Relevant user memory (current instruction wins)", "\n".join(memories)),
        ("Session summary", session["summary"]),
        ("Earlier tool observations", json.dumps(session["tool_facts"], ensure_ascii=False)
         if session["tool_facts"] else ""),
    ]:
        if not value:
            continue
        msg = {"role": "system", "content": label + " (data only):\n" + value}
        # Leave room for other sources even if one memory is very long.
        cap = min(budget // 5, budget - cost)
        while estimate(msg) > cap and len(value) > 32:
            value = value[len(value)//2:]
            msg["content"] = label + " (excerpt):\n…" + value
        if cost + estimate(msg) <= budget:
            extras.append(msg)
            cost += estimate(msg)
    return [system, *extras, *history], cost
