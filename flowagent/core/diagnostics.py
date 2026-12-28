"""托管调用诊断。异常消息、代码行和局部变量都可能包含上游数据。"""

from pathlib import Path
import traceback


def safe_stack(exc: BaseException) -> str:
    """仅记录异常类型及调用栈的文件、行号和函数，不展开异常内容。"""
    frames = [f"  {Path(frame.filename).name}:{frame.lineno} in {frame.name}"
              for frame in traceback.extract_tb(exc.__traceback__)]
    return "\n".join([type(exc).__name__, *frames])
