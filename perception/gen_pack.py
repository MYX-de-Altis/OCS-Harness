# -*- coding: utf-8 -*-
"""Generate two data tables from a GBII-compatible sector. Importing never writes files."""
import argparse
import json
import sys
from collections import OrderedDict as OD
from pathlib import Path


def generate(sector_path=None, pack_dir=None, *, ask=None):
    """Use explicit paths or let the host ask for missing ones before any writes."""
    if sector_path is None and ask:
        sector_path = ask('本项目的区域资料文件（sector.json）在哪里？')
    if pack_dir is None and ask:
        pack_dir = ask('本项目的数据包目录在哪里（写入 counters.json 和 hexes.json）？')
    if not sector_path or not str(sector_path).strip() or not pack_dir or not str(pack_dir).strip():
        raise ValueError('需要指定 --sector 和 --pack-dir')
    sector = Path(sector_path).expanduser().resolve()
    folder = Path(pack_dir).expanduser().resolve()
    sec = json.loads(sector.read_text(encoding='utf-8-sig'), object_pairs_hook=OD)

    # ---- counters
    types=OD((k,v) for k,v in sec['types'].items() if v['kind']!='dump')
    counters=OD((k,v) for k,v in sec['counters'].items() if sec['types'][v['type']]['kind']!='dump')
    counter_data = OD([
     ('schema','ocs-perception/counters/1'),('version','1.0.0'),
     ('source',OD([('origin',sector.name + ' 的 types 与 counters'),
       ('method','按本地 VMOD 算子图像人工标定正反面数值；VMOD 与存档本身不含印刷数值'),
       ('verified','按输入区域文件转换，需对照本项目初设核对')])),
     ('fields',OD([('kind','ground、hq、gun、air'),('steps','满编步数'),('re','满编 RE'),
       ('combat / move','该面的 [战力, AR, MA, 移动类型, HQ 投送距离(仅 hq)]'),('class','战斗地形类别下标：0 其他、1 装甲、2 机械化'),
       ('at','反坦克等级'),('capable','false 表示不能攻击且不施加 ZOC'),('fire / air_ar','[完好, 受损] 两面的射击值和空战值'),
       ('radius','航程（格）'),('throw_type','HQ 投送所用移动类型')])),
     ('lineage',OD([('setup_sha',sec['setup_sha']),('note','counters 里的 id 是 VASSAL 算子 ID，只适用于对应初设及其后续存档，换剧本须重新登记')])),
     ('types',types),('counters',counters),
     ('by_name',OD([('Ge Ju.87b','Ju'),('Ge Bf.109f','Bf')])),
     ('by_name_note','同名机型印刷数值相同，可按名称匹配；地面单位数值随番号不同，只接受 counters 里逐枚登记的'),
     ('estimates',OD([('basis','directions/README.md 的规模估算：师 3、旅团 1、营 ½。属于估算，不是印刷值'),
       ('re_by_name',[[r'( Div| RD| ID)( \(.*\))?$|RD ?\(mot\)$',3],[r' (Bde|Rgt)$| Rgt ',1],[r' Bn$',0.5]]),
       ('hq_by_name',r' (Corps|Army|Pz Grp|Op Grp|Cav Grp)$')]))
    ])

    # ---- hexes
    tmap={'open':('open','open'),'woods':('light_woods','light_woods'),'village':('village','open'),'city':('major_city','open')}
    hexes=OD((h,OD([('terrain',tmap[t][0]),('ground',tmap[t][1])])) for h,t in sec['hexes'].items())
    emap={'plain':OD(),'road':OD([('road','secondary_road')]),'minor':OD([('river','minor_river')]),
          'bridge':OD([('river','minor_river'),('road','secondary_road')])}
    edges=[[a,b,emap[k]] for a,b,k in sec['edges']]
    hex_data = OD([
     ('schema','ocs-perception/hexes/1'),('version','1.0.0'),
     ('source',OD([('origin',sector.name + ' 的 hexes、edges、trace、bases、airspace'),
       ('method','对照 VMOD 底图与 Terrain Key 人工标定'),('verified','按输入区域文件转换，需对照本项目图版核对')])),
     ('fields',OD([('terrain','战斗地形（Combat TEC 的行）'),('ground','移动地形（Movement TEC 的行）。城市、村庄对移动无影响，取所在地面'),
       ('edges','[格, 邻格, {river: 河流格边, road: 道路类型}]，双向相同')])),
     ('region',OD([('name',sec.get('label', sector.stem)),('weather_region','north'),('complete',False),
       ('note','未列出的格与格边一律未知，不能解释为不可通行或无敌情')])),
     ('hexes',hexes),('edges',edges),
     ('trace',sec['trace']),('bases',sec['bases']),('airspace',sec['airspace']),('noncombat',sec['noncombat']),
     ('dead',sec['dead']),('hip',sec['hip'])
    ])

    folder.mkdir(parents=True, exist_ok=True)
    tables = {'counters.json': counter_data, 'hexes.json': hex_data}
    if any((folder / name).exists() and (folder / name).samefile(sector) for name in tables):
        raise ValueError('输出文件不能覆盖输入的区域资料')
    for name, obj in tables.items():
        with (folder / name).open('w', encoding='utf-8', newline='\n') as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.write('\n')
    return dict(types=len(types), counters=len(counters), hexes=len(hexes), edges=len(edges))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sector', help='Path to the sector JSON file')
    parser.add_argument('--pack-dir', help='Project data directory for the two output tables')
    args = parser.parse_args()
    try:
        result = generate(args.sector, args.pack_dir,
                          ask=(lambda question: input(question).strip().strip('"')) if sys.stdin.isatty() else None)
    except (OSError, ValueError, KeyError, EOFError) as exc:
        parser.error(str(exc))
    print('ok', result['types'], result['counters'], result['hexes'], result['edges'])


if __name__ == '__main__':
    main()
