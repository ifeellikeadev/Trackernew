"""Bundled tracker modules with tested health and runtime fixes."""
import importlib.abc as _abc
import importlib.util as _util
import sys as _sys
from pathlib import Path as _Path
_SOURCES = {}

# Module: src/diagnostics.py
_SOURCES['diagnostics'] = r'''"""Consolidated diagnostics implementation. See INSTALL.txt for migration details."""
from __future__ import annotations

# ========================================================================
# source_budget: consolidated implementation
# ========================================================================
"""One synchronous deadline per employer, shared by listing and detail calls.
SIGALRM enforcement targets the Linux main-thread GitHub runner. Other runtimes
use cooperative checks and explicitly report that enforcement is unavailable.
No worker threads, login automation or background delivery.
"""
import contextvars, logging, signal, threading, time
from contextlib import contextmanager
_CURRENT = contextvars.ContextVar('source_budget', default=None)
logger = logging.getLogger('job_scraper.ats')
DEFAULT_SOURCE_SECONDS = 180.0
class SourceDeadline(BaseException):
    """Not swallowed by generic scraper except Exception handlers."""
class SourceBudget:
    def __init__(self, seconds=DEFAULT_SOURCE_SECONDS):
        self.seconds=float(seconds);self.started=time.monotonic();self.deadline=self.started+self.seconds
        self.candidates=[];self.expired=False;self.listing_interrupted=False;self.detail_skipped=0;self.phase=''
        self.enforced=hasattr(signal,'setitimer') and threading.current_thread() is threading.main_thread()
    def remaining(self):return max(0.0,self.deadline-time.monotonic())
    def remember(self,jobs):
        from src.extraction import dedupe
        self.candidates=dedupe(self.candidates+list(jobs))
        return jobs
    def call(self,fn,*args,default=None,phase='operation',**kwargs):
        self.phase=phase
        if self.remaining()<=0:
            self.expired=True
            return default
        if not self.enforced:
            try:return fn(*args,**kwargs)
            except SourceDeadline:
                self.expired=True
                return default
        # Preserve any enclosing alarm; never replace an existing watchdog.
        old_timer=signal.getitimer(signal.ITIMER_REAL)
        if old_timer[0]>0:
            logger.warning('Source deadline alarm unavailable: enclosing timer active')
            self.enforced=False
            try:return fn(*args,**kwargs)
            except SourceDeadline:
                self.expired=True
                return default
        old_handler=signal.getsignal(signal.SIGALRM)
        def timeout(signum,frame):
            self.expired=True
            # Bound a stuck finally/browser-close during exception unwinding too.
            signal.setitimer(signal.ITIMER_REAL,2.0)
            raise SourceDeadline()
        signal.signal(signal.SIGALRM,timeout)
        signal.setitimer(signal.ITIMER_REAL,max(.001,self.remaining()))
        try:return fn(*args,**kwargs)
        except SourceDeadline:
            self.expired=True
            logger.warning('%s deadline reached; retaining %s checkpointed candidates',phase,len(self.candidates))
            return default
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            signal.signal(signal.SIGALRM,old_handler)
    def listing_call(self, fn, company):
        # Reserve a portion of the source deadline for actual matching vacancy details.
        original=self.deadline
        reserve=min(45.0, max(5.0, self.seconds*.20), self.seconds*.40)
        allowance=min(self.remaining()-reserve, float(company.get('listing_seconds', self.seconds)))
        self.deadline=min(original,time.monotonic()+max(.001,allowance))
        try:
            result=self.call(fn,company,default=None,phase='listing')
            if self.expired or self.remaining()<=0 or result is None:
                self.listing_interrupted=True
                return None if result is None else result
            return result
        except SourceDeadline:
            self.listing_interrupted=True
            return None
        finally:
            self.deadline=original
            # A listing timeout is not the full source timeout.
            self.expired=self.remaining()<=0
    def diagnostics(self):
        return dict(limit_seconds=self.seconds,elapsed_seconds=round(time.monotonic()-self.started,2),
                    expired=self.expired,listing_interrupted=self.listing_interrupted,alarm_enforced=self.enforced,detail_requests_skipped=self.detail_skipped,
                    checkpointed_candidates=len(self.candidates),last_phase=self.phase)
@contextmanager
def source_budget(seconds=DEFAULT_SOURCE_SECONDS):
    budget=SourceBudget(seconds);token=_CURRENT.set(budget)
    try:yield budget
    finally:_CURRENT.reset(token)
def current_budget():return _CURRENT.get()
def checkpoint(jobs):
    budget=current_budget()
    if budget:budget.remember(jobs)
    return jobs
def request_timeout(default=20):
    budget=current_budget()
    if budget and budget.remaining()<=0:raise SourceDeadline()
    return max(.001,min(float(default),budget.remaining())) if budget else default


# ========================================================================
# scraper_health: consolidated implementation
# ========================================================================
"""Per-source diagnostics for the synchronous scrape pipeline."""
import html,json,logging,re,time
from contextlib import contextmanager
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import patch
import requests

@contextmanager
def observe(row):
    original_get,original_post=requests.get,requests.post
    def wrapper(fn):
        def call(url,*args,**kwargs):
            try:
                response=fn(url,*args,**kwargs)
                row['requests']+=1
                if response.status_code>=400:
                    row.setdefault('http_events',[]).append({'status':response.status_code,'url':str(url)})
                    row['issues'].append('HTTP '+str(response.status_code)+' '+str(url))
                else:
                    for issue in list(row['issues']):
                        if issue.startswith('HTTP ') and issue.endswith(' '+str(url)):
                            row['issues'].remove(issue)
                return response
            except requests.RequestException as exc:
                row['requests']+=1
                row['issues'].append(type(exc).__name__+': '+str(exc)[:200])
                raise
        return call
    class Capture(logging.Handler):
        def emit(self,record):
            if record.levelno>=logging.WARNING:
                row['issues'].append(record.getMessage()[:300])
    logger=logging.getLogger('job_scraper.ats');handler=Capture();logger.addHandler(handler)
    try:
        with patch.object(requests,'get',wrapper(original_get)),patch.object(requests,'post',wrapper(original_post)):
            yield
    finally:logger.removeHandler(handler)

def new_row(company):
    return dict(company=company['name'],url=company.get('careers_url',''),status='',requests=0,raw_candidates=0,date_rejected=0,extraction_unresolved=0,title_rejected=0,location_rejected=0,eligible=0,unknown_dates=0,missing_descriptions=0,short_descriptions=0,detail_fetches=0,methods=[],issues=[],seconds=0)

def finish(row,error=None):
    stats=row.get('pagination') or {}
    completion=stats.get('completion','')
    complete={'reported_total_reached','empty_page','all_pages_fetched','single_feed_complete','empty_feed_confirmed'}
    if completion and completion not in complete:
        row['issues'].append('Incomplete pagination: '+completion)
    if row.get('source_quality') and not row['source_quality'].get('pagination_complete') and completion in complete:
        row['issues'].append('Pagination count mismatch: extracted candidates do not match advertised total')
    if row.get('funnel_balanced') is False:
        row['issues'].append('Candidate funnel accounting is unbalanced')
    row['issues']=list(dict.fromkeys(row['issues']))
    if error:row['status']='ERROR';row['issues'].append(str(error)[:300])
    elif row['raw_candidates'] and row.get('title_unresolved',0)>=row['raw_candidates']:row['status']='EXTRACTION_INCOMPLETE'
    elif not row['raw_candidates'] and row.get('source_quality',{}).get('empty_confirmed') and not row.get('runtime_budget',{}).get('expired'):row['status']='EMPTY_CONFIRMED'
    elif row['issues']:row['status']='PARTIAL_OR_WARNING' if row['raw_candidates'] else 'FAILED_OR_BLOCKED'
    elif not row['raw_candidates']:row['status']='EMPTY_UNVERIFIED'
    elif row.get('title_unresolved',0) or row.get('location_unconfirmed',0):row['status']='PARTIAL_OR_WARNING'
    elif row['eligible']:row['status']='MATCHES_FOUND'
    else:row['status']='NO_MATCHES_IN_EXTRACTED_RESULTS'
    text=(' '.join(row['issues'])+' '+str(stats.get('completion',''))).lower()
    if row.get('runtime_budget',{}).get('expired'):category,action='SOURCE_TIME_BUDGET_EXHAUSTED','Source deadline reached. Partial candidates retained; remaining details skipped. Coverage is incomplete.'
    elif row.get('runtime_budget',{}).get('listing_interrupted'):category,action='LISTING_TIME_BUDGET_EXHAUSTED','Listing deadline reached; remaining source time reserved for matching vacancy details.'
    elif row['status']=='EMPTY_CONFIRMED':category,action='EMPTY_CONFIRMED','Valid public feed explicitly reports zero results for the queried scope.'
    elif row.get('title_unresolved',0):category,action='UNRESOLVED_JOB_TITLES','Some job titles could not be extracted. These are extraction gaps, not rejected job preferences. Review unresolved URL examples.'
    elif row.get('location_unconfirmed',0):category,action='LOCATION_NEEDS_REVIEW','Title/date survivors have unconfirmed locations. Unconfirmed locations are excluded from the board. Counts remain available for diagnostics.'
    elif '429' in text:category,action='RATE_LIMITED','Reduce repeated requests; respect rate limits. Do not bypass blocks.'
    elif 'certificate' in text or 'sslerror' in text:category,action='TLS_ERROR','Verify official URL/certificate. Keep TLS verification enabled.'
    elif 'name_not_resolved' in text or 'nameresolutionerror' in text:category,action='DNS_ERROR','Verify domain; a single run cannot prove a permanent outage.'
    elif not row['raw_candidates'] and re.search(r'\bHTTP[_ ]404\b', text, re.I):category,action='URL_OR_BOARD_NOT_FOUND','Verify careers URL or board token against the employer site.'
    elif '403' in text or '405' in text or '406' in text:category,action='HTTP_ACCESS_ERROR','Check supported public careers source; do not assume no vacancies.'
    elif 'toomanyredirects' in text or 'too_many_redirects' in text or ('exceeded' in text and 'redirects' in text):category,action='REDIRECT_LOOP','Replace the stale route with the official vacancy listing.'
    elif completion=='personio_listing_coverage_unverified':category,action='PERSONIO_LISTING_FALLBACK','Public Personio job links recovered; total coverage and posting dates are unverified.'
    elif completion=='personio_no_vacancies_extracted':category,action='PERSONIO_EXTRACTION_UNVERIFIED','No job links extracted from the Personio feed or board; absence of vacancies is unverified.'
    elif 'pagination' in text:category,action='INCOMPLETE_PAGINATION','Some pages may be missing. Review pagination response and totals.'
    elif 'coverage unverified' in text:category,action='COVERAGE_UNVERIFIED','Candidates may be partial. Review page counts and stop reasons; empty is not proof of no vacancies.'
    elif 'budget exhausted' in text:category,action='BROWSER_BUDGET_EXHAUSTED','Browser fallback was skipped; extraction coverage unverified.'
    elif 'headless' in text or 'browser' in text:category,action='BROWSER_ERROR','Review browser navigation/rendering warning.'
    elif error:category,action='EXTRACTION_ERROR','Inspect exception and source response.'
    elif row['status']=='EMPTY_CONFIRMED':category,action='EMPTY_CONFIRMED','Valid public feed explicitly reports zero results for the queried scope.'
    elif not row['raw_candidates']:category,action='EMPTY_UNVERIFIED','No extracted vacancies; source coverage needs verification.'
    elif row.get('unverified_candidates',0):category,action='LINK_EXTRACTION_UNVERIFIED','Candidates include HTML links; extraction is not certified complete.'
    elif row['eligible']:category,action='MATCHES_FOUND','Matches extracted; completeness still unverified.'
    else:category,action='FILTERED_RESULTS','Review rejected-title samples and date/location/score counts.'
    row['diagnosis']=category;row['recommended_action']=action
    return row

def save_report(rows,path):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    from collections import Counter
    summary = dict(source_statuses=dict(Counter(r['status'] for r in rows)), regions=dict(Counter(r.get('source_region', 'unknown') for r in rows)), eligible=sum(r.get('eligible', 0) for r in rows), location_review=sum(r.get('location_unconfirmed', 0) for r in rows), **{k:sum(r.get(k,0) for r in rows) for k in ('unknown_dates','missing_descriptions','short_descriptions')})
    path.write_text(json.dumps({'summary':summary,'generated_at':datetime.now(timezone.utc).isoformat(),'scope':'Coverage applies to the reported query scope. EMPTY_CONFIRMED requires explicit feed evidence; EMPTY_UNVERIFIED does not prove zero vacancies. Eligible is before tracker deduplication.','companies':rows},indent=2),encoding='utf-8')

def append_to_page(rows,path):
    path=Path(path)
    if not path.exists():return
    cols=['company','status','diagnosis','title_recovered','title_unresolved','raw_candidates','date_rejected','extraction_unresolved','title_rejected','location_rejected','location_unconfirmed','eligible','unknown_dates','missing_descriptions','short_descriptions','detail_fetches','requests','seconds']
    headers=''.join('<th>'+html.escape(c.replace('_',' ').title())+'</th>' for c in cols)
    body=[]
    for row in rows:
        cells=''.join('<td>'+html.escape(str(row.get(c,'')))+'</td>' for c in cols)
        details=html.escape((row.get('recommended_action','')+' | '+('; '.join(row['issues']) or 'No captured HTTP/browser warnings')))
        if row.get('runtime_budget'):
            details += '<br>Runtime budget: ' + html.escape(json.dumps(row['runtime_budget']))
        if row.get('pagination'):
            details += '<br>Pagination: ' + html.escape(json.dumps(row['pagination']))
        if row.get('unresolved_samples'):
            details += '<br>Unresolved examples: ' + html.escape(json.dumps(row['unresolved_samples'],ensure_ascii=False))
        for key in ('date_decisions','date_rejected_samples','date_kept_samples','location_rejected_samples','title_rejection_details'):
            if row.get(key):details += '<br>'+html.escape(key.replace('_',' ').title())+': '+html.escape(json.dumps(row[key],ensure_ascii=False))
        samples=html.escape('; '.join(row.get('title_rejected_samples',[])))
        details += '<br>Rejected-title examples: '+samples if samples else ''
        body.append('<tr>'+cells+'<td><details><summary>View diagnostics</summary><div>'+details+'</div></details></td></tr>')
    section='<h2>Scraper health</h2><p>EMPTY_CONFIRMED refers to the verified feed/query scope; other empty results are unverified. Eligible counts precede tracker deduplication. Link candidates may be unverified. Unresolved titles are extraction gaps, not title-filter rejections. Warnings include detail-page requests.</p><div class="scroll-wrap"><table><thead><tr>'+headers+'<th>Issues</th></tr></thead><tbody>'+''.join(body)+'</tbody></table></div>'
    from collections import Counter
    statuses=Counter(row.get('status','UNKNOWN') for row in rows)
    badges=''.join('<span>'+html.escape(status.replace('_',' ').title())+': '+str(count)+'</span>' for status,count in sorted(statuses.items()))
    section='<details id="scraper-health" class="health-panel"><summary>Source health &amp; diagnostics <span>'+str(len(rows))+' sources checked · expand for coverage details</span></summary><div class="health-content"><div class="health-stats">'+badges+'</div>'+section+'</div></details>'
    text=path.read_text(encoding='utf-8')
    # Replace an existing panel rather than duplicate it on repeated appends.
    start='<!-- TRACKER_HEALTH_START -->';end='<!-- TRACKER_HEALTH_END -->'
    if start in text and end in text:
        a=text.index(start);b=text.index(end,a)+len(end);text=text[:a]+text[b:]
    path.write_text(text.replace('id="health-link" hidden', 'id="health-link"').replace('</body>',start+section+end+'</body>'),encoding='utf-8')
'''

# Module: src/extraction.py
_SOURCES['extraction'] = r'''"""Consolidated extraction implementation. See INSTALL.txt for migration details."""
from __future__ import annotations

# ========================================================================
# vacancy_extract: consolidated implementation
# ========================================================================
"""Evidence-based vacancy extraction; unknown dates and locations stay unknown."""
import json,re
from urllib.parse import urljoin,urlparse,parse_qs,urlencode,urlunparse
from bs4 import BeautifulSoup

def plain(value):
    return BeautifulSoup(str(value or ''),'html.parser').get_text(' ',strip=True)

def description_text(value):
    """Keep paragraph/list boundaries without rendering employer-supplied markup."""
    source = str(value or '')
    if not re.search(r'</?[a-zA-Z][^>]*>', source):
        return source.strip()
    soup = BeautifulSoup(source, 'html.parser')
    for tag in soup(['script','style','template','noscript']):
        tag.decompose()
    for tag in soup(['p','h1','h2','h3','h4','h5','h6','br','li','div','tr']):
        tag.insert_before('\n' if tag.name != 'li' else '\n\u2022 ')
        if tag.name != 'br':
            tag.insert_after('\n')
    return '\n'.join(line for line in (' '.join(x.split()) for x in soup.get_text().splitlines()) if line)


def walk(value):
    if isinstance(value,dict):
        kind=value.get('@type',[])
        if kind=='JobPosting' or isinstance(kind,list) and 'JobPosting' in kind:yield value
        for child in value.values():yield from walk(child)
    elif isinstance(value,list):
        for child in value:yield from walk(child)

def location(value):
    """Normalize only explicitly supplied location fields; preserve separate workplaces."""
    if isinstance(value,list):
        return '; '.join(dict.fromkeys(part for x in value for part in location(x).split('; ') if part))
    if isinstance(value,str):return clean_label(value)
    if not isinstance(value,dict):return ''
    if value.get('address'):
        result=location(value['address'])
        if result:return result
    parts=[]
    for alternatives in (('addressLocality','city','locality','municipality'),('addressRegion','region','state'),('postalCode','zipCode'),('addressCountry','country','countryCode')):
        raw=next((value[k] for k in alternatives if value.get(k)),None)
        if isinstance(raw,dict):raw=raw.get('name') or raw.get('code') or raw.get('value') or raw.get('label') or raw.get('displayName')
        if isinstance(raw,str) and raw.strip():parts.append(clean_label(raw))
    if parts:return ', '.join(dict.fromkeys(parts))
    for key in ('location_str','location','locationName','locationsText','locationDisplayName','displayName','name','label'):
        if isinstance(value.get(key),(str,dict,list)):
            text=location(value[key])
            if text:return text
    return ''


NAV = re.compile(r'^(?:zum hauptinhalt springen|zum inhalt springen|skip to (?:main )?content|contact(?: us)?|kontakt|faqs?(?:.*)?|support|help(?:.*)?|review accommodations.*|privacy.*|datenschutz.*|impressum|legal(?: notice| information| disclaimer)?|cookie.*|sign in|log in|register|search(?: jobs)?|all jobs|view all jobs|careers|karriere|jobs|stellenangebote|open positions|job alerts?|talent community|benefits|our culture|about us|locations|saved jobs|actions|to the vacancies|apply unsolicited now|bewerberlogin|candidate login|my applications)$',re.I)
APPLY = re.compile(r'^(?:apply(?: now| here| for this job)?|bewerben|jetzt bewerben|direkt bewerben|mehr erfahren|learn more|read more|details|view job|view details|job details|view|hier|here|to the complete job advertisement|zur stellenanzeige|zur stellenausschreibung|zur bewerbung|zur online bewerbung)$',re.I)
from src.sustainability import family_for as sustainability_family
ROLE = re.compile(r'\b(?:manager|management|engineer|engineering|consultant|specialist|analyst|coordinator|director|head|lead|developer|architect|officer|assistant|associate|buyer|intern|technician|scientist|designer|administrator|controller|accountant|nurse|sales|recruiter|werkstudent|praktikant|leiter|leitung|referent|berater|entwickler|projekt|mitarbeiter|sachbearbeiter|kaufmann|kauffrau|fachkraft|monteur|techniker|ingenieur)\w*\b',re.I)
DETAIL = re.compile(r'/(?:jobs?|positions?|postings?|vacancies|stellenangebote|job-detail|o)/[^/?#]+',re.I)
BAD_PATH = re.compile(r'(?:^|/)(?:zum hauptinhalt springen|zum inhalt springen|skip to (?:main )?content|contact|kontakt|faq|support|privacy|legal|accommodations|benefits|culture|alerts?|search|saved|saved-jobs|login|register|hvhapply|apply|application|bewerbung|bewerben)(?:/|$)',re.I)

def is_vacancy_url(url):
    parsed=urlparse(str(url or ''));path=parsed.path.lower();query=parse_qs(parsed.query)
    if parsed.scheme not in ('http','https') or not parsed.hostname or BAD_PATH.search(path):return False
    if path.endswith(('.pdf','.png','.jpg','.css','.js')):return False
    if re.search(r'/(?:jobs|careers|vacancies)/(?:page/\d+|results|search|saved)/?$',path):return False
    if re.search(r'/(?:jobs|careers|vacancies)/?$',path) and any(k.lower() in ('page','start','offset') for k in query):return False
    if re.search(r'/(?:jobs|vacancies)/(?:all|results|search)/?$|/applications/?$',path):return False
    if any(k.lower() in ('action','mode','career_ns') and any(str(v).lower() in ('login','register','apply','application','job_application') for v in values) for k,values in query.items()):return False
    return True

def develey_posting_id(url):
    p = urlparse(str(url or ''))
    if p.scheme != 'https' or p.hostname != 'develey.pi-asp.de' or p.path != '/bewerber-web':
        return ''
    match = re.fullmatch(r'position,id=([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}),jobportalid=[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', p.fragment, re.I)
    return match[1].lower() if match else ''


def canonical_job_url(url):
    parsed=urlparse(str(url or ''))
    query=[(k,v) for k,values in parse_qs(parsed.query,keep_blank_values=True).items() for v in values if not k.lower().startswith(('utm_','gh_src')) and k.lower() not in ('source','ref','referral','trackingid','jsessionid')]
    path=re.sub(r';jsessionid=[^/;?]+','',parsed.path,flags=re.I)
    fragment = parsed.fragment if develey_posting_id(url) else ''
    return urlunparse(parsed._replace(path=path,params='',query=urlencode(sorted(query)),fragment=fragment))

def clean_label(value):
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    return re.sub(r'(?:\s*(?:new\s*tab(?:\s*icon)?|opens? in (?:a )?new (?:tab|window)|wird (?:auf|in) einer neuen registerkarte geöffnet|external link(?: icon)?))+$', '', text, flags=re.I).strip()

def anchor_label(anchor):
    clone = BeautifulSoup(str(anchor), 'html.parser')
    for tag in clone.select('svg,img,[aria-hidden="true"],.icon,.sr-only,.visually-hidden'):
        tag.decompose()
    return clean_label(clone.get_text(' ', strip=True))

def usable_title(title):
    title = clean_label(title)
    return bool(3<=len(title)<=200 and not NAV.fullmatch(title) and not APPLY.fullmatch(title) and not re.fullmatch(r'(?:\d+|[-–—]+|job openings?|job search|job opportunities|open vacancies|all vacancies|aktuelle stellenangebote|offene stellen|stellen suchen|stellenbörse|jobbörse|error|page not found|access denied|loading[. ]*)',title,re.I))

def resolve_job_url(base, target):
    """Resolve observed links, including Google's app-root-relative results links."""
    if not isinstance(target, str) or not target.strip():return ''
    target=target.strip()
    parsed=urlparse(base)
    if parsed.hostname in ('google.com','www.google.com','careers.google.com') and target.startswith('jobs/results/') and '/jobs/results' in parsed.path:
        root=parsed.path.split('/jobs/results',1)[0]
        return urljoin(base,root+'/'+target)
    return urljoin(base,target)

def document_base(soup,url):
    tag=soup.find('base',href=True)
    if tag:
        target=urljoin(url,tag['href'])
        if urlparse(target).scheme in ('http','https') and urlparse(target).hostname==urlparse(url).hostname:return target
    return url

def structured_jobs(html,url):
    soup=BeautifulSoup(html,'html.parser');jobs=[]
    for script in soup.find_all('script',type='application/ld+json'):
        try:items=list(walk(json.loads(script.string or script.get_text())))
        except (ValueError,TypeError):continue
        for item in items:
            title=plain(item.get('title'));target=item.get('url') or (url if len(items)==1 else '')
            if not usable_title(title) or not isinstance(target,str) or not target:continue
            target=resolve_job_url(document_base(soup,url),target)
            if urlparse(target).scheme not in ('http','https'):continue
            jobs.append(dict(title=title,location=location(item.get('jobLocation')),url=target,description=description_text(item.get('description')),posted_date=item.get('datePosted') or '',_date_raw=item.get('datePosted') or '',_date_field='datePosted',_date_kind='publication',_date_source=url,_extraction='jsonld'))
    return dedupe(jobs)

def dedupe(jobs):
    """Keep stable order and enrich duplicate URLs instead of losing richer cards."""
    result=[];seen={}
    for original in jobs:
        key=('id',urlparse(str(original.get('url',''))).hostname,str(original['_job_id'])) if original.get('_job_id') else canonical_job_url(original.get('url',''))
        if not key:continue
        if key not in seen:
            item=dict(original);seen[key]=item;result.append(item);continue
        item=seen[key]
        if usable_title(original.get('title','')) and (not usable_title(item.get('title','')) or item.get('_needs_title')):
            item['title']=original['title'];item.pop('_needs_title',None)
        for field in ('location','description','_detail_api_url','_pagination'):
            if not item.get(field) and original.get(field):item[field]=original[field]
        if original.get('posted_date') and (not item.get('posted_date') or original.get('_extraction')=='jsonld' and item.get('_extraction')!='jsonld'):
            for field in ('posted_date','_date_raw','_date_field','_date_kind','_date_source','_date_observed_on'):
                item.pop(field,None)
                if field in original:item[field]=original[field]
        if original.get('_extraction') in ('jsonld','public_embedded_jobs'):
            item['_extraction']=original['_extraction']
    return result

def card_title(anchor):
    # Recover a nearby title only from a small card, not the whole job board.
    for parent in list(anchor.parents)[:3]:
        if parent.name in ('body','html','nav','footer','header'):break
        headings=parent.select('h2,h3,h4,h5,h6,[itemprop="title"],.job-title,.position-title,[data-ph-at-id="job-link"],.jobTitle,[data-testid="job-title"],[data-automation-id="jobTitle"]')
        valid=list(dict.fromkeys(clean_label(h.get_text(' ',strip=True)) for h in headings if usable_title(h.get_text(' ',strip=True))))
        if len(valid)==1:return valid[0],parent
        if len(valid)>1:break
    return '',None

def html_jobs(html,url):
    structured=structured_jobs(html,url);soup=BeautifulSoup(html,'html.parser');jobs=[];base=document_base(soup,url)
    for a in soup.find_all('a',href=True):
        if a.find_parent(['nav','footer','header']):continue
        target=resolve_job_url(base,a['href']);parsed=urlparse(target);title=anchor_label(a)
        if not usable_title(title):
            for attr in ('title','aria-label'):
                label=clean_label(a.get(attr,''))
                if usable_title(label) and (ROLE.search(label) or sustainability_family(label)):title=label;break
        if parsed.scheme not in ('http','https') or parsed.path.lower().endswith(('.pdf','.png','.jpg','.css','.js')) or BAD_PATH.search(parsed.path):continue
        if NAV.fullmatch(title):continue
        if not is_vacancy_url(target):continue
        query=parse_qs(parsed.query)
        detail=bool((parsed.hostname=='join.com' and re.search(r'/companies/[^/]+/\d+[-/]',parsed.path)) or DETAIL.search(parsed.path) or re.search(r'/(?:stellen|stelle|jobangebot|stellenanzeige|job-posting)/[^/]+|[-/]j\d+\.html$',parsed.path,re.I) or any(k.lower() in ('jobid','job_id','postingid','positionid','jobofferid','career_job_req_id') for k in query))
        if not detail:continue
        card=None;method='html_link_unverified'
        if not usable_title(title) or not (ROLE.search(title) or sustainability_family(title)):
            recovered,card=card_title(a);method='html_card_unverified'
            if recovered:title=recovered
            elif not usable_title(title):title=''
            if not title:
                jobs.append(dict(title='',location='',url=target,description='',posted_date='',_extraction='detail_link_unverified',_needs_title=True));continue
        if not usable_title(title):continue
        # A detail-looking path alone is insufficient for a generic label.
        if not (ROLE.search(title) or sustainability_family(title)) and not re.search(r'\d|[0-9a-f]{8}-',parsed.path,re.I) and card is None:continue
        loc=''
        if card is None:
            for parent in list(a.parents)[:3]:
                if parent.name in ('body','html','main'):break
                links={link.get('href') for link in parent.select('a[href]') if DETAIL.search(urlparse(resolve_job_url(base,link.get('href',''))).path)}
                if len(links)>1:break
                if parent.select_one('[itemprop="jobLocation"],.job-location,.position-location,[data-testid="job-location"],[data-ph-at-id="job-location"]'):
                    card=parent;break
        if card is not None:
            tag=card.select_one('[itemprop="jobLocation"],.job-location,.position-location,[data-testid="job-location"],[data-ph-at-id="job-location"]')
            if tag:loc=tag.get_text(' ',strip=True)
        jobs.append(dict(title=title,location=loc,url=target,description='',posted_date='',_extraction=method))
    return dedupe(structured+jobs)

def detail_title(html):
    soup=BeautifulSoup(html,'html.parser')
    for tag in soup(['nav','footer','header','script','style','aside']):tag.decompose()
    # Explicit title metadata and job-specific selectors take precedence over H1.
    candidates=[]
    for node in soup.select('[itemprop="title"],[data-testid="job-title"],[data-automation-id="jobPostingHeader"],h1.job-title,h1.jobTitle,meta[property="og:title"],meta[name="twitter:title"]'):
        title=clean_label(node.get('content') or node.get_text(' ',strip=True))
        if usable_title(title) and (ROLE.search(title) or sustainability_family(title)):candidates.append(title)
    if candidates:return candidates[0]
    for node in soup.select('main h1,article h1,h1'):
        title=clean_label(node.get_text(' ',strip=True))
        if usable_title(title) and (ROLE.search(title) or sustainability_family(title)):return title
    return ''


def ashby_jobs(data):
    if not isinstance(data,dict) or not isinstance(data.get('jobs'),list):raise ValueError('Ashby jobs response shape invalid')
    jobs=[]
    for j in data['jobs']:
        if j.get('isListed') is False or not j.get('title') or not j.get('jobUrl'):continue
        loc=location([j.get('location'),j.get('secondaryLocations')])
        jobs.append(dict(title=j['title'],location=loc,url=j['jobUrl'],description=j.get('descriptionPlain') or description_text(j.get('descriptionHtml')),posted_date=j.get('publishedAt') or '',_date_raw=j.get('publishedAt') or '',_date_field='publishedAt',_date_kind='publication',_date_source=j['jobUrl'],_extraction='ashby_api'))
    return dedupe(jobs)
'''

