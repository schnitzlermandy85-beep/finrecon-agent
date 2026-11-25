"""小模型输出的格式修复。

只做一类修复：把 JSON 数值位里的**算术算式**求值成数字
（例：``"amount": 37330.21 - 10981.21`` → ``"amount": 26349.0``）。

不改科目、不改凭证、不改结构、不补缺失字段——任何语义改动都不做，
因为一旦开始"猜"，评分就不再反映模型真实输出。
"""

from __future__ import annotations

import ast
import re
from typing import Any

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)
_EXPRESSION = re.compile(r"(?<=:)\s*([-+]?[\d.]+(?:\s*[-+*/]\s*[\d.()]+)+)\s*(?=[,}\]])")


def safe_eval(expression: str) -> float | None:
    """只允许数字与四则运算的求值，任何其它节点一律放弃。"""
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        return None

    def walk(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = walk(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        if isinstance(node, ast.BinOp) and isinstance(
            node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)
        ):
            left, right = walk(node.left), walk(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if right == 0:
                raise ValueError("division by zero")
            return left / right
        raise ValueError(f"unsupported node {type(node).__name__}")

    try:
        return round(walk(tree), 2)
    except (ValueError, TypeError):
        return None


def extract_json_text(text: str) -> str:
    """去掉代码块围栏，截取最外层 JSON 对象。"""
    fenced = _FENCE.search(text)
    body = fenced.group(1).strip() if fenced else (text or "").strip()
    start, end = body.find("{"), body.rfind("}")
    if start >= 0 and end > start:
        body = body[start : end + 1]
    return body


def repair_answer(text: str) -> tuple[str, list[dict[str, Any]]]:
    """返回 (修复后的 JSON 文本, 修复记录)。修复记录用于审计与报告。"""
    body = extract_json_text(text)
    repairs: list[dict[str, Any]] = []

    def replace(match: re.Match[str]) -> str:
        expression = match.group(1).strip()
        value = safe_eval(expression)
        if value is None:
            return match.group(0)
        repairs.append({"expression": expression, "value": value})
        return f" {value}"

    return _EXPRESSION.sub(replace, body), repairs
