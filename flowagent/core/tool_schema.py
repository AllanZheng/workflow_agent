"""在本地解析工具输入约束，绝不为模型请求访问外部 Schema。"""

import json
from typing import Any

from jsonschema import Draft202012Validator, SchemaError
from jsonschema.validators import validator_for
from referencing import Registry


def _check_references(node: Any) -> None:
    """只允许当前文档内的引用，禁用远程和文件解析。"""
    if isinstance(node, list):
        for member in node:
            _check_references(member)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in ("$ref", "$dynamicRef", "$recursiveRef") and (
                not isinstance(value, str) or not value.startswith("#")
            ):
                raise ValueError("external_schema_reference")
            _check_references(value)


def compile_schema(schema: dict):
    """按显式方言选验证器，缺省使用 2020-12。未知方言不得悄悄降级。"""
    if not isinstance(schema, dict) or schema.get("type", "object") != "object":
        raise ValueError("invalid_tool_schema")
    try:
        _check_references(schema)
        cls = validator_for(schema, default=None) if "$schema" in schema else Draft202012Validator
        if cls is None:
            raise ValueError("unsupported_tool_schema")
        cls.check_schema(schema)
        return cls(schema, registry=Registry())
    except (SchemaError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("invalid_tool_schema") from exc


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    """重复字段无法确定模型的真实意图，避免后值覆盖前值。"""
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate_json_key")
    return value


def strict_object(raw: str) -> dict:
    """工具参数必须是标准 JSON 对象，不接收 NaN、无穷大或重复键。"""
    parsed = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(parsed, dict):
        raise ValueError("invalid_tool_arguments")
    json.dumps(parsed, allow_nan=False)
    return parsed