# Module: src/sustainability.py
_SOURCES['sustainability'] = r"""# Bilingual vacancy routing for the separate sustainability track.
import re
import unicodedata

MATCH_TYPE = 'Sustainability role'

def clean(title):
    value = unicodedata.normalize('NFKC', str(title or '')).casefold()
    value = value.translate(str.maketrans({'ä':'ae','ö':'oe','ü':'ue'}))
    return ' '.join(re.findall(r'[^\W_]+', value))

EXCLUDED = re.compile(r'\b(?:intern(?:s|ship)?|praktik\w*|werkstud\w*|working student|student assistant|thesis|abschlussarbeit\w*|ausbildung\w*|azubi\w*|trainee\w*|talent pool|open application|initiativbewerbung\w*|sales|vertrieb\w*|account executive|account manager|business development|marketing|recruit\w*|headhunt\w*|project\s*(?:manager|management|lead|director)\w*|(?:programme?|programm)\s*(?:manager|management|lead|director|leiter)\w*|(?:teil)?projekt\s*(?:manager|leiter|leitung|management)\w*)\b')
ROLE = re.compile(r'\b(?:analyst\w*|specialist\w*|spezialist\w*|consultant\w*|consulting|manager\w*|management|officer\w*|associate\w*|coordinator\w*|koordinator\w*|controller\w*|reporting|data|daten\w*|berater\w*|beratung|referent\w*|beauftragt\w*|experte\w*|expert\w*|fachreferent\w*|wissenschaftler\w*|scientist\w*|researcher\w*|modellier\w*|model(?:l)?er\w*|ingenieur\w*|engineer\w*|fachkraft\w*|methodolog\w*|accountant\w*|editor\w*|auditor\w*|klimamanag\w*|umweltmanag\w*|nachhaltigkeitsmanag\w*|nachhaltigkeitsberat\w*|klimaschutzmanag\w*|umweltwissenschaft\w*|klimaschutzbeauftragt\w*|energie(?:effizienz)?berat\w*|nachhaltigkeitsbeauftragt\w*|nachhaltigkeitsreferent\w*|nachhaltigkeitsreport\w*|nachhaltigkeitsbericht\w*|umweltbeauftragt\w*|umweltgutacht\w*)\b')
FAMILIES = [(label,re.compile(pattern)) for label,pattern in (
    ('Carbon accounting & emissions', r'\b(?:carbon account\w*|carbon footprint\w*|carbon data|carbon analyst\w*|carbon management|carbon specialist\w*|greenhouse gas\w*|ghg|emissions? (?:account\w*|reporting|data|analyst\w*|inventory|management)|co2 ?bilanz\w*|treibhausgas\w*|emissionsdat\w*|emissionsbilanz\w*|thg ?bilanz\w*|klimabilanz\w*)\b'),
    ('ESG, reporting & sustainable finance', r'\b(?:esg\w*|csrd|esrs|sustainable finance|responsible invest\w*|sustainability report\w*|nachhaltigkeitsbericht\w*|nachhaltigkeitsreport\w*|nachhaltige finanz\w*)\b'),
    ('Environmental data, research & LCA', r'\b(?:environmental (?:data|scientist\w*|research\w*|analyst\w*|consult\w*|specialist\w*|management)|climate (?:data|scientist\w*|research\w*|modelling|modeling|model(?:l)?er\w*|risk)|life cycle assessment|lca|oekobilanz\w*|umweltdaten\w*|umweltanalys\w*|umweltforsch\w*|umweltwissenschaft\w*|umweltmanag\w*)\b'),
    ('Sustainability, climate & energy efficiency', r'\b(?:sustainability|nachhaltig\w*|climate (?:action|strategy|policy|transition|analyst\w*|specialist\w*)|klimaschutz\w*|klimaanpassung\w*|klimamanag\w*|decarboni[sz]\w*|dekarbonis\w*|net zero|energy efficiency|energieeffizienz\w*|energieaudit\w*|air quality|luftreinhaltung\w*|luftqualitaet\w*)\b'),
)]

def family_for(title):
    text=clean(title)
    if EXCLUDED.search(text) or not ROLE.search(text):
        return ''
    return next((label for label,pattern in FAMILIES if pattern.search(text)), '')
"""

# Module: src/main.py
_SOURCES['main'] = r'''"""Consolidated main implementation. See INSTALL.txt for migration details."""
from __future__ import annotations

# ========================================================================
# main: consolidated implementation
# ========================================================================
"""Synchronous Munich-region pipeline with auditable filtering and confirmed-location results only."""
import logging,re,sys,time,os
from datetime import datetime
from src.runtime import selected, source_seconds
from src.review import review_hint, review_candidate, save_review
from src.source_quality import quality
from collections import Counter
from pathlib import Path
import yaml
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from src.scrapers import scrape_company, fetch_job_details, reset_headless_budget, detail_access_blocked
from src.diagnostics import source_budget
from src.matching import title_decision, location_decision, related_role_candidate, role_decision, background_decision
from src.matching import filter_recent_jobs, parse_posted, date_decision, publication_date, usable_description
from src.extraction import usable_title, dedupe, is_vacancy_url, location as normalize_location
from src.tracker import update_tracker
from src.sustainability import MATCH_TYPE, family_for
from src.website import generate as generate_html
from src.diagnostics import observe, new_row, finish, save_report, append_to_page
logging.basicConfig(level=logging.INFO,format='%(asctime)s [%(levelname)s] %(message)s')
logger=logging.getLogger('job_scraper.main')
ROOT=Path(__file__).resolve().parent.parent
COMPANIES_FILE=ROOT/'config/companies.yaml'
JOB_BOARDS_FILE=ROOT/'config/job_boards.yaml'
CV_PROFILE_FILE=ROOT/'config/cv_profile.yaml'
TRACKER_FILE=ROOT/'data/job_tracker.xlsx'
HEALTH_FILE=ROOT/'docs/scraper_health.json'
DATE_FIELDS=('_date_raw','_date_field','_date_kind','_date_source','_date_observed_on')

def load_yaml(path):
    if not path.exists():return {}
    return yaml.safe_load(path.read_text(encoding='utf-8')) or {}

def excluded(company):
    name=re.sub('[^a-z0-9]','',company.get('name','').lower());url=company.get('careers_url','').lower()
    from src.matching import excluded_source
    return excluded_source(company) or company.get('city') != 'Munich'

def enrich(job,details,source_city="Munich"):
    for field in ('location','description'):
        if details.get(field) and (not job.get(field) or (field=='description' and usable_description(details[field]) and (not usable_description(job.get(field)) or len(details[field]) > len(job.get(field) or ''))) or (field=='location' and location_decision(job, source_city)['status']=='unconfirmed')):
            job[field]=details[field]
            if field=='location':job['_location_source']=details.get('_location_source','detail_explicit_location')
    if publication_date(details) and not publication_date(job):
        job['posted_date']=details['posted_date']
        for field in DATE_FIELDS:
            job.pop(field,None)
            if field in details:job[field]=details[field]

def audit_date(row,job,stage):
    decision=date_decision(job)
    row['date_decisions'][decision['reason']]=row['date_decisions'].get(decision['reason'],0)+1
    example={'title':job.get('title',''),'url':job.get('url',''),'stage':stage,**decision}
    target='date_rejected_samples' if not decision['keep'] else 'date_kept_samples'
    limit=20 if not decision['keep'] else 8
    # Kept-date samples are stratified by reason so missing/uncertain dates
    # cannot be hidden behind the first eight ordinary publication dates.
    used=len(row[target]) if not decision['keep'] else sum(x['reason']==decision['reason'] for x in row[target])
    if used<limit:row[target].append(example)
    return decision

def scrape_all_any_city(companies,cv_profile,schedule=None):
    review_rows=[]
    jobs=[];reports=[];counts={'ok':0,'empty':0,'errored':0,'total':0,'title_matched':0,'location_confirmed':0}
    detail_cache={}
    def cached_details(url,row):
        if not url or company.get('detail_fetch_mode','matched_only')=='none':return {},''
        if url not in detail_cache:
            if budget.remaining()<=0:
                budget.expired=True;budget.detail_skipped+=1
                return {},''
            row['detail_fetches']+=1
            try:
                result=budget.call(fetch_job_details,url,default=None,phase='job_detail')
                if result is None:
                    budget.detail_skipped+=1
                    return {},''
                detail_cache[url]=result
            except Exception as exc:
                row['issues'].append('Detail extraction failed: '+str(url)+' | '+str(exc)[:180]);detail_cache[url]=({},'')
        return detail_cache[url]
    def enrich_candidate(job, row, source_city):
        api = job.get('_detail_api_url')
        url = job.get('url')
        details, _ = cached_details(api or url, row)
        enrich(job, details, source_city)
        if api and url and api != url and not detail_access_blocked(api) and (
            not publication_date(job) or not usable_description(job.get('description')) or
            location_decision(job, source_city)['status'] == 'unconfirmed'
        ):
            details, _ = cached_details(url, row)
            enrich(job, details, source_city)
    for company in companies:
        if excluded(company) or not selected(company,schedule):continue
        source_city=company.get('city', 'Munich')
        counts['total']+=1;row=new_row(company);start=time.monotonic();error=None;budget=None
        row.update(location_unconfirmed=0,non_job_links_removed=0,duplicate_candidates_removed=0,date_decisions={},date_rejected_samples=[],date_kept_samples=[],location_rejected_samples=[],title_rejection_details=[])
        try:
            with source_budget(source_seconds(company,schedule)) as budget, observe(row):
                extracted=budget.listing_call(scrape_company,company)
                if extracted is None:extracted=budget.candidates
                if budget.listing_interrupted:
                    from src.scrapers import SourceResult
                    previous=getattr(extracted,'pagination',{})
                    partial=dedupe(list(extracted)+budget.candidates)
                    extracted=SourceResult(partial, {**previous,'completion':'listing_time_limit','unique_candidates':len(partial)})
                    row['issues'].append('Listing deadline reached; retained partial candidates and reserved time for job details.')
                budget.remember(extracted)
                row['verification_status']=company.get('verification_status','unknown')
                row['source_region']=source_city
                valid=[j for j in extracted if is_vacancy_url(j.get('url',''))]
                row['non_job_links_removed']=len(extracted)-len(valid)
                raw=dedupe(valid)
                for candidate in raw:candidate['location']=normalize_location(candidate.get('location'))
                row['duplicate_candidates_removed']=len(valid)-len(raw);row['raw_candidates']=len(raw)
                row['pagination']=getattr(extracted,'pagination',None) or next((j['_pagination'] for j in raw if j.get('_pagination')), {})
                row['title_recovered']=0;row['title_unresolved']=0;recovery_budget=60
                for candidate in raw:
                    if usable_title(candidate.get('title','')) and not candidate.get('_needs_title'):continue
                    if recovery_budget<=0:row['title_unresolved']+=1;continue
                    recovery_budget-=1
                    details,_=cached_details(candidate.get('_detail_api_url') or candidate.get('url',''),row)
                    if not usable_title(details.get('title','')) and candidate.get('_detail_api_url') and candidate.get('url') and not detail_access_blocked(candidate['_detail_api_url']):
                        details,_=cached_details(candidate['url'],row)
                    if usable_title(details.get('title','')):
                        candidate['title']=details['title'];enrich(candidate,details,source_city);candidate.pop('_needs_title',None);row['title_recovered']+=1
                    else:row['title_unresolved']+=1
                row['unresolved_samples']=[{'url':j.get('url',''),'label':j.get('title','')} for j in raw if j.get('_needs_title') or not usable_title(j.get('title',''))][:8]
                row['sample_titles']=[str(j.get('title',''))[:160] for j in raw[:8]]
                row['unverified_candidates']=sum(str(j.get('_extraction','')).endswith('_unverified') for j in raw)
                row['methods']=sorted({j.get('_extraction','existing_ats_adapter') for j in raw})
                if company.get('detail_fetch_mode')=='all':
                    for item in raw:
                        if location_decision(item, source_city)['status'] not in ('outside','excluded'):
                            details,body=cached_details(item.get('_detail_api_url') or item.get('url',''),row)
                            enrich(item,details,source_city)
                recent=[]
                for job in raw:
                    if audit_date(row,job,'list')['keep']:recent.extend(filter_recent_jobs([job]))
                    else:row['date_rejected']+=1
                readable=[j for j in recent if usable_title(j.get('title','')) and not j.get('_needs_title')]
                row['extraction_unresolved']=len(recent)-len(readable)
                titled=[]
                for job in readable:
                    if (related_role_candidate(job['title'],cv_profile) or review_hint(job,cv_profile)) and location_decision(job, source_city)['status'] not in ('outside','excluded') and not job.get('description'):
                        details,body=cached_details(job.get('_detail_api_url') or job.get('url',''),row)
                        enrich(job,details,source_city)
                        row['related_detail_fetch_attempts']=row.get('related_detail_fetch_attempts',0)+1
                    decision=role_decision(job,cv_profile)
                    if not decision['keep']:
                        family=family_for(job['title'])
                        if family:
                            decision=dict(keep=True, match_type=MATCH_TYPE, match_reason=family)
                    if decision['keep']:
                        job['match_type']=decision['match_type'];job['match_reason']=decision['match_reason']
                        if decision['match_type']=='Related role':row['related_roles_qualified']=row.get('related_roles_qualified',0)+1
                    if decision['keep']:titled.append(job)
                    else:
                        review=review_candidate(job,cv_profile,company)
                        if review:
                            review_rows.append(review)
                            row['review_candidates']=row.get('review_candidates',0)+1
                        row['title_rejected']+=1
                        if len(row['title_rejection_details'])<20:row['title_rejection_details'].append({'title':job['title'],'url':job['url'],**decision})
                row['title_rejected_samples']=[j['title'] for j in row['title_rejection_details'][:8]]
                counts['title_matched']+=len(titled);confirmed=[]
                # Preserve PM detail-fetch priority under each source's runtime budget.
                for job in sorted(titled,key=lambda item: (item['match_type']==MATCH_TYPE, location_decision(item,source_city)['status']!='confirmed')):
                    loc_before=location_decision(job, source_city)
                    # Known outside/excluded locations do not need expensive details.
                    if loc_before['status'] not in ('outside','excluded') and job.get('url') and (loc_before['status']=='unconfirmed' or not usable_description(job.get('description')) or not publication_date(job) or job.get('_extraction') in ('amazon_public_search','public_embedded_jobs','workable_public_api')):
                        enrich_candidate(job,row,source_city)
                    mismatch=background_decision(job,cv_profile) if job['match_type']!=MATCH_TYPE else {'keep':True}
                    if not mismatch['keep']:
                        row['title_rejected']+=1
                        row['title_rejection_details'].append({'title':job['title'],'url':job['url'],**mismatch})
                        continue
                    decision=audit_date(row,job,'after_detail')
                    if not decision['keep']:row['date_rejected']+=1;continue
                    job=filter_recent_jobs([job])[0]
                    loc=location_decision(job, source_city)
                    if loc['status'] in ('outside','excluded'):
                        row['location_rejected']+=1
                        if len(row['location_rejected_samples'])<20:row['location_rejected_samples'].append({'title':job['title'],'url':job['url'],**loc})
                        continue
                    if loc['status']=='unconfirmed':
                        row['location_unconfirmed']+=1
                        review_rows.append(dict(company=company['name'],title=job['title'],location=job.get('location',''),url=job['url'],review_reason='Matching title; explicit workplace could not be confirmed',location_status='unconfirmed'))
                        continue
                    job['company']=company['name'];job['city']=loc.get('city') or 'Munich';job.pop('matched_city',None);confirmed.append(job)
                counts['location_confirmed']+=len(confirmed)
                row['source_quality']=quality(raw,pagination=row['pagination'],expected_locations=company.get('expected_locations'))
                row['eligible']=len(confirmed)
                row['sustainability_eligible']=sum(j['match_type']==MATCH_TYPE for j in confirmed)
                row['unknown_dates']=sum(publication_date(j) is None for j in confirmed)
                row['missing_descriptions']=sum(not str(j.get('description') or '').strip() for j in confirmed)
                row['short_descriptions']=sum(bool(str(j.get('description') or '').strip()) and not usable_description(j.get('description')) for j in confirmed)
                jobs.extend(confirmed);counts['ok' if raw else 'empty']+=1
        except Exception as exc:
            error=exc;counts['errored']+=1;logger.exception('FAILED %s',company['name'])
        row['runtime_budget']=budget.diagnostics() if budget else {}
        if budget and budget.expired:row['issues'].append('Source runtime budget exhausted; coverage incomplete; partial candidates retained and remaining details skipped.')
        if budget and not budget.enforced:row['issues'].append('Source deadline enforcement unavailable in this runtime; cooperative checks only.')
        row['seconds']=round(time.monotonic()-start,2)
        row['funnel_accounted']=sum(row.get(k,0) for k in ('date_rejected','extraction_unresolved','title_rejected','location_rejected','location_unconfirmed','eligible'))
        row['funnel_balanced']=row['funnel_accounted']==row['raw_candidates']
        finish(row,error);reports.append(row)
        logger.info('HEALTH %s | %s | raw=%d date=%d unresolved=%d title=%d outside=%d location_review=%d eligible=%d',company['name'],row['status'],row['raw_candidates'],row['date_rejected'],row['extraction_unresolved'],row['title_rejected'],row['location_rejected'],row['location_unconfirmed'],row['eligible'])
        time.sleep(.3)
    counts['source_statuses']=dict(Counter(row['status'] for row in reports))
    save_report(reports,HEALTH_FILE)
    save_review(review_rows,ROOT/'data/review_candidates.csv')
    return jobs,counts,reports

def run():
    profile=load_yaml(CV_PROFILE_FILE);reset_headless_budget()
    configuration=load_yaml(COMPANIES_FILE)
    companies=[c for c in configuration.get('companies',[])+load_yaml(JOB_BOARDS_FILE).get('companies',[]) if not excluded(c)]
    names={n.strip().casefold() for n in os.getenv('SCRAPE_COMPANIES','').split(',') if n.strip()}
    if names:
        known={c['name'].casefold():c for c in companies if c.get('enabled',True)}
        missing=names-set(known)
        if missing:raise ValueError('Unknown or disabled company names: '+', '.join(sorted(missing)))
        companies=[c for c in companies if c['name'].casefold() in names]
    logger.info('Run mode: %s; configured companies: %d',os.getenv('SCRAPE_TIER','all'),len(companies))
    jobs,counts,reports=scrape_all_any_city(companies,profile,configuration.get('scrape_schedule'))
    if os.getenv('SCRAPE_HEALTH_ONLY')=='1':
        logger.info('Health-only run: reports and review CSV updated; workbook and website not modified. Counts: %s',counts);return
    if reports and all(row['status']=='EMPTY_CONFIRMED' for row in reports):
        logger.info('All selected feeds explicitly empty; existing tracker and webpage retained.');return
    if not reports or not any(row.get('raw_candidates',0)>row.get('extraction_unresolved',0) for row in reports) or all(row['status'] in ('ERROR','FAILED_OR_BLOCKED','EMPTY_UNVERIFIED','EXTRACTION_INCOMPLETE','EMPTY_CONFIRMED') for row in reports):
        raise RuntimeError('No usable source results; existing tracker and webpage retained.')
    summary=update_tracker(TRACKER_FILE,jobs,related_roles_enabled=(profile.get('related_roles') or {}).get('enabled') is True)
    generate_html();append_to_page(reports,ROOT/'docs/index.html')
    logger.info('Run counts: %s | Tracker: %s',counts,summary)
if __name__=='__main__':run()
'''

# Module: src/matching.py
_SOURCES['matching'] = r'''"""Consolidated matching implementation. See INSTALL.txt for migration details."""
from __future__ import annotations

# ========================================================================
# location_priority: consolidated implementation
# ========================================================================
"""Location priority uses explicit vacancy location text, never company HQ."""
import re,unicodedata

def normalize(value):
    text=str(value or '').lower().replace('ä','ae').replace('ö','oe').replace('ü','ue').replace('ß','ss')
    return ''.join(c for c in unicodedata.normalize('NFKD',text) if not unicodedata.combining(c))

def contains(text,word):
    return re.search(r'(?<!\w)'+re.escape(normalize(word))+r'(?!\w)',normalize(text)) is not None

PREFERRED={
 'Taufkirchen':['taufkirchen'],
 'Unterhaching':['unterhaching'],
 'Ottobrunn':['ottobrunn'],
 'Unterfoehring':['unterfoehring','unterföhring'],
 'Bogenhausen':['bogenhausen'],
 'Werksviertel':['werksviertel'],
 'Lehel':['lehel'],
 'Downtown':['altstadt','innenstadt','city centre','city center','downtown','marienplatz','odeonsplatz','karlsplatz','sendlinger tor'],
}
MUNICH_LABELS=['munich','münchen','muenchen','munich metropolitan region','metropolregion münchen']
REGIONAL_LABELS=['augsburg','ingolstadt','kaufbeuren','landshut','altötting','bad tölz','wolfratshausen','dachau','dillingen an der donau','dingolfing','landau an der isar','donau-ries','ebersberg','freising','fürstenfeldbruck','garmisch-partenkirchen','kelheim','landsberg am lech','miesbach','mühldorf am inn','ostallgäu','pfaffenhofen an der ilm','starnberg']

def area_priority(location):
    for label,terms in PREFERRED.items():
        if any(contains(location,t) for t in terms):
            # Other towns share the name Taufkirchen: do not prioritise
            # an explicit contradictory district as the Hachinger Tal site.
            if label=='Taufkirchen' and any(contains(location,t) for t in ['vils','erding','mühldorf']):continue
            return 0,label
    if any(contains(location,t) for t in ['munich','münchen','muenchen']):return 1,'Munich (area unspecified)'
    return 2,'Wider region / area unspecified'

def sort_key(location,score):
    rank,_=area_priority(location)
    return (rank,)


# ========================================================================
# job_scope: consolidated implementation
# ========================================================================
"""Shared Munich-area scope and excluded recruitment-source checks."""
import re
from urllib.parse import urlparse
SCOPE_EXCLUDED_LOCATION = re.compile(r"\b(?:zurich|zürich|zuerich|switzerland|schweiz|suisse|svizzera|basel|basle|bern|berne|geneva|genève|geneve|lausanne|lucerne|luzern|zug|winterthur|kloten|wallisellen|dübendorf|duebendorf|opfikon|adliswil|horgen|dietikon|uster|regensdorf|schlieren|volketswil|wetzikon|thalwil)\b", re.I)
def excluded_agency(name='', url=''):
    compact = re.sub(r'[^a-z0-9]', '', str(name).lower())
    host = urlparse(str(url)).netloc.lower()
    return any(x in compact for x in ('randstad','michaelpage','michalpage')) or any(x in host for x in ('randstad','michaelpage'))
UAE_EXCLUSION = re.compile(r'\b(?:uae|united arab emirates|dubai|abu[\s-]*dhabi|sharjah|ajman|ras al khaimah|fujairah|umm al quwain|al ain)\b|الإمارات|دبي|أبو ظبي', re.I)
def excluded_source(entry):
    return excluded_agency(entry.get('name',''), entry.get('careers_url','')) or any(rx.search(' '.join(str(entry.get(k,'')) for k in ('city','country','name','region','source_region'))) for rx in (SCOPE_EXCLUDED_LOCATION,UAE_EXCLUSION))
def allowed_job(job):
    if excluded_agency(job.get('company',''), job.get('url','')):
        return False
    city, workplace = job.get('city'), str(job.get('location') or '')
    return city == 'Munich' and location_decision({'location': workplace})['status'] == 'confirmed'


# ========================================================================
# job_recency: consolidated implementation
# ========================================================================
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import re
MAX_JOB_AGE_DAYS = 21

def today_local():
    return datetime.now(ZoneInfo("Europe/Berlin")).date()

def parse_posted(value, *, today=None, allow_relative=False):
    today = today or today_local()
    if isinstance(value, datetime):
        return value.astimezone(ZoneInfo("Europe/Berlin")).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.astimezone(ZoneInfo("Europe/Berlin")).date() if parsed.tzinfo else parsed.date()
    except ValueError:
        pass
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", text):
        try:
            return datetime.strptime(text, "%d.%m.%Y").date()
        except ValueError:
            return None
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:return datetime.strptime(text,fmt).date()
        except ValueError:pass
    if not allow_relative:
        return None
    t = re.sub(r"^(?:posted|published|veröffentlicht)\s+", "", text.lower()).strip()
    t = re.sub(r"(?<=\d)\+", "", t)
    if t in ("today", "heute", "just posted"):
        return today
    if t in ("yesterday", "gestern"):
        return today - timedelta(days=1)
    m = re.fullmatch(r"(\d+)\s+(day|days|week|weeks|hour|hours)\s+ago", t)
    if m:
        n = int(m.group(1)); unit = m.group(2)
        days = n * 7 if unit.startswith("week") else n if unit.startswith("day") else n // 24
        return today - timedelta(days=days)
    m = re.fullmatch(r"vor\s+(\d+)\s+(tag|tagen|tage|woche|wochen)", t)
    if m:
        n = int(m.group(1))
        return today - timedelta(days=n * 7 if m.group(2).startswith("woch") else n)
    return None

def publication_date(job, *, today=None):
    today = today or today_local()
    if job.get('_date_kind') not in (None, '', 'publication', 'publication_unspecified'):
        return None
    observed = parse_posted(job.get('_date_observed_on'), today=today) or today
    value = parse_posted(job.get('posted_date'), today=observed, allow_relative=True)
    return value if value and value <= today else None

def usable_description(text):
    text = _responsibility_text(text)
    return len(text) >= 120 and len(text.split()) >= 20

def keep_posted(value, *, today=None, allow_relative=False):
    today = today or today_local()
    posted = parse_posted(value, today=today, allow_relative=allow_relative)
    return posted is None or posted > today or (today - posted).days <= MAX_JOB_AGE_DAYS

def date_decision(job, *, today=None):
    today=today or today_local()
    raw=job.get('_date_raw',job.get('posted_date',''))
    field=job.get('_date_field','posted_date_unspecified')
    kind=job.get('_date_kind','publication_unspecified')
    observed=job.get('_date_observed_on',today.isoformat())
    if kind in ('creation_unverified','update','first_seen'):
        return dict(keep=True,reason='not_a_verified_publication_date',raw=str(raw or ''),field=field,kind=kind,parsed='',age_days=None,observed_on=observed,source=job.get('_date_source',job.get('url','')))
    # Prefer an absolute date already anchored at retrieval. Relative text is
    # parsed against this run only; it is never refreshed in saved workbook rows.
    value=job.get('posted_date','')
    anchor=parse_posted(observed,today=today) or today
    posted=parse_posted(value,today=anchor,allow_relative=True)
    if posted is None:reason='missing_date' if not str(value or '').strip() else 'unparseable_date'
    elif posted>today:reason='future_date_needs_review'
    elif (today-posted).days>MAX_JOB_AGE_DAYS:reason='older_than_21_days'
    else:reason='within_21_days'
    return dict(keep=reason!='older_than_21_days',reason=reason,raw=str(raw or ''),field=field,kind=kind,parsed=posted.isoformat() if posted else '',age_days=(today-posted).days if posted else None,observed_on=observed,source=job.get('_date_source',job.get('url','')))

def filter_recent_jobs(jobs, *, today=None):
    today=today or today_local();kept=[]
    for job in jobs:
        decision=date_decision(job,today=today)
        if not decision['keep']:continue
        item=dict(job);item['_date_audit']=decision
        if decision['reason'] in ('not_a_verified_publication_date','future_date_needs_review','unparseable_date'):item['posted_date']=''
        elif decision['parsed'] and decision['reason']!='future_date_needs_review':item['posted_date']=decision['parsed']
        kept.append(item)
    return kept

def prune_old_rows(ws, columns, *, today=None):
    today = today or today_local()
    if "Job Posted" not in columns:
        return 0
    col = columns.index("Job Posted") + 1
    removed = 0
    for row in range(ws.max_row, 1, -1):
        if not keep_posted(ws.cell(row=row, column=col).value, today=today):
            ws.delete_rows(row)
            removed += 1
    return removed


# ========================================================================
# matcher: consolidated implementation
# ========================================================================
"""Munich-region location matching without a driving-time or distance cutoff.
A regional town list still excludes unrelated locations; it is not a commute assessment.
"""



from typing import Any

import re
EXCLUDED_LOCATION = re.compile(r"\b(?:zurich|zürich|zuerich|switzerland|schweiz|suisse|svizzera|basel|basle|bern|berne|geneva|genève|geneve|lausanne|lucerne|luzern|zug|winterthur|kloten|wallisellen|dübendorf|duebendorf|opfikon|adliswil|horgen|dietikon|uster|regensdorf|schlieren|volketswil|wetzikon|thalwil)\b", re.I)

DEFAULT_SCORE_CEILING = 15

CITY_KEYWORDS = {'Munich': ['munich', 'münchen', 'muenchen', 'ottobrunn', 'taufkirchen', 'unterhaching', 'neubiberg', 'haar', 'putzbrunn', 'vaterstetten', 'parsdorf', 'poing', 'aschheim', 'kirchheim', 'feldkirchen', 'ismaning', 'unterföhring', 'unterfoehring', 'garching', 'freising', 'erding', 'hallbergmoos', 'fürstenfeldbruck', 'fuerstenfeldbruck', 'dachau', 'unterschleißheim', 'unterschleissheim', 'oberschleißheim', 'oberschleissheim', 'gilching', 'oberpfaffenhofen', 'weßling', 'wessling', 'germering', 'gräfelfing', 'graefelfing', 'planegg', 'martinsried', 'krailling', 'puchheim', 'starnberg', 'holzkirchen', 'grünwald', 'gruenwald', 'pullach', 'baierbrunn', 'höhenkirchen', 'hoehenkirchen', 'siegertsbrunn', 'brunnthal', 'sauerlach', 'hohenbrunn', 'bogenhausen', 'werksviertel', 'lehel', 'altstadt', 'haidhausen', 'berg am laim', 'obersendling', 'trudering', 'riem', 'schwabing']}

CITY_KEYWORDS['Munich'] = list(dict.fromkeys(CITY_KEYWORDS['Munich'] + REGIONAL_LABELS + MUNICH_LABELS + ['karlsfeld','eresing','unterhaching','neufahrn bei freising','grasbrunn','oberding','oberhaching','neuried','brunnthal','puchheim','olching','germering','haag an der amper']))

def normalized_title(value):
    import unicodedata
    text=unicodedata.normalize('NFKC',str(value or '')).casefold()
    text=re.sub(r'[\s\-\u2010-\u2015_]+',' ',text)
    # Equivalent spelling only, not new occupational categories.
    text=re.sub(r'\bprojekt\s+(manager|leiter)(in)?\b',r'projekt\1\2',text)
    text=re.sub(r'\bproject\s*manager\b','project manager',text)
    text=re.sub(r'\b(programme|program)\s*manager\b',r'\1 manager',text)
    return text.strip()

def excluded_seniority(title):
    """Explicit junior/entry-level title labels only; never description mentions."""
    import unicodedata
    text=unicodedata.normalize('NFKC',str(title or '')).casefold()
    text=''.join(c for c in text if unicodedata.category(c)!='Cf')
    text=re.sub(r'[\s\u2010-\u2015_-]+',' ',text)
    return bool(re.search(r'(?<!\w)(?:junior|jr\.?|entry\s*level|berufseinsteiger(?:in|innen)?)(?!\w)',text))

def title_decision(title,must_match,must_not_match=None):
    if excluded_seniority(title):return {'keep':False,'reason':'excluded_junior_seniority','term':'junior / entry-level'}
    text=normalized_title(title)
    excluded=next((term for term in (must_not_match or []) if normalized_title(term) in text),None)
    included=next((term for term in must_match if normalized_title(term) in text),None)
    if excluded:return {'keep':False,'reason':'excluded_title_term','term':excluded}
    return {'keep':bool(included),'reason':'matched_title_term' if included else 'no_requested_title_term','term':included or ''}

def title_matches(title,must_match,must_not_match=None):
    return title_decision(title,must_match,must_not_match)['keep']

OUTSIDE_LOCATION=re.compile(r'\b(?:berlin|hamburg|frankfurt|stuttgart|dresden|leipzig|bremen|hannover|cologne|köln|koeln|düsseldorf|duesseldorf|nürnberg|nuernberg|nuremberg|karlsruhe|mannheim|london|paris|vienna|wien|graz|amsterdam|warsaw|prague|poland|czech|united states|united kingdom|india|china|singapore|canada|australia)\b',re.I)

def location_decision(job, source_city="Munich"):
    # Only explicit vacancy location fields, never corporate/footer/body mentions.
    from src.extraction import location as normalize_location
    evidence=normalize_location(job.get('location')).strip()
    if source_city != 'Munich':
        return dict(status='outside', reason='source_outside_munich', evidence=evidence, source='vacancy_location')
    if UAE_EXCLUSION.search(evidence) and not find_matching_city(evidence):
        return dict(status='outside', reason='explicit_outside_location', evidence=evidence, source='vacancy_location')
    if EXCLUDED_LOCATION.search(evidence):return {'status':'excluded','reason':'excluded_swiss_location','evidence':evidence,'source':job.get('_location_source','vacancy_location')}
    if find_matching_city(evidence):return {'status':'confirmed','reason':'explicit_region_match','evidence':evidence,'source':job.get('_location_source','vacancy_location')}
    if job.get('_location_country') and job['_location_country']!='DE' and not re.search(r'available in|multiple|various|remote|hybrid|\+\s*\d+',evidence,re.I):
        return {'status':'outside','reason':'explicit_non_german_country','evidence':evidence,'source':'structured_vacancy_country'}
    if not evidence:return {'status':'unconfirmed','reason':'missing_location','evidence':'','source':'none'}
    if OUTSIDE_LOCATION.search(evidence) and not re.search(r'available in|multiple|various|remote|\+\s*\d+',evidence,re.I):return {'status':'outside','reason':'explicit_outside_location','evidence':evidence,'source':job.get('_location_source','vacancy_location')}
    if re.search(r'available in|\+\s*\d+|multiple|various|remote|hybrid|deutschland|germany|europe|emea',evidence,re.I):
        return {'status':'unconfirmed','reason':'broad_remote_or_multiple_location','evidence':evidence,'source':job.get('_location_source','vacancy_location')}
    if OUTSIDE_LOCATION.search(evidence):return {'status':'outside','reason':'explicit_outside_location','evidence':evidence,'source':job.get('_location_source','vacancy_location')}
    return {'status':'unconfirmed','reason':'unrecognised_location_needs_review','evidence':evidence,'source':job.get('_location_source','vacancy_location')}

def location_status(location, expected_city):
    if not location:
        return 'unconfirmed'
    if expected_city != 'Munich' or EXCLUDED_LOCATION.search(location):
        return 'mismatch'
    return 'confirmed' if find_matching_city(location) else 'unconfirmed'

def filter_by_title_and_location(
    jobs: list[dict[str, Any]], cv_profile: dict[str, Any], expected_city: str = ""
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    must_match = cv_profile.get("title_must_match", [])
    must_not_match = cv_profile.get("title_must_not_match", [])

    kept = []
    title_matched_count = 0
    for job in jobs:
        title = job.get("title", "")
        if not title or not title_matches(title, must_match, must_not_match):
            continue
        title_matched_count += 1

        loc_status = location_status(job.get("location", ""), expected_city)
        if loc_status != "confirmed":
            continue

        kept.append(job)

    stats = {"title_matched": title_matched_count, "location_confirmed": len(kept)}
    return kept, stats



MAIN_LIST_CITIES = {"Munich"}
SWISS_CITIES = set()  # Compatibility only; no approved Swiss targets.
ALL_APPROVED_CITIES = list(CITY_KEYWORDS.keys())  # Munich, Zurich, Basel, Bern, Geneva, Lausanne, Lucerne


def find_matching_city(location, candidate_cities=None):
    if not location or EXCLUDED_LOCATION.search(location):
        return None
    if re.search(r'\btaufkirchen\b',location,re.I) and re.search(r'\b(?:vils|erding|mühldorf|muehldorf)\b',location,re.I) and not any(contains(location,x) for x in MUNICH_LABELS):
        return None
    if candidate_cities is not None and 'Munich' not in candidate_cities:
        return None
    loc = location.lower()
    return 'Munich' if any(contains(loc, kw) for kw in CITY_KEYWORDS['Munich']) else None

def filter_by_title_only(jobs: list[dict[str, Any]], cv_profile: dict[str, Any]) -> list[dict[str, Any]]:
    must_match = cv_profile.get("title_must_match", [])
    must_not_match = cv_profile.get("title_must_not_match", [])
    return [
        job for job in jobs
        if job.get("title") and title_matches(job["title"], must_match, must_not_match)
    ]


def resolve_city_for_job(job: dict[str, Any], search_text: str | None = None) -> str | None:
    matched_city = find_matching_city(search_text if search_text is not None else job.get("location", ""))
    if matched_city is None:
        return None
    job["matched_city"] = matched_city
    return matched_city


def extract_location_snippet(text: str, matched_city: str, window: int = 30) -> str:
    loc = text.lower()
    for kw in CITY_KEYWORDS.get(matched_city, [matched_city.lower()]):
        idx = loc.find(kw)
        if idx != -1:
            start = max(0, idx - window)
            end = min(len(text), idx + len(kw) + window)
            snippet = text[start:end].strip()
            return ("..." if start > 0 else "") + snippet + ("..." if end < len(text) else "")
    return matched_city


def filter_by_title_and_any_city(
    jobs: list[dict[str, Any]], cv_profile: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    title_matched = filter_by_title_only(jobs, cv_profile)
    kept = [job for job in title_matched if resolve_city_for_job(job) is not None]
    stats = {"title_matched": len(title_matched), "location_confirmed": len(kept)}
    return kept, stats


def score_jobs(jobs: list[dict[str, Any]], cv_profile: dict[str, Any]) -> list[dict[str, Any]]:
    from src.hybrid_relevance import score_rules
    return score_rules(jobs, cv_profile)


# RELATED_ROLE_TRIAL_V1: does not change title_decision or keyword scoring.
def _responsibility_text(value):
    import html, unicodedata
    text = html.unescape(str(value or '')).casefold()
    text = text.replace('ä','ae').replace('ö','oe').replace('ü','ue').replace('ß','ss')
    text = unicodedata.normalize('NFKC', text)
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', text)).strip()

def related_role_candidate(title, profile):
    settings = profile.get('related_roles') or {}
    if settings.get('enabled') is not True:
        return False
    direct = title_decision(title, profile.get('title_must_match', []), profile.get('title_must_not_match', []))
    if direct['keep'] or direct['reason'] != 'no_requested_title_term':
        return False
    text = normalized_title(title)
    return any(re.search(pattern, text, re.I) for pattern in settings.get('candidate_title_patterns', []))

def role_decision(job, profile):
    mismatch = background_decision(job, profile)
    if not mismatch['keep']:
        return dict(mismatch, match_type='', match_reason='', groups=[])
    direct = title_decision(job.get('title',''), profile.get('title_must_match', []), profile.get('title_must_not_match', []))
    if direct['keep']:
        return dict(direct, match_type='Direct role', match_reason='Title: '+direct['term'], groups=[])
    if not related_role_candidate(job.get('title',''), profile):
        return dict(direct, match_type='', match_reason='', groups=[])
    settings = profile['related_roles']
    text = _responsibility_text(job.get('description',''))
    groups, evidence = [], {}
    for group, terms in settings.get('responsibility_groups', {}).items():
        hits = [term for term in terms if re.search(r'(?<!\w)'+re.escape(_responsibility_text(term))+r'(?!\w)', text)]
        if hits:
            groups.append(group); evidence[group] = hits
    required = settings.get('required_any_group', [])
    # Missing keywords or descriptions are uncertainty, not a rejection.
    return dict(keep=True, reason='related_role_manual_review', term='',
                match_type='Related role',
                match_reason=('CV responsibility overlap: '+', '.join(groups) if groups else
                              'Related title; responsibilities need manual review'),
                groups=groups, evidence=evidence)


def background_decision(job, profile):
    """Reject explicit mismatches only; never reject on missing CV keywords.

    Title domains are explicit. Description exclusions require a requirement
    clause, not employer/industry boilerplate. This is a conservative heuristic,
    not a semantic guarantee; ambiguous requirements remain for manual review.
    """
    cfg = profile.get('background_filter') or {}
    title = _responsibility_text(job.get('title', ''))
    domains = cfg.get('excluded_specialist_domains', ['hospitality', 'hotel management', 'hotellerie', 'gastronomie'])
    for term in domains:
        if re.search(r'(?<!\w)' + re.escape(_responsibility_text(term)) + r'(?!\w)', title):
            return dict(keep=False, reason='explicit_background_mismatch', term=term)
    description = _responsibility_text(job.get('description', ''))
    clauses = re.split(r'[.!?;\n]+', description)
    for clause in clauses:
        if re.search(r'\b(?:preferred|desirable|advantage|nice to have|optional|ideally|wuenschenswert|von vorteil)\b', clause):
            continue
        if re.search(r'\b(?:not required|not mandatory|no .{0,60} required|nicht erforderlich|keine .{0,60} erforderlich)\b', clause):
            continue
        for term in domains:
            domain = re.escape(_responsibility_text(term))
            # Require experience + domain together and an explicit obligation.
            experience = r'(?:experience|background|erfahrung|berufserfahrung)'
            obligation = r'(?:required|mandatory|essential|must have|must bring|must possess|erforderlich|zwingend|voraussetzung)'
            patterns = [experience+r'[^.!?;]{0,55}'+domain+r'[^.!?;]{0,35}'+obligation,
                        obligation+r'[^.!?;]{0,35}'+experience+r'[^.!?;]{0,55}'+domain,
                        domain+r'[^.!?;]{0,20}'+experience+r'[^.!?;]{0,35}'+obligation]
            if any(re.search(p, clause) for p in patterns):
                return dict(keep=False, reason='explicit_background_mismatch', term=term)
    return dict(keep=True, reason='no_explicit_background_mismatch', term='')
'''

