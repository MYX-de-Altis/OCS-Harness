"""裸名导入的唯一归属表。装上之后，导入到哪个文件不取决于先后顺序、当前目录或 sys.path 的次序。Python 3.6+，只用标准库。

工程里有两类目录：
  平铺目录（FLAT）  目录里的模块互相用裸名导入（import ledger、import scheduler），别的目录也用裸名取它们。
                    裸名归它们所有，同一个裸名只能有一个主人；重名的（cli）一律不许裸名导入，用 load('loop/cli.py')。
  包目录            roles、host_adapter、history、planning 等，内部用相对导入，对外用带包名的导入。
                    里面的模块不占裸名：history/store.py 只能写作 history.store，裸名 store 恒为 memory/store.py。
工程外的脚本目录（ocs-vassal-turn/scripts）不进 sys.path，用 turn_script('segment') 按文件路径载入，
注册名带 ocs_turn_ 前缀，不占裸名。它们彼此之间的裸名导入在载入期间指向同目录的那一份。

各目录的 __init__.py（analysis_tools、embedding 不用裸名，除外）和平铺目录里最先载入的模块都导入本模块，导入即生效。新脚本从工程外启动时先
    sys.path.insert(0, 工程根); import harness_imports

"""
import ast
import hashlib
import importlib.util
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TURN_SCRIPTS = ROOT.parent / 'ocs-vassal-turn' / 'scripts'
FLAT = ('.', 'acceptance', 'loop', 'memory', 'review', 'session', 'supervise', 'tools', 'vassal')
# 包目录里个别被裸名使用的模块
EXTRA = {'snapshot': 'directions/snapshot.py',
         'ocs_crt_calculator': 'analysis_tools/ocs_crt_calculator.py'}
_LOCK = threading.RLock()
_READY = set()                                      # 已载入完的注册名


def scan():
    """返回 (归属表 {裸名: 文件}, 重名 {裸名: [文件]})。包以它的 __init__.py 表示。"""
    found = {}
    for folder in FLAT:
        for f in sorted((ROOT / folder).iterdir()):
            if f.suffix == '.py' and f.stem != '__init__':
                found.setdefault(f.stem, []).append(f)
            elif f.suffix == '' and (f / '__init__.py').is_file():
                found.setdefault(f.name, []).append(f / '__init__.py')
    for name, rel in EXTRA.items():
        found.setdefault(name, []).append(ROOT / rel)
    return ({k: v[0] for k, v in found.items() if len(v) == 1}, {k: v for k, v in found.items() if len(v) > 1})


class Finder:
    """放在 sys.meta_path 最前。只管归属表里的顶层名字，其余照常查找。"""

    def __init__(self):
        self.owned, self.clash = scan()

    def find_spec(self, name, path=None, target=None):
        if path is not None:
            return None
        f = self.owned.get(name)
        if f is not None:
            more = dict(submodule_search_locations=[str(f.parent)]) if f.name == '__init__.py' else {}
            return importlib.util.spec_from_file_location(name, str(f), **more)
        if name in self.clash and not name.startswith('test_'):
            raise ImportError('裸名 {} 在工程里有多份（{}），不能确定取哪一份。用 harness_imports.load(相对路径)'.format(
                name, '、'.join(f.relative_to(ROOT).as_posix() for f in self.clash[name])), name=name)
        return None


def install():
    """把归属表装到查找链最前。重复调用无妨。"""
    with _LOCK:
        if FINDER not in sys.meta_path:
            sys.meta_path.insert(0, FINDER)


def _load(name, path, siblings=None):
    if name in _READY and name in sys.modules:
        return sys.modules[name]
    with _LOCK:
        if name in sys.modules:
            return sys.modules[name]
        spec = importlib.util.spec_from_file_location(name, str(path))
        mod = importlib.util.module_from_spec(spec)
        kept = {k: sys.modules.get(k) for k in siblings or {}}
        sys.modules[name] = mod
        sys.modules.update(siblings or {})
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        finally:
            for k, old in kept.items():
                if old is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old
        _READY.add(name)
        return mod


def load(rel):
    """按相对工程根的路径载入工程内的一个文件，如 load('loop/cli.py')，注册名为 ocs_loop_cli。"""
    path = (ROOT / rel).resolve()
    return _load('ocs_' + '_'.join(path.relative_to(ROOT).with_suffix('').parts), path)


def turn_script(name, folder=None):
    """载入工程外脚本目录里的一个模块，注册名为 ocs_turn_<名>。folder 省略时为 ocs-vassal-turn/scripts。"""
    home = TURN_SCRIPTS if folder is None else Path(folder).resolve()
    tag = '' if home == TURN_SCRIPTS else hashlib.sha256(str(home).encode('utf8')).hexdigest()[:8] + '_'
    full = 'ocs_turn_' + tag + name
    if full in _READY and full in sys.modules:
        return sys.modules[full]
    path = home / (name + '.py')
    if not path.is_file():
        raise ImportError('找不到脚本 ' + str(path), name=name)
    mates = {n: turn_script(n, folder) for n in bare_imports(path) if n != name and (home / (n + '.py')).is_file()}
    return _load(full, path, mates)


def bare_imports(path):
    """文件里绝对导入的顶层名字，不论写在哪一层。"""
    out = set()
    for x in ast.walk(ast.parse(Path(path).read_text('utf-8-sig'))):
        if isinstance(x, ast.Import):
            out.update(a.name.split('.')[0] for a in x.names)
        elif isinstance(x, ast.ImportFrom) and not x.level:
            out.add(x.module.split('.')[0])
    return out


FINDER = Finder()
install()
