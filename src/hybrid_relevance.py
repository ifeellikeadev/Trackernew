"""Personal vacancy ranking: deterministic duties + optional local multilingual E5."""
from functools import lru_cache
import logging
import math
import os
import re
import unicodedata
from bs4 import BeautifulSoup

MODEL = 'intfloat/multilingual-e5-small'
LOG = logging.getLogger(__name__)
HEADINGS = {
    'duties': r'key responsibilities|your responsibilities|responsibilities|your mission|what you(?: will|[’\']ll) do|the role|deine aufgaben|ihre aufgaben|aufgaben(?:bereich)?|das erwartet dich|dein aufgabenbereich|deine mission',
    'required': r'must.haves?|minimum qualifications|required qualifications|required skills|mandatory requirements|muss.anforderungen|zwingende voraussetzungen|mindestens erforderlich',
    'preferred': r'preferred qualifications|preferred skills|nice.to.haves?|bonus points|desirable qualifications|wünschenswert|von vorteil|optionale anforderungen',
    'check': r'qualifications|requirements|your profile|what you bring|what we(?: are|[’\']re) looking for|dein profil|ihr profil|das bringst du mit|was du mitbringst|anforderungen|voraussetzungen',
    'skip': r'about us|about the company|who we are|we offer|what we offer|our benefits|benefits|why join us|apply now|über uns|wer wir sind|wir bieten|das bieten wir|deine vorteile|jetzt bewerben',
}
ALL = '|'.join('(?:'+v+')' for v in HEADINGS.values())
MUST = re.compile(r'\b(?:must|required|mandatory|essential|prerequisite|non.negotiable|zwingend|erforderlich|vorausgesetzt|unerlässlich|notwendig|pflicht)\b',re.I)
PREF = re.compile(r'\b(?:preferred|desirable|a plus|nice.to.have|advantage|ideally|idealerweise|von vorteil|wünschenswert|optional|von nutzen)\b',re.I)
NEG = re.compile(r'\b(?:not (?:required|necessary|mandatory)|no .{0,55}required|nicht (?:zwingend )?(?:erforderlich|notwendig|vorausgesetzt)|keine .{0,55}erforderlich)\b',re.I)
OWNER = re.compile(r'\b(?:own(?:s|ing)?|lead(?:s|ing)?|drive|oversee|take (?:full )?(?:ownership|responsibility)|accountable for|responsible for|manage(?:s)?|verantworte(?:n|st)?|verantwortung für|verantwortest|leite(?:n|st)?|steuer(?:n|st|ung)|führ(?:en|st)|eigenverantwortlich|gesamtverantwortung)\b',re.I)
DELIVERY = re.compile(r'\b(?:deliver(?:y|ables?|ing)?|implementation|rollout|go.live|execution|milestones?|workstreams?|acceptance|handover|programmes?|programs?|projects?|projekt\w*|programm\w*|umsetzung|einführung|abnahme|meilenstein\w*|inbetriebnahme|übergabe|liefer\w*)\b',re.I)
SUPPORT = re.compile(r'\b(?:support(?:s|ing)?|assist(?:s|ing)?|help(?:s|ing)?|contribute to|unterstütz\w*|mitwirk\w*|mitarbeit\w*|zuarbeiten)\b',re.I)
GENERIC = {'stakeholders','stakeholder management','budget','budgets','communication','reporting','governance','planning','schedule','risks','risk management','team','pmp','scrum','agile','project management','projektmanagement'}
OWNERSHIP_ONLY = re.compile(r'\b(?:budget\w*|stakeholder\w*|communications?|meeting\w*|reporting|schedules?|scheduling|plans?|financ\w*|costs?|documentation|besprechung\w*|termin\w*|kosten\w*|planung|bericht\w*)\b',re.I)
GERMAN = re.compile(r'\b(?:german(?: language)?|deutsch\w*)\b',re.I)
LEVEL = re.compile(r'(?<!\w)([abc][12])(?!\w)',re.I)
HIGH = re.compile(r'\b(?:fluent|fluency|business.fluent|native|verhandlungssicher\w*|fließend\w*|fliessend\w*|muttersprach\w*|sehr gut\w*)\b',re.I)
CERTS = {'PMP': r'\bpmp\b|\bproject management professional\b', 'PSM I': r'\bpsm\s*i\b|\bprofessional scrum master\s+i\b', 'CAPM': r'\bcapm\b|\bcertified associate in project management\b'}
FLAT_HEADING = re.compile(r'(?<!\w)('+ALL+r')\s*[:：]\s*',re.I)
FULL_HEADING = re.compile(r'(?:'+ALL+r')\s*[:：]?',re.I)

