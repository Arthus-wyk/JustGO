/** Export retained events once, with model inputs and outputs as separate sections. */
export const logRoleLabels = { parent: "父助手", search: "搜索子助手", host: "保存执行器" };

export function formatLogContext({ run, events, truncated }) {
  const json = value => typeof value === "string" ? value : JSON.stringify(value, null, 2);
  const sections = events.map(event => {
    const header = `[${event.timestamp}] ${event.type}${event.role ? ` · ${logRoleLabels[event.role] || event.role}` : ""}${event.stage ? ` (${event.stage})` : ""}`;
    if (event.type === "model_request") {
      const { body, messages, content, ...metadata } = event;
      const { messages: bodyMessages, ...parameters } = body || {};
      return `${header}\n模型输入\n${json(messages ?? bodyMessages ?? content)}\n请求参数与记录信息\n${json({ ...metadata, ...(body ? { parameters } : {}) })}`;
    }
    if (event.type === "model_response") {
      const { body, content, tool_calls, ...metadata } = event;
      return `${header}\n模型输出\n${json(body ?? { content, tool_calls })}\n响应记录信息\n${json(metadata)}`;
    }
    if (event.type === "tool_use") return `${header}\nTool call（工具调用）\n${json(event)}`;
    if (event.type === "tool_result") return `${header}\nTool result（工具结果）\n${json(event)}`;
    return `${header}\n${json(event)}`;
  });
  return `会话：${run.sessionId}\n${run.source === "review" ? "来源：路线助手\n" : ""}状态：${run.status}\n${truncated ? "注意：仅包含保留范围内的日志，较早记录可能已截断。\n" : ""}\n${sections.join("\n\n")}`;
}
