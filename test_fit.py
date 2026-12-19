import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'.fitness-deps'))
from fitness import *
from tempfile import TemporaryDirectory
day=dt.date(2026,12,19)
names=['Луна','Искра']
s='Луна\n18 декабря\nПодвижность\n620/500 ККАЛ\nРасстояние\n7,4 км'
r=parse(s,names,day)
assert r==('Луна','2026-12-18',620,7.4,124)
assert parse(s.replace('Луна','ЛУНА ЗВЁЗДНАЯ'),{'Луна':'Луна Звёздная'},day)==r
try:
    parse(s,{'Луна':'Луна Звёздная'},day)
except ValueError:
    pass
else:
    raise AssertionError('short name accepted')
for bad in ['Фокс','18 ноября','17 декабря\n18 декабря']:
    try: parse(s.replace('Луна' if bad=='Фокс' else '18 декабря',bad),names,day)
    except ValueError: continue
    raise AssertionError()
assert parse(s.replace('620/500','620'),names,day)[4] is None
assert parse(s.replace('км','мили'),names,day)[3] is None
with TemporaryDirectory() as tmp:
    path=Path(tmp)/'demo.db'
    db=Store(path)
    sample=Path(tmp)/'checked.json'
    sample.write_text(json.dumps([['Луна',str(today()-dt.timedelta(days=1)),620,500,7.4]]))
    import_checked(db,sample,names)
    assert db.rows(names,'','z')[0][-1]==124
    db.q('DELETE FROM scores')
    db.save(r)
    db.save((*r[:3],8,None))
    assert db.claim('date')
    db.db.close()
    db=Store(path)
    assert not db.claim('date')
    rows=db.rows(names,r[1],r[1])
    assert rows==[(*r[:3],8,124)]
    assert post([],names) is None and 'неполные' in post(rows,names)
    db.db.close()
print('PASS')