def sections(value):
    text = str(value or '')[:30000].replace('•','\n')
    if '<' in text:
        soup=BeautifulSoup(text,'html.parser')
        for tag in soup(['script','style']):tag.decompose()
        for tag in soup(['li','p','h1','h2','h3','h4','h5','h6','br']):tag.insert_before('\n')
        text=soup.get_text(' ',strip=False)
    text = FLAT_HEADING.sub(lambda m: '\n'+m[1]+':\n',text[:30000])
    state='unclassified'
    result=[]
    for line in re.split(r'\n+|(?<=[.!?;])\s+(?=[A-ZÄÖÜ])',text):
        line=' '.join(line.strip(' \t-–*').split())
        if not line: continue
        if FULL_HEADING.fullmatch(line):
            heading=line.rstrip(':： ').casefold()
            state=next(k for k,v in HEADINGS.items() if re.fullmatch(v,heading,re.I))
        elif state!='skip':
            result.append((state,line))
    return result

def clean(value):
    x=str(value or '').casefold().replace('ä','ae').replace('ö','oe').replace('ü','ue')
    return ' '.join(''.join(c if c.isalnum() else ' ' for c in unicodedata.normalize('NFKC',x)).split())

def has(text, term):
    needle=clean(term)
    return bool(needle and ' '+needle+' ' in ' '+text+' ')

def owns(line):
    verb=OWNER.search(line)
    if not verb or SUPPORT.search(line[:verb.start()]):return False
    scope=line[verb.end():verb.end()+120]
    if not DELIVERY.search(scope):return False
    # Managing a project's budget, reporting or stakeholders is supportive evidence, not delivery ownership.
    specific=re.search(r'\b(?:delivery|implementation|execution|rollout|go.live|acceptance|handover|umsetzung|einführung|inbetriebnahme|abnahme|übergabe|end.to.end)\b', scope,re.I)
    return bool(specific or not OWNERSHIP_ONLY.search(scope))

