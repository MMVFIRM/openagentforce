from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping


class ExpressionError(ValueError):
    pass


class ScriptExecutionError(RuntimeError):
    pass


MAX_AST_NODES = 96
MAX_DEPTH = 16
MAX_STRING = 4096
MAX_COLLECTION = 256
MAX_NUMERIC_ABS = 1e12
_ALLOWED_CALLS = {"len", "contains", "exists", "coalesce", "min", "max", "abs", "round"}


def _validate_tree(tree: ast.AST) -> None:
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_AST_NODES:
        raise ExpressionError("expression is too complex")
    def depth(node: ast.AST) -> int:
        children = list(ast.iter_child_nodes(node))
        return 1 + max((depth(x) for x in children), default=0)
    if depth(tree) > MAX_DEPTH:
        raise ExpressionError("expression is too deeply nested")
    forbidden = (ast.Attribute, ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.NamedExpr)
    if any(isinstance(x, forbidden) for x in nodes):
        raise ExpressionError("attribute access and comprehensions are forbidden")


def evaluate(expression: str | int | float | bool | None, context: Mapping[str, Any]) -> Any:
    if not isinstance(expression, str):
        return expression
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ExpressionError(str(exc)) from exc
    _validate_tree(tree)
    return _eval(tree.body, context)