# Module: src/onboard_company.py
_SOURCES['onboard_company'] = r'''"""Test an employer and optionally promote only after quality acceptance."""
import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path
import yaml
from src.scrapers import discover_real_careers_url, platform_from_url, scrape_company
from src.diagnostics import source_budget
from src.source_quality import quality, valid_url

ROOT = Path(__file__).resolve().parent.parent

def propose(name, url, priority=2, sectors=None, seconds=90, configured=None):
    if not str(name).strip() or not valid_url(url):
        raise ValueError('A company name and an HTTP(S) careers URL are required')
    if priority not in (1, 2, 3): raise ValueError('priority must be 1, 2 or 3')
    entry = dict(name=name.strip(), city='Munich', careers_url=url, ats='auto', board_token='',
                 enabled=True, priority=priority, sector=sectors or ['general'],
                 expected_locations=['Munich', 'Muenchen', 'München'], max_pages=20,
                 detail_fetch_mode='matched_only', verification_status='pending')
    if configured:
        entry={**configured,**entry,'ats':configured.get('ats','auto'),'board_token':configured.get('board_token',''),'max_pages':configured.get('max_pages',20),'expected_locations':configured.get('expected_locations',entry['expected_locations'])}
        entry.pop('verified_on',None)
    with source_budget(seconds) as budget:
        def discover():
            direct = platform_from_url(url)
            return direct if direct[0] else discover_real_careers_url(url)
        detected = ((None, None, None) if configured and configured.get('careers_url') == url
                    and configured.get('ats') not in (None, '', 'auto') else
                    budget.call(discover, default=(None, None, None), phase='discovery'))
        final, platform, token = detected or (None, None, None)
        entry.update(careers_url=final or url, ats=platform or entry['ats'], board_token=token or entry['board_token'])
        jobs = budget.call(scrape_company, entry, default=None, phase='listing')
        if jobs is None: jobs = budget.candidates
        result = quality(jobs, expected_locations=entry['expected_locations'])
        if budget.expired:
            result['passes'] = False
            result['reasons'].append('source_budget_exhausted')
    if result['passes']:
        entry['verified_on'] = datetime.now(timezone.utc).date().isoformat()
        entry['verification_status'] = 'passed'
    return entry, result

def promote(entry, result, config):
    if not result.get('passes'): raise ValueError('Cannot promote a source that failed quality checks')
    path = Path(config)
    data = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    companies = data.setdefault('companies', [])
    key = lambda value: re.sub(r'[^\w]', '', value.casefold())
    for index, company in enumerate(companies):
        if key(company['name']) == key(entry['name']):
            companies[index] = {**company, **entry}
            break
    else: companies.append(entry)
    backup = path.with_suffix(path.suffix + '.bak')
    backup.write_bytes(path.read_bytes())
    temporary = path.with_suffix('.tmp')
    temporary.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding='utf-8')
    temporary.replace(path)

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('name'); ap.add_argument('url')
    ap.add_argument('--priority', type=int, choices=[1, 2, 3], default=2)
    ap.add_argument('--sector', action='append'); ap.add_argument('--seconds', type=int, default=90)
    ap.add_argument('--promote', action='store_true')
    ap.add_argument('--config', type=Path, default=ROOT/'config/companies.yaml')
    args = ap.parse_args()
    if not 1 <= args.seconds <= 600: ap.error('--seconds must be between 1 and 600')
    entry, result = propose(args.name, args.url, args.priority, args.sector, args.seconds)
    print(yaml.safe_dump({'company': entry, 'quality': result}, sort_keys=False, allow_unicode=True))
    if args.promote and result['passes']: promote(entry, result, args.config)
    if not result['passes']: raise SystemExit(2)

if __name__ == '__main__': main()
'''

# Module: src/reset_tracker.py
_SOURCES['reset_tracker'] = r'''"""Consolidated reset_tracker implementation. See INSTALL.txt for migration details."""
from __future__ import annotations

# ========================================================================
# reset_tracker: consolidated implementation
# ========================================================================



import logging
from pathlib import Path

from src.tracker import archive_and_reset
from src.website import generate as generate_html

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("job_scraper.reset")

ROOT = Path(__file__).resolve().parent.parent
TRACKER_FILE = ROOT / "data" / "job_tracker.xlsx"
ARCHIVE_DIR = ROOT / "archive"


def run() -> None:
    archived = archive_and_reset(TRACKER_FILE, ARCHIVE_DIR)
    if archived:
        logger.info("Archived previous tracker to %s", archived)
    else:
        logger.info("No existing tracker to archive; created a fresh one at %s", TRACKER_FILE)
    generate_html()


if __name__ == "__main__":
    run()
'''

# Module: src/review.py
_SOURCES['review'] = r'''"""Separate review queue; never bypasses the main tracker's filters."""
import csv
import re
from pathlib import Path
from src.extraction import usable_title, is_vacancy_url
from src.matching import title_decision, location_decision, date_decision, excluded_seniority, background_decision

FIELDS = ['company', 'title', 'location', 'url', 'review_reason', 'location_status']

def review_hint(job, profile):
    cfg = profile.get('review_candidates') or {}
    if cfg.get('enabled') is not True:
        return False
    title = job.get('title', '')
    direct = title_decision(title, profile.get('title_must_match', []), profile.get('title_must_not_match', []))
    if direct.get('reason') != 'no_requested_title_term' or excluded_seniority(title):
        return False
    text = title + ' ' + job.get('description', '')
    return any(re.search(r'(?<!\w)' + re.escape(t) + r'(?!\w)', text, re.I) for t in cfg.get('terms', []))

def review_candidate(job, profile, company):
    if not review_hint(job, profile) or not usable_title(job.get('title')) or not is_vacancy_url(job.get('url', '')):
        return None
    if not background_decision(job, profile)['keep'] or not date_decision(job)['keep']:
        return None
    loc = location_decision(job, company.get('city', 'Munich'))
    if loc['status'] in ('outside', 'excluded'):
        return None
    return dict(company=company['name'], title=job['title'], location=job.get('location', ''),
                url=job['url'], location_status=loc['status'],
                review_reason='Possible CV-related responsibilities; manual review, no score threshold')
def save_review(rows, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    seen = set()
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            if row['url'] in seen:
                continue
            seen.add(row['url'])
            # Prevent formula execution when opened in spreadsheet applications.
            safe = {k: ("'" + str(row.get(k, '')) if str(row.get(k, '')).startswith(('=', '+', '-', '@')) else row.get(k, '')) for k in FIELDS}
            writer.writerow(safe)
    temporary.replace(path)
'''

# Module: src/runtime.py
_SOURCES['runtime'] = r'''"""Validated run policy. Full coverage is the default; tiers are opt-in."""
import os
from datetime import datetime
from zoneinfo import ZoneInfo
from contextvars import ContextVar
from contextlib import contextmanager

_OPTIONS = ContextVar('company_options', default={})
DEFAULT_SCHEDULE = {
    'priority_1': {'weekdays': list(range(7)), 'source_seconds': 90},
    'priority_2': {'weekdays': [1, 4], 'source_seconds': 45},
    'priority_3': {'weekdays': [6], 'source_seconds': 25},
}

def priority(company):
    value = int(company.get('priority', 3))
    if value not in (1, 2, 3):
        raise ValueError('priority must be 1, 2 or 3')
    return value

def selected(company, schedule=None, mode=None, now=None):
    if company.get('enabled', True) is not True:
        return False
    tier = priority(company)
    mode = (mode or os.getenv('SCRAPE_TIER', 'all')).lower()
    if mode in ('all', 'full'):
        return True
    if mode in ('daily', '1', 'priority_1'):
        return tier == 1
    if mode in ('2', 'priority_2'):
        return tier <= 2
    if mode != 'scheduled':
        raise ValueError('Unknown SCRAPE_TIER: ' + mode)
    rule = (schedule or DEFAULT_SCHEDULE).get('priority_' + str(tier), {})
    days = rule.get('weekdays', DEFAULT_SCHEDULE['priority_' + str(tier)]['weekdays'])
    if not isinstance(days, list) or any(type(d) is not int or d not in range(7) for d in days):
        raise ValueError('weekdays must contain integers 0 (Monday) through 6 (Sunday)')
    today = now or datetime.now(ZoneInfo('Europe/Berlin'))
    return today.weekday() in days

def source_seconds(company, schedule=None, mode=None):
    rule = (schedule or DEFAULT_SCHEDULE).get('priority_' + str(priority(company)), {})
    mode=(mode or os.getenv('SCRAPE_TIER','all')).lower()
    default=(schedule or {}).get('full_run_source_seconds',180) if mode in ('all','full') else rule.get('source_seconds',DEFAULT_SCHEDULE['priority_' + str(priority(company))]['source_seconds'])
    value = float(company.get('source_seconds',default))
    if not 1 <= value <= 600:
        raise ValueError('source_seconds must be between 1 and 600')
    return value

@contextmanager
def company_options(company):
    token = _OPTIONS.set(company)
    try:
        yield
    finally:
        _OPTIONS.reset(token)

def page_limit(default):
    value = int(_OPTIONS.get().get('max_pages', default))
    if not 1 <= value <= 1000:
        raise ValueError('max_pages must be between 1 and 1000')
    return value
'''

