"""OCS 全流程历史与追溯。只读查询层加一个自己的旁库。用法见同目录 README.md。Python 3.6+。"""
import harness_imports  # noqa: F401  裸名按固定归属表查找，见该文件
from .index import HistoryError, Index, digest, make_id, parse_id, read_batch, scope_of
from .store import Store, default_path
from .query import chain, query, trace
from .views import VIEWS
from .export import archive, drop_branch, export, prune, rebuild, verify


def open_history(loop=None, memory=None, batches=(), scope=None, store=None, directions=None):
    """打开一个范围的历史。store 给旁库路径或 Store；不给则不读批注、用量和快照，也不会新建旁库。"""
    if store is not None and not isinstance(store, Store):
        store = Store(store)
    return Index(loop=loop, memory=memory, batches=batches, scope=scope, store=store, directions=directions)
