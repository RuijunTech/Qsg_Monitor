"""受限表达式静态校验器。

只用 ast.parse 做语法/白名单校验，绝不 eval/exec，不执行任何表达式。
signal-code-spec 的 ExpressionEngine 只是运行时 eval Protocol，没有 grammar/静态校验，
故 M7 自建校验器；策略计算任务执行前仍须做最终校验（纵深防御）。
"""

import ast
from typing import Dict, List, Set

from .catalog import MetadataCatalog


class ExpressionValidationError(ValueError):
    pass


ALLOWED_BINOPS = {ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.Pow}
ALLOWED_CMPOPS = {ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq}
ALLOWED_UNARYOPS = {ast.USub, ast.UAdd, ast.Not}
ALLOWED_BOOLOPS = {ast.And, ast.Or}
ALLOWED_FUNCTIONS = {"abs", "min", "max"}
MAX_EXPR_LEN = 200
MAX_DEPTH = 10


def _check_ast(node: ast.AST, var_names: Set[str], depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise ExpressionValidationError("表达式嵌套过深")

    if isinstance(node, ast.Expression):
        _check_ast(node.body, var_names, depth)
    elif isinstance(node, ast.Constant):
        v = node.value
        if not isinstance(v, (int, float, bool)):
            raise ExpressionValidationError(f"不支持的常量: {v!r}")
        if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
            raise ExpressionValidationError("不允许 NaN/Inf 常量")
    elif isinstance(node, ast.Name):
        if node.id not in var_names:
            raise ExpressionValidationError(f"未知变量: {node.id}")
    elif isinstance(node, ast.BinOp):
        if type(node.op) not in ALLOWED_BINOPS:
            raise ExpressionValidationError(f"不允许的运算符: {type(node.op).__name__}")
        _check_ast(node.left, var_names, depth + 1)
        _check_ast(node.right, var_names, depth + 1)
    elif isinstance(node, ast.Compare):
        _check_ast(node.left, var_names, depth + 1)
        for op in node.ops:
            if type(op) not in ALLOWED_CMPOPS:
                raise ExpressionValidationError(f"不允许的比较运算符: {type(op).__name__}")
        for c in node.comparators:
            _check_ast(c, var_names, depth + 1)
    elif isinstance(node, ast.UnaryOp):
        if type(node.op) not in ALLOWED_UNARYOPS:
            raise ExpressionValidationError(f"不允许的一元运算符: {type(node.op).__name__}")
        _check_ast(node.operand, var_names, depth + 1)
    elif isinstance(node, ast.BoolOp):
        if type(node.op) not in ALLOWED_BOOLOPS:
            raise ExpressionValidationError(f"不允许的布尔运算符: {type(node.op).__name__}")
        for v in node.values:
            _check_ast(v, var_names, depth + 1)
    elif isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_FUNCTIONS:
            raise ExpressionValidationError("不允许的函数调用（白名单: abs/min/max）")
        for a in node.args:
            _check_ast(a, var_names, depth + 1)
    else:
        raise ExpressionValidationError(f"不允许的语法: {type(node).__name__}")


def validate_expression(expression: str, var_names: Set[str]) -> None:
    if not expression or len(expression) > MAX_EXPR_LEN:
        raise ExpressionValidationError("表达式为空或过长")
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as e:
        raise ExpressionValidationError(f"语法错误: {e}")
    _check_ast(tree, var_names)


class ExpressionValidator:
    def __init__(self, catalog: MetadataCatalog) -> None:
        self.catalog = catalog

    def validate_signal(
        self,
        expression: str,
        var_map: Dict[str, str],
        required_fields: List[dict],
    ) -> None:
        validate_expression(expression, set(var_map.keys()))
        field_names = {f.name for f in self.catalog.list_signal_fields()}
        for var, field in var_map.items():
            if not var.isidentifier():
                raise ExpressionValidationError(f"非法变量名: {var}")
            if field not in field_names:
                raise ExpressionValidationError(f"未知字段: {field}")
        for rf in required_fields:
            name = rf.get("name") if isinstance(rf, dict) else None
            if not name or name not in field_names:
                raise ExpressionValidationError(f"未知 required 字段: {name}")

    def validate_strategy(
        self,
        expression: str,
        var_map: Dict[str, str],
        allowed_signal_ids: Set[str],
    ) -> None:
        validate_expression(expression, set(var_map.keys()))
        for var, sig in var_map.items():
            if not var.isidentifier():
                raise ExpressionValidationError(f"非法变量名: {var}")
            if sig not in allowed_signal_ids:
                raise ExpressionValidationError(f"不可用信号: {sig}")