# Module: src/scrapers.py
_SOURCES['scrapers'] = r'''"""Consolidated scrapers implementation. See INSTALL.txt for migration details."""
from __future__ import annotations

# ========================================================================
# source_adapters: consolidated implementation
# ========================================================================
"""Explicit public-source adapters; no login, stealth or access-control bypass."""
import json,logging,re,time
from src.runtime import company_options, page_limit
from urllib.parse import urljoin,urlparse
from bs4 import BeautifulSoup
from src.extraction import walk, plain, location, usable_title, is_vacancy_url, dedupe, resolve_job_url
logger=logging.getLogger('job_scraper.ats')


from src.extraction import description_text

def jsonld_records(data,url):
    jobs=[]
    for item in walk(data):
        target=resolve_job_url(url,item.get('url') or '')
        if not usable_title(item.get('title','')) or not is_vacancy_url(target):continue
        ident=item.get('identifier') or {}
        jobs.append(dict(title=plain(item['title']),location=location(item.get('jobLocation')),url=target,description=description_text(item.get('description')),posted_date=item.get('datePosted') or '',_date_raw=item.get('datePosted') or '',_date_field='datePosted',_date_kind='publication',_date_source=url,_extraction='jsonld_feed',_job_id=str(ident.get('value','')) if isinstance(ident,dict) else str(ident)))
    return dedupe(jobs)


def scrape_jsonld_feed(name,url,get):
    response=get(url)
    if response is None:return []
    try:data=response.json()
    except (ValueError,TypeError):
        logger.warning('Public JSON-LD feed invalid for %s',name);return []
    jobs=jsonld_records(data,response.url or url)
    expected=data.get('numberOfItems') if isinstance(data,dict) else None
    completion='reported_total_reached' if isinstance(expected,int) and expected==len(jobs) else 'feed_unverified'
    if completion!='reported_total_reached':logger.warning('JSON-LD feed coverage unverified for %s: expected=%s extracted=%s',name,expected,len(jobs))
    for j in jobs:j['_pagination']={'reader':'jsonld_feed','pages':1,'advertised_total':expected,'unique_candidates':len(jobs),'completion':completion}
    return jobs


def bmw_cards(html,url):
    """Read observed BMW detail URLs, not invented API paths."""
    if urlparse(url).hostname not in ('www.bmwgroup.jobs','bmwgroup.jobs'):return []
    soup=BeautifulSoup(html,'lxml');jobs=[]
    for anchor in soup.find_all('a',href=True):
        target=urljoin(url,anchor['href'])
        match=re.search(r'/jobfinder/job-description(?:-copy)?\.(\d+)\.html$',urlparse(target).path)
        if not match:continue
        lines=[x.strip() for x in anchor.get_text('\n',strip=True).splitlines() if x.strip()]
        heading=anchor.select_one('h2,h3,h4,h5,.job-title,[itemprop="title"]')
        title=heading.get_text(' ',strip=True) if heading else next((x for x in lines if not re.fullmatch(r'\d+|New|Neu',x,re.I) and not re.match(r'Published:|Veröffentlicht:',x,re.I)),'')
        title=re.sub(r'^\d{4,}\s+','',title)
        date_match=re.search(r'(?:Published|Veröffentlicht)\s*:\s*(\d{2}\.\d{2}\.\d{4})',anchor.get_text(' ',strip=True),re.I)
        loc=anchor.select_one('.job-location,.location,[itemprop="jobLocation"]')
        loc_text=loc.get_text(' ',strip=True) if loc else ''
        # The observed card repeats its explicit location at the end. Only use
        # this narrow repeated-value pattern, never the board's country/HQ.
        clean=[x for x in lines if x.lower() not in ('new','neu')]
        if not loc_text and len(clean)>3 and clean[-1]==clean[-2]:loc_text=clean[-1]
        if not usable_title(title):title=''
        jobs.append(dict(title=title,location=loc_text,url=target,description='',posted_date=date_match.group(1) if date_match else '',_date_raw=date_match.group(1) if date_match else '',_date_field='Published card label',_date_kind='publication',_date_source=url,_job_id=match.group(1),_extraction='bmw_card_unverified',**({'_needs_title':True} if not title else {})))
    return dedupe(jobs)


def scrape_amazon(name,url,get,max_pages=100,seconds=150):
    """Public search JSON, scoped to the configured country; defaults to Germany."""
    max_pages=page_limit(max_pages)
    jobs=[];seen=set();offset=0;total=None;pages=0;reason='empty_page';began=time.monotonic()
    country = parse_qs(urlparse(url).query).get('country', ['DEU'])[0].upper()
    if not re.fullmatch(r'[A-Z]{3}', country):
        raise ValueError('Amazon country query parameter must be a three-letter code')
    endpoint='https://www.amazon.jobs/en/search.json'
    while pages<max_pages and time.monotonic()-began<seconds:
        response=get(endpoint,params={'country':country,'result_limit':100,'offset':offset,'sort':'recent'})
        if response is None:reason='request_failed';break
        try:data=response.json()
        except (ValueError,TypeError):reason='invalid_json';break
        if not isinstance(data,dict) or not isinstance(data.get('jobs'),list):reason='unexpected_schema';break
        page=data['jobs'];pages+=1
        if isinstance(data.get('hits'),int):total=data['hits']
        if not page:
            reason='reported_total_reached' if total is not None and len(jobs)==total else 'empty_page_unverified' if total is None else 'early_empty_page';break
        added=0
        for item in page:
            target=item.get('job_path') or item.get('url') or ''
            target=urljoin('https://www.amazon.jobs',target)
            if not re.search(r'/jobs/\d+',urlparse(target).path) or not is_vacancy_url(target):continue
            ident=str(item.get('id_icims') or item.get('id') or target)
            if ident in seen:continue
            seen.add(ident);added+=1
            loc=item.get('location') or ', '.join(str(item[k]) for k in ('city','state','country') if item.get(k))
            raw=item.get('posted_date') or ''
            jobs.append(dict(title=plain(item.get('title')),location=loc if isinstance(loc,str) else '',url=target,description=description_text(item.get('description')),posted_date=raw,_date_raw=raw,_date_field='posted_date',_date_kind='publication',_date_source=endpoint,_job_id=ident,_extraction='amazon_public_search'))
        if not added:reason='repeated_or_unreadable_page';break
        checkpoint(jobs)
        offset+=len(page)
        if total is not None and len(jobs)>=total:reason='reported_total_reached' if len(jobs)==total else 'count_mismatch';break
    if reason!='reported_total_reached':
        if pages>=max_pages:reason='page_limit'
        elif time.monotonic()-began>=seconds:reason='time_limit'
    if reason not in ('empty_page','reported_total_reached'):logger.warning('Amazon incomplete pagination: %s; retained %s',reason,len(jobs))
    if not jobs and reason!='reported_total_reached' and not detail_access_blocked(endpoint):
        return scrape_html_board(name,url,get)
    return SourceResult(jobs,{'reader':'amazon_public_search','pages':pages,'advertised_total':total,'unique_candidates':len(jobs),'completion':reason})


# ========================================================================
# priority_boards: consolidated implementation
# ========================================================================
"""Narrow first-party extraction for IABG, Allianz and Infineon.
Only observed links/attributes are followed. No invented offer IDs, authentication,
CAPTCHA handling, guessed private endpoints or location inference from search terms.
"""
import logging,re
from urllib.parse import urlparse,urljoin,parse_qs,urlencode,urlunparse
from bs4 import BeautifulSoup
from src.extraction import clean_label, usable_title, ROLE, dedupe, plain
logger=logging.getLogger('job_scraper.ats')

def priority_cards(html,url):
    host=urlparse(url).hostname
    if host not in ('jobboerse.iabg.de','careers.allianz.com','jobs.infineon.com'):return []
    soup=BeautifulSoup(html,'lxml');jobs=[]
    for anchor in soup.select('a[href], [data-href], [data-url]'):
        raw=anchor.get('href') or anchor.get('data-href') or anchor.get('data-url') or ''
        if raw.startswith(('javascript:','#')):continue
        target=urljoin(url,raw);p=urlparse(target);q=parse_qs(p.query)
        if p.hostname!=host:continue
        if host=='jobboerse.iabg.de':
            ident=q.get('jobOfferId',[''])[0]
            if not ident or 'showJobOfferDetail.do' not in p.path:continue
            path=re.sub(r'(?:;|%3[bB])jsessionid=[^/?;]+','',p.path)
            query={'jobOfferId':ident}
            if q.get('j'):query['j']=q['j'][0]
            target=urlunparse(p._replace(path=path,params='',query=urlencode(query),fragment=''))
        else:
            match=re.search(r'/job/([^/]+)',p.path)
            if not match:continue
            ident=match.group(1)
        heading=anchor.select_one('h2,h3,h4,[itemprop="title"],.job-title,.position-title')
        lines=[clean_label(x) for x in anchor.get_text('\n',strip=True).splitlines()]
        title=clean_label(heading.get_text(' ',strip=True)) if heading else next((x for x in lines if usable_title(x) and ROLE.search(x)), '')
        card=anchor
        for parent in list(anchor.parents)[:4]:
            if parent.name in ('body','html','main'):break
            distinct=set()
            for a in parent.select('a[href]'):
                link=urlparse(urljoin(url,a['href']));qs=parse_qs(link.query)
                if host=='jobboerse.iabg.de' and qs.get('jobOfferId'):distinct.add(qs['jobOfferId'][0])
                elif re.search(r'/job/([^/]+)',link.path):distinct.add(re.search(r'/job/([^/]+)',link.path).group(1))
            if len(distinct)>1:break
            card=parent
            if not title:
                heads=[clean_label(x.get_text(' ',strip=True)) for x in parent.select('h2,h3,h4,.job-title,.position-title')]
                valid=[x for x in heads if usable_title(x) and ROLE.search(x)]
                if len(set(valid))==1:title=valid[0]
        loc=card.select_one('[itemprop="jobLocation"],.job-location,.jobLocation,.location,.position-location,[data-ph-at-id="job-location"],[data-testid="job-location"]')
        loc_text=loc.get_text(' ',strip=True) if loc else ''
        # IABG table rows can explicitly label their workplace.
        if not loc_text:
            for label in card.select('dt,th,label'):
                if label.get_text(' ',strip=True).lower().rstrip(':') in ('standort','standorte','location','locations','arbeitsort'):
                    value=label.find_next_sibling(['dd','td','span'])
                    if value:loc_text=value.get_text(' ',strip=True);break
        # Never turn a filtered search or a "+ more" badge into a confirmed town.
        jobs.append(dict(title=title,location=loc_text,url=target,description='',posted_date='',
                         _job_id=ident,_extraction='priority_card_unverified',**({'_needs_title':True} if not title else {})))
    return dedupe(jobs)

def sap_search_form(html,url):
    host=urlparse(url).hostname
    if host not in ('jobs.man.eu','jobs.webasto.com','jobs.wacker.com'):
        return None
    for form in BeautifulSoup(html,'lxml').select('form[action]'):
        action=urljoin(url,form['action']); parsed=urlparse(action)
        if parsed.scheme!='https' or parsed.hostname!=host or parsed.path.rstrip('/')!='/search':continue
        if form.get('method','get').casefold()!='get' or form.select('input[type="password"],input[type="file"]'):continue
        fields=[(n['name'], n.get('value','')) for n in form.select('input[name]') if n['name'].lower() in ('q','locale','locationsearch')]
        if any(name.lower()=='q' for name,_ in fields):return action,'get',fields
    return None

def public_search_form(html,url):
    """Only an explicit same-host IABG search form; never login/application forms."""
    if urlparse(url).hostname!='jobboerse.iabg.de':return None
    soup=BeautifulSoup(html,'lxml')
    for form in soup.find_all('form',action=True):
        action=urljoin(url,form['action']);p=urlparse(action)
        if p.hostname!='jobboerse.iabg.de' or not re.search(r'/searchJobOffers(?:Quick)?\.do(?:;|$)',p.path):continue
        if form.select('input[type="password"],input[type="file"]'):continue
        fields=[]
        for tag in form.select('input[name],select[name]'):
            if tag.name=='select':
                selected=tag.find('option',selected=True)
                if selected:fields.append((tag['name'],selected.get('value','')))
                continue
            kind=tag.get('type','text').lower()
            if kind in ('submit','button','image','reset'):continue
            if kind in ('checkbox','radio') and not tag.has_attr('checked'):continue
            fields.append((tag['name'],tag.get('value','')))
        return action,form.get('method','get').lower(),fields
    return None

def scrape_priority_board(name,url,get):

    return scrape_html_board(name,url,get)

def priority_detail_location(html,url):
    """Explicit label/value pairs on a priority vacancy page, never body/HQ text."""
    p=urlparse(url)
    if p.hostname not in ('jobboerse.iabg.de','careers.allianz.com','jobs.infineon.com'):return ''
    if not (re.search(r'/job/[^/]+',p.path) or parse_qs(p.query).get('jobOfferId')):return ''
    soup=BeautifulSoup(html,'lxml')
    for tag in soup(['nav','header','footer','script','style']):tag.decompose()
    for label in soup.select('dt,th,label,span,div'):
        if label.get_text(' ',strip=True).casefold().rstrip(':') not in ('standort','standorte','arbeitsort','location','locations'):continue
        value=label.find_next_sibling(['dd','td','span','div'])
        if value:
            text=value.get_text(' ',strip=True)
            if 1<=len(text)<=250 and not value.find(['form','button','h1','h2']):return text
    return ''


def supplemental_cards(html,url):
    """Public HRlab and Personio card readers; no guessed locations or dates."""
    p=urlparse(url);host=p.hostname or ''
    personio=bool(re.fullmatch(r'[a-z0-9-]+\.jobs\.personio\.(?:de|com)',host))
    hrlab=host=='app.hrlab.de'
    if not (personio or hrlab):return []
    soup=BeautifulSoup(html,'lxml');out=[]
    for a in soup.select('a[href]'):
        target=urljoin(url,a['href']);q=urlparse(target)
        if q.hostname!=host:continue
        if personio and not re.fullmatch(r'/job/\d+/?',q.path):continue
        if hrlab and not re.fullmatch(r'/(?:de|en)/jobs/[^/]+/\d+/?',q.path):continue
        heading=a.select_one('h2,h3,h4,[itemprop="title"],.job-title')
        lines=[clean_label(x) for x in a.get_text('\n',strip=True).splitlines()]
        title=clean_label(heading.get_text(' ',strip=True)) if heading else next((x for x in lines if usable_title(x) and ROLE.search(x)), '')
        card=a
        for parent in list(a.parents)[:3]:
            if parent.name in ('body','html','main'):break
            links={urlparse(urljoin(url,b['href'])).path for b in parent.select('a[href]') if re.search(r'/job/\d+|/jobs/[^/]+/\d+',urlparse(urljoin(url,b['href'])).path)}
            if len(links)>1:break
            card=parent
            if not title:
                heads=[clean_label(x.get_text(' ',strip=True)) for x in parent.select('h2,h3,h4,.job-title')]
                heads=[x for x in heads if usable_title(x) and ROLE.search(x)]
                if len(set(heads))==1:title=heads[0]
        loc=card.select_one('[itemprop="jobLocation"],.location,.job-location,[data-testid="job-location"]')
        out.append(dict(title=title,location=loc.get_text(' ',strip=True) if loc else '',url=target,description='',posted_date='',_extraction='supplemental_card_unverified',**({'_needs_title':True} if not title else {})))
    return dedupe(out)


# ========================================================================
# public_boards: consolidated implementation
# ========================================================================
"""Public career-board readers. No authentication, stealth, CAPTCHA solving or guessed private API.
Limits and stopping reasons are recorded; extraction is not a coverage certificate.
"""
import json,logging,re,time
from src.runtime import company_options, page_limit
import requests
from src.diagnostics import checkpoint, request_timeout, current_budget
from urllib.parse import urlparse,urljoin,parse_qs,urlencode,urlunparse
from bs4 import BeautifulSoup
from src.extraction import html_jobs, structured_jobs, plain, dedupe, usable_title, ROLE, clean_label, resolve_job_url, document_base, location as structured_location, is_vacancy_url
logger=logging.getLogger('job_scraper.ats')
MAX_PAGES=200
SOURCE_SECONDS=150
BROWSER_SECONDS=75


def job_url(url):
    p=urlparse(str(url));q=parse_qs(p.query)
    return is_vacancy_url(url) and bool(re.search(r'/(?:jobs?|positions?|postings?|vacancies|o|stellenanzeige|job-posting)/[^/]+|/companies/[^/]+/\d+[-/]',p.path,re.I) or any(k.lower() in ('jobofferid','jobid','job_id','postingid','career_job_req_id') for k in q))


def json_records(data,url,collection=False,depth=0):
    """Read only recognisable job records, not arbitrary titles in page configuration."""
    if depth>24:return []
    out=[]
    if isinstance(data,list):
        for item in data:out.extend(json_records(item,url,collection,depth+1))
    elif isinstance(data,dict):
        title=data.get('jobTitle') or data.get('job_title') or data.get('title') or (data.get('name') if collection else '')
        target=data.get('jobUrl') or data.get('job_url') or data.get('absolute_url') or data.get('public_url') or data.get('url')
        if collection and not target and urlparse(url).hostname in ('jobs.infineon.com','jobs.siemens.com','www.jobs.siemens.com') and data.get('id'):
            ident=str(data['id'])
            if re.fullmatch(r'\d+',ident):target=urljoin(url,'/careers/job/'+ident)
        if isinstance(target,str) and (isinstance(title,str) and usable_title(clean_label(title)) or collection):
            target=resolve_job_url(url,target)
            if job_url(target) and (collection or data.get('jobId') or data.get('jobSeqNo')):
                locations=[]
                for key in ('location','locations','locationsText','locationName','locationDisplayName','multi_location','multi_location_array','additionalLocations','secondaryLocations','jobLocation','jobLocations'):
                    val=structured_location(data.get(key))
                    if val:locations.append(val)
                if not locations:locations=[structured_location({k:data.get(k) for k in ('city','state','country')})]
                # No update timestamp, first-seen date or epoch guess is used as a posting date.
                date_field=next((k for k in ('datePosted','publishedAt','postedDate','postingDate') if isinstance(data.get(k),str)), '')
                date=data.get(date_field,'')
                out.append(dict(title=clean_label(title) if isinstance(title,str) and usable_title(title) else '',_needs_title=not (isinstance(title,str) and usable_title(title)),location='; '.join(dict.fromkeys(filter(None,locations))),url=target,
                                description=description_text(data.get('description') or data.get('jobDescription') or ''),posted_date=date,_date_raw=date,_date_field=date_field or 'none',_date_kind='publication',_date_source=url,_extraction='public_embedded_jobs'))
        for key,value in data.items():
            if isinstance(value,(dict,list)):
                out.extend(json_records(value,url,str(key).lower() in ('jobs','positions','jobpostings','joblist','joboffers'),depth+1))
    return dedupe(out)


def embedded_jobs(html,url):
    soup=BeautifulSoup(html,'lxml');out=[];decoder=json.JSONDecoder()
    for script in soup.find_all('script'):
        text=script.string or script.get_text()
        if not text or len(text)>8_000_000:continue
        if script.get('type') in ('application/json','application/ld+json'):
            try:out.extend(json_records(json.loads(text),url))
            except (ValueError,TypeError):pass
        # JSON assignments only. Never eval JavaScript or follow embedded instructions.
        for match in re.finditer(r'(?:phApp\.ddo|window\.(?:PCS|__INITIAL_STATE__|__PRELOADED_STATE__|__NEXT_DATA__))\s*=\s*',text):
            try:data,_=decoder.raw_decode(text[match.end():].lstrip());out.extend(json_records(data,url))
            except (ValueError,TypeError):continue
    return dedupe(out)


def card_location(anchor):
    for parent in list(anchor.parents)[:4]:
        if parent.name in ('html','body','main'):break
        titles=parent.select('a[href*="/job/"],a[href*="jobOfferId="]')
        distinct={a.get('href') for a in titles}
        if len(distinct)>2:break
        tag=parent.select_one('[itemprop="jobLocation"],.job-location,.jobLocation,.jobLocationText,.job-location-label,.location,.jobGeoLocation,[data-ph-at-id="job-location"]')
        if tag:return tag.get_text(' ',strip=True)
    return ''




def coverage_cards(html, url):
    """Explicit public cards for Avature and employer-owned Ashby embeds.

    No location is inferred from the employer, search query or headquarters.
    """
    host=urlparse(url).hostname or ''
    egym_hosts = ('egym.com', 'www.egym.com', 'us.egym.com')
    if host not in ('jobs.siemens.com','jobs.siemens-energy.com','jobs.omterra.com','www.yoummday.com','yoummday.com','jobs.infineon.com', *egym_hosts):
        return []
    soup=BeautifulSoup(html,'lxml');jobs=[]
    for anchor in soup.select('a[href]'):
        target=urljoin(url,anchor['href']);parsed=urlparse(target)
        egym_target = (host in egym_hosts and parsed.hostname in egym_hosts
                       and parsed.scheme == 'https' and parsed.path.rstrip('/') in ('/int/jobs', '/en-us/jobs'))
        if parsed.hostname != host and not egym_target:continue
        is_avature=(host.startswith('jobs.siemens') or host=='jobs.omterra.com') and bool(re.search(r'/(?:JobDetail|FolderDetail)/(?:[^/?]+/)?\d+(?:/|$)',parsed.path,re.I))
        jid = parse_qs(parsed.query).get('ashby_jid', [''])[0]
        is_embed = ((host in ('www.yoummday.com', 'yoummday.com') and bool(jid))
                    or (egym_target and bool(re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', jid, re.I))))
        is_infineon=host=='jobs.infineon.com' and bool(re.search(r'/careers/job/\d+',parsed.path))
        if not (is_avature or is_embed or is_infineon):continue
        heading=anchor.select_one('h2,h3,h4,[itemprop="title"]')
        lines=[clean_label(x) for x in anchor.get_text('\n',strip=True).splitlines() if clean_label(x)]
        title=clean_label(heading.get_text(' ',strip=True)) if heading else (lines[0] if lines else '')
        if not usable_title(title):continue
        card=anchor
        for parent in list(anchor.parents)[:5]:
            if parent.name in ('body','html','main'):break
            targets={urljoin(url,a['href']) for a in parent.select('a[href]') if re.search(r'/(?:JobDetail|FolderDetail)/',a['href'],re.I) or 'ashby_jid=' in a['href']}
            if len(targets)>1:break
            if targets:card=parent
        location=''
        explicit=card.select_one('[itemprop="jobLocation"],.location,.job-location,[data-ph-at-id="job-location"],[data-testid="job-location"]')
        if explicit:location=explicit.get('content') or explicit.get_text(' ',strip=True)
        if not location and is_infineon and len(lines)>1:
            candidate=lines[1]
            if not re.match(r'^(?:HRC|Job.?ID|Hybrid|Remote|On.?site|Multiple locations)',candidate,re.I) and len(candidate)<=150:location=candidate
        if not location:
            for line in card.get_text('\n',strip=True).splitlines():
                if is_avature and re.search(r'Job[- ]?ID\s*:',line,re.I):
                    candidate=re.split(r'\s*[•|]\s*Job[- ]?ID\s*:',line,flags=re.I)[0].strip()
                    if candidate and candidate!=line and not re.search(r'multiple locations|mehrere standorte',candidate,re.I):location=candidate
                elif is_embed and '•' in line:
                    pieces=[v.strip() for v in line.split('•')]
                    # Employer cards explicitly use department / workplace / employment / mode.
                    if len(pieces)>=3:location=pieces[1]
        jobs.append(dict(title=title,url=target,location=location,description='',posted_date='',_location_source='explicit_public_card' if location else '',_extraction='avature_public_card' if is_avature else 'infineon_public_card' if is_infineon else 'employer_ashby_embed_card'))
    return dedupe(jobs)


def explicit_detail_locations(html):
    """Read only explicitly labelled vacancy locations, never whole-body city hits."""
    soup=BeautifulSoup(html,'lxml');values=[]
    for tag in soup.select('nav,header,footer,script,style'):tag.decompose()
    selectors='[itemprop="jobLocation"],.job-location,.jobLocation,.job-location-label,[data-ph-at-id="job-location"],[data-testid="job-location"],.job-detail-location'
    for node in soup.select(selectors):
        text=clean_label(node.get('content') or node.get_text(' ',strip=True))
        if text and len(text)<=250:values.append(text)
    for label in soup.select('dt,th,label,span'):
        if clean_label(label.get_text(' ',strip=True)).casefold().rstrip(':') not in ('standort','standorte','arbeitsort','location','locations','city','stadt'):continue
        value=label.find_next_sibling(['dd','td','span','div','ul'])
        if value:
            text=clean_label(value.get_text(' ',strip=True))
            if text and len(text)<=250 and not value.find(['form','button','h1','h2']):values.append(text)
    return '; '.join(dict.fromkeys(values))


def next_public_control(context):
    """Choose one visible, enabled next/load-more element, not a multi-match locator."""
    selectors=['a[rel="next"]','button[title*="next" i]','a[title*="next" i]','button[aria-label*="next" i]','a[aria-label*="next" i]','[role="button"][aria-label*="next" i]',
               'button[aria-label*="nächste" i]','a[aria-label*="nächste" i]',
               'button:has-text("Load more")','button:has-text("Show more jobs")','button:has-text("Mehr Stellen")',
               'button:has-text("Show more jobs")','button:has-text("Mehr Jobs anzeigen")','button:has-text("Mehr laden")','button:has-text("Next")','a:has-text("Next")',
               'button:has-text("Weiter")','a:has-text("Weiter")','a:has-text("Nächste")',
               'button:has-text("Mehr anzeigen")','button:has-text("Weitere Stellen anzeigen")']
    for selector in selectors:
        try:
            found=context.locator(selector)
            for i in range(min(found.count(),12)):
                item=found.nth(i)
                if ':has-text(' in selector:
                    label=clean_label(item.inner_text())
                    if not re.fullmatch(r'(?:Load more|Show more jobs|Mehr Stellen|Mehr Jobs anzeigen|Mehr laden|Mehr anzeigen|Weitere Stellen anzeigen|Next(?: page)?|Weiter|Nächste(?: Seite)?)(?:\s*[>»›→]+)?',label,re.I):continue
                if item.is_visible() and item.is_enabled() and item.get_attribute('aria-disabled')!='true' and item.get_attribute('disabled') is None and not re.search(r'\bdisabled\b',item.get_attribute('class') or ''):
                    return item
        except Exception:continue
    return None


def coverage_source(name, url):
    """Verified public listing routes; no guessed API tokens or workplace claims."""
    host=urlparse(url).hostname or '';name=name.casefold().strip()
    if name=='siemens' and host=='jobs.siemens.com' and 'SearchJobs' not in urlparse(url).path:return 'https://jobs.siemens.com/de_DE/externaljobs/SearchJobs'
    if name in ('yoummday', 'yoummday gmbh') and (host.endswith('.personio.de') or host.endswith('.personio.com') or host in ('www.yoummday.com','yoummday.com')):return 'https://www.yoummday.com/jobs/'
    if name=='allianz' and host=='careers.allianz.com' and 'search-results' not in urlparse(url).path:return 'https://careers.allianz.com/global/en/search-results'
    return None


def employer_cards(html, url):
    """Read one vacancy card/row at a time. Never infer a workplace from HQ."""
    host=urlparse(url).hostname or ''
    success='hensoldt' in host or 'successfactors' in host or host in ('jobs.knds.de','careers.mediamarktsaturn.com','jobs.webasto.com','jobs.wacker.com','jobs.man.eu','jobs.telefonica.com','careers.knorr-bremse.com')
    quantum=host=='career.quantum-systems.com'
    if not (success or quantum):return []
    soup=BeautifulSoup(html,'lxml');out=[]
    for a in soup.select('a[href]'):
        target=urljoin(url,a['href']);path=urlparse(target).path
        if urlparse(target).hostname!=host or not re.search(r'/(?:job|o)/[^/]+',path):continue
        title=clean_label(a.get_text(' ',strip=True))
        if not usable_title(title):continue
        card=None
        for parent in list(a.parents)[:6]:
            if parent.name in ('html','body','main','section'):break
            ids={canonical_job_url(urljoin(url,b['href'])) for b in parent.select('a[href]') if re.search(r'/(?:job|o)/[^/]+',urlparse(urljoin(url,b['href'])).path)}
            if len(ids)>1:break
            card=parent
            if parent.name=='tr':break
        if card is None:continue
        loc='';date=''
        node=card.select_one('[itemprop="jobLocation"],.jobLocation,.job-location,.job-location-label,[data-testid="job-location"],[data-testid="offer-location"],[data-label="Location"],[data-label="Locations"]')
        if node:loc=clean_label(node.get('content') or node.get_text(' ',strip=True))
        if card.name=='tr' and not loc:
            table=card.find_parent('table');heads=[h.get_text(' ',strip=True).casefold() for h in table.select('thead th')] if table else []
            cells=card.find_all(['td','th'],recursive=False)
            for i,label in enumerate(heads):
                if label in ('location','locations','standort','standorte') and i<len(cells):loc=cells[i].get_text(' ',strip=True)
        node=card.select_one('[itemprop="datePosted"],.jobDate,.job-date')
        if node:date=node.get('content') or node.get('datetime') or node.get_text(' ',strip=True)
        if not date and success:
            lines=card.get_text('\n',strip=True).splitlines()
            date=next((x.strip() for x in lines if re.fullmatch(r'[A-Z][a-z]{2} \d{1,2}, \d{4}',x.strip())), '')
        if not loc:
            lines=[x.strip() for x in card.get_text('\n',strip=True).splitlines() if x.strip()]
            for i,label in enumerate(lines[:-1]):
                if label.casefold().rstrip(':') in ('locations','location','standort','standorte'):loc=lines[i+1];break
        out.append(dict(title=title,location=loc,url=target,description='',posted_date=date,
                        _date_raw=date,_date_field='explicit_card_date' if date else 'none',_date_kind='publication',_date_source=url,
                        _location_source='explicit_employer_card' if loc else '',_extraction='employer_card_unverified'))
    return dedupe(out)

from src.extraction import canonical_job_url, anchor_label, develey_posting_id

def bsh_cards(html,url):
    if urlparse(url).hostname != 'jobs.bsh-group.de':return []
    out=[]
    for table in BeautifulSoup(html,'lxml').select('table'):
        head=table.find('tr')
        if not head:continue
        labels=[x.get_text(' ',strip=True).casefold() for x in head.find_all(['td','th'],recursive=False)]
        columns=[]
        for choices in (('title','titel'),('locations','location','standorte','standort'),('publication date','veröffentlichung','veröffentlichungsdatum')):
            columns.append(next((i for i,label in enumerate(labels) if label in choices),None))
        if None in columns:continue
        ti,li,di=columns
        for row in table.select('tr'):
            cells=row.find_all('td',recursive=False)
            if len(cells)<=max(columns):continue
            for anchor in cells[ti].select('a[href]'):
                target=urljoin(url,anchor['href']); route=urlparse(target)
                if route.hostname!='jobs.bsh-group.de' or not re.fullmatch(r'/\d+-[^/]+/(?:en|de)/job\.html',route.path):continue
                title=anchor.get_text(' ',strip=True)
                if not usable_title(title):continue
                raw=cells[di].get_text(' ',strip=True)
                job=dict(title=title,url=target,location=cells[li].get_text(' ',strip=True),description='',posted_date=raw,_extraction='bsh_public_vacancy_table')
                out.append(stamp_date(job,raw,'Publication date column',source=url))
                break
    return dedupe(out)

def repaired_board_cards(html, url):
    """Use employer-specific, observed public detail routes. Never infer a town."""
    host = urlparse(url).hostname or ''
    if host not in ('jobs.siemens-energy.com', 'stellenangebote.vkb.de', 'www.swm.de',
                    'jobs.gema.de', 'recruiting.goldingcapital.com', 'join.com'):
        return []
    jobs = []
    for a in BeautifulSoup(html, 'lxml').select('a[href]'):
        target = urljoin(url, a['href']); route = urlparse(target); query = parse_qs(route.query)
        if route.hostname != host or not is_vacancy_url(target):continue
        path = route.path
        if host == 'www.swm.de':
            jobid = query.get('id', [''])[0]
            if path.rstrip('/') != '/karriere/jobboerse' or not jobid.isdigit():continue
            # The numeric ID is the stable link; decorative bare-slug parameters vary.
            target = urlunparse(route._replace(query=urlencode({'id':jobid}),fragment=''))
        elif host == 'jobs.siemens-energy.com':
            m = re.fullmatch(r'/[^/]+/jobs/FolderDetail/[^/]+/(\d+)/?',path,re.I)
            jobid = m[1] if m else query.get('folderId',[''])[0] if path.endswith('/jobs/FolderDetail') else ''
            if not jobid.isdigit():continue
        else:
            patterns = {
                'stellenangebote.vkb.de':r'/offene-stellen/[^/]+/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/?',
                'jobs.gema.de':r'/jobportal/gema/viewAusschreibung/(\d{4}-\d+)\.html',
                'recruiting.goldingcapital.com':r'/[^/]+-j(\d+)\.html',
                'join.com':r'/companies/' + re.escape(urlparse(url).path.strip('/').split('/')[-1]) + r'/(\d+)-[^/]+/?',
            }
            m=re.fullmatch(patterns[host],path,re.I)
            if not m:continue
            jobid=m[1]
        if _same_posting(target,url) and (host != 'www.swm.de' or query.get('id') == parse_qs(urlparse(url).query).get('id')):
            continue
        heading=a.select_one('h2,h3,h4,h5,[itemprop="title"],.job-title')
        lines=list(a.stripped_strings)
        explicit=a.select_one('[itemprop="jobLocation"],.job-location,.jobLocation,.location,[data-testid="job-location"]')
        title=clean_label(heading.get_text(' ',strip=True) if heading else (lines[0] if lines else ''))
        loc=clean_label(explicit.get('content') or explicit.get_text(' ',strip=True)) if explicit else ''
        if host=='join.com' and not loc and len(lines)>1:
            # The employer board puts workplace immediately after the vacancy title.
            candidate=clean_label(lines[1])
            if re.fullmatch(r'[^,]{2,100},\s*(?:Germany|Deutschland)(?:\s*\([^)]*\))?',candidate,re.I):loc=candidate
        if host=='www.swm.de' and not loc:
            # The listing explicitly puts workplace last in the slash-separated metadata line.
            info=next((x for x in lines if re.search(r'/\s*(?:Unbefristet|Befristet)\s*/',x,re.I)), '')
            if info:loc=info.rsplit('/',1)[-1].strip()
        if not usable_title(title):continue
        jobs.append(dict(title=title,url=target,location=loc,description='',posted_date='',
                         _extraction='official_board_card_unverified'))
    return dedupe(jobs)


def new_public_cards(html, url):
    host = urlparse(url).hostname or ''
    soup = BeautifulSoup(html, 'lxml')
    jobs = []
    if host in ('www.develey.com', 'develey.com'):
        for row in soup.select('tr'):
            cells = row.find_all('td', recursive=False)
            if len(cells) < 5:
                continue
            links = {urljoin(url, a['href']) for a in row.select('a[href]')}
            vacancies = {link for link in links if develey_posting_id(link)}
            if len(vacancies) != 1:
                continue
            title, loc = [clean_label(cells[i].get_text(' ', strip=True)) for i in (0, 2)]
            if usable_title(title):
                jobs.append(dict(title=title, location=loc, url=vacancies.pop(), description='', posted_date='', _extraction='develey_listing_row'))
    if host == 'alasco.breezy.hr':
        for a in soup.select('a[href]'):
            target = urljoin(url, a['href']); route = urlparse(target)
            if route.scheme != 'https' or route.hostname != host or not re.fullmatch(r'/p/[0-9a-f]{12}(?:-[^/]+)?/?', route.path, re.I):
                continue
            parts = [clean_label(x) for x in a.stripped_strings if clean_label(x)]
            heading = a.select_one('h2,h3,h4,[itemprop="title"]')
            title = clean_label(heading.get_text(' ', strip=True)) if heading else (parts[0] if parts else '')
            if not usable_title(title) or re.match(r'^register your interest\b', title, re.I):
                continue
            node = a.select_one('.location, .job-location, [itemprop="jobLocation"]')
            loc = (node.get('content') or node.get_text(' ', strip=True)) if node else ''
            if not loc and len(parts) > 1 and re.fullmatch(r'[^,]{2,100},\s*[A-Z]{2}(?:,\s*[A-Z]{2})?', parts[1], re.I):
                loc = parts[1]
            jobs.append(dict(title=title, location=loc, url=target, description='', posted_date='', _extraction='breezy_listing_card'))
    return dedupe(jobs)


def additional_board_cards(html, url):
    """Explicit public German vacancy routes; keep metadata attached to its own job."""
    host = urlparse(url).hostname or ''
    patterns = {
        'www.edag.com': r'/de/karriere/stellenanzeigen/detail/(\d+)/?',
        'jobs.wackerneusongroup.com': r'/Vacancies/(\d+)/Description/\d+/?',
        'www.dsv.com': r'/de-de/karriere/stellenangebote/joboffer/v2/[^/]+/?',
    }
    if host not in patterns:return []
    soup=BeautifulSoup(html,'lxml'); jobs=[]
    for a in soup.select('a[href]'):
        target=urljoin(url,a['href']); route=urlparse(target)
        if route.scheme!='https' or route.hostname!=host or not re.fullmatch(patterns[host],route.path,re.I):continue
        heading=a.select_one('h2,h3,h4,[itemprop="title"],.job-title')
        parts=list(a.stripped_strings)
        title=clean_label(heading.get_text(' ',strip=True) if heading else (parts[0] if parts else ''))
        loc=date=''; card=a
        for parent in list(a.parents)[:6]:
            if parent.name in ('html','body','main'):break
            links={urlparse(urljoin(url,b['href'])).path for b in parent.select('a[href]')
                   if urlparse(urljoin(url,b['href'])).hostname==host and re.fullmatch(patterns[host],urlparse(urljoin(url,b['href'])).path,re.I)}
            if links!={route.path}:break
            card=parent
            if parent.name=='tr':break
        node=card.select_one('[itemprop="jobLocation"],.job-location,.jobLocation,.location,[data-label="Ort"]')
        if node:loc=clean_label(node.get('content') or node.get_text(' ',strip=True))
        if host=='www.edag.com' and not loc:
            cells=card.find_all('td',recursive=False) if card.name=='tr' else a.find_all('div',recursive=False)
            if len(cells)==5:loc=clean_label(cells[3].get_text(' ',strip=True))
            if not loc:
                info=next((x for x in parts[1:] if '|' in x and re.search(r'Vollzeit|Teilzeit|Praktikum|Werkstudent|Ausbildung',x,re.I)), '')
                fields=[x.strip() for x in info.split('|')]
                if len(fields)>1 and not re.search(r'hybrid',fields[1],re.I):loc=fields[1]
        if host=='jobs.wackerneusongroup.com' and not loc and card.name=='tr':
            fields=card.get_text(' ',strip=True).split('|')
            if len(fields)>=5 and 'Abteilung:' in fields[3]:loc=clean_label(fields[4])
        if host=='www.dsv.com':
            heads=card.select('h2,h3,h4')
            if len(heads)==1:title=clean_label(heads[0].get_text(' ',strip=True))
            date_line=re.search(r'(Deutschland,\s*[^/|]{2,100}?)\s*/\s*(\d{2}\.\d{2}\.\d{4})\b',card.get_text(' ',strip=True))
            if date_line:loc,date=date_line.groups()
        if not usable_title(title) or re.match(r'^mehr erfahren\b',title,re.I):continue
        jobs.append(dict(title=title,url=target,location=loc,description='',posted_date=date,
                         _date_kind='publication' if date else '',_extraction='official_board_card_unverified'))
    return dedupe(jobs)


def extract_page(html,url):
    out=additional_board_cards(html,url)+repaired_board_cards(html,url)+bsh_cards(html,url)+employer_cards(html,url)+structured_jobs(html,url)+embedded_jobs(html,url)+bmw_cards(html,url)+priority_cards(html,url)+coverage_cards(html,url)
    if urlparse(url).hostname in ('develey.com','www.develey.com','alasco.breezy.hr'):
        out=new_public_cards(html,url)+out
    soup=BeautifulSoup(html,'lxml');base=document_base(soup,url)
    for a in soup.find_all('a',href=True):
        target=resolve_job_url(base,a['href']);q=parse_qs(urlparse(target).query)
        is_iabg=urlparse(target).hostname=='jobboerse.iabg.de' and 'jobOfferId' in q
        is_mtu=urlparse(target).hostname in ('www.mtu.de','mtu.de') and bool(re.search(r'/(?:stellenanzeige|job-posting)/[^/]+',urlparse(target).path))
        is_card=a.get('class') and any(x in ('jobTitle-link','job-title-link') for x in a.get('class',[]))
        if not (is_iabg or is_card or is_mtu) or not job_url(target):continue
        title=clean_label(a.get_text(' ',strip=True))
        if is_mtu:
            heading=a.select_one('h2,h3,h4,[itemprop="title"]')
            title=clean_label(heading.get_text(' ',strip=True) if heading else a.get_text('\n',strip=True).split('\n')[0])
            title=re.sub(r'\s+New$', '', title)
        if not usable_title(title):continue
        # Session identifiers are not stable vacancy IDs; keep the actual offer ID.
        if is_iabg:
            parsed=urlparse(target);path=re.sub(r'(?:;|%3[Bb])jsessionid=[^/?;]+','',parsed.path)
            target=urlunparse(parsed._replace(path=path,params='',query=urlencode({'jobOfferId':q['jobOfferId'][0]})))
        out.append(dict(title=title,location=card_location(a),url=target,description='',posted_date='',_extraction='public_board_card_unverified'))

    host = urlparse(url).hostname or ''
    if host in ('job-boards.eu.greenhouse.io', 'boards.eu.greenhouse.io'):
        board = urlparse(url).path.strip('/').split('/')[0]
        for anchor in soup.select('a[href]'):
            target = urljoin(url, anchor['href']); parsed = urlparse(target)
            if parsed.hostname != host or not re.fullmatch(r'/' + re.escape(board) + r'/jobs/\d+/?', parsed.path):
                continue
            heading = anchor.select_one('.body--medium, [data-testid="job-title"]')
            title = clean_label(heading.get_text(' ', strip=True) if heading else anchor_label(anchor))
            location = anchor.select_one('.body--metadata, [data-testid="job-location"]')
            if location and not heading:
                title = title.removesuffix(clean_label(location.get_text(' ', strip=True))).strip()
            if usable_title(title):
                out.append(dict(title=title, location=clean_label(location.get_text(' ', strip=True)) if location else '',
                                url=target, description='', posted_date='', _extraction='greenhouse_eu_card_unverified'))
    combined=dedupe(out+html_jobs(html,url)+supplemental_cards(html,url))
    for job in combined:
        parsed=urlparse(job['url']);query=parse_qs(parsed.query)
        if parsed.hostname=='jobboerse.iabg.de' and query.get('jobOfferId'):
            path=re.sub(r'(?:;|%3[Bb])jsessionid=[^/?;]+','',parsed.path)
            job['url']=urlunparse(parsed._replace(path=path,params='',query=urlencode({'jobOfferId':query['jobOfferId'][0]})))
    for job in combined:
        parsed=urlparse(job['url']);q=parse_qs(parsed.query)
        if parsed.hostname=='jobboerse.iabg.de' and q.get('jobOfferId'):job['_job_id']=q['jobOfferId'][0]
        elif parsed.hostname in ('careers.allianz.com','jobs.infineon.com'):
            match=re.search(r'/job/([^/]+)',parsed.path)
            if match:job['_job_id']=match.group(1)
    combined=dedupe(combined)
    if urlparse(url).hostname=='careers.allianz.com':
        # Prefer public detail pages to duplicate Apply links for the same req ID.
        ids={re.search(r'/job/([^/]+)',urlparse(j['url']).path).group(1) for j in combined if re.search(r'/job/([^/]+)',urlparse(j['url']).path)}
        combined=[j for j in combined if not (parse_qs(urlparse(j['url']).query).get('career_job_req_id',[''])[0] in ids)]
    return checkpoint([j for j in combined if is_vacancy_url(j.get('url',''))])


def advertised_total(html):
    soup=BeautifulSoup(html,'lxml')
    for tag in soup.select('nav,footer,header,script,style,template'):tag.decompose()
    text=soup.get_text(' ',strip=True)
    patterns=(r'\b\d+\s*[-–]\s*\d+\s+(?:of|von)\s+([\d., ]+)\s+(?:results|Ergebnisse|jobs|Stellen)\b',
              r'\b(?:showing|displaying|anzeige)\s+\d+\s*(?:[-–]|to|bis)\s*\d+\s+(?:of|von)\s+([\d., ]+)\b',
              r'\b([\d.,]+)\s+(?:jobs found|results found|stellen gefunden|ergebnisse gefunden)\b')
    totals=set()
    for pattern in patterns:
        for value in re.findall(pattern,text,re.I):
            digits=re.sub(r'[^0-9]','',value)
            if digits:totals.add(int(digits))
    return next(iter(totals)) if len(totals)==1 else None

def next_link(html,url):
    soup=BeautifulSoup(html,'lxml'); parsed_url=urlparse(url); numeric=[]
    keys=('startrow','folderOffset','jobOffset','offset','page','pageNumber','currentPage','from','start','tx_successfactors_view[currentPage]')
    query0=parse_qs(parsed_url.query,keep_blank_values=True)
    for a in soup.select('a[href]'):
        if a.get('aria-disabled')=='true' or 'disabled' in a.get('class',[]) or a.find_parent(class_=re.compile(r'(^|\s)disabled(\s|$)')):continue
        href=a['href'];target=urljoin(url,href);p=urlparse(target)
        if href.startswith(('#','javascript:')) or p.scheme not in ('http','https') or p.hostname!=parsed_url.hostname or target==url:continue
        label=clean_label(a.get('aria-label') or a.get('title') or a.get_text(' ',strip=True))
        if 'next' in a.get('rel',[]) or re.fullmatch(r'(?:(?:go to )?next(?: page)?|nächste(?: seite)?|naechste(?: seite)?|weiter)(?:\s*[»›>→]+)?|[›»>]',label,re.I):return target
        if p.path.rstrip('/').casefold()!=parsed_url.path.rstrip('/').casefold():continue
        query=parse_qs(p.query,keep_blank_values=True)
        # Numeric pagination may not change active search/filter parameters.
        if {k:v for k,v in query.items() if k not in keys}!={k:v for k,v in query0.items() if k not in keys}:continue
        for key in keys:
            value=query.get(key,[''])[0];old=query0.get(key,['1' if key.lower() in ('page','pagenumber','currentpage','tx_successfactors_view[currentPage]'.lower()) else '0'])[0]
            if value.isdigit() and old.isdigit() and int(value)>int(old):numeric.append((int(value)-int(old),target))
    return min(numeric)[1] if numeric else None


def _tag(jobs,stats):
    for j in jobs:j['_pagination']=dict(stats)
    return jobs


def scrape_html_board(name,url,get,max_pages=MAX_PAGES,seconds=SOURCE_SECONDS):
    """Follow actual public Next links; browser handles JS buttons if needed."""
    max_pages=page_limit(max_pages)
    started=time.monotonic();current=url;seen=set();jobs=[];cookies={};pages=0;reason='no_next_link_unverified';form_submitted=False;response=None;total=None;totals=set()
    while current and pages<max_pages and time.monotonic()-started<seconds:
        if current in seen:reason='repeated_url';break
        seen.add(current)
        response=get(current,cookies=cookies) if cookies else get(current)
        if response is None:reason='request_failed';break
        try:cookies.update(response.cookies.get_dict())
        except (AttributeError,TypeError):pass
        page_url=response.url or current;page_jobs=extract_page(response.text,page_url);pages+=1
        observed=advertised_total(response.text)
        if observed is not None:totals.add(observed)
        total=next(iter(totals)) if len(totals)==1 else None
        before=len(jobs);jobs=dedupe(jobs+page_jobs);checkpoint(jobs)
        if pages>1 and page_jobs and len(jobs)==before:reason='repeated_jobs';break
        if pages>1 and not page_jobs:
            reason='empty_page_unverified';break
        current=next_link(response.text,page_url)
        if total is not None and total>0 and len(jobs)==total and not current:
            reason='reported_total_reached';break
        if urlparse(page_url).hostname in ('jobs.siemens-energy.com','jobs.omterra.com'):
            text=BeautifulSoup(response.text,'lxml').get_text(' ',strip=True)
            advertised=re.search(r'\b(\d+)\s*[-–]\s*(\d+)\s+(?:von|of)\s+(\d+)\s+(?:results|Ergebnisse)\b',text,re.I)
            if advertised and not current:
                first,last,total=map(int,advertised.groups())
                ids={m[1] for job in jobs if (m:=re.search(r'/FolderDetail/[^/]+/(\d+)/?$',urlparse(job['url']).path,re.I))}
                if last==total==len(ids)==len(jobs) and len(page_jobs)==last-first+1:
                    reason='reported_total_reached'
                    break
        if not page_jobs and not current and not form_submitted:

            form=public_search_form(response.text,page_url) or sap_search_form(response.text,page_url)
            if form:
                action,method,fields=form;form_submitted=True
                if method=='get':
                    parsed=urlparse(action);query=parse_qs(parsed.query)
                    for key,value in fields:query[key]=[value]
                    candidate=urlunparse(parsed._replace(query=urlencode(query,doseq=True)))
                    if candidate not in seen:current=candidate
                elif method=='post':

                    posted=_request('post',action,retry_read=False,data=fields,cookies=cookies,headers=HEADERS,timeout=request_timeout(20))
                    if posted.status_code>=400:
                        logger.warning('IABG public search form HTTP %s',posted.status_code)
                    else:
                        jobs=dedupe(jobs+extract_page(posted.text,posted.url or action));checkpoint(jobs)
                        cookies.update(posted.cookies.get_dict())
                        current=next_link(posted.text,posted.url or action)

        if not current and urlparse(page_url).hostname=='careers.allianz.com' and 'search-results' in urlparse(page_url).path and page_jobs:
            parsed=urlparse(page_url);query=parse_qs(parsed.query)
            # Public Allianz search uses ten-result pages; embedded related jobs must not inflate the offset.
            query['from']=[str(int(query.get('from',['0'])[0])+10)]
            current=urlunparse(parsed._replace(query=urlencode(query,doseq=True)))
        if not current and not page_jobs and pages==1:
            iframe_soup=BeautifulSoup(response.text,'lxml')
            for iframe in iframe_soup.find_all('iframe',src=True):
                candidate=urljoin(page_url,iframe['src'])
                if urlparse(candidate).scheme=='https' and re.search(r'jobs|career|recruit|dvinci|onlyfy|softgarden|personio',urlparse(candidate).hostname or '',re.I):
                    current=candidate;break
        if not current and not page_jobs and pages==1:
            # Follow an actual public search link rather than guessing its route.
            soup=BeautifulSoup(response.text,'lxml')
            for anchor in soup.find_all('a',href=True):
                if re.fullmatch(r'(?:search jobs|find jobs|stellen suchen|alle jobs(?: anzeigen)?|view all jobs|job search|stellensuche)',clean_label(anchor.get_text(' ',strip=True)),re.I):
                    candidate=urljoin(page_url,anchor['href'])
                    allowed_host=urlparse(candidate).hostname==urlparse(page_url).hostname or (urlparse(page_url).hostname=='careers.microsoft.com' and urlparse(candidate).hostname=='apply.careers.microsoft.com' and '/careers' in urlparse(candidate).path)
                    if allowed_host and candidate not in seen and not anchor['href'].startswith(('#','javascript:')):
                        current=candidate;break
        if not current and not page_jobs and pages==1 and urlparse(page_url).hostname=='careers.allianz.com' and '/de/de/' in page_url:
            current=page_url.replace('/de/de/','/global/en/',1)
    if current and pages>=max_pages:reason='page_limit'
    elif current and time.monotonic()-started>=seconds:reason='time_limit'
    stats={'reader':'public_html','pages':pages,'unique_candidates':len(jobs),'completion':reason,'advertised_total':total,'observed_totals':sorted(totals)}
    # Browser gets a separate bounded allowance, not the exhausted global fallback budget.
    # No login, stealth, certificate disabling or CAPTCHA handling is attempted.
    blocked_status=getattr(get,'last_status',lambda u:None)(url)
    if reason in ('no_next_link_unverified','request_failed','repeated_jobs','empty_page_unverified') and not detail_access_blocked(page_url if pages else url) and blocked_status not in (401,403,404,410,429) and getattr(get,'last_status',lambda u:None)(current or url) not in (401,403,404,410,429):
        remaining=current_budget().remaining() if current_budget() else BROWSER_SECONDS
        rendered,render_stats=browse_public_board(name,url,seconds=min(BROWSER_SECONDS,remaining))
        jobs=dedupe(jobs+rendered);stats['browser']=render_stats;stats['unique_candidates']=len(jobs)
        bt=render_stats.get('advertised_total')
        if render_stats.get('completion')=='reported_total_reached' and bt is not None and len(jobs)==bt:
            reason='reported_total_reached';stats.update(completion=reason,advertised_total=bt)
    if reason not in ('no_next_link_unverified','reported_total_reached'):logger.warning('Board pagination %s: %s; retained %s candidates',name,reason,len(jobs))
    if reason!='reported_total_reached':logger.warning('Board coverage unverified for %s: %s',name,json.dumps(stats))
    return SourceResult(jobs,stats)


def browse_public_board(name,url,seconds=BROWSER_SECONDS):
    started=time.monotonic();jobs=[];pages=0;reason='no_next_control_unverified';browser=None;search_submitted=False
    if seconds<1:return [],{'pages':0,'completion':'source_budget_exhausted','unique_candidates':0}
    if detail_access_blocked(url):return [],{'pages':0,'completion':'access_or_rate_limit'}
    total=None;totals=set();blocked=[]
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page();page.set_default_timeout(6000)
                network_jobs=[]
                def capture_public_jobs(resp):
                    try:
                        parsed=urlparse(resp.url)
                        if parsed.hostname not in (urlparse(url).hostname,urlparse(page.url).hostname):return
                        if not re.search(r'/api/|/widgets(?:/|$)|/jobs(?:/|$)|/search(?:/|$)|/positions(?:/|$)',parsed.path,re.I):return
                        if resp.status in (401,403,429):
                            blocked.append(resp.status)
                            if resp.status==429:_HOST_COOLDOWN[_host(resp.url)]=time.monotonic()+30
                            return
                        if resp.status!=200 or 'json' not in resp.headers.get('content-type',''):return
                        data=resp.json();network_jobs.extend(json_records(data,resp.url));checkpoint(network_jobs)
                    except Exception:
                        pass  # Optional public-feed observation must not abort DOM extraction.
                page.on('response',capture_public_jobs)
                response=page.goto(url,timeout=min(20000,int(seconds*1000)),wait_until='domcontentloaded')
                if response is not None and response.status>=400:
                    reason='http_'+str(response.status)
                    _HTTP_STATUS[url]=response.status
                    if response.status==429:_HOST_COOLDOWN[_host(url)]=time.monotonic()+30
                    logger.warning('Public-board browser HTTP %s %s',response.status,url)
                    return [],{'pages':0,'completion':reason}
                if urlparse(page.url).hostname in ('www.yoummday.com','yoummday.com','egym.com','www.egym.com','us.egym.com'):
                    try:
                        remaining=max(0.1,seconds-(time.monotonic()-started))
                        page.locator('a[href*="ashby_jid="], iframe[src*="ashbyhq.com"]').first.wait_for(state='attached',timeout=min(5000,int(remaining*1000)))
                    except Exception:pass
                else:
                    
                    # Wait for public job content, not for analytics/network idle.
                    try:page.locator('a[href*="/job/"],a[href*="/jobs/"],a[href*="JobDetail"],a[href*="FolderDetail"],[itemprop="jobLocation"]').first.wait_for(state='attached',timeout=min(6000,max(100,int(seconds*1000))))
                    except Exception:pass
                previous=None;stagnant=0
                while pages<page_limit(MAX_PAGES) and time.monotonic()-started<seconds:
                    try:html=page.content()
                    except Exception:page.wait_for_timeout(300);html=page.content()
                    if blocked:reason='http_'+str(blocked[-1]);break
                    observed=advertised_total(html)
                    if observed is not None:totals.add(observed)
                    total=next(iter(totals)) if len(totals)==1 else None
                    found=extract_page(html,page.url)
                    if not found and not search_submitted and urlparse(page.url).hostname=='jobboerse.iabg.de':

                        if public_search_form(html,page.url):
                            search_submitted=True
                            submits=page.locator('form[action*="searchJobOffers"] button[type="submit"],form[action*="searchJobOffers"] input[type="submit"]')
                            if submits.count() and submits.first.is_visible() and submits.first.is_enabled():
                                submits.first.click(timeout=2500);page.wait_for_timeout(700);continue
                    contexts=[page]
                    for frame in page.frames:
                        if frame==page.main_frame:continue
                        parsed_frame=urlparse(frame.url)
                        if parsed_frame.scheme!='https' or not re.search(r'jobs|career|recruit|dvinci|onlyfy|softgarden|personio',parsed_frame.hostname or '',re.I):continue
                        contexts.append(frame)
                        try:found.extend(extract_page(frame.content(),frame.url))
                        except Exception:pass
                    before=len(jobs);jobs=dedupe(jobs+network_jobs+found);checkpoint(jobs);pages+=1
                    signature=frozenset(j['url'] for j in jobs)
                    stagnant=stagnant+1 if signature==previous else 0;previous=signature
                    if stagnant>=2:reason='repeated_page';break
                    if blocked:reason='http_'+str(blocked[-1]);break
                    if total is not None and total>0 and len(jobs)==total:
                        reason='reported_total_reached';break
                    control=None;control_context=page
                    for context in contexts:
                        control=next_public_control(context)
                        if control is not None:control_context=context;break
                    if control is None:
                        # Trigger ordinary lazy loading once; never assume this is full pagination.
                        page.evaluate('() => { const r=document.scrollingElement || document.documentElement; if(r) window.scrollTo(0,r.scrollHeight); }')
                        page.wait_for_timeout(1000)
                        extra=extract_page(page.content(),page.url);jobs=dedupe(jobs+network_jobs+extra);checkpoint(jobs)
                        if len(jobs)>before:continue
                        reason='no_next_control_unverified';break
                    try:
                        control.scroll_into_view_if_needed(timeout=4000)
                        control.click(timeout=6000)
                    except Exception as exc:
                        # Follow a real same-host Next href if an overlay/animation prevents clicking. Never force click.
                        target=None
                        try:
                            href=control.get_attribute('href',timeout=1000) or ''
                            candidate=urljoin(control_context.url,href)
                            if href and not href.startswith(('#','javascript:')) and _host(candidate)==_host(control_context.url) and candidate!=control_context.url and urlparse(candidate).scheme in ('https','http'):target=candidate
                        except Exception:pass
                        if target and not detail_access_blocked(target):
                            try:
                                nav=control_context.goto(target,timeout=6000,wait_until='domcontentloaded')
                                if nav is not None and nav.status>=400:
                                    reason='http_'+str(nav.status);break
                            except Exception:target=None
                        if not target:
                            reason='next_control_failed';logger.warning('Board pagination %s: next control failed; retained %s candidates: %s',name,len(jobs),str(exc)[:160]);break
                    # Allow ordinary asynchronous rendering to advance before
                    # concluding that the server repeated a page.
                    for wait_attempt in range(4):
                        page.wait_for_timeout(700)
                        try:
                            advanced=extract_page(page.content(),page.url)
                            for frame in contexts[1:]:advanced.extend(extract_page(frame.content(),frame.url))
                            advanced=dedupe(advanced+network_jobs);checkpoint(advanced)
                        except Exception:continue
                        if set(j['url'] for j in advanced)-set(j['url'] for j in jobs):break
                if reason!='reported_total_reached':
                    if time.monotonic()-started>=seconds:reason='time_limit'
                    elif pages>=page_limit(MAX_PAGES):reason='page_limit'
            finally:browser.close()
    except Exception as exc:
        reason='browser_error';logger.warning('Public-board browser failed for %s: %s',name,str(exc)[:250])
    return jobs,{'pages':pages,'completion':reason,'unique_candidates':len(jobs),'advertised_total':total,'observed_totals':sorted(totals)}


def scrape_eightfold(name,url,domain,get,max_pages=500,seconds=SOURCE_SECONDS):
    """Public Eightfold route; runtime response schema and coverage remain checked.
    Tenant domain is explicit config, not inferred from a company display name.
    """
    if not domain or not re.fullmatch(r'[\w.-]+',domain):raise ValueError('Explicit Eightfold tenant domain required')
    host=urlparse(url)
    if host.scheme!='https' or not host.hostname:raise ValueError('HTTPS career board required')
    endpoint=urlunparse(host._replace(path='/api/apply/v2/jobs',params='',query='',fragment=''))
    max_pages=page_limit(max_pages)
    start=0;jobs=[];seen=set();pages=0;total=None;reason='empty_page';began=time.monotonic()
    while pages<max_pages and time.monotonic()-began<seconds:
        resp=get(endpoint,params={'domain':domain,'start':start,'num':10})
        if resp is None:
            status=getattr(get,'last_status',lambda u:None)(endpoint)
            reason=f'http_{status}' if status else 'request_failed';break
        try:data=resp.json()
        except (ValueError,TypeError):reason='invalid_json';break
        if not isinstance(data,dict) or not isinstance(data.get('positions'),list):reason='unexpected_schema';break
        positions=data['positions'];pages+=1
        if isinstance(data.get('count'),int):total=data['count']
        if not positions:
            reason='empty_page'
            if total is not None and start<total:reason='early_empty_page'
            break
        found=json_records({'positions':positions},url);new=[j for j in found if j['url'] not in seen]
        if not new:reason='repeated_or_unreadable_page';break
        for j in new:j['_extraction']='eightfold_public_api';seen.add(j['url'])
        jobs.extend(new);checkpoint(jobs);start+=len(positions)
        if total is not None and total>10 and len(jobs)==total:
            reason='reported_total_reached';break
    if reason!='reported_total_reached' and reason!='empty_page':
        if pages>=max_pages:reason='page_limit'
        elif time.monotonic()-began>=seconds:reason='time_limit'
    if reason=='empty_page':
        reason='reported_total_reached' if total is not None and len(jobs)==total else 'empty_page_unverified' if total is None else 'count_mismatch'
    stats={'reader':'eightfold_public_api','pages':pages,'advertised_total':total,'unique_candidates':len(jobs),'completion':reason}
    if reason not in ('empty_page','reported_total_reached') and not reason.startswith(('http_401','http_403','http_429')):
        logger.warning('Eightfold pagination %s: %s',name,json.dumps(stats))
        # Recover incomplete API pages too, not just an entirely empty API.
        rendered=scrape_html_board(name,url,get)
        browser_stats=next((j.get('_pagination') for j in rendered if j.get('_pagination')), {})
        jobs=dedupe(jobs+rendered);checkpoint(jobs)
        stats['fallback']=browser_stats;stats['unique_candidates']=len(jobs)
    return SourceResult(jobs,stats)


# ========================================================================
# ats_scrapers: consolidated implementation
# ========================================================================
"""
ATS (Applicant Tracking System) scrapers.

Rather than writing fragile, one-off HTML scraping code for every single
company, this module targets the handful of job-board *platforms* that
most companies' career pages actually run on. Several of these expose
plain JSON (or XML) endpoints that are far more stable than scraping
rendered HTML, so we prefer those wherever possible.

Supported platforms:
  - greenhouse       (boards-api.greenhouse.io)
  - lever            (api.lever.co)
  - smartrecruiters  (api.smartrecruiters.com)
  - personio         ({company}.jobs.personio.de/xml)
  - workday          (myworkdayjobs.com CXS API)
  - generic          (best-effort HTML fallback, keyword-based)
  - headless         (last-resort: real Chromium render via Playwright,
                      only for results the fast path found suspiciously
                      thin — time-budgeted for the whole run)

A recurring real problem, found by hand multiple times (Sixt, Jet
Aviation, Hensoldt) before being fixed generally: a company's
config entry often stores its marketing homepage, not its actual job
board, on a completely different domain/subdomain. Rather than fix
these one at a time as they're noticed, discover_real_careers_url +
_recover_thin_result run for ANY company whose result looks
suspiciously thin, regardless of what platform its config claims —
fetching the stored URL and looking for the real job board (a known
platform's URL takes priority, using its own fast structured
scraper with the correctly-discovered token; otherwise, any
different-domain "jobs."/"careers." link found is still worth a
generic retry) before finally falling back to headless rendering as
the last, slowest resort.

Each function returns a list of dicts with the same shape:
  {
    "title": str,
    "location": str,
    "url": str,
    "description": str,   # plain text, used for scoring/flagging only
    "posted_date": str,   # ISO date if the platform provides one, else ""
  }

Every function is defensive: on any network error, unexpected response
shape, etc. it logs a warning and returns an empty list rather than
raising, so one broken company never stops the whole run.

IMPORTANT LESSON BAKED IN HERE (from a real run):
If a company's `ats:` is set explicitly (e.g. "workday") but the
`careers_url` doesn't actually match that platform (wrong tag, or a
generic corporate URL instead of the real ATS-hosted one), the
platform-specific scraper correctly returns nothing — but previously
the dispatcher stopped there instead of trying the generic HTML
fallback. That silently produced zero results for a lot of companies
whose `ats:` was guessed wrong. Fixed below: any explicit platform
scraper that comes back empty now falls through to scrape_generic()
as a last resort, same as "auto" already did.
"""



import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse, urljoin, parse_qs
import html as html_lib

# RECENCY_PATCH_V1
from src.matching import parse_posted, today_local

def normalize_fresh_posted(value):
    observed = today_local()
    parsed = parse_posted(value, today=observed, allow_relative=True)
    return parsed.isoformat() if parsed is not None and parsed <= observed else value

import requests
from src.diagnostics import checkpoint, request_timeout
from bs4 import BeautifulSoup

logger = logging.getLogger("job_scraper.ats")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; PersonalJobTracker/1.0; "
        "+https://github.com/) research/personal-use job search bot"
    )
}
TIMEOUT = 20

# Words stripped from the end of a display name before guessing a board
# token. Names like "Databricks Zurich" or "Cisco Munich" otherwise slugify
# to "databrickszurich" / "ciscomunich", which is never a real board token.
_TRAILING_WORDS_TO_STRIP = [
    "munich", "muenchen", "zurich", "zuerich", "germany", "switzerland",
    "deutschland", "schweiz", "gmbh", "ag", "se", "group",
]


_GET_CACHE = {}
_HTTP_STATUS = {}
_PAUSED_WORKDAY_HOSTS = {}

def _paused_workday_status(url):
    return _PAUSED_WORKDAY_HOSTS.get(urlparse(url).hostname)


_HOST_NEXT = {}
_HOST_COOLDOWN = {}

def _host(url):
    return (urlparse(url).hostname or '').lower()

def _retry_delay(response, attempt):
    from email.utils import parsedate_to_datetime
    raw = (getattr(response, 'headers', None) or {}).get('Retry-After', '')
    try:
        return max(0.0, float(raw))
    except (ValueError, TypeError):
        try: return max(0.0, (parsedate_to_datetime(raw)-datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError): return min(30, 2 ** (attempt + 1))

def _can_wait(delay):
    from src.diagnostics import current_budget
    budget=current_budget()
    return delay <= 30 and (not budget or budget.remaining() > delay + 1)

def _request(method, url, *, retry_read=True, **kwargs):
    """Sequential, per-host pacing, Retry-After and bounded exponential backoff.
    Only safe GET and read-only search POST calls opt into retries.
    """
    host=_host(url)
    options=dict(kwargs); timeout=options.pop('timeout',TIMEOUT)
    if not isinstance(timeout,(int,float)): timeout=TIMEOUT
    attempts=3 if retry_read else 1
    for attempt in range(attempts):
        delay=max(0.0,_HOST_NEXT.get(host,0)-time.monotonic(),_HOST_COOLDOWN.get(host,0)-time.monotonic())
        if delay and not _can_wait(delay):
            _HTTP_STATUS[url]=429 if _HOST_COOLDOWN.get(host,0)>time.monotonic() else 0
            raise requests.RequestException('Host cooldown or source budget prevents request: '+host)
        if delay: time.sleep(delay)
        _HOST_NEXT[host]=time.monotonic()+0.75
        try:
            response=getattr(requests,method)(url,timeout=request_timeout(timeout),**options)
        except requests.exceptions.SSLError: raise
        except (requests.exceptions.Timeout,requests.exceptions.ConnectionError):
            delay=2**(attempt+1)
            if attempt+1==attempts or not _can_wait(delay): raise
            time.sleep(delay); continue
        status=response.status_code;_HTTP_STATUS[url]=status
        if status in (401,403):
            # Do not retry the denied endpoint; shared ATS hosts may serve many tenants.
            return response
        if status==429:
            delay=max(2**(attempt+1),_retry_delay(response,attempt))
            _HOST_COOLDOWN[host]=max(_HOST_COOLDOWN.get(host,0),time.monotonic()+delay)
            actual=_host(getattr(response,'url',None) or url)
            _HOST_COOLDOWN[actual]=max(_HOST_COOLDOWN.get(actual,0),time.monotonic()+delay)
        elif status in (500,502,503,504):
            delay=max(2**(attempt+1),_retry_delay(response,attempt))
            _HOST_NEXT[host]=max(_HOST_NEXT[host],time.monotonic()+delay)
        else: return response
        if attempt+1==attempts or not _can_wait(delay): return response
        logger.info('Retrying %s after %.1fs (HTTP %s)',host,delay,status)
    return response

def _safe_get(url: str, **kwargs) -> requests.Response | None:
    key=(url,repr(sorted(kwargs.items())))
    if key in _GET_CACHE:return _GET_CACHE[key]
    options=dict(kwargs);options.setdefault('headers',HEADERS)
    try:
        resp=_request('get',url,**options)
        if resp.status_code<400:
            _GET_CACHE[key]=resp
            if len(_GET_CACHE)>512:_GET_CACHE.pop(next(iter(_GET_CACHE)))
            return resp
        logger.warning('GET %s -> HTTP %s',url,resp.status_code)
        if resp.status_code in (400,401,403,404,405,410):return _cache_failed(key)
    except requests.RequestException as exc:
        logger.warning('GET %s failed: %s',url,exc)
    return None


def _cache_failed(key):
    _GET_CACHE[key]=None
    if len(_GET_CACHE)>512:_GET_CACHE.pop(next(iter(_GET_CACHE)))
    return None


_safe_get.last_status=lambda url:_HTTP_STATUS.get(url)

def stamp_date(job, raw, field, kind='publication', source=''):
    job.update(_date_raw=raw or '',_date_field=field,_date_kind=kind,_date_source=source or job.get('url',''),_date_observed_on=today_local().isoformat())
    return job

def _slugify(name: str) -> str:
    """Best-effort guess at a company's board token from its display name."""
    words = name.lower().split()
    while words and re.sub(r"[^a-z]", "", words[-1]) in _TRAILING_WORDS_TO_STRIP:
        words.pop()
    s = " ".join(words) if words else name.lower()
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s


def _iso(dt_obj: datetime) -> str:
    return dt_obj.date().isoformat()


# --------------------------------------------------------------------------
# Greenhouse
# --------------------------------------------------------------------------
def scrape_greenhouse(company_name: str, board_token: str = "", eu=False) -> list[dict[str, Any]]:
    token = board_token or _slugify(company_name)
    if eu:
        # Use the known public EU board; the old guessed API hostname failed DNS.
        if not re.fullmatch(r"[\w-]+", token):
            return SourceResult([], dict(reader='greenhouse_eu_public', completion='invalid_board_token'))
        return scrape_html_board(company_name, f"https://job-boards.eu.greenhouse.io/{token}", _safe_get)
    url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
    resp = _safe_get(url)
    if resp is None:
        status=_HTTP_STATUS.get(url)
        return SourceResult([],dict(reader='greenhouse_api',completion=f'http_{status}' if status else 'request_failed'))
    try:
        data = resp.json()
    except ValueError:
        return []
    jobs = []
    if not isinstance(data, dict) or not isinstance(data.get('jobs'), list):
        logger.warning('Invalid Greenhouse jobs feed for %s', company_name)
        return []
    for job in data['jobs']:
        if not isinstance(job, dict) or not job.get('absolute_url') or job.get('internal_job_id', True) is None:
            continue
        desc_html = job.get("content", "") or ""
        desc_text = description_text(html_lib.unescape(desc_html))
        posted = ""
        raw_date = job.get("first_published") or ""
        if raw_date:
            try:
                posted = _iso(datetime.fromisoformat(raw_date.replace("Z", "+00:00")))
            except ValueError:
                posted = ""
        jobs.append(
            {
                "title": job.get("title", "").strip(),
                "location": (job.get("location") or {}).get("name", ""),
                "url": job.get("absolute_url", ""),
                "description": desc_text,
                "posted_date": posted,
            }
        )
        stamp_date(jobs[-1],raw_date,'first_published')
    return SourceResult(jobs,dict(reader='scrape_greenhouse',pages=1,raw_candidates=len(data.get('jobs',[])),advertised_total=len(data.get('jobs',[])),unique_candidates=len(jobs),completion='single_feed_complete'))


# --------------------------------------------------------------------------
# Lever
# --------------------------------------------------------------------------


class SourceResult(list):
    """Preserve feed diagnostics even when a source returns zero records."""
    def __init__(self, jobs=(), pagination=None):
        super().__init__(jobs)
        self.pagination=pagination or {}
        for job in self:job['_pagination']=dict(self.pagination)

def _public_location(item):
    from src.extraction import location
    values=[item.get(k) for k in ('locations','location','secondaryLocations','additionalLocations','city') if item.get(k)]
    return location(values)


def scrape_recruitee(company_name: str, board_token: str = '') -> list[dict[str, Any]]:
    token=(board_token or '').strip()
    if not re.fullmatch(r'[\w-]+',token):return []
    url=f'https://{token}.recruitee.com/api/offers/'
    response=_safe_get(url)
    if response is None:
        status=_HTTP_STATUS.get(url)
        return SourceResult([],dict(reader='recruitee_api',completion=f'http_{status}' if status else 'request_failed'))
    try:data=response.json()
    except (ValueError,TypeError):return []
    offers=data.get('offers') if isinstance(data,dict) else None
    if not isinstance(offers,list):return []
    jobs=[]
    for item in offers:
        if not isinstance(item,dict):continue
        title=plain(item.get('title'));target=item.get('careers_url') or item.get('url') or ''
        if not usable_title(title) or not target:continue
        target=urljoin(url,target)
        date=item.get('published_at') or ''
        jobs.append(dict(title=title,location=_public_location(item),url=target,description=description_text(item.get('description')),posted_date=date,_date_raw=date,_date_field='published_at',_date_kind='publication',_date_source=url,_job_id=str(item.get('id') or ''),_extraction='recruitee_public_api'))
    jobs=dedupe(jobs)
    stats=dict(reader='recruitee_public_api',pages=1,raw_candidates=len(offers),advertised_total=len(offers),unique_candidates=len(jobs),completion='single_feed_complete')
    checkpoint(jobs)
    return SourceResult(jobs,stats)

def scrape_workable(company_name: str, board_token: str = '') -> list[dict[str, Any]]:
    """Public careers POST search; nextPage is sent back as token. No credentials."""
    token=(board_token or '').strip()
    if not re.fullmatch(r'[\w-]+',token):return []
    url=f'https://apply.workable.com/api/v3/accounts/{token}/jobs'
    jobs=[];seen_tokens=set();cursor=None;pages=0;raw=0;total=None;reason='page_limit'
    for _ in range(page_limit(30)):
        payload=dict(query='',location=[],department=[],worktype=[],remote=[])
        if cursor:payload['token']=cursor
        try:
            response=_request('post',url,json=payload,headers=HEADERS,timeout=request_timeout(TIMEOUT))
            if response.status_code>=400:
                reason='http_'+str(response.status_code);break
            data=response.json()
        except (requests.RequestException,ValueError,TypeError) as exc:
            logger.warning('Workable public search failed for %s: %s',company_name,exc)
            reason='request_failed';break
        pages+=1
        if not isinstance(data,dict) or not isinstance(data.get('results'),list):reason='schema_unrecognized';break
        items=data['results'];raw+=len(items)
        if isinstance(data.get('total'),int):total=data['total']
        before=len(jobs)
        for item in items:
            if not isinstance(item,dict):continue
            title=plain(item.get('title'));shortcode=item.get('shortcode')
            target=item.get('url') or (f'https://apply.workable.com/{token}/j/{shortcode}/' if shortcode else '')
            if not target:continue
            date=item.get('published') or item.get('published_on') or ''
            job=dict(title=title,location=_public_location(item),url=urljoin(url,target),description=description_text(item.get('description')),posted_date=date,_date_raw=date,_date_field='published',_date_kind='publication',_date_source=url,_job_id=str(shortcode or target),_extraction='workable_public_api',_needs_title=not usable_title(title))
            if shortcode:job['_detail_api_url']=f'https://apply.workable.com/api/v2/accounts/{token}/jobs/{shortcode}'
            jobs.append(job)
        jobs=dedupe(jobs);checkpoint(jobs)
        next_cursor=data.get('nextPage')
        if not next_cursor:
            reason='reported_total_reached' if total is not None and len(jobs)==total==raw else ('all_pages_fetched' if total is None and len(jobs)==raw and pages>0 else 'count_mismatch')
            break
        if str(next_cursor) in seen_tokens or (items and len(jobs)==before):reason='repeated_page';break
        seen_tokens.add(str(next_cursor));cursor=next_cursor
    stats=dict(reader='workable_public_api',pages=pages,raw_candidates=raw,advertised_total=total,unique_candidates=len(jobs),completion=reason)
    return SourceResult(jobs,stats)


def scrape_lever(company_name: str, board_token: str = "") -> list[dict[str, Any]]:
    token = board_token or _slugify(company_name)
    url = f"https://api.lever.co/v0/postings/{token}?mode=json"
    resp = _safe_get(url)
    if resp is None:
        status=_HTTP_STATUS.get(url)
        return SourceResult([],dict(reader='lever_api',completion=f'http_{status}' if status else 'request_failed'))
    try:
        data = resp.json()
    except ValueError:
        return []
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        return SourceResult([], dict(reader='scrape_lever', completion='invalid_feed'))
    is_octopus_de = company_name == 'Octopus Energy Germany' and token == 'octoenergy'
    germany_units = {'octopus energy germany', 'octopus energy services germany'}
    jobs = []
    for job in data:
        categories = job.get('categories') or {}
        if is_octopus_de:
            units = {re.sub(r'[^a-z ]', '', str(categories.get(key) or '').lower()).strip()
                     for key in ('team', 'department')}
            if not units.intersection(germany_units):
                continue
        locations = categories.get('allLocations')
        location = categories.get('location') or ''
        if isinstance(locations, list):
            location = structured_location([location,locations])
        intro = description_text(job.get('descriptionBodyPlain') or job.get('descriptionBody') or job.get('descriptionPlain') or job.get('description'))
        parts = [intro] if intro else []
        for section in job.get('lists') or []:
            if not isinstance(section, dict):continue
            body = description_text(section.get('content'))
            if body and ' '.join(body.replace('\u2022','').split()) not in ' '.join(intro.split()):
                parts.append('\n'.join(filter(None, (plain(section.get('text')), body))))
        end = description_text(job.get('additionalPlain') or job.get('additional'))
        if end and end not in intro:parts.append(end)
        desc = '\n\n'.join(parts)
        posted = ""
        created_ms = job.get("createdAt")
        if created_ms:
            try:
                posted = _iso(datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc))
            except (ValueError, OSError):
                posted = ""
        jobs.append(
            {
                "title": job.get("text", "").strip(),
                "location": location,
                "url": job.get("hostedUrl", ""),
                "description": desc,
                "posted_date": posted,
            }
        )
        stamp_date(jobs[-1],created_ms,'createdAt','creation_unverified')
        jobs[-1]['posted_date']=''
    if is_octopus_de and not jobs:
        return SourceResult([], dict(reader='scrape_lever', pages=1, scope='german_business_units',
                                     raw_candidates=0, completion='feed_coverage_unverified'))
    return SourceResult(jobs,dict(reader='scrape_lever',pages=1,raw_candidates=len(jobs),advertised_total=len(jobs),unique_candidates=len(jobs),completion='single_feed_complete',scope='german_business_units' if is_octopus_de else 'entire_board'))


# --------------------------------------------------------------------------
# SmartRecruiters
# --------------------------------------------------------------------------
def scrape_smartrecruiters(company_name: str, board_token: str = "") -> list[dict[str, Any]]:
    from urllib.parse import quote
    token = board_token or company_name.replace(" ", "")
    base = f"https://api.smartrecruiters.com/v1/companies/{quote(token, safe='')}/postings"
    jobs, seen, offset = [], set(), 0
    total=None;pages=0
    def result(reason):
        return SourceResult(jobs,dict(reader="smartrecruiters_api",pages=pages,advertised_total=total,unique_candidates=len(jobs),completion=reason))
    for _ in range(page_limit(200)):
        resp = _safe_get(base, params={"limit": 100, "offset": offset})
        if resp is None:
            logger.warning("SmartRecruiters incomplete pagination at offset %s; retaining %s candidates", offset, len(jobs))
            status=_HTTP_STATUS.get(base)
            return result(f"http_{status}" if status else "request_or_schema_failure")
        try:
            data = resp.json()
            page = data.get("content")
            if not isinstance(page, list):raise ValueError("SmartRecruiters content must be a list")
        except (ValueError, TypeError, AttributeError) as exc:
            logger.warning("SmartRecruiters incomplete pagination at offset %s: %s; retaining %s candidates", offset, str(exc)[:200], len(jobs))
            return result("request_or_schema_failure")
        pages+=1
        reported=data.get("totalFound")
        if type(reported) is int and reported>=0:
            if total is not None and total!=reported:return result("total_changed")
            total=reported
        if not page:return result("reported_total_reached" if total is not None and len(jobs)==total else "empty_page_unverified" if total is None else "count_mismatch")
        added = 0
        for job in page:
            if not isinstance(job,dict):continue
            ident = str(job.get("id") or job.get("uuid") or "")
            if not ident or ident in seen:
                continue
            seen.add(ident)
            added += 1
            # Fetch descriptions only for date/title survivors in main.py.
            loc = job.get("location") or {}
            extra=[job.get('locations'),job.get('additionalLocations'),job.get('secondaryLocations')]
            country=loc.get('country') if isinstance(loc,dict) else None
            country=country.upper() if isinstance(country,str) and re.fullmatch(r'[A-Za-z]{2}',country) and not any(extra) else ''
            desc = ""
            raw_date = job.get("releasedDate") or ""
            posted = ""
            if raw_date:
                try:
                    posted = _iso(datetime.fromisoformat(raw_date.replace("Z", "+00:00")))
                except ValueError:
                    pass
            candidate = job.get("jobAdUrl") or ""
            if not isinstance(candidate, str) or not candidate.startswith(("https://", "http://")):
                candidate = f"https://jobs.smartrecruiters.com/{quote(token, safe='')}/{quote(ident, safe='')}"
            jobs.append({"title": (job.get("name") or "").strip(),
                         "location": structured_location([loc,*extra]),
                         "_location_country":country,
                         "url": candidate,
                         "description": BeautifulSoup(desc, "lxml").get_text(" ", strip=True),
                         "posted_date": posted, "_extraction": "smartrecruiters_api",
                         "_detail_api_url": base + "/" + quote(ident, safe="")})
            stamp_date(jobs[-1],raw_date,'releasedDate')
        checkpoint(jobs)
        if not added:
            logger.warning("SmartRecruiters incomplete pagination: repeated page; retaining %s candidates", len(jobs))
            return result("repeated_page")
        offset += len(page)
        if total is not None and offset >= total:
            return result("reported_total_reached" if len(jobs)==total else "count_mismatch")
    logger.warning("SmartRecruiters incomplete pagination: safety limit; retaining %s candidates", len(jobs))
    return result("page_limit")


# --------------------------------------------------------------------------
# Personio
# --------------------------------------------------------------------------
def _parse_personio_xml(resp, token: str, domain: str) -> list[dict[str, Any]]:
    """Shared XML parsing for scrape_personio's .de/.com attempts."""
    import xml.etree.ElementTree as ET
    try:root_xml=ET.fromstring(resp.content)
    except (ET.ParseError,TypeError):return SourceResult([],dict(reader='personio_xml',completion='invalid_xml_feed'))
    if root_xml.tag!='workzag-jobs':return SourceResult([],dict(reader='personio_xml',completion='invalid_xml_root'))
    soup=BeautifulSoup(resp.content,'xml')
    root=soup.find('workzag-jobs')
    jobs = []
    for position in root.find_all('position') if root else soup.find_all('position'):
        name = position.find("name")
        office = position.find("office")
        job_id = position.find("id")
        if not job_id or not re.fullmatch(r'\d+',job_id.get_text(strip=True)):continue
        offices=[office.get_text(strip=True)] if office else []
        extra=position.find('additionalOffices')
        if extra:offices.extend(x.get_text(strip=True) for x in extra.find_all(['office','additionalOffice']) if x.get_text(strip=True))
        created = position.find("createdAt") or position.find("created_at")
        link = f"https://{token}.jobs.personio.{domain}/job/{job_id.text}" if job_id else ""
        posted = ""
        if created and created.text:
            # Personio's createdAt is usually "YYYY-MM-DD HH:MM:SS" or just a date
            posted = created.text.strip()[:10]

        # Personio's feed includes full description sections (title +
        # HTML body per section, e.g. "Your tasks", "Your profile") —
        # this was previously left blank; concatenating it gives the
        # relevance scorer real text to work with instead of just the
        # job title, which is the single biggest lever we have for
        # more accurate scores on Personio-based postings.
        description_parts = []
        for desc_block in position.find_all("jobDescription"):
            value = desc_block.find("value")
            if value and value.text:
                text_only = description_text(value.text)
                heading = desc_block.find('name')
                if text_only:
                    description_parts.append('\n'.join(filter(None, (heading.get_text(strip=True) if heading else '', text_only))))
        description = '\n\n'.join(description_parts)

        jobs.append(
            {
                "title": name.text.strip() if name else "",
                "location": "; ".join(dict.fromkeys(offices)),
                "url": link,
                "description": description,
                "posted_date": posted,
            }
        )
        published=position.find('publishedAt') or position.find('published_at')
        if published and published.text:
            jobs[-1]['posted_date']=published.text.strip()
            stamp_date(jobs[-1],published.text.strip(),published.name)
        else:
            stamp_date(jobs[-1],created.text.strip() if created else '',created.name if created else 'none','creation_unverified')
            jobs[-1]['posted_date']=''
    raw=len(root.find_all('position',recursive=False));jobs=dedupe(jobs)
    valid_structure=all(child.tag=='position' for child in root_xml)
    complete=valid_structure and raw==len(jobs)
    return SourceResult(jobs,dict(reader='personio_xml',pages=1,raw_candidates=raw,advertised_total=raw,unique_candidates=len(jobs),completion=('empty_feed_confirmed' if raw==0 else 'single_feed_complete') if complete else 'personio_xml_count_mismatch'))


def _personio_board_cards(html, board):
    """Only use explicit public vacancy IDs and title/location fields; never HQ."""
    from src.extraction import anchor_label, clean_label
    host = urlparse(board).hostname
    soup = BeautifulSoup(html, 'lxml')
    found = {}
    for link in soup.select('a[href]'):
        parsed = urlparse(urljoin(board, link['href']))
        match = re.fullmatch(r'/job/([0-9]+)/?', parsed.path)
        if not match or parsed.scheme != 'https' or parsed.hostname != host:
            continue
        heading = link.select_one('[itemprop="title"], .job-title, .position-title, h2, h3, h4, h5, h6')
        # Anchors for the card often include the office and contract after the title.
        title = clean_label(heading.get_text(' ', strip=True)) if heading else anchor_label(link)
        if not heading and len(list(link.stripped_strings)) > 1:
            title = clean_label(next(iter(link.stripped_strings), ''))
        if not usable_title(title) or re.fullmatch(r'(?:apply(?: now)?|view(?: job| details)?|more details|learn more|read more|jetzt bewerben|zur stelle|mehr erfahren|details|bewerben|auf diese stelle bewerben)',title,re.I):
            title='' 
        node = link.select_one('[itemprop="jobLocation"], .job-location, .position-location, .location, [data-testid="job-location"]')
        loc = (node.get('content') or node.get_text(' ', strip=True)) if node else ''
        job_id = match[1]
        if job_id not in found or (loc and not found[job_id]['location']):
            found[job_id] = dict(title=title, url=f'https://{host}/job/{job_id}',
                                 location=loc, description='', posted_date='',
                                 _job_id=job_id, _extraction='personio_public_board',_needs_title=not bool(title))
    return list(found.values())


def scrape_personio(company_name: str, board_token: str = "", preferred_domain: str = "de", careers_url: str = "") -> list[dict[str, Any]]:
    """Use the configured tenant's public XML feed or listing page, without retrying a block."""
    token = board_token or _slugify(company_name)
    if not re.fullmatch(r'[a-z0-9-]+',token,re.I):
        return SourceResult([], dict(reader='personio',completion='invalid_board_token'))
    attempts = []
    for domain in dict.fromkeys((preferred_domain, 'de', 'com')):
        root = f'https://{token}.jobs.personio.{domain}'
        feed = root + '/xml'
        resp = _safe_get(feed)
        if _HTTP_STATUS.get(feed) in (401, 403, 429):
            status = _HTTP_STATUS[feed]
            return SourceResult([], dict(reader='personio_xml',completion=f'http_{status}'))
        if resp is not None and urlparse(getattr(resp,'url',None) or feed).hostname in (f'{token}.jobs.personio.de',f'{token}.jobs.personio.com'):
            actual_domain=urlparse(getattr(resp,'url',None) or feed).hostname.rsplit('.',1)[-1]
            jobs = _parse_personio_xml(resp, token, actual_domain)
            if jobs or jobs.pagination.get('completion')=='empty_feed_confirmed':
                return jobs
        board = (careers_url if urlparse(careers_url).hostname == urlparse(root).hostname else root + '/')
        resp = _safe_get(board)
        if _HTTP_STATUS.get(board) in (401, 403, 429):
            status = _HTTP_STATUS[board]
            return SourceResult([], dict(reader='personio_public_board',completion=f'http_{status}'))
        attempts.append({'feed':feed,'feed_http':_HTTP_STATUS.get(feed),'board':board,'board_http':_HTTP_STATUS.get(board)})
        if resp is None:
            continue
        final_url = getattr(resp,'url',None) or board
        if (urlparse(final_url).scheme != 'https' or
                urlparse(final_url).hostname not in (f'{token}.jobs.personio.de',f'{token}.jobs.personio.com')):
            continue
        jobs = _personio_board_cards(resp.text, final_url)
        if jobs:
            if next_link(resp.text,final_url):
                extra=scrape_html_board(company_name,final_url,_safe_get)
                merged=dedupe(jobs+extra);stats=dict(getattr(extra,'pagination',{}));stats['unique_candidates']=len(merged)
                if stats.get('advertised_total') is not None and stats['advertised_total']!=len(merged):stats['completion']='count_mismatch'
                return SourceResult(merged,stats)
            return SourceResult(jobs, dict(reader='personio_public_board',pages=1,unique_candidates=len(jobs),
                                           completion='personio_listing_coverage_unverified', attempts=attempts))
    for attempt in attempts:
        if attempt['board_http'] != 200:
            continue
        result = scrape_html_board(company_name, attempt['board'], _safe_get)
        if result:
            return result
    return SourceResult([], dict(reader='personio', completion='personio_no_vacancies_extracted', attempts=attempts))


# --------------------------------------------------------------------------
# Workday
# --------------------------------------------------------------------------
_WORKDAY_URL_RE = re.compile(
    r"https?://([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[a-z]{2}/)?((?!wday(?:/|$))[\w-]+)", re.I
)


def _discover_workday_url(careers_url: str) -> str | None:
    """
    Most companies' `careers_url` in config is their own vanity domain
    (e.g. careers.astrazeneca.com), not the actual myworkdayjobs.com
    URL the workday API regex needs — so the direct match in
    scrape_workday fails for the large majority of workday-tagged
    companies even when they genuinely run on Workday.

    This fetches the vanity URL and looks for the real Workday URL in
    two places: (1) where the request actually ends up after redirects
    (requests follows redirects by default, and many corporate career
    pages permanently redirect straight to their Workday tenant), and
    (2) anywhere in the page's raw HTML (a myworkdayjobs.com link is
    very often embedded even without a server-side redirect — e.g. an
    "Apply" button pointing at it, or a client-side JS redirect that
    still leaves the target URL sitting in the page source as a string).

    Returns the discovered myworkdayjobs.com URL, or None if nothing
    was found (a real signal that the company likely isn't on Workday
    at all, whatever the config guessed).
    """
    resp = _safe_get(careers_url, allow_redirects=True)
    if resp is None:return None
    if _WORKDAY_URL_RE.search(resp.url):return resp.url
    source = html_lib.unescape(resp.text).replace('\\/', '/')
    match = _WORKDAY_URL_RE.search(source)
    return match.group(0) if match else None


def scrape_workday(company_name: str, careers_url: str):
    from src.runtime import _OPTIONS
    m=_WORKDAY_URL_RE.match(careers_url)
    if not m:
        found=_discover_workday_url(careers_url)
        m=_WORKDAY_URL_RE.match(found or '')
    if not m:
        if detail_access_blocked(careers_url):return SourceResult([],dict(reader='workday_api',completion='access_or_rate_limit'))
        return scrape_html_board(company_name,careers_url,_safe_get)
    tenant,dc,site=m.groups()
    base=f'https://{tenant}.{dc}.myworkdayjobs.com'
    api=f'{base}/wday/cxs/{tenant}/{site}'
    prior_status = _paused_workday_status(base)
    if prior_status:
        logger.warning('Workday %s: HTTP %s, tenant already paused this run', company_name, prior_status)
        _HTTP_STATUS[careers_url] = prior_status
        return SourceResult([], dict(reader='workday_api', pages=0, unique_candidates=0, completion=f'http_{prior_status}_tenant_paused'))
    options=_OPTIONS.get();queries=list(dict.fromkeys(options.get('search_queries') or ['']))
    jobs=[];searches=[];started=time.monotonic();blocked=False
    for query in queries:
        offset=0;total=None;pages=0;seen=set();reason='page_limit';invalid=0;changed_total=False
        for _ in range(page_limit(500)):
            if time.monotonic()-started>=float(options.get('listing_seconds',150)):
                reason='listing_time_limit';break
            try:
                resp=_request('post',api+'/jobs',json={'limit':20,'offset':offset,'searchText':query,'appliedFacets':options.get('applied_facets') or {}},headers={**HEADERS,'Accept':'application/json','Content-Type':'application/json'},timeout=request_timeout(TIMEOUT))
                if resp.status_code in (401,403,429):
                    _HTTP_STATUS[careers_url]=resp.status_code;reason='http_'+str(resp.status_code);blocked=True
                    _PAUSED_WORKDAY_HOSTS[urlparse(base).hostname] = resp.status_code
                    logger.warning('Workday %s: HTTP %s; stopping after request policy',company_name,resp.status_code);break
                resp.raise_for_status();data=resp.json();page=data.get('jobPostings')
                if not isinstance(page,list):raise ValueError('jobPostings must be a list')
            except (requests.RequestException,ValueError,TypeError,AttributeError) as exc:
                reason='request_or_schema_failure';logger.warning('Workday %s: %s',company_name,str(exc)[:200]);break
            pages+=1
            reported=data.get('total')
            if type(reported) is int and reported>=0:
                if total is None:total=reported
                elif reported!=total:changed_total=True
            if not page:
                reason='reported_total_reached' if total is not None and len(seen)==total and not invalid and not changed_total else 'empty_page_unverified' if total is None else 'early_empty_or_count_mismatch';break
            added=0
            for posting in page:
                if not isinstance(posting,dict):invalid+=1;continue
                path=posting.get('externalPath') or ''
                if not isinstance(path,str) or not path.startswith('/job/') or path.startswith('//'):invalid+=1;continue
                if path in seen:continue
                seen.add(path);added+=1
                item=dict(title=plain(posting.get('title')),location=structured_location([posting.get('locationsText'),posting.get('locations'),posting.get('additionalLocations')]),url=base+'/'+site+path,
                          description='',posted_date=normalize_fresh_posted(posting.get('postedOn','')),
                          _detail_api_url=api+path,_extraction='workday_api')
                stamp_date(item,posting.get('postedOn',''),'postedOn');jobs.append(item)
            jobs=dedupe(jobs);checkpoint(jobs)
            if not added:reason='repeated_page';break
            offset+=len(page)
            if total is not None and offset>=total:
                if len(seen)==total and not invalid and not changed_total:reason='reported_total_reached'
                else:reason='count_mismatch'
                break
        searches.append(dict(query=query,pages=pages,advertised_total=total,unique_candidates=len(seen),rows_seen=offset,invalid_rows=invalid,total_changed=changed_total,completion=reason))
        if blocked or reason=='listing_time_limit':break
    complete=len(searches)==len(queries) and all(x['completion'] in ('reported_total_reached','empty_page') for x in searches)
    stats=dict(reader='workday_api',pages=sum(x['pages'] for x in searches),unique_candidates=len(jobs),
               scope='configured_searches' if queries!=[''] else 'entire_board',searches=searches,
               completion='all_pages_fetched' if complete else next((x['completion'] for x in searches if x['completion'] not in ('reported_total_reached','empty_page')),'searches_incomplete'))
    if not complete:logger.warning('Workday incomplete coverage %s: %s',company_name,json.dumps(stats))
    if not complete and not jobs and not blocked and not detail_access_blocked(careers_url):
        fallback=scrape_html_board(company_name,careers_url,_safe_get)
        stats['fallback']=getattr(fallback,'pagination',{});jobs=dedupe(jobs+fallback);stats['unique_candidates']=len(jobs)
    return SourceResult(jobs,stats)
# --------------------------------------------------------------------------
# Description enrichment (fetch the job's OWN posting page)
# --------------------------------------------------------------------------
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)


def fetch_description_fallback(url: str, max_chars: int = 3000) -> str:
    """
    For platforms that don't include description text in their list
    endpoint (SmartRecruiters, Workday, generic HTML), this fetches
    the job posting's OWN page directly and pulls out visible text.

    This is first-party (the actual posting, not a third-party
    aggregator like Glassdoor/Indeed) — those are unreliable for
    scraping (actively blocked, against their terms, and would need
    fuzzy title/company matching to even find the right listing).
    Fetching the posting's own URL avoids all of that: we already
    know it's the exact right page.

    Deliberately called only for jobs that already passed the title +
    location filter (see main.py) — a handful of extra requests for
    genuine candidates, not one per raw posting scraped.

    Returns "" on any failure, or for pages that are JS-rendered SPAs
    with no server-side text (a real, unavoidable limitation — same
    one documented for scrape_generic).
    """
    resp = _safe_get(url)
    if resp is None:
        return ""
    try:
        html = resp.text
        html = _SCRIPT_STYLE_RE.sub(" ", html)
        text = BeautifulSoup(html, "lxml").get_text(" ", strip=True)
        return text[:max_chars]
    except Exception as exc:
        logger.warning("Description fallback failed for %s: %s", url, exc)
        return ""


# --------------------------------------------------------------------------
# Generic HTML fallback
# --------------------------------------------------------------------------
JOB_LINK_HINTS = re.compile(
    r"(job|career|position|vacan|stelle|karriere)", re.IGNORECASE
)


def scrape_generic(company_name, careers_url):
    return scrape_html_board(company_name,careers_url,_safe_get)


# --------------------------------------------------------------------------
# Headless-browser fallback — for JS-rendered single-page career sites
# (Sixt, Google, Amazon, Apple, Microsoft, SAP, Oracle, and others like
# them) where scrape_generic's plain HTTP request only ever sees the
# page's pre-JavaScript "shell" (nav links, footer, social links) — the
# actual job cards get injected by JavaScript after the page loads in a
# real browser, so they're invisible to a plain request no matter how
# scrape_generic's link-extraction is tuned.
#
# Rather than hand-maintaining a fixed list of "known JS-rendered
# companies" (inevitably incomplete — this exact problem was found on
# Sixt's site by accident, not because it was on any such list), this
# triggers automatically whenever the normal pipeline (API scraper +
# scrape_generic) comes back suspiciously thin for a given company —
# a real, low-effort proxy for "this is probably a JS shell, not a
# real empty job board." That means it opportunistically helps
# WHICHEVER companies actually need it, in Munich, Singapore, a Swiss
# city, or a Dream City alike, rather than only the ones already
# known about.
#
# GUARDRAIL: rendering a real browser page is 5-10x slower than a
# plain HTTP request. To keep total run time predictable regardless of
# how many companies trigger this, cumulative headless time across the
# WHOLE run (all passes combined — see main.py's reset_headless_budget
# call) is capped by _HEADLESS_BUDGET_SECONDS. Once the budget is
# spent, remaining companies just keep whatever scrape_generic already
# found — same as before this feature existed, not worse.
# --------------------------------------------------------------------------
_HEADLESS_BUDGET_SECONDS = 900  # 15 minutes reserved for the whole run
_headless_time_used = 0.0
GENERIC_RESULT_SUSPICIOUSLY_LOW = 5  # fewer real-looking links than this -> probably a JS shell, worth a retry


def reset_headless_budget() -> None:
    """Call once per full run (see main.py) so the budget doesn't leak across runs."""
    global _headless_time_used
    _headless_time_used = 0.0
    _GET_CACHE.clear()
    _HTTP_STATUS.clear()
    _PAUSED_WORKDAY_HOSTS.clear()
    _HOST_NEXT.clear();_HOST_COOLDOWN.clear()


def headless_budget_remaining() -> float:
    """Seconds of headless-rendering time left before this run's cap kicks in."""
    return max(0.0, _HEADLESS_BUDGET_SECONDS - _headless_time_used)


def scrape_headless(company_name: str, careers_url: str):
    global _headless_time_used
    started=time.monotonic()
    try:
        jobs,stats=browse_public_board(company_name,careers_url,seconds=min(BROWSER_SECONDS,headless_budget_remaining()))
        return SourceResult(jobs,stats)
    finally:_headless_time_used+=time.monotonic()-started


# --------------------------------------------------------------------------
# Generalized platform discovery — extends the fix originally built for
# Workday (see _discover_workday_url above) to EVERY known ATS platform,
# not just Workday. The root problem is the same one found repeatedly
# by hand — Sixt, Jet Aviation, and Hensoldt were all silently broken
# because their config entry stored the company's own vanity homepage
# instead of the real job board, on three completely different
# platforms (a JS-rendered shell, a wrong domain entirely, and
# SuccessFactors). Rather than keep finding these one at a time, this
# runs the same "fetch the vanity page, look for the real board" check
# for every company whose result looks thin — regardless of what its
# config says the platform is.
# --------------------------------------------------------------------------
def scrape_ashby(company_name, board_token=''):
    from src.extraction import ashby_jobs
    from urllib.parse import quote
    if not board_token:
        raise ValueError('Ashby board token must come from an actual board URL')
    resp = _safe_get('https://api.ashbyhq.com/posting-api/job-board/' + quote(board_token, safe=''))
    if resp is None:
        raise RuntimeError('Ashby public feed unavailable')
    data=resp.json()
    jobs=ashby_jobs(data)
    count=len(data.get('jobs',[]))
    return SourceResult(jobs,dict(reader='ashby_public_api',pages=1,raw_candidates=count,advertised_total=count,unique_candidates=len(jobs),completion='single_feed_complete'))

_PLATFORM_URL_PATTERNS = {
    "ashby": re.compile(r"https?://jobs\.ashbyhq\.com/([\w-]+)"),
    "greenhouse": re.compile(r"https?://(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/((?!embed(?:/|$))[\w-]+)"),
    "lever": re.compile(r"https?://jobs\.lever\.co/([\w-]+)"),
    "recruitee": re.compile(r"https?://([\w-]+)\.recruitee\.com"),
    "workable": re.compile(r"https?://apply\.workable\.com/([\w-]+)"),
    "personio": re.compile(r"https?://([\w-]+)\.jobs\.personio\.(?:de|com)"),
    "smartrecruiters": re.compile(r"https?://(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)"),
}

_PLATFORM_SCRAPERS = {
    "ashby": scrape_ashby,
    "greenhouse": scrape_greenhouse,
    "lever": scrape_lever,
    "recruitee": scrape_recruitee,
    "workable": scrape_workable,
    "personio": scrape_personio,
    "smartrecruiters": scrape_smartrecruiters,
}

# A same-domain "careers" link on the vanity page itself isn't a real
# discovery (that's just the page we already have) — only a DIFFERENT
# domain counts as finding the real, separately-hosted job board.
_GENERIC_JOB_BOARD_HINT = re.compile(r"jobs\.|careers\.|/careers|/jobs", re.IGNORECASE)


def platform_from_url(url):
    parsed = urlparse(html_lib.unescape(url))
    host = (parsed.hostname or '').lower()
    if host in ('boards.greenhouse.io', 'job-boards.greenhouse.io', 'boards.eu.greenhouse.io', 'job-boards.eu.greenhouse.io'):
        parts = parsed.path.strip('/').split('/')
        token = parse_qs(parsed.query).get('for', [''])[0] if parts[0] == 'embed' else parts[0]
        if token and token != 'embed' and re.fullmatch(r'[\w-]+', token):
            return url, 'greenhouse', token
        return None, None, None
    for platform, pattern in _PLATFORM_URL_PATTERNS.items():
        match = pattern.search(url)
        if match:return url, platform, match.group(1)
    if _WORKDAY_URL_RE.search(url):return url, 'workday', None
    return None, None, None

def discover_real_careers_url(vanity_url):
    resp = _safe_get(vanity_url, allow_redirects=True)
    if resp is None:return None, None, None
    soup = BeautifulSoup(resp.text, 'lxml')
    candidates = [resp.url]
    for tag in soup.find_all(['a', 'iframe', 'script']):
        target = tag.get('href') or tag.get('src')
        if target:candidates.append(urljoin(resp.url, html_lib.unescape(target)))
    candidates += re.findall(r'https?://[^\s"<>\']+', html_lib.unescape(resp.text))
    candidates=[c for c in candidates if urlparse(c).scheme in ('http','https') and not urlparse(c).path.lower().endswith(('.pdf','.png','.jpg','.js','.css')) and not any(x in urlparse(c).path.lower() for x in ('privacy','datenschutz','legal'))]
    for candidate in candidates:
        found = platform_from_url(candidate)
        if found[0]:return found
    for candidate in candidates:
        path = urlparse(candidate).path.lower()
        if candidate.rstrip('/') == vanity_url.rstrip('/'):continue
        if path.endswith(('.pdf','.png','.jpg','.js','.css')) or any(x in path for x in ('privacy','datenschutz','legal')):continue
        if _GENERIC_JOB_BOARD_HINT.search(candidate):return candidate, None, None
    return None, None, None


def _recover_thin_result(company_name: str, careers_url: str, current_result: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Last-resort recovery chain for a suspiciously thin result, tried in
    order of cost — cheapest first, headless (the slowest, budget-
    capped option) only as the final step:
      1. discover_real_careers_url — if the stored URL is actually a
         vanity homepage, find the real job board. If it's a known
         platform, use that platform's own fast structured scraper
         with the correctly-discovered token, not a guessed one.
      2. If a URL was discovered but isn't a recognized platform,
         retry the generic scraper against THAT url instead of the
         original — often enough on its own without ever needing
         headless rendering.
      3. If still thin, headless-render whichever URL is most likely
         correct (discovered if found, else the original one).
    Only runs any of this if current_result is already thin — a
    healthy result never pays any of these costs.
    """
    from src.extraction import usable_title, dedupe
    usable = sum(usable_title(j.get('title','')) and not j.get('_needs_title') for j in current_result)
    stats=getattr(current_result,'pagination',{})
    if stats.get('completion') in ('reported_total_reached','single_feed_complete','all_pages_fetched','empty_feed_confirmed') or detail_access_blocked(careers_url):
        return current_result
    if usable >= GENERIC_RESULT_SUSPICIOUSLY_LOW:
        return current_result

    best_result = current_result
    best_url = careers_url

    discovered_url, platform, token = discover_real_careers_url(careers_url)
    if discovered_url and discovered_url.rstrip('/')!=careers_url.rstrip('/'):
        best_url = discovered_url
        try:
            if platform=='greenhouse':
                candidate=scrape_greenhouse(company_name,token or '',eu='.eu.greenhouse.io' in (urlparse(discovered_url).hostname or ''))
            elif platform=='personio':
                candidate=scrape_personio(company_name,token or '', 'com' if urlparse(discovered_url).hostname.endswith('.com') else 'de',discovered_url)
            elif platform in _PLATFORM_SCRAPERS:
                candidate = _PLATFORM_SCRAPERS[platform](company_name, token or "")
            elif platform == "workday":
                candidate = scrape_workday(company_name, discovered_url)
            else:
                candidate = scrape_generic(company_name, discovered_url)
        except Exception as exc:
            logger.warning('Discovered board failed for %s; keeping existing candidates: %s',company_name,str(exc)[:200])
            candidate = []
        # Same reasoning as the headless case below: any NON-EMPTY
        # result from here wins outright, not just a bigger one — a
        # real platform's own API (or a retry against the actually-
        # correct URL) is trustworthy even if it happens to return
        # fewer raw entries than whatever junk the thin result had.
        if isinstance(candidate,SourceResult) and candidate.pagination.get('completion') in ('reported_total_reached','single_feed_complete','all_pages_fetched','empty_feed_confirmed'):
            return candidate
        if candidate:
            best_result = SourceResult(dedupe(best_result + candidate),dict(reader='discovery_merge',completion='coverage_unverified',discovered=getattr(candidate,'pagination',{})))

    if sum(usable_title(j.get('title','')) and not j.get('_needs_title') for j in best_result) >= GENERIC_RESULT_SUSPICIOUSLY_LOW:
        return best_result
    if stats.get('browser') and best_url==careers_url:
        return best_result
    if headless_budget_remaining() <= 0:
        logger.warning("Browser budget exhausted; coverage unverified for %s", company_name)
        return best_result

    if _HTTP_STATUS.get(best_url) in (401,403,429):
        logger.warning('Access/rate limit for %s; no browser retry against the same URL',company_name)
        return best_result
    headless_result = scrape_headless(company_name, best_url)
    from src.extraction import dedupe
    return SourceResult(dedupe(best_result + headless_result),dict(reader='headless_merge',completion='coverage_unverified',browser=getattr(headless_result,'pagination',{})))


# Kept as an alias: _maybe_headless_upgrade was the name used before
# this was generalized beyond just headless rendering. Same signature,
# same call sites — _recover_thin_result is the real implementation now.
_maybe_headless_upgrade = _recover_thin_result


# --------------------------------------------------------------------------
# Dispatcher
# --------------------------------------------------------------------------
def scrape_celonis(company_name, careers_url):
    # The employer advertises this feed and jobId link prefix on its careers page.
    endpoint = 'https://dxp-api.celonis.com/v1/jobs'
    resp = _safe_get(endpoint)
    status = _HTTP_STATUS.get(endpoint)
    if resp is None:
        if status:
            _HTTP_STATUS[careers_url] = status
        return SourceResult([], dict(reader='celonis_jobs_feed', completion=f'http_{status}' if status else 'request_failed'))
    try:
        payload = resp.json()
        rows = payload['jobs']
        if not isinstance(rows, list):
            raise ValueError('jobs must be a list')
    except (ValueError, KeyError, TypeError):
        return SourceResult([], dict(reader='celonis_jobs_feed', completion='invalid_feed'))
    jobs = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        job_id = str(row.get('jobId', ''))
        title = row.get('title')
        if not re.fullmatch(r'[0-9]+', job_id) or not isinstance(title, str) or not title.strip():
            continue
        location = row.get('groupedLocation')
        jobs[job_id] = dict(title=title.strip(), location=location.strip() if isinstance(location, str) else '',
                            url='https://careers.celonis.com/join-us/open-positions/job-detail?jobId=' + job_id,
                            _detail_api_url='https://boards-api.greenhouse.io/v1/boards/celonis/jobs/' + job_id,
                            description='', posted_date='', _extraction='celonis_jobs_feed')
    total = payload.get('total')
    # An edit timestamp is not an original posting date. Leave posted_date for detail lookup.
    complete = type(total) is int and total == len(jobs) == len(rows)
    return SourceResult(jobs.values(), dict(reader='celonis_jobs_feed', pages=1, unique_candidates=len(jobs),
                                             reported_total=total, completion='reported_total_reached' if complete else 'feed_coverage_unverified'))


def _structured_or_public(name,url,result):
    if result:return result
    stats=getattr(result,'pagination',{})
    completion=stats.get('completion','')
    from src.source_quality import quality
    if quality(result,pagination=stats)['empty_confirmed'] or detail_access_blocked(url) or completion.startswith(('http_401','http_403','http_429','access_or_rate_limit')):
        return result
    # Do not repeat an already attempted public/browser fallback.
    if stats.get('reader') in ('public_html','generic_html','headless_merge') or stats.get('fallback') is not None:
        return result
    fallback=scrape_generic(name,url)
    recovered=_recover_thin_result(name,url,fallback)
    if recovered or getattr(recovered,'pagination',{}).get('completion') in ('reported_total_reached','single_feed_complete','all_pages_fetched','empty_feed_confirmed'):
        return recovered
    return SourceResult([],dict(reader='ats_public_fallback',completion='coverage_unverified',primary=stats,fallback=getattr(recovered,'pagination',{})))


def scrape_company(company: dict[str, Any]) -> list[dict[str, Any]]:
    if company.get('enabled',True) is not True:return []
    if company.get('detail_fetch_mode','matched_only') not in ('matched_only','all','none'):
        raise ValueError('detail_fetch_mode must be matched_only, all or none')
    with company_options(company):
        return _scrape_company_impl(company)

def _scrape_company_impl(company: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Dispatch to the right scraper based on the company's configured ATS.
    Any explicit platform scraper that returns nothing falls back to the
    generic HTML scraper before giving up — see module docstring. If
    THAT also comes back suspiciously thin, one more retry happens via
    a real headless browser (scrape_headless / _maybe_headless_upgrade)
    before finally giving up — see that section's docstring for why
    and how this is time-budgeted.
    """
    name = company["name"]
    careers_url = company["careers_url"]
    ats = (company.get("ats") or "auto").lower()
    token = company.get("board_token") or ""

    try:
        host=urlparse(careers_url).hostname or ''
        if host in ('freeletics.com','www.freeletics.com') and urlparse(careers_url).path.rstrip('/') in ('/en/careers','/de/careers'):
            logger.warning('Using verified Freeletics careers entry instead of stale /careers URL; extraction remains unverified')
            careers_url='https://www.freeletics.com/de/corporate/jobs/'
        if name.casefold().strip()=='hat.tec' and host in ('hattec.de','www.hattec.de'):

            result=scrape_html_board(name,careers_url,_safe_get)
            if result or detail_access_blocked(careers_url):return result
            logger.warning('HAT.tec official page empty: trying public HRlab employer board; coverage unverified')
            return scrape_html_board(name,'https://app.hrlab.de/de/jobs/hattec',_safe_get)
        if host=='app.hrlab.de':

            return scrape_html_board(name,careers_url,_safe_get)
        replacement=coverage_source(name,careers_url)
        if replacement and ats != 'ashby':
            logger.info('Using verified public listing route for %s: %s',name,replacement)
            result=scrape_html_board(name,replacement,_safe_get)
            if not result and host=='careers.allianz.com' and not detail_access_blocked(careers_url) and not detail_access_blocked(replacement or careers_url):
                return scrape_html_board(name,'https://careers.allianz.com/de/de/search-results?keywords=M%C3%BCnchen',_safe_get)
            return result
        if ats == "jsonld_feed":

            return scrape_jsonld_feed(name,careers_url,_safe_get)
        if ats == "amazon":

            return scrape_amazon(name,careers_url,_safe_get)
        if urlparse(careers_url).hostname in ('jobboerse.iabg.de','careers.allianz.com'):

            result=scrape_priority_board(name,careers_url,_safe_get)
            if not result and host=='careers.allianz.com' and not detail_access_blocked(careers_url) and not detail_access_blocked(replacement or careers_url):
                logger.warning('Allianz listing empty; trying verified Munich keyword listing. This is targeted, not complete metropolitan coverage.')
                return scrape_html_board(name,'https://careers.allianz.com/de/de/search-results?keywords=M%C3%BCnchen',_safe_get)
            return result
        if ats == "celonis_feed":
            return scrape_celonis(name, careers_url)
        if ats == "public_board":

            return scrape_html_board(name, careers_url, _safe_get)
        if ats == "eightfold":

            return scrape_eightfold(name, careers_url, token, _safe_get)
        if ats == "ashby":
            match = _PLATFORM_URL_PATTERNS["ashby"].search(careers_url)
            try:
                return scrape_ashby(name, token or (match.group(1) if match else ""))
            except (ValueError, RuntimeError) as exc:
                from urllib.parse import quote
                board = token or (match.group(1) if match else '')
                api = 'https://api.ashbyhq.com/posting-api/job-board/' + quote(board,safe='')
                if detail_access_blocked(api):
                    return SourceResult([],dict(reader='ashby_public_api',completion='http_'+str(_HTTP_STATUS.get(api,429))))
                logger.warning('Ashby feed unavailable for %s: %s; trying the configured public board',name,exc)
                return scrape_html_board(name,careers_url,_safe_get)
        if ats == "greenhouse":
            _, _, discovered_token = platform_from_url(careers_url)
            result = scrape_greenhouse(name, token or discovered_token, eu=".eu.greenhouse.io" in host)
            return _structured_or_public(name,careers_url,result)
        if ats == "lever":
            result = scrape_lever(name, token)
            return _structured_or_public(name,careers_url,result)
        if ats == "recruitee":
            result = scrape_recruitee(name, token)
            return _structured_or_public(name,careers_url,result)
        if ats == "workable":
            result = scrape_workable(name, token)
            return _structured_or_public(name,careers_url,result)
        if ats == "smartrecruiters":
            result = scrape_smartrecruiters(name, token)
            return _structured_or_public(name,careers_url,result)
        if ats == "personio":
            preferred='com' if '.jobs.personio.com' in careers_url else 'de'
            pattern = _PLATFORM_URL_PATTERNS['personio'].search(careers_url)
            result = scrape_personio(name, token or (pattern.group(1) if pattern else ''), preferred, careers_url if pattern else '')
            if result or pattern or str(getattr(result,'pagination',{}).get('completion','')).startswith('http_'):
                return result
            return scrape_html_board(name,careers_url,_safe_get)
        if ats == "workday":
            result = scrape_workday(name, careers_url)
            return _structured_or_public(name,careers_url,result)
        if ats == "auto":
            for platform, pattern in _PLATFORM_URL_PATTERNS.items():
                found_url, found_platform, found_token = platform_from_url(careers_url)
                if found_platform == platform:
                    if platform == 'greenhouse':
                        result = scrape_greenhouse(name, token or found_token, eu=host.endswith('.eu.greenhouse.io'))
                    elif platform == 'personio':
                        result = scrape_personio(name,token or found_token,'com' if host.endswith('.com') else 'de',careers_url)
                    else:
                        result = _PLATFORM_SCRAPERS[platform](name, token or found_token)
                    return _structured_or_public(name,careers_url,result)
            if _WORKDAY_URL_RE.match(careers_url):
                result = scrape_workday(name, careers_url)
                return _structured_or_public(name,careers_url,result)
            return _maybe_headless_upgrade(name, careers_url, scrape_generic(name, careers_url))
        # unknown value in companies.yaml -> fall back to generic
        return _maybe_headless_upgrade(name, careers_url, scrape_generic(name, careers_url))
    except Exception as exc:  # belt-and-braces: never let one company kill the run
        logger.error("Unhandled error scraping %s: %s", name, exc)
        raise


def detail_access_blocked(url):
    return bool(_paused_workday_status(url) or _HTTP_STATUS.get(url) in (401,403,429) or _HOST_COOLDOWN.get(_host(url),0)>time.monotonic())

def _same_posting(left, right):
    def identity(url):
        parsed = urlparse(canonical_job_url(url))
        return parsed.hostname, parsed.path.rstrip('/'), parsed.query
    return bool(left and right and identity(left) == identity(right))

def _job_page_evidence(soup, source):
    from src.matching import publication_date, usable_description
    from html import unescape
    selectors = ('[itemprop="description"], .job-description, .jobDescription, .job-description-content, '
                 '.job-details-description, .jobad-description, .posting-description, '
                 '[data-testid="job-description"], [data-ph-at-id="job-description"], '
                 '[data-testid="job-description-content"], #job-description')
    descriptions = [description_text(unescape(node.get('content') or node.decode_contents())) for node in soup.select(selectors)
                    if not node.find_parent(['nav','aside','footer','header'])]
    label = r'(?:date posted|posting date|published(?: on)?|posted(?: on)?|veröffentlicht(?: am)?|veröffentlichungsdatum|startdatum der ausschreibung|ausschreibungsbeginn)'
    route=urlparse(source)
    gh_job=(route.hostname in ('job-boards.eu.greenhouse.io','boards.eu.greenhouse.io',
                              'job-boards.greenhouse.io','boards.greenhouse.io')
            and re.fullmatch(r'/[^/]+/jobs/\d+/?',route.path))
    if gh_job:
        for node in soup.select('#content, .job__description, [data-testid="job-description"]'):
            if node.find_parent(['nav','aside','footer','header','form']) or node.find(['form','input']):continue
            descriptions.append(description_text(node.decode_contents()))
    description = max((value for value in descriptions if usable_description(value)), key=len, default='')
    if not description:
        # A visible, explicitly labelled role section may exist without schema markup.
        headings = soup.select('h2,h3' if gh_job else 'main h2,main h3,article h2,article h3')
        parts = []
        for heading in headings:
            if heading.find_parent(['nav','aside','footer','header','form']):continue
            if not re.fullmatch(r'(?:your (?:tasks|responsibilities|profile|qualifications)|(?:key )?responsibilities|requirements|qualifications|what you(?: will|.ll) do|deine aufgaben|ihre aufgaben|dein profil|ihr profil|was du mitbringst|was sie mitbringen)' if not gh_job else r'(?:job description|(?:key )?responsibilities|requirements|qualifications|about you|your role)', heading.get_text(' ',strip=True), re.I):continue
            for node in heading.next_siblings:
                if getattr(node,'name',None) in ('h1','h2','h3','footer','nav'):break
                if getattr(node,'name',None) in ('p','ul','ol','dl'):
                    line=node.get_text(' ',strip=True)
                    if re.match(label+r'\s*:',line,re.I):break
                    parts.append(line)
        candidate = ' '.join(parts)
        if usable_description(candidate):description=candidate
    dates=[]
    for node in soup.select('[itemprop="datePosted"],meta[property="job:published_time"],meta[name="datePosted"]'):
        if not node.find_parent(['nav','aside','footer','header']):
            dates.append((node.get('content') or node.get('datetime') or node.get_text(' ',strip=True),'datePosted metadata'))
    for scope in soup.select('main,article') or [soup]:
        for node in scope.select('dt,th,label,strong,p,time,span'):
            if node.find_parent(['nav','aside','footer','header']):continue
            line = node.get_text(' ',strip=True)
            if len(line)>95:continue
            match = re.fullmatch(label+r'\s*:\s*(.+)',line,re.I)
            if match:dates.append((match[1],'explicit posting label'))
            elif re.fullmatch(label+r'\s*:?',line,re.I):
                sibling = node.find_next_sibling(['dd','td','span','time','p'])
                if sibling:dates.append((sibling.get('datetime') or sibling.get_text(' ',strip=True),'explicit posting label'))
    evidence = {'description':description} if description else {}
    valid = {}
    for value, field in dates:
        if field=='explicit posting label' and re.fullmatch(r'\d{1,2}\.\d{1,2}\.\d{2}',value or ''):
            day,month,year=value.split('.');value=f'{day.zfill(2)}.{month.zfill(2)}.20{year}'
        date=publication_date({'posted_date':value})
        if date:valid[date]=(value,field)
    if len(valid)==1:
        date,(value,field)=next(iter(valid.items()))
        evidence['posted_date']=date.isoformat()
        stamp_date(evidence,value,field,source=source)
    return evidence

def _render_detail_html(url):
    """One ordinary public navigation for a detail page lacking a readable title."""
    global _headless_time_used
    if detail_access_blocked(url) or headless_budget_remaining()<8:return '',url
    from src.diagnostics import current_budget
    budget=current_budget()
    if budget and budget.remaining()<10:return '',url
    start=time.monotonic()
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page();response=page.goto(url,timeout=8000,wait_until='domcontentloaded')
                if response is not None and response.status>=400:
                    _HTTP_STATUS[url]=response.status
                    if response.status==429:_HOST_COOLDOWN[_host(url)]=time.monotonic()+30
                    return '',url
                try:page.locator('main h1,article h1,[itemprop="title"],[data-automation-id="jobPostingHeader"],[data-testid="job-title"]').first.wait_for(state='attached',timeout=3000)
                except Exception:pass
                return page.content(),page.url
            finally:browser.close()
    except Exception as exc:
        logger.info('Detail rendering unavailable for %s: %s',url,str(exc)[:120]);return '',url
    finally:_headless_time_used+=time.monotonic()-start

def fetch_job_details(url):
    from src.extraction import structured_jobs, plain, detail_title
    # HTTP does not transmit the browser-only Develey vacancy fragment.
    if develey_posting_id(url):
        return {}, ''
    if _paused_workday_status(url):
        return {}, ''
    resp = _safe_get(url)
    status = _HTTP_STATUS.get(url)
    host = urlparse(url).hostname or ''
    if host.endswith('.myworkdayjobs.com') and status in (401, 403, 429):
        _PAUSED_WORKDAY_HOSTS[host] = status
    if resp is None:
        return {}, ''
    if '.myworkdayjobs.com' in (urlparse(url).hostname or '') and '/wday/cxs/' in urlparse(url).path:
        try:data=resp.json()
        except (ValueError,TypeError):return {},''
        info=data.get('jobPostingInfo') if isinstance(data,dict) else None
        if not isinstance(info,dict):return {},''
        locations=structured_location([info.get('location'),info.get('additionalLocations'),info.get('locations')])
        desc=description_text(info.get('jobDescription'))
        details=dict(title=plain(info.get('title')),description=desc,location=locations,_location_source='workday_detail_locations')
        date=info.get('postedOn')
        if date:
            details['posted_date']=normalize_fresh_posted(date);stamp_date(details,date,'postedOn',source=url)
        return details,desc
    if urlparse(url).hostname=='apply.workable.com' and '/api/v2/accounts/' in urlparse(url).path:
        try:data=resp.json()
        except (ValueError,TypeError):return {},''
        if not isinstance(data,dict):return {},''
        description=description_text(data.get('full_description')) or '\n\n'.join(dict.fromkeys(filter(None, (description_text(data.get(k)) for k in ('description','requirements','benefits')))))
        details=dict(title=plain(data.get('title')),description=description,location=_public_location(data))
        date=data.get('published') or data.get('published_on')
        if date:
            details['posted_date']=date
            stamp_date(details,date,'published',source=url)
        return details,description
    gh_api = re.fullmatch(r'/v1/boards/celonis/jobs/(\d+)/?',urlparse(url).path)
    if host=='boards-api.greenhouse.io' and gh_api:
        try:data=resp.json()
        except (ValueError,TypeError):return {},''
        if not isinstance(data,dict) or str(data.get('id'))!=gh_api[1]:return {},''
        desc=description_text(html_lib.unescape(data.get('content') or ''))
        loc=data.get('location')
        details=dict(title=plain(data.get('title')),description=desc,
                     location=loc.get('name','') if isinstance(loc,dict) else '')
        raw=data.get('first_published')
        if isinstance(raw,str) and raw:
            details['posted_date']=normalize_fresh_posted(raw)
            stamp_date(details,raw,'first_published',source=url)
        return details,desc
    if urlparse(url).hostname == 'api.smartrecruiters.com':
        data = resp.json()
        sections = (data.get('jobAd') or {}).get('sections') or {}
        desc = '\n\n'.join('\n'.join(filter(None, (plain(section.get('title')), description_text(section.get('text'))))) for section in sections.values() if isinstance(section,dict) and section.get('text'))
        loc = data.get('location') or {}
        return {'title':plain(data.get('name') or data.get('title')), 'description': desc, 'location': structured_location(loc), 'posted_date': normalize_fresh_posted(data.get('releasedDate','')),'_date_raw':data.get('releasedDate',''),'_date_field':'releasedDate','_date_kind':'publication','_date_source':url}, desc
    final_url = resp.url or url
    soup = BeautifulSoup(resp.text, 'lxml')
    egym_embed = host in ('egym.com', 'www.egym.com', 'us.egym.com') and 'ashby_jid' in parse_qs(urlparse(url).query)
    if egym_embed:
        # The list shell can show other titles/descriptions; use only the selected posting.
        jid = parse_qs(urlparse(url).query)['ashby_jid'][0]
        if parse_qs(urlparse(final_url).query).get('ashby_jid') != [jid]:
            return {}, ''
        exact = [job for job in structured_jobs(resp.text, final_url)
                 if _same_posting(job.get('url'), url)]
        if len(exact) != 1:
            return {}, ''
        detail = exact[0].copy()
        return detail, detail.get('description') or ''
    jobs = [job for job in structured_jobs(resp.text, final_url) if
            _same_posting(job.get('url'), url) or _same_posting(job.get('url'), final_url)]
    details = jobs[0].copy() if len(jobs) == 1 else {}
    recovered = detail_title(resp.text) if _same_posting(url,final_url) or (urlparse(url).hostname==urlparse(final_url).hostname and re.search(r'/(?:job|jobs|position|posting|JobDetail|FolderDetail)/[^/]+',urlparse(final_url).path,re.I)) else ''
    if not details and recovered:
        details['title'] = recovered
    if not details and _same_posting(url,final_url) and is_vacancy_url(url) and re.search(r'/(?:job|jobs|position|posting|JobDetail|FolderDetail|job-description)[^/]*/[^/]+',urlparse(url).path,re.I):
        rendered,rendered_url=_render_detail_html(url)
        if rendered and _same_posting(url,rendered_url):
            exact=[j for j in structured_jobs(rendered,rendered_url) if _same_posting(j.get('url'),url)]
            title=detail_title(rendered)
            if len(exact)==1:details=exact[0].copy()
            elif title:details={'title':title}
            if details:
                soup=BeautifulSoup(rendered,'lxml');final_url=rendered_url
    if not details:
        return {}, ''
    from src.matching import publication_date, usable_description
    evidence = _job_page_evidence(soup,final_url)
    if evidence.get('description') and len(evidence['description']) > len(details.get('description') or ''):
        details['description']=evidence['description']
    if not publication_date(details) and evidence.get('posted_date'):
        details.update({k:v for k,v in evidence.items() if k != 'description'})
    if not details.get('location'):
        explicit=explicit_detail_locations(str(soup))
        if explicit:details['location']=explicit;details['_location_source']='detail_explicit_locations'
    if not details.get('location'):
        location_tag = soup.select_one('[itemprop="jobLocation"],.job-location,.jobLocation,.job-location-label,[data-ph-at-id="job-location"],[data-testid="job-location"]')
        if location_tag:
            details['location'] = location_tag.get('content') or location_tag.get_text(' ', strip=True)
            details['_location_source']='detail_explicit_location'
        else:
            for label in soup.select('dt,th'):
                if label.get_text(' ', strip=True).lower().rstrip(':') in ('standort','standorte','location','locations','arbeitsort'):
                    value = label.find_next_sibling(['dd','td'])
                    if value:details['location'] = value.get_text(' ', strip=True);break
    if not details.get('location'):

        explicit=priority_detail_location(str(soup),final_url)
        if explicit:details['location']=explicit;details['_location_source']='detail_explicit_location'
    for tag in soup(['script','style','nav','footer','header']):tag.decompose()
    return details, soup.get_text(' ',strip=True)[:10000]
'''

