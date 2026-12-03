"""梦羽 AI Studio 插件异常定义。"""

from __future__ import annotations


class ImageGenerationError(Exception):
    """生图流程中可以直接展示给用户的异常。"""


class ConfigError(ImageGenerationError):
    """配置缺失或参数不合法。"""


class ApiError(ImageGenerationError):
    """梦羽 AI Studio 接口返回错误或响应无法解析。"""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
