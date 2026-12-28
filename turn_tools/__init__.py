"""Public host interface. Do not expose ctx or the source path as model arguments."""
import harness_imports  # noqa: F401  裸名按固定归属表查找，见该文件
import os
from pathlib import Path
from jsonschema import Draft7Validator
from tools.registry import merge
from . import transport, scenario, phase, legal, verify, special_rules
from .core import HERE, Query, read, require

SPEC = read(HERE / 'toolspec.json')
SCHEMAS = {t['name']: merge(SPEC['defaults'], t) for t in SPEC['tools']}
HANDLERS = {
    'transport.network': transport.network,
    'scenario.weather': scenario.weather,
    'scenario.arrivals': scenario.arrivals,
    'scenario.special': scenario.special,
    'scenario.specials': special_rules.listing,
    'actions.legal': legal.legal,
    'phase.survey': lambda q, a: phase.process(q, a, False),
    'phase.close': lambda q, a: phase.process(q, a, True),
    'rules.verify': verify.verify,
}


def validate(schema, value):
    problem = next(Draft7Validator(schema).iter_errors(value), None)
    if problem:
        raise ValueError('{}: {}'.format(list(problem.absolute_path), problem.message))


def run(name, ctx, args, source=None, *, pack_dir=None, ask=None):
    require(name in HANDLERS, 'unknown turn tool')
    spec = SCHEMAS[name]
    validate(spec['input']['schema'], dict(ctx=ctx, args=args))
    if source is None and os.environ.get('OCS_TURN_SOURCE'):
        source = read(Path(os.environ['OCS_TURN_SOURCE']))
    q = Query(ctx, source, pack_dir=pack_dir, ask=ask)
    try:
        result = HANDLERS[name](q, args)
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError('invalid input or host projection: {}'.format(exc)) from exc
    if result['coverage'] != 'complete':                    # 其余缺项只作说明，不改变已查全的结果；用到的由工具经 q.noted 计入
        result['gaps'] += [g for g in q.src.get('projection_missing', []) if g not in result['gaps']]
    validate(spec['output']['schema'], result)
    return result


def _entry(name):
    def call(ctx, args, *, pack_dir=None, ask=None):
        return run(name, ctx, args, pack_dir=pack_dir, ask=ask)
    return call


for _name in HANDLERS:
    globals()[_name.replace('.', '_')] = _entry(_name)
