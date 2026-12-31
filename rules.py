"""Pure room and message rules, shared by the scheduler and offline tests."""
import re

RANK = {'single': 0, 'double': 1, 'family': 2}
WORDS = {'first':1,'second':2,'third':3,'fourth':4,
         '1st':1,'2nd':2,'3rd':3,'4th':4,'ground':1}

def mins(t):
    if isinstance(t,(int,float)): return int(t)
    m=re.search(r'(\d{1,2}):(\d{2})',str(t or ''))
    if not m: return 0
    h=int(m[1]); minute=int(m[2]); suffix=str(t)[m.end():].strip().lower()
    if suffix.startswith('pm') and h<12: h+=12
    if suffix.startswith('am') and h==12: h=0
    return h*60+minute

def room_requirements(b):
    c=(b.get('comment') or '').lower()
    rank=RANK.get(b.get('room_type'),0)
    if re.search(r'\b(bigger|larger|upgrade|king|queen|double bed|two adults|partner|husband|wife|sister|brother)\b',c):
        rank=max(rank,1)
    if re.search(r'\b(family room|two children|three children|four children|large family|two kids|three kids)\b',c):
        rank=2
    lo,hi=1,4
    if b.get('step_free') or re.search(r'wheelchair|step.free|no stairs|cannot climb|can.t climb|mobility',c):
        hi=1
    floor_pattern=r'(?:floor\s*([1-4])|\b(first|second|third|fourth|1st|2nd|3rd|4th|ground)\s*floor)'
    for m in re.finditer(floor_pattern,c):
        f=int(m[1]) if m[1] else WORDS[m[2]]
        before=c[max(0,m.start()-35):m.start()]
        after=c[m.end():m.end()+28]
        if re.search(r'nothing above|no (?:higher|above)|not above|at most|maximum|up to|below or on',before) or re.match(r'\s*(?:or lower|or below|and below|or less)',after):
            hi=min(hi,f)
        elif re.search(r'at least|above|higher than',before):
            lo=max(lo,f+(1 if re.search(r'above|higher than',before) else 0))
        elif re.match(r'\s*(?:or higher|and above|or above|or more)',after):
            lo=max(lo,f)
        else:
            lo=max(lo,f); hi=min(hi,f)
    return rank,lo,hi

def choose(b,rooms,excluded=()):
    if b.get('room_type') not in RANK: return None
    rank,lo,hi=room_requirements(b)
    c=(b.get('comment') or '').lower()
    options=[]
    for r in rooms:
        if r['room'] in excluded or r.get('occupied_by') or not r.get('clean') or r.get('cleaner_inside'): continue
        rr=RANK.get(r.get('type'),-1)
        if rr<rank or not lo<=r.get('floor',0)<=hi: continue
        score=(rr-rank)*20+(5 if r['floor']==1 and hi>1 else 0)
        if re.search(r'high floor|upper floor|highest',c): score-=r['floor']*3
        if re.search(r'low floor|lower floor',c): score+=r['floor']*3
        options.append((score,r['room'],r))
    return min(options,key=lambda x:(x[0],x[1]))[2] if options else None

def classify(text):
    s=(text or '').lower()
    patterns={
      'room_problem':r'\bbroken\b|\bleak\w*|\bflood\w*|not work|doesn.t work|stopped working|no (?:hot water|water|power|heat|air|ac|a/c)|\bfault\w*|\brepair\w*|\bblocked\b|\bclog\w*|burning smell.*(?:socket|wire)|(?:socket|wire).*burning smell|no funciona|averiad|se (?:rompi|atasc)',
      'noise':r'noise|noisy|loud|music|banging|disturb|quiet|shouting|ruido',
      'late_arrival':r'late (?:arrival|check.in|arriv)|arriv\w* late|after midnight|delayed flight|flight (?:is |was )?delayed|11pm|late check',
      'early_checkin':r'early (?:check.in|arriv)|check.in early|arriv\w* early|before check.in|hours? before check.in|into the room.*before',
      'refund':r'refund|money back|reimburse|compensat|chargeback|reembolso',
      'lost_property':r'\blost\b|left (?:my|our|a|the)|missing (?:my|our|a|the)|forgot|perd[ií]|dej[eé] mi',
      'safety':r'burning smell|smell of burning|electrical fault|live wire|unsafe|danger|injur|hurt|smoke|fire|gas smell|smell of gas|sparks?|electric shock|electri[cç].*shock|hazard|flood|slip|blood|medical|emergency|threat|fell|fall|broken glass|carbon monoxide|peligro|humo|incendio',
    }
    topics=[k for k,p in patterns.items() if re.search(p,s)]
    if not topics or '?' in s or '¿' in s: topics.append('question')
    return topics

def reply_text(topics):
    parts=[]
    if 'safety' in topics: parts.append('Please move away from the hazard and contact local emergency services if there is immediate danger. I am alerting the duty manager now.')
    if 'refund' in topics: parts.append('I have referred your request to the manager for review. I cannot approve or promise a refund.')
    if 'room_problem' in topics: parts.append('I am sorry about the room issue. We will arrange maintenance as soon as possible.')
    if 'noise' in topics: parts.append('I am sorry about the noise. We will investigate and ask the source to keep it down.')
    if 'late_arrival' in topics: parts.append('Thank you for letting us know. Our front desk will assist with late check-in.')
    if 'early_checkin' in topics: parts.append('We will check for a suitable clean room on arrival and offer early check-in if one is available.')
    if 'lost_property' in topics: parts.append('We will check with housekeeping and lost property. Please share any identifying details.')
    if 'question' in topics: parts.append('Our front desk will check the details and assist you shortly.')
    return ' '.join(parts)
