"""Opt-in MODEL adapter. Importing this package does not start a game or a model."""
import harness_imports  # noqa: F401  裸名按固定归属表查找，见该文件
from .catalog import Catalog
from .host import ModelHost
from .lessons import Lessons

__all__ = ['Catalog', 'ModelHost', 'Lessons']