# Module: src/source_quality.py
_SOURCES['source_quality'] = r'''"""Conservative extraction acceptance: unknown coverage never passes."""
from urllib.parse import urlparse
from src.extraction import usable_title, is_vacancy_url

COMPLETE = {'reported_total_reached', 'empty_page', 'all_pages_fetched', 'single_feed_complete','empty_feed_confirmed'}

def valid_url(value):
    try:
        u = urlparse(value or '')
        return u.scheme in ('https', 'http') and bool(u.hostname) and not u.username and not u.password
    except (TypeError, ValueError):
        return False

def quality(jobs, pagination=None, expected_locations=None):
    stats = pagination or getattr(jobs, 'pagination', None) or next((j.get('_pagination') for j in jobs if j.get('_pagination')), {})
    declared=stats.get('advertised_total')
    count=declared if type(declared) is int and declared>=0 else 0
    # Some adapters drop malformed entries. Keep the original denominator where available.
    raw = max(len(jobs), int(stats.get('raw_candidates') or 0), count)
    usable = sum(usable_title(j.get('title', '')) and valid_url(j.get('url')) and is_vacancy_url(j.get('url', '')) for j in jobs)
    from src.extraction import location
    located = sum(bool(location(j.get('location'))) for j in jobs)
    title_ratio = usable / raw if raw else 0
    location_ratio = located / raw if raw else 0
    complete = stats.get('completion') in COMPLETE and (declared is None or len(jobs)==count) and raw==len(jobs)
    empty_confirmed=complete and not jobs and (stats.get('completion')=='empty_feed_confirmed' or (declared==0 and stats.get('reader') not in ('public_html','generic_html')) or (stats.get('reader')=='workday_api' and bool(stats.get('searches')) and all(x.get('advertised_total')==0 for x in stats['searches'])))
    reasons = []
    if not jobs and not empty_confirmed: reasons.append('empty_unverified')
    if not empty_confirmed and title_ratio < .95: reasons.append('usable_title_url_below_95_percent')
    if not empty_confirmed and location_ratio < .80: reasons.append('explicit_location_below_80_percent')
    if not complete: reasons.append('pagination_incomplete_or_unknown')
    expected = expected_locations or []
    expected_matches = sum(any(str(x).casefold() in str(j.get('location', '')).casefold() for x in expected) for j in jobs)
    return dict(raw=raw, extracted=len(jobs), usable=usable, with_location=located,
                usable_ratio=round(title_ratio, 4), location_ratio=round(location_ratio, 4),
                pagination=stats, pagination_complete=complete, empty_confirmed=empty_confirmed, expected_location_matches=expected_matches,
                passes=not reasons, reasons=reasons)
'''

