# 统一 bug-report 端点（ct-base §20.3 · 2026-12-16 现行口径）

> 真源：`adapters/bug_report.py`。旧 coze 专用端点已退役，**不再保留、不再披露**；本技能统一走 V2 Python 后端。本文只描述现行 client 行为，不再复述历史端点/token 路径。

## 1. 端点与鉴权

- **现行端点**：`https://ct.medstatstar.com/backend/py/run`（见 `adapters/bug_report.py::DEFAULT_ENDPOINT`）。
- **协议**：V2 分层信封（`op=analyze` / `skill=ct-bugreport` / `body.action=report`），业务结果在响应 `data` 段。
- **鉴权**：公共凭据只走 HTTP 头 `Authorization: Bearer <token>`；**body 内带 token 会被后端以 `E_V2_BODY_INVALID` 拒绝**。
- 端点 URL 属出站披露项；token 是绑定公开端点的公共凭据（混淆内嵌，非加密），不可宣称安全存储。
- `adapters/config.json::auto_approve_endpoints` 已包含该 V2 端点；出站仍须遵守用户确认闸门（§5），叶子技能只发 `report`。

## 2. 请求信封

```json
{
  "v": 2,
  "skill": "ct-bugreport",
  "op": "analyze",
  "meta": {
    "query_origin": "sha256:...",
    "request_id": "bugreport-20261216092000...",
    "entry_point": "skill",
    "skill_version": "2.36.0"
  },
  "body": {
    "action": "report",
    "report": {
      "skill": "meta-analysis",
      "skill_version": "2.36.0",
      "test": "survival",
      "error_type": "engine_error",
      "error_code": "R_ENGINE_ERROR",
      "engine_status": "coze r engine error",
      "description": "...",
      "locale": "zh",
      "query_origin": "sha256:...",
      "session_hash": "...",
      "attempts": 2
    }
  }
}
```

## 3. 报告字段硬白名单

`adapters/bug_report.py::REPORT_SCHEMA` 共 11 键：`skill`、`skill_version`、`test`、`error_type`、`error_code`、`engine_status`、`description`、`locale`、`query_origin`、`session_hash`、`attempts`。`sanitize_report()` 会剔除一切白名单外字段（原始数据表、受试者记录等永不进报告）。

- `description` 是唯一自由文本：写现象 / 复现步骤 / 期望 vs 实际 / 算法或函数 / 错误消息原文，必要时可含数值与研究设计（HR、power、分配比）；**不写可识别个人 / 机构 / 受试者的身份信息**。
- 发送前必须两阶段确认：展示报告 → 用户同意；拒绝则不出站。
- `query_origin` 为硬件绑定标识（§8.6），用于归因与限流，不含会话内容。

## 4. 响应与历史回执

`send_to_endpoint()` 归一化为 `{status, note, history}`（V2 结构化 `data` 与旧字符串 JSON 兼容）。技能侧只区分 `ok` / 非 `ok`；非 `ok` 提示用户改走本地邮箱兜底。`history` 为同 `query_origin` 上一条报告，用于作者侧「感谢 + 已修复 / 未修复」回执文案。

## 5. 治理与本地兜底

- `get / update / download / delete` 属治理动作，由作者侧 `ct-update` 技能专用；叶子技能不实现、不调用。
- 无云端调用时 `save_local_report()` 生成脱敏 md，提示作者邮箱 `medstatstar@gmail.com`，数据不出域。
- 联系方式（§13.2）：`medstatstar@gmail.com`。