def check_requirements(parts, conf):
    checks={}
    priority={'Preferred':1,'Check wording':2,'Required':3}
    def add(label, kind):
        if label not in checks or priority[kind]>priority[checks[label]]:checks[label]=kind
    for section,line in parts:
        if section=='duties' and not (MUST.search(line) or PREF.search(line)):continue
        # Contrastive clauses can carry different requirements even in a single sentence.
        for clause in re.split(r'\s+(?:but|however|whereas|aber|jedoch|während)\s+|[,;]\s*(?=(?:German|Deutsch|English|Englisch|PMP|CAPM|PSM)\b)',line,flags=re.I):
            if NEG.search(clause):continue
            optional=PREF.search(clause)
            mandatory=MUST.search(clause)
            if section in ('unclassified','duties') and not (optional or mandatory):continue
            kind='Preferred' if optional and not mandatory else 'Check wording' if optional and mandatory else 'Required' if mandatory or section=='required' else 'Preferred' if section=='preferred' else 'Check wording'
            if GERMAN.search(clause):
                ordered='A1 A2 B1 B2 C1 C2'.split()
                level=next((m[1].upper() for m in LEVEL.finditer(clause) if re.search(r'(?:german|deutsch\w*)',clause[max(0,m.start()-38):m.end()+24],re.I)), '')
                # Avoid attaching a neighboring English level to German in mixed-language clauses.
                if re.search(r'\b(?:english|englisch)\b',clause,re.I) and not re.search(r'(?:german|deutsch\w*)\s*(?:(?:level|niveau|auf)\s*)?[:(]?\s*[abc][12]\b|\b[abc][12]\s*(?:german|deutsch\w*)',clause,re.I): level=''
                baseline=(conf.get('german_level') or '').upper()
                if level in ordered and baseline in ordered:
                    if ordered.index(level)>ordered.index(baseline):add('German '+level,kind)
                elif HIGH.search(clause):add('German fluency',kind)
                elif level in ordered:add('German '+level,kind)
            for label,pat in CERTS.items():
                if re.search(pat,clause,re.I):
                    add(label+(' (documented)' if label in conf.get('certifications',[]) else ' (verify)'),kind)
            for label,terms in conf.get('check_requirements',{}).items():
                if label.startswith('German requirement'):continue
                if any(has(clean(clause),term) for term in terms):add(label.removeprefix('Check ').removesuffix(' requirements'),kind)
    return '; '.join(f'{kind}: {label}' for label,kind in sorted(checks.items(),key=lambda x:-priority[x[1]]))

def round_score(points):return max(1,min(10,int(points/10+.5)))

def duty_lines(parts):
    action=re.compile(r'^(?:you (?:will |are responsible for )?|du |sie )?(?:coordinate|deliver|implement|facilitate|align|track|plan|run|ensure|roll out|koordinier\w*|begleit\w*|plan\w*|organisier\w*|verantwort\w*)\b',re.I)
    return list(dict.fromkeys(t for k,t in parts if (k=='duties' or (k=='unclassified' and (action.search(t) or (DELIVERY.search(t) and (OWNER.search(t) or SUPPORT.search(t)))))) and not (MUST.search(t) or PREF.search(t))))

def points_for(title,duties,conf):
    hits=[]
    title_points=22 if any(has(clean(title),t) for t in conf.get('core_titles',[])) else 10
    owned=sum(owns(line) for line in duties)
    points=title_points+(27+min(11,6*(owned-1)) if owned else 0)
    if owned:hits.append('Explicit ownership of delivery')
    elif any(SUPPORT.search(x) for x in duties):hits.append('Delivery support, not explicit ownership')
    text=clean(' '.join(duties))
    capabilities=0
    for group in conf.get('groups',[]):
        matched=[label for label,terms in group['concepts'].items() if any(clean(t) not in GENERIC and has(text,t) for t in terms)]
        if matched:
            capabilities+=min(8,3*len(matched)); hits.append(group['label']+': '+', '.join(matched[:2]))
    points+=min(30,capabilities)
    if duties and any(has(text,t) for g in conf.get('domains',[]) for t in g['terms']):
        points+=5; hits.append('Industry overlap in duties')
    return points,'; '.join(hits) or 'Little delivery evidence in captured text'

def score_rules(jobs,profile):
    conf=profile.get('relevance') or {}
    for job in jobs:
        job.pop('_fit_raw',None);job.pop('_fit_duties',None)
        parts=sections(job.get('description',''))
        duties=duty_lines(parts)
        notes=check_requirements(parts,conf)
        if not duties or len(' '.join(duties).split())<8:
            job.update(relevance_score=None,relevance_evidence='Insufficient evidence: duties missing or too short',relevance_notes=notes)
            continue
        points,hits=points_for(job.get('title',''),duties,conf)
        job.update(relevance_score=round_score(points),relevance_evidence='Rules v2 | '+hits,relevance_notes=notes,_fit_raw=points,_fit_duties=duties)
    return jobs