# Module: src/tracker.py
_SOURCES['tracker'] = r'''"""Consolidated tracker implementation. See INSTALL.txt for migration details."""
from __future__ import annotations

# ========================================================================
# tracker: consolidated implementation
# ========================================================================



import datetime as dt
from pathlib import Path
from typing import Any, Callable

from src.matching import allowed_job
from src.matching import excluded_seniority
from src.sustainability import MATCH_TYPE
from src.matching import sort_key
from src.matching import filter_recent_jobs, prune_old_rows, publication_date, parse_posted, today_local
from src.extraction import canonical_job_url
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

COLUMNS = [
    "Job Posted",
    "Company",
    "City",
    "Job Title",
    "Location",
    "URL",
    "Match Type",
    "Match Reason",
]
COLUMN_WIDTHS = [14, 22, 21, 40, 30, 60, 18, 65]


DESCRIPTION_SHEET = "Job descriptions"
DESCRIPTION_HEADERS = ["Company", "URL", "Part", "Captured job description"]
DESCRIPTION_CHUNK = 15000

HEADER_FILL = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True)
NEW_ROW_FILL = PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid")  # green


def _style_header(ws: Worksheet, columns: list[str], widths: list[int]) -> None:
    for col_idx in range(1, len(columns) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
    ws.freeze_panes = "A2"
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w


def _new_workbook() -> Workbook:
    wb = Workbook()
    ws = wb.active
    ws.title = "Jobs"
    ws.append(COLUMNS)
    _style_header(ws, COLUMNS, COLUMN_WIDTHS)

    return wb


def _migrate_sheet(wb: Workbook, sheet_name: str, columns: list[str], widths: list[int], sheet_index: int) -> None:
    ws = wb[sheet_name]
    existing_headers = [c.value for c in ws[1]]
    if existing_headers == columns:
        return  # already current

    location_confirmed_idx = None
    if "Location Confirmed" in existing_headers:
        location_confirmed_idx = existing_headers.index("Location Confirmed")

    rows = []
    for row_idx in range(2, ws.max_row + 1):
        if location_confirmed_idx is not None:
            confirmed_val = ws.cell(row=row_idx, column=location_confirmed_idx + 1).value
            if confirmed_val != "Yes":
                continue  # drop rows that weren't a confirmed-location match
        row_dict = {}
        for col_idx, header in enumerate(existing_headers, start=1):
            if header in columns:
                row_dict[header] = ws.cell(row=row_idx, column=col_idx).value
        if row_dict:
            rows.append(row_dict)

    wb.remove(ws)
    new_ws = wb.create_sheet(sheet_name, sheet_index)
    new_ws.append(columns)
    for row_dict in rows:
        new_ws.append([row_dict.get(col, "") for col in columns])
    _style_header(new_ws, columns, widths)


def _ensure_sheet(wb: Workbook, sheet_name: str, columns: list[str], widths: list[int], sheet_index: int) -> None:
    if sheet_name not in wb.sheetnames:
        ws = wb.create_sheet(sheet_name, sheet_index)
        ws.append(columns)
        _style_header(ws, columns, widths)
    else:
        _migrate_sheet(wb, sheet_name, columns, widths, sheet_index)


def load_or_create(path: Path) -> Workbook:
    if not path.exists():
        return _new_workbook()

    wb = load_workbook(path)
    _ensure_sheet(wb, "Jobs", COLUMNS, COLUMN_WIDTHS, 0)
    # Remove legacy tracking sheets outside the requested scope.
    from src.matching import UAE_EXCLUSION
    for name in list(wb.sheetnames):
        if UAE_EXCLUSION.search(name.replace('_',' ')) or any(term in name.lower() for term in ('swiss', 'zurich', 'zuerich', 'zürich', 'switzerland')):
            wb.remove(wb[name])
    ws = wb['Jobs']
    ws.column_dimensions['C'].width = max(ws.column_dimensions['C'].width, 21)
    for row in range(ws.max_row, 1, -1):
        record = {col: ws.cell(row, i + 1).value for i, col in enumerate(COLUMNS)}
        if (record.get('Match Type') != MATCH_TYPE and excluded_seniority(record.get('Job Title'))) or not allowed_job({'city':record.get('City'), 'company':record.get('Company'), 'url':record.get('URL'), 'location':record.get('Location')}):
            ws.delete_rows(row)
    return wb


def job_identity(company, url):
    return str(company or '').strip().casefold(), canonical_job_url(url)


def read_descriptions(wb):
    if DESCRIPTION_SHEET not in wb.sheetnames:
        return {}
    grouped = {}
    for company, url, part, value in wb[DESCRIPTION_SHEET].iter_rows(min_row=2, max_col=4, values_only=True):
        if url and type(part) is int and isinstance(value, str):
            grouped.setdefault(job_identity(company, url), {})[part] = value
    return {key: ''.join(p[i] for i in sorted(p)) for key, p in grouped.items()}


def _save_descriptions(wb, descriptions, columns):
    if DESCRIPTION_SHEET in wb.sheetnames:
        wb.remove(wb[DESCRIPTION_SHEET])
    ws = wb.create_sheet(DESCRIPTION_SHEET)
    ws.append(DESCRIPTION_HEADERS)
    _style_header(ws, DESCRIPTION_HEADERS, [24, 40, 10, 40])
    ci, ui = columns.index('Company'), columns.index('URL')
    written = set()
    for values in wb['Jobs'].iter_rows(min_row=2, max_col=len(columns), values_only=True):
        company, url = values[ci], values[ui]
        if not url:
            continue
        key = job_identity(company, url)
        body = descriptions.get(key, '')
        if not body or key in written:
            continue
        written.add(key)
        # Chunk below the Excel cell limit, including for non-BMP characters.
        for start in range(0, len(body), DESCRIPTION_CHUNK):
            row = ws.max_row + 1
            for col, value in enumerate((company, url, start // DESCRIPTION_CHUNK + 1, body[start:start+DESCRIPTION_CHUNK]), 1):
                cell = ws.cell(row, col, value)
                if isinstance(value, str):
                    cell.data_type = 's'
            ws.cell(row, 4).alignment = Alignment(wrap_text=True, vertical='top')
            ws.row_dimensions[row].height = 36


def _sort_jobs(
    ws: Worksheet, columns: list[str], fill: PatternFill, newly_added_urls: set[str]
) -> None:
    url_col = columns.index("URL")

    rows = []
    for row in range(2, ws.max_row + 1):
        values = [ws.cell(row=row, column=c).value for c in range(1, len(columns) + 1)]
        rows.append(values)

    def order(values):
        date = parse_posted(values[columns.index('Job Posted')])
        return (values[url_col] not in newly_added_urls, -date.toordinal() if date else 0,
                sort_key(values[columns.index('Location')], 0), str(values[columns.index('Company')] or '').casefold(),
                str(values[columns.index('Job Title')] or '').casefold())
    rows.sort(key=order)

    for row in range(2, ws.max_row + 1):
        for col in range(1, len(columns) + 1):
            ws.cell(row=row, column=col).value = None
            ws.cell(row=row, column=col).fill = PatternFill(fill_type=None)

    for i, values in enumerate(rows):
        row_idx = i + 2
        for col_idx, value in enumerate(values, start=1):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.value = value
            if isinstance(value, str):cell.data_type = "s"
        if values[url_col] in newly_added_urls:
            for col_idx in range(1, len(columns) + 1):
                ws.cell(row=row_idx, column=col_idx).fill = fill


def _update_sheet(
    wb: Workbook,
    sheet_name: str,
    columns: list[str],
    fill: PatternFill,
    new_jobs: list[dict[str, Any]],
    row_builder: Callable[[dict[str, Any], str], list],
) -> dict[str, int]:
    ws = wb[sheet_name]
    new_jobs = [j for j in filter_recent_jobs(new_jobs) if allowed_job(j) and (j.get('match_type') == MATCH_TYPE or not excluded_seniority(j.get('title')))]
    age_pruned = prune_old_rows(ws, columns)
    lookup = {name: columns.index(name) + 1 for name in columns}
    descriptions = read_descriptions(wb)
    existing = {job_identity(ws.cell(row, lookup['Company']).value, ws.cell(row, lookup['URL']).value):row
                for row in range(2, ws.max_row + 1) if ws.cell(row, lookup['URL']).value}
    added = already_tracked = dates_backfilled = descriptions_updated = 0
    newly_added_urls = set()
    for job in new_jobs:
        url = job.get('url', '')
        if not url:
            continue
        identity = job_identity(job.get('company'), url)
        body = ILLEGAL_CHARACTERS_RE.sub('', str(job.get('description') or '')).replace('\r\n','\n').replace('\r','\n').strip()
        previous = descriptions.get(identity, '')
        # A failed or thinner scrape must not erase richer text from an earlier run.
        if body and body != previous and len(body) >= len(previous):
            descriptions[identity] = body
            descriptions_updated += 1
        if identity in existing:
            already_tracked += 1
            row = existing[identity]
            date_cell = ws.cell(row, lookup['Job Posted'])
            old = parse_posted(date_cell.value)
            fresh = publication_date(job)
            if fresh and (not old or old > today_local()):
                date_cell.value = fresh.isoformat()
                dates_backfilled += 1
            for field, column in (('match_type','Match Type'),('match_reason','Match Reason')):
                if job.get(field):
                    ws.cell(row, lookup[column]).value = job[field]
            continue
        ws.append(row_builder(job, url))
        existing[identity] = ws.max_row
        newly_added_urls.add(url)
        added += 1
    pruned = age_pruned
    _sort_jobs(ws, columns, fill, newly_added_urls)
    _save_descriptions(wb, descriptions, columns)
    return {"added": added, "already_tracked": already_tracked, "pruned": pruned, "dates_backfilled": dates_backfilled, "descriptions_updated": descriptions_updated, "total_rows": ws.max_row - 1}


def _build_jobs_row(job: dict[str, Any], url: str) -> list:
    return [
        publication_date(job).isoformat() if publication_date(job) else "",
        job.get("company", ""),
        job.get("city", ""),
        job.get("title", ""),
        job.get("location", ""),
        url,
        job.get("match_type", ""),
        job.get("match_reason", ""),
    ]


def update_tracker(path: Path, new_jobs: list[dict[str, Any]], min_score: int = 0, related_roles_enabled: bool = True) -> dict[str, int]:
    wb = load_or_create(path)
    if not related_roles_enabled:
        ws = wb["Jobs"]
        match_col = COLUMNS.index("Match Type") + 1
        for row in range(ws.max_row, 1, -1):
            if ws.cell(row, match_col).value == "Related role":ws.delete_rows(row)
        new_jobs = [j for j in new_jobs if j.get("match_type") != "Related role"]
    summary = _update_sheet(wb, "Jobs", COLUMNS, NEW_ROW_FILL, new_jobs, _build_jobs_row)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.stem + ".pending.xlsx")
    try:
        wb.save(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return summary


def archive_and_reset(path: Path, archive_dir: Path) -> Path | None:
    if not path.exists():
        _new_workbook().save(path)
        return None

    archive_dir.mkdir(parents=True, exist_ok=True)
    month_tag = dt.date.today().strftime("%Y-%m")
    archive_path = archive_dir / f"job_tracker_{month_tag}.xlsx"

    counter = 2
    final_path = archive_path
    while final_path.exists():
        final_path = archive_dir / f"job_tracker_{month_tag}_v{counter}.xlsx"
        counter += 1

    path.rename(final_path)
    _new_workbook().save(path)
    return final_path
'''