def _bounded(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_STRING:
        raise ExpressionError("string result exceeds limit")
    if isinstance(value, (list, tuple, dict, set)) and len(value) > MAX_COLLECTION:
        raise ExpressionError("collection exceeds limit")
    if isinstance(value, (int, float)) and abs(value) > MAX_NUMERIC_ABS:
        raise ExpressionError("numeric result exceeds limit")
    return value


def _eval(node: ast.AST, ctx: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Constant): return _bounded(node.value)
    if isinstance(node, ast.Name):
        if node.id not in ctx: raise ExpressionError(f"unknown name {node.id}")
        return ctx[node.id]
    if isinstance(node, ast.List): return _bounded([_eval(x, ctx) for x in node.elts])
    if isinstance(node, ast.Tuple): return _bounded(tuple(_eval(x, ctx) for x in node.elts))
    if isinstance(node, ast.Dict): return _bounded({_eval(k, ctx): _eval(v, ctx) for k, v in zip(node.keys, node.values)})
    if isinstance(node, ast.Subscript):
        value = _eval(node.value, ctx)
        key = _eval(node.slice, ctx)
        if not isinstance(value, Mapping) or not isinstance(key, (str, int)):
            raise ExpressionError("only mapping lookup by string/integer key is allowed")
        return value.get(key)
    if isinstance(node, ast.UnaryOp):
        value = _eval(node.operand, ctx)
        if isinstance(node.op, ast.Not): return not value
        if isinstance(node.op, ast.USub) and isinstance(value, (int, float)): return _bounded(-value)
        if isinstance(node.op, ast.UAdd) and isinstance(value, (int, float)): return _bounded(+value)
    if isinstance(node, ast.BoolOp):
        vals = [_eval(x, ctx) for x in node.values]
        return all(vals) if isinstance(node.op, ast.And) else any(vals)
    if isinstance(node, ast.BinOp):
        left, right = _eval(node.left, ctx), _eval(node.right, ctx)
        if isinstance(node.op, ast.Add): return _bounded(left + right)
        if isinstance(node.op, ast.Sub): return _bounded(left - right)
        if isinstance(node.op, ast.Mult):
            if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
                raise ExpressionError("multiplication is numeric-only")
            return _bounded(left * right)
        if isinstance(node.op, ast.Div): return _bounded(left / right)
        if isinstance(node.op, ast.Mod): return _bounded(left % right)
    if isinstance(node, ast.Compare):
        left = _eval(node.left, ctx)
        for op, other_node in zip(node.ops, node.comparators):
            right = _eval(other_node, ctx)
            try:
                ok = ((isinstance(op, ast.Eq) and left == right) or (isinstance(op, ast.NotEq) and left != right)
                      or (isinstance(op, ast.Lt) and left < right) or (isinstance(op, ast.LtE) and left <= right)
                      or (isinstance(op, ast.Gt) and left > right) or (isinstance(op, ast.GtE) and left >= right)
                      or (isinstance(op, ast.In) and left in right) or (isinstance(op, ast.NotIn) and left not in right)
                      or (isinstance(op, ast.Is) and left is right) or (isinstance(op, ast.IsNot) and left is not right))
            except (TypeError, ValueError):
                ok = False
            if not ok: return False
            left = right
        return True
    if isinstance(node, ast.IfExp): return _eval(node.body if _eval(node.test, ctx) else node.orelse, ctx)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _ALLOWED_CALLS:
        args = [_eval(x, ctx) for x in node.args]
        name = node.func.id
        if name == "len": return len(args[0])
        if name == "contains": return args[1] in args[0]
        if name == "exists": return args[0] is not None
        if name == "coalesce": return next((x for x in args if x is not None), None)
        if name == "min": return min(args)
        if name == "max": return max(args)
        if name == "abs": return _bounded(abs(args[0]))
        if name == "round": return round(*args)
    raise ExpressionError(f"unsupported expression node {type(node).__name__}")


def resolve(value: Any, context: Mapping[str, Any]) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$expr"}: return evaluate(value["$expr"], context)
        return {k: resolve(v, context) for k, v in value.items()}
    if isinstance(value, list): return [resolve(v, context) for v in value]
    return value


@dataclass
class ScriptResult:
    status: str
    variables: dict[str, Any]
    output: Any = None
    trace: list[dict[str, Any]] = field(default_factory=list)


class ScriptEngine:
    def __init__(self, *, policies: Mapping[str, str], action_runner: Callable, knowledge_retriever: Callable, delegate_runner: Callable | None = None):
        self.policies = dict(policies); self.action_runner = action_runner; self.knowledge_retriever = knowledge_retriever; self.delegate_runner = delegate_runner

    def run(self, steps: list[dict[str, Any]], inputs: dict[str, Any], execute: bool = False) -> ScriptResult:
        variables = dict(inputs); trace: list[dict[str, Any]] = []
        status, output = self._steps(steps, variables, trace, execute)
        return ScriptResult(status, variables, output, trace)

    def _steps(self, steps, variables, trace, execute):
        for step in steps:
            if len(step) != 1: raise ScriptExecutionError("each script step must contain one operation")
            op, body = next(iter(step.items()))
            if op == "set": variables[body["var"]] = resolve(body.get("value"), variables); trace.append({"op": op, "var": body["var"]})
            elif op == "require":
                name = body["policy"]; passed = bool(evaluate(self.policies[name], variables)); trace.append({"op": op, "policy": name, "passed": passed})
                if not passed: return "blocked", {"policy": name, "reason": body.get("message", "policy failed")}
            elif op == "retrieve":
                query = str(evaluate(body["query"], variables)); result = self.knowledge_retriever(body["library"], query, int(body.get("limit", 5))); variables[body.get("into", "evidence")] = result; trace.append({"op": op, "count": len(result)})
            elif op == "action":
                arguments = resolve(body.get("arguments", {}), variables); result = self.action_runner(body["name"], arguments, execute, body.get("idempotency_key")); variables[body.get("into", "action_result")] = result; trace.append({"op": op, "name": body["name"], "result": result})
            elif op == "delegate":
                if self.delegate_runner is None: raise ScriptExecutionError("delegate runner not configured")
                payload = resolve(body.get("inputs", {}), variables); result = self.delegate_runner(body.get("agent") or body.get("subagent"), payload, execute); variables[body.get("into", "delegated_result")] = result; trace.append({"op": op, "target": body.get("agent") or body.get("subagent")})
            elif op == "if":
                condition = bool(evaluate(body["condition"], variables)); trace.append({"op": op, "value": condition}); status, output = self._steps(body.get("then", []) if condition else body.get("else", []), variables, trace, execute)
                if status != "completed" or output is not None: return status, output
            elif op == "stop":
                output = resolve(body.get("output"), variables); status = str(body.get("status", "completed")); trace.append({"op": op, "status": status}); return status, output
            else: raise ScriptExecutionError(f"unsupported script operation {op}")
        return "completed", variables.get("action_result")
