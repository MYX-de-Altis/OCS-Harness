"""Single-file offline report. No external JS, fonts, remote assets or external service."""
from pathlib import Path
import json

def report(result):
    payload=json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(',',':')).replace('<',r'\u003c')
    return Path(__file__).with_name('dashboard.html').read_text('utf8').replace('__DATA__',payload)


def review(run, **options):
    """模块 11 的复盘统计入口。只读一方的调度器库，返回可直接存成 JSON 的结果。

    options 可给 usage、prices、outcomes、memory、label，含义见 review/README.md。结果只作复盘用途。
    """
    import sys
    folder = str(Path(__file__).with_name('review'))
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import stats
    return stats.summary(str(run), **options)


if __name__ == '__main__':
    import runpy
    import sys
    sys.argv[0] = str(Path(__file__).with_name('review') / 'cli.py')
    runpy.run_path(sys.argv[0], run_name='__main__')