# Module: src/validate_sources.py
_SOURCES['validate_sources'] = r'''"""Live extraction-quality checks; no configuration mutation by default."""
import argparse
import json
from pathlib import Path
import yaml
from src.onboard_company import propose, promote, ROOT

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--company', action='append', help='Exact company name; repeat to select several')
    ap.add_argument('--pending', action='store_true')
    ap.add_argument('--expansion', action='store_true', help='Only newly added sustainability employers')
    ap.add_argument('--promote', action='store_true')
    ap.add_argument('--seconds', type=int, default=90)
    ap.add_argument('--config', type=Path, default=ROOT/'config/companies.yaml')
    ap.add_argument('--output', type=Path, default=ROOT/'docs/source_validation.json')
    args = ap.parse_args()
    if not 1 <= args.seconds <= 600: ap.error('--seconds must be between 1 and 600')
    companies = (yaml.safe_load(args.config.read_text(encoding='utf-8')) or {}).get('companies', [])
    names = {n.casefold() for n in args.company or []}
    from src.matching import excluded_source
    selected = [c for c in companies if c.get('city')=='Munich' and not excluded_source(c) and (not names or c['name'].casefold() in names) and (not args.pending or c.get('verification_status') != 'passed') and (not args.expansion or (c.get('source_origin') in ('sustainability_expansion', 'munich_employer_expansion') or c.get('verification_status')=='replacement_route_github_pending'))]
    if not selected: ap.error('No companies match the selection')
    results = []
    for company in selected:
        try:
            entry, result = propose(company['name'], company['careers_url'], company.get('priority', 2), company.get('sector'), args.seconds, configured=company)
            if args.promote and result['passes']: promote(entry, result, args.config)
            results.append({'name': company['name'], 'company': entry, 'quality': result})
        except Exception as exc:
            results.append({'name': company['name'], 'quality': {'passes': False, 'reasons': [str(exc)]}})
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding='utf-8')
    print(f'Validated {len(results)} sources; passed {sum(r["quality"]["passes"] for r in results)}; report: {args.output}')
    if not all(r['quality']['passes'] for r in results): raise SystemExit(2)

if __name__ == '__main__': main()
'''

