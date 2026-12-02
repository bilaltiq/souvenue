"""Download concert-type venues in the US from Overture Maps into overture-venues.json.

Used by "Find shows from your photos" to turn a photo's location into a venue name.
Run it again every few months to pick up new and renamed venues:

    pip install duckdb
    python3 import_overture_venues.py            # latest Overture release
    python3 import_overture_venues.py 2026-11-18.0

Overture places are CDLA Permissive 2.0 / Apache 2.0 (set per place). Credit:
"Venue locations © Overture Maps Foundation" (shown on /credits).
"""
import json,re,sys,urllib.request
from datetime import date
from pathlib import Path

ROOT=Path(__file__).parent
DEST=ROOT/'overture-venues.json'
# Overture's basic categories that host concerts, plus a few specific ones filed elsewhere.
BASIC={'music_venue','stadium_arena','theatre_venue','performing_arts_venue','festival_venue','dance_club','nightlife_venue'}
EXTRA={'auditorium','event_venue','amphitheater','concert_hall','opera_and_ballet','jazz_and_blues_venue'}
SKIP={'karaoke_venue','choir'}
MIN_CONFIDENCE=0.5

def latest_release():
 with urllib.request.urlopen('https://stac.overturemaps.org/catalog.json',timeout=30) as r:return json.load(r)['latest']

def main():
 import duckdb
 release=sys.argv[1] if len(sys.argv)>1 else latest_release()
 src=f's3://overturemaps-us-west-2/release/{release}/theme=places/type=place/*'
 c=duckdb.connect()
 for s in ('INSTALL httpfs','LOAD httpfs',"SET s3_region='us-west-2'"):c.execute(s)
 inlist=lambda xs:','.join("'"+x+"'" for x in sorted(xs))
 rows=c.execute(f"""
  SELECT coalesce(names.common['en'],names.primary) AS name,addresses[1].locality AS city,addresses[1].region AS region,
         round((bbox.ymin+bbox.ymax)/2,5) AS lat,round((bbox.xmin+bbox.xmax)/2,5) AS lng,
         taxonomy.primary AS category,coalesce(operating_status,'') AS status,round(confidence,2) AS confidence
  FROM read_parquet('{src}',hive_partitioning=false)
  WHERE bbox.xmin BETWEEN -180 AND -64 AND bbox.ymin BETWEEN 17 AND 72
    AND addresses[1].country='US' AND confidence>={MIN_CONFIDENCE}
    AND names.primary IS NOT NULL AND addresses[1].locality IS NOT NULL
    AND (basic_category IN ({inlist(BASIC)}) OR taxonomy.primary IN ({inlist(EXTRA)}))
    AND taxonomy.primary NOT IN ({inlist(SKIP)})
  ORDER BY lat,lng""").fetchall()
 seen=set();venues=[]
 for name,city,region,lat,lng,category,status,confidence in rows:
  key=(name.casefold(),round(lat,3),round(lng,3))
  if key in seen or not re.search('[A-Za-z]',name):continue  # skip duplicates and names with no English spelling
  seen.add(key);venues.append([name.strip(),city.strip(),(region or '').strip(),lat,lng,category,status,confidence])
 DEST.write_text(json.dumps({'source':'Overture Maps Foundation','release':release,'imported_at':date.today().isoformat(),'license':'CDLA-Permissive-2.0 / Apache-2.0 (per place)',
  'fields':['name','city','region','lat','lng','category','status','confidence'],'venues':venues},ensure_ascii=False,separators=(',',':'))+'\n',encoding='utf-8')
 print(f'Saved {len(venues):,} venues from Overture {release} to {DEST.name} ({DEST.stat().st_size/1e6:.1f} MB)')

if __name__=='__main__':main()