@lru_cache(maxsize=2)
def load_encoder(offline=True):
    import torch
    from transformers import AutoModel, AutoTokenizer
    torch.set_num_threads(2)
    kwargs=dict(local_files_only=offline,trust_remote_code=False)
    tok=AutoTokenizer.from_pretrained(MODEL,**kwargs)
    model=AutoModel.from_pretrained(MODEL,use_safetensors=True,**kwargs).eval()
    def encode(texts):
        out=[]
        for i in range(0,len(texts),16):
            batch=tok(texts[i:i+16],padding=True,truncation=True,max_length=256,return_tensors='pt')
            with torch.inference_mode():
                states=model(**batch).last_hidden_state
                mask=batch['attention_mask'].unsqueeze(-1).bool()
                avg=states.masked_fill(~mask,0).sum(dim=1)/mask.sum(dim=1).clamp(min=1)
                out.extend(torch.nn.functional.normalize(avg,dim=1).tolist())
        return out
    return encode

def chunks(duties):
    words=' '.join(duties).split()[:440]
    return [' '.join(words[i:i+110]) for i in range(0,len(words),110)]

def hybrid_rank(jobs,profile,encode=None):
    if encode is None and os.getenv('TRACKER_EMBEDDINGS','0')!='1':return 0
    cards=[str(x) for x in (profile.get('relevance') or {}).get('experience_examples',[]) if str(x).strip()][:24]
    entries=[(j,chunks(j['_fit_duties'])) for j in jobs if j.get('_fit_duties') and j.get('_fit_raw') is not None]
    if not cards or not entries:return 0
    try:
        encode=encode or load_encoder()
        examples=encode(['passage: '+x for x in cards])
        # Batch and deduplicate text across the run; no vectors or CV text are persisted or logged.
        queries=list(dict.fromkeys(c for _,cs in entries for c in cs))
        best={}
        for start in range(0,len(queries),96):
            block=queries[start:start+96]
            vectors=encode(['query: '+c for c in block])
            if len(vectors)!=len(block) or len(examples)!=len(cards):raise ValueError('Invalid embedding batch size')
            for key,vec in zip(block,vectors):
                similarity=max(sum(a*b for a,b in zip(vec,example)) for example in examples)
                if not math.isfinite(similarity):raise ValueError('Non-finite embedding similarity')
                best[key]=similarity
        updates=[]
        for job,parts in entries:
            sims=sorted((best[part] for part in parts),reverse=True)[:2]
            signal=sum(sims)/len(sims)
            # Starting calibration only; not a confidence/probability. Never penalize or override requirements.
            boost=20*max(0.,min(1.,(signal-.70)/.18))
            updates.append((job,round_score(job['_fit_raw']+boost)))
        for job,score in updates:
            job['relevance_score']=score
            job['relevance_evidence']=job['relevance_evidence'].replace('Rules v2 |','Hybrid v2 |',1)
        LOG.info('Hybrid relevance applied to %d postings',len(entries))
        return len(entries)
    except Exception as exc:
        LOG.warning('Embeddings unavailable (%s); keeping rules-only scores',type(exc).__name__)
        return 0

if __name__=='__main__':
    import sys
    if sys.argv[1:]!=['--warmup']:raise SystemExit('Usage: python -m src.hybrid_relevance --warmup')
    encode=load_encoder(offline=False)
    # Public synthetic test, not the career profile.
    query, related, unrelated=encode(['query: Leitung der Einführung einer Datenplattform und Koordination externer Dienstleister', 'passage: Led a data platform rollout and coordinated external vendors', 'passage: How to grow tomatoes and basil in your garden'])
    assert len(query)==384 and abs(sum(a*a for a in query)-1)<1e-4
    assert sum(a*b for a,b in zip(query,related))>sum(a*b for a,b in zip(query,unrelated)), 'Cross-language smoke ranking failed'
    print('Local multilingual E5 model is ready; German/English smoke ranking passed.')