# Module: src/validate_urls.py
_SOURCES['validate_urls'] = r'''"""Consolidated validate_urls implementation. See INSTALL.txt for migration details."""
from __future__ import annotations

# ========================================================================
# validate_urls: consolidated implementation
# ========================================================================



import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.matching import excluded_source
from src.scrapers import discover_real_careers_url

ROOT = Path(__file__).resolve().parent.parent
COMPANIES_FILE = ROOT / "config" / "companies.yaml"
JOB_BOARDS_FILE = ROOT / "config" / "job_boards.yaml"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; PersonalJobTracker/1.0; "
        "+https://github.com/) research/personal-use job search bot"
    )
}
TIMEOUT = 8


def load_yaml(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("companies", [])


def check_one(company: dict) -> dict:
    name = company["name"]
    city = company.get("city", "")
    url = company.get("careers_url", "")

    if not url:
        return {"name": name, "city": city, "url": url, "status": "NO_URL", "detail": "no careers_url set", "suggested_fix": None}

    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
    except requests.exceptions.SSLError as exc:
        return {"name": name, "city": city, "url": url, "status": "SSL_ERROR", "detail": str(exc)[:150], "suggested_fix": None}
    except requests.exceptions.ConnectionError as exc:
        detail = "DNS resolution failed / connection refused" if "NameResolutionError" in str(exc) else str(exc)[:150]
        return {"name": name, "city": city, "url": url, "status": "CONNECTION_ERROR", "detail": detail, "suggested_fix": None}
    except requests.exceptions.Timeout:
        return {"name": name, "city": city, "url": url, "status": "TIMEOUT", "detail": f"no response within {TIMEOUT}s", "suggested_fix": None}
    except requests.exceptions.RequestException as exc:
        return {"name": name, "city": city, "url": url, "status": "OTHER_ERROR", "detail": str(exc)[:150], "suggested_fix": None}

    final_domain = urlparse(resp.url).netloc
    original_domain = urlparse(url).netloc
    redirect_note = f" (redirected to {final_domain})" if final_domain != original_domain else ""

    if resp.status_code == 200:
        return {"name": name, "city": city, "url": url, "status": "OK", "detail": f"200{redirect_note}", "suggested_fix": None}

    suggested_fix = None
    try:
        discovered_url, platform, _token = discover_real_careers_url(url)
        if discovered_url and discovered_url != url:
            suggested_fix = f"{discovered_url}" + (f" (platform: {platform})" if platform else "")
    except Exception:
        pass  # discovery is best-effort here; a failure just means no suggestion, not a crash

    if resp.status_code in (403, 999):
        return {"name": name, "city": city, "url": url, "status": "BLOCKED", "detail": f"{resp.status_code}{redirect_note} — may just be anti-bot, not necessarily wrong", "suggested_fix": suggested_fix}
    elif resp.status_code == 404:
        return {"name": name, "city": city, "url": url, "status": "NOT_FOUND", "detail": f"404{redirect_note}", "suggested_fix": suggested_fix}
    else:
        return {"name": name, "city": city, "url": url, "status": "HTTP_ERROR", "detail": f"{resp.status_code}{redirect_note}", "suggested_fix": suggested_fix}


def run() -> None:
    companies = load_yaml(COMPANIES_FILE) + load_yaml(JOB_BOARDS_FILE)
    companies = [c for c in companies if c.get('city')=='Munich' and not excluded_source(c)]
    print(f"Checking {len(companies)} companies...\n")

    results = []
    for i, company in enumerate(companies, 1):
        result = check_one(company)
        results.append(result)
        print(f"[{i}/{len(companies)}] {result['status']:18} {result['name']}")
        time.sleep(0.1)  # be polite

    print("\n" + "=" * 70)
    by_status = {}
    for r in results:
        by_status.setdefault(r["status"], []).append(r)

    print("SUMMARY:")
    for status in ["OK", "BLOCKED", "NOT_FOUND", "CONNECTION_ERROR", "TIMEOUT", "SSL_ERROR", "HTTP_ERROR", "OTHER_ERROR", "NO_URL"]:
        if status in by_status:
            print(f"  {status}: {len(by_status[status])}")

    no_page_at_all = by_status.get("CONNECTION_ERROR", []) + by_status.get("NO_URL", [])
    other_broken = by_status.get("NOT_FOUND", []) + by_status.get("HTTP_ERROR", []) + by_status.get("TIMEOUT", []) + by_status.get("SSL_ERROR", []) + by_status.get("OTHER_ERROR", [])

    has_fix = [r for r in other_broken if r.get("suggested_fix")]
    needs_research = [r for r in other_broken if not r.get("suggested_fix")]

    if has_fix:
        print(f"\n{'=' * 70}")
        print(f"BROKEN WITH A SUGGESTED FIX ({len(has_fix)}) — discovery found a real link on the page:")
        for r in has_fix:
            print(f"  {r['name']} ({r['city']}): {r['url']}  [{r['status']}]")
            print(f"      -> suggested: {r['suggested_fix']}")

    if needs_research or no_page_at_all:
        combined = no_page_at_all + needs_research
        print(f"\n{'=' * 70}")
        print(f"BROKEN, NEEDS MANUAL RESEARCH ({len(combined)}) — no page to auto-discover from")
        print("(domain doesn't resolve at all, or nothing useful was found on the response):")
        for r in combined:
            print(f"  {r['name']} ({r['city']}): {r['url']}  [{r['status']}: {r['detail']}]")

    blocked = by_status.get("BLOCKED", [])
    if blocked:
        print(f"\n{'=' * 70}")
        print(f"BLOCKED ({len(blocked)}) — likely just anti-bot, probably fine (the real scraper uses a")
        print("real browser User-Agent and headless rendering as a last resort — check an actual")
        print("scrape run's log before assuming these are wrong):")
        for r in blocked:
            fix_note = f"  -> possible fix: {r['suggested_fix']}" if r.get("suggested_fix") else ""
            print(f"  {r['name']} ({r['city']}): {r['url']}{fix_note}")


if __name__ == "__main__":
    run()
'''

# Module: src/website.py
_SOURCES['website'] = r'''"""Static, readable job board. Javascript adds search and export, not job content."""
import datetime as dt
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from openpyxl import load_workbook
from src.matching import allowed_job, excluded_seniority, parse_posted, area_priority
from src.tracker import read_descriptions, job_identity, NEW_ROW_FILL
from src.sustainability import MATCH_TYPE

ROOT = Path(__file__).resolve().parent.parent
TRACKER_FILE = ROOT / 'data' / 'job_tracker.xlsx'
OUTPUT_FILE = ROOT / 'docs' / 'index.html'
CV_PROFILE_FILE = ROOT / 'config' / 'cv_profile.yaml'


def _records(wb):
    if 'Jobs' not in wb.sheetnames:
        return []
    descriptions = read_descriptions(wb)
    profile = (yaml.safe_load(CV_PROFILE_FILE.read_text(encoding='utf-8')) or {}) if CV_PROFILE_FILE.exists() else {}
    related_enabled = (profile.get('related_roles') or {}).get('enabled') is True
    rows = iter(wb['Jobs'].iter_rows())
    headers = [c.value for c in next(rows, [])]
    result = []
    for cells in rows:
        record = dict(zip(headers, (c.value for c in cells)))
        company, url = record.get('Company'), record.get('URL')
        loc, title = record.get('Location'), record.get('Job Title')
        if not title or (record.get('Match Type') != MATCH_TYPE and excluded_seniority(title)) or not allowed_job(dict(city=record.get('City'),company=company,url=url,location=loc)):
            continue
        if record.get('Match Type') == 'Related role' and not related_enabled:
            continue
        try:
            parsed = urlsplit(str(url or ''))
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                continue
        except ValueError:
            continue
        date = parse_posted(record.get('Job Posted'))
        result.append(dict(company=company or 'Employer unspecified', url=url, title=title, location=loc,
                           date=date.isoformat() if date else '', rank=area_priority(loc)[0],
                           new=getattr(getattr(cells[0].fill, 'start_color', None), 'rgb', None) == NEW_ROW_FILL.start_color.rgb,
                           track='sustainability' if record.get('Match Type') == MATCH_TYPE else 'pm',
                           category=(record.get('Match Reason') or '') if record.get('Match Type') == MATCH_TYPE else '',
                           description=descriptions.get(job_identity(company, url), '')))
    return sorted(result, key=lambda r: (not r['new'], -dt.date.fromisoformat(r['date']).toordinal() if r['date'] else 0,
                                         r['rank'], str(r['company']).casefold(), str(r['title']).casefold()))


def _card(job):
    e = lambda text: escape(str(text or ''), quote=True)
    badge = '<span class="badge">New to tracker</span>' if job['new'] else ''
    category = f'<p class="category">{e(job["category"])}</p>' if job['category'] else ''
    date = '<time datetime="{0}">{0}</time>'.format(e(job['date'])) if job['date'] else 'Unknown'
    desc = ('<div class="description-text" tabindex="0" aria-label="Captured job description">' + e(job['description']) + '</div>'
            if job['description'] else '<p class="muted">Description not captured. Check the original posting.</p>')
    return f"""<article class="job" data-new="{int(job['new'])}" data-track="{job['track']}">
      <div class="role">{badge}<h2>{e(job['title'])}</h2><p class="company">{e(job['company'])}</p>{category}
        <p class="location">{e(job['location'])}</p><p class="posted">Posted: {date}</p>
        <a class="original" href="{e(job['url'])}" target="_blank" rel="noopener noreferrer">Open original posting &nearr;</a></div>
      <section class="description" aria-label="Job description"><h3>Job description</h3>{desc}</section></article>"""


STYLE = """
:root{color-scheme:light dark;--bg:#f4f6fa;--surface:#fff;--ink:#172a38;--muted:#4b606f;--line:#cbd7df;--accent:#075e54;--soft:#eaf7f1}
*{box-sizing:border-box}[hidden]{display:none!important}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif}main,.header-inner{max-width:1320px;margin:auto;padding:0 24px}header{background:var(--surface);border-bottom:1px solid var(--line)}.header-inner{min-height:60px;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}.brand{font-weight:750}h1{font-size:clamp(26px,4vw,36px);margin:24px 0 2px;letter-spacing:-.03em}.intro,.muted,.location,.posted{color:var(--muted)}.intro{margin:0 0 18px;font-size:13px}.toolbar{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:12px;display:flex;gap:12px;align-items:end;flex-wrap:wrap}.search{display:grid;gap:4px;flex:1 1 270px;min-width:0;font-size:13px;font-weight:650}input[type=search],button{font:inherit;border:1px solid var(--line);border-radius:7px;min-height:40px;padding:7px 11px;background:var(--surface);color:var(--ink)}input[type=search]{width:100%}button{cursor:pointer}button:disabled{opacity:.6;cursor:default}.check{display:flex;align-items:center;gap:6px;min-height:40px}.export{background:var(--accent);color:var(--surface);border-color:transparent;font-weight:650}a{color:var(--accent)}a:focus-visible,button:focus-visible,input:focus-visible,[tabindex]:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:3px}.results{margin:14px 0 10px;color:var(--muted);font-size:13px}.jobs{display:grid;gap:10px}.job{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.8fr);gap:22px;border:1px solid var(--line);border-radius:12px;padding:15px 18px;background:var(--surface);overflow-wrap:anywhere}.role h2{font-size:18px;line-height:1.28;margin:0 0 5px}.role p{margin:3px 0;font-size:13px}.company{font-weight:650}.original{display:inline-block;margin-top:8px;font-size:13px;font-weight:650}.badge{display:inline-block;margin:0 0 6px;padding:1px 7px;border-radius:4px;color:var(--accent);background:var(--soft);font-size:11px;font-weight:700}.description{border-left:1px solid var(--line);padding-left:18px;min-width:0}.description h3{margin:0 0 6px;font-size:12px}.description p,.description-text{font-size:13px;margin:0}.description-text{white-space:pre-wrap;max-height:12rem;overflow:auto;scrollbar-gutter:stable;padding-right:6px}.description-text.expanded{max-height:none;overflow:visible}.description button{margin-top:7px;min-height:29px;font-size:12px;padding:3px 8px}.health-panel{max-width:1272px;margin:22px auto;padding:12px 18px;border:1px solid var(--line);border-radius:12px;background:var(--surface)}summary{cursor:pointer}.health-panel summary span{font-size:12px;color:var(--muted)}.scroll-wrap{overflow:auto;max-height:450px}table{border-collapse:collapse;font-size:12px}th,td{text-align:left;vertical-align:top;padding:6px 9px;border-bottom:1px solid var(--line)}td:last-child{min-width:270px;overflow-wrap:anywhere}.footnote{font-size:12px;color:var(--muted);margin:20px 0}
@media(max-width:700px){main,.header-inner{padding:0 13px}.toolbar{align-items:center}.job{grid-template-columns:1fr;gap:12px;padding:12px}.description{border-left:0;border-top:1px solid var(--line);padding:10px 0 0}.health-panel{margin:20px 13px}}@media(prefers-color-scheme:dark){:root{--bg:#10202a;--surface:#182c38;--ink:#eef5f8;--muted:#bed0da;--line:#46616f;--accent:#94ead0;--soft:#243e43}}
"""
STYLE += """
.track-controls{display:flex;flex-wrap:wrap;gap:8px;margin:16px 0}
.track-controls[hidden],.track-section[hidden]{display:none}
.track-controls button{font:inherit;font-weight:650;cursor:pointer;border:1px solid var(--line);border-radius:8px;background:var(--surface);color:var(--ink);padding:8px 12px}
.track-controls button[aria-pressed=true]{background:var(--soft);border-color:var(--accent);box-shadow:inset 0 -2px var(--accent)}
.track-controls button:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.track-section{margin:18px 0 30px}.track-section>h2{font-size:1.28rem;margin:0 0 7px}.category,.track-empty{color:var(--muted);font-size:.87rem}
"""
SCRIPT = """
(() => {
  const board = document.querySelector('#tracker');
  const cards = [...board.querySelectorAll('.job')];
  const query = board.querySelector('#query');
  const news = board.querySelector('#new-only');
  const reset = board.querySelector('#reset');
  const download = board.querySelector('#download');
  const count = board.querySelector('#result-count');
  const switches = [...board.querySelectorAll('[data-switch-track]')];
  const sections = [...board.querySelectorAll('[data-track-section]')];
  let track = 'pm';
  for (const button of switches) {
    button.addEventListener('click', () => {track=button.dataset.switchTrack;update();});
  }
  const norm = s => s.normalize('NFKD').replace(/\\p{M}/gu,'').toLowerCase();
  const text = (card, selector) => card.querySelector(selector)?.textContent.trim() || '';
  const index = cards.map(card => ({card, value:norm(['h2','.company','.location','.category','.description-text'].map(s=>text(card,s)).join(' '))}));
  function update() {
    const terms = norm(query.value.trim()).split(/\\s+/).filter(Boolean);
    let visible = 0;
    let total = 0;
    for (const button of switches) button.setAttribute('aria-pressed',String(button.dataset.switchTrack === track));
    for (const section of sections) section.hidden = section.dataset.trackSection !== track;
    for (const {card,value} of index) {
      if (card.dataset.track === track) total++;
      card.hidden = card.dataset.track !== track || (news.checked && card.dataset.new !== '1') || !terms.every(term => value.includes(term));
      if (!card.hidden) visible++;
    }
    count.textContent = `${visible} of ${total} jobs shown`;
    for (const section of sections) {
      const message = section.querySelector('.track-empty');
      if (!section.hidden) {
        message.hidden = visible !== 0;
        message.textContent = total ? 'No jobs match your filters. Try clearing them.' : 'No jobs tracked in this section yet. Check back after the next scrape.';
      }
    }
    download.disabled = visible === 0;
  }
  query.addEventListener('input',update);
  news.addEventListener('change',update);
  reset.addEventListener('click',()=>{query.value='';news.checked=false;update();query.focus();});
  for (const [i,card] of cards.entries()) {
    const body = card.querySelector('.description-text');
    if (!body) continue;
    body.id = `description-${i+1}`;
    const button = document.createElement('button');
    button.type = 'button'; button.textContent = 'Expand description';
    button.setAttribute('aria-controls', body.id);
    button.setAttribute('aria-expanded','false');
    button.addEventListener('click',()=>{
      const open = body.classList.toggle('expanded');
      button.textContent = open ? 'Collapse description' : 'Expand description';
      button.setAttribute('aria-expanded',String(open));
    });
    body.after(button);
  }
  download.addEventListener('click',()=>{
    const jobs=cards.filter(card=>!card.hidden).map(card=>({
      title:text(card,'h2'), company:text(card,'.company'), location:text(card,'.location'),
      posted_date:card.querySelector('time')?.dateTime || null, url:card.querySelector('.original').href,
      track:card.dataset.track, category:text(card,'.category') || null,
      new_to_tracker:card.dataset.new==='1', description:text(card,'.description-text') || null
    }));
    const blob=new Blob([JSON.stringify(jobs,null,2)+'\\n'],{type:'application/json;charset=utf-8'});
    const url=URL.createObjectURL(blob);
    const link=document.createElement('a'); link.href=url; link.download='munich-jobs-for-ai.json';
    board.append(link); link.click(); link.remove(); setTimeout(()=>URL.revokeObjectURL(url),1000);
  });
  board.querySelector('.toolbar').hidden=false;
  board.querySelector('.track-controls').hidden=false;
  update();
})();
"""


def generate(tracker_path=TRACKER_FILE, output_path=OUTPUT_FILE):
    tracker_path, output_path = Path(tracker_path), Path(output_path)
    records = []
    if tracker_path.exists():
        wb = load_workbook(tracker_path, read_only=True, data_only=True)
        try:
            records = _records(wb)
        finally:
            wb.close()
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%d %b %Y, %H:%M UTC')
    tracks = (('pm','PM jobs'),('sustainability','Sustainability & ESG jobs'))
    groups = {key: [r for r in records if r['track'] == key] for key, _ in tracks}
    controls, sections = [], []
    for key, label in tracks:
        roles = groups[key]
        label = escape(label)
        controls.append(f'<button type="button" data-switch-track="{key}" aria-controls="track-{key}" aria-pressed="{str(key == "pm").lower()}">{label} ({len(roles)})</button>')
        cards = ''.join(_card(r) for r in roles)
        empty = '<p class="track-empty"' + (' hidden' if roles else '') + '>No jobs tracked in this section yet.</p>'
        sections.append(f'<section class="track-section" id="track-{key}" data-track-section="{key}" aria-labelledby="heading-{key}"><h2 id="heading-{key}">{label}</h2>{empty}<div class="jobs">{cards}</div></section>')
    captured = sum(bool(r['description']) for r in records)
    new = sum(r['new'] for r in records)
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1"><title>Munich Job Tracker</title><style>{STYLE}</style></head>
    <body><header><div class="header-inner"><span class="brand">Job Tracker</span><a href="#scraper-health" id="health-link" hidden>Source health</a></div></header>
    <main id="tracker"><h1>Munich-area jobs</h1><p class="intro">{len(records)} tracked &middot; {new} new to the tracker &middot; {captured} with captured text<br>Page generated: {stamp}</p>
    <nav class="track-controls" aria-label="Job sections" hidden>{''.join(controls)}</nav>
    <div class="toolbar" hidden><label class="search" for="query">Search jobs and descriptions<input type="search" id="query" placeholder="Try a role, employer, or skill"></label>
    <label class="check"><input type="checkbox" id="new-only"> New only</label><button type="button" id="reset">Clear filters</button><button type="button" id="download" class="export">Download jobs for AI</button></div>
    <p id="result-count" class="results" aria-live="polite"></p>
    {''.join(sections)}<p class="footnote">Descriptions show the text captured by the scraper, without shortening it on this page. Some sources may provide only part of the posting. New means added in the latest tracker update. The tracker keeps postings up to 21 days old plus undated listings.</p></main>
    <script>{SCRIPT}</script></body></html>"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_suffix('.tmp')
    temporary.write_text(page, encoding='utf-8')
    temporary.replace(output_path)


if __name__ == '__main__':
    generate()
'''
class _BundledLoader(_abc.SourceLoader):
    def __init__(self, fullname):
        self.fullname = fullname

    def get_filename(self, fullname):
        return str(_Path(__file__).resolve().parent / (fullname.rsplit('.', 1)[-1] + '.py'))

    def get_data(self, path):
        name = _Path(path).stem
        if name not in _SOURCES:
            raise OSError('Unknown bundled source: ' + str(path))
        return _SOURCES[name].encode('utf-8')

    def path_stats(self, path):
        return {'mtime': 0, 'size': len(self.get_data(path))}

    def set_data(self, path, data):
        pass  # Never recreate individual source or bytecode files.

class _BundledFinder(_abc.MetaPathFinder):
    _tracker_bundle = __name__

    def find_spec(self, fullname, path=None, target=None):
        prefix = __name__ + '.'
        if fullname.startswith(prefix) and fullname[len(prefix):] in _SOURCES:
            loader = _BundledLoader(fullname)
            return _util.spec_from_file_location(fullname, loader.get_filename(fullname), loader=loader)
        return None

if not any(getattr(f, '_tracker_bundle', None) == __name__ for f in _sys.meta_path):
    _sys.meta_path.insert(0, _BundledFinder())
