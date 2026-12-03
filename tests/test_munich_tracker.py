import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from openpyxl import Workbook, load_workbook
from src import main, matching, scrapers, tracker, website


class MunichTrackerTest(unittest.TestCase):
    profile = main.load_yaml(main.CV_PROFILE_FILE)
    candidate = dict(company='Test Employer', city='Munich', title='Senior Project Manager',
                     location='Munich', url='https://example.com/job/123', match_type='Direct match',
                     description=('Own end to end delivery and project planning, maintain the risk register and coordinate '
                                  'budget management, cross functional teams and vendor coordination. Lead platform '
                                  'implementation and process improvement for a grid operator in the energy sector. '
                                  'PMP preferred. Fluent German and solar PV experience are required.'))

    def test_scoring_and_missing_description(self):
        strong = dict(self.candidate)
        weak = dict(strong, description='Responsibilities: Maintain the office filing system and arrange shared desk allocation each week.')
        insufficient = dict(strong, description='This position covers general office administration.')
        missing = dict(strong, description='')
        matching.score_jobs([strong, weak, insufficient, missing], self.profile)
        self.assertGreater(strong['relevance_score'], weak['relevance_score'])
        self.assertIn('Required: German fluency', strong['relevance_notes'])
        self.assertIn('solar', strong['relevance_notes'])
        self.assertIn('supplier delivery', strong['relevance_evidence'])
        self.assertIsNone(insufficient['relevance_score'])
        self.assertIsNone(missing['relevance_score'])
        self.assertFalse(self.profile['related_roles']['enabled'])

    def test_scope_keeps_explicit_local_locations_only(self):
        for city in ('Munich', 'München / Hamburg', 'Karlsfeld', 'Eresing', 'Neubiberg'):
            self.assertTrue(matching.allowed_job(dict(self.candidate, location=city)), city)
        for city in ('Dubai', 'Abu Dhabi', 'Germany', '', 'Berlin'):
            self.assertFalse(matching.allowed_job(dict(self.candidate, location=city)), city)
        self.assertTrue(main.excluded({'name':'test', 'city':'UAE'}))
        self.assertTrue(main.excluded({'name':'test', 'city':'Munich', 'source_region':'UAE'}))
        self.assertTrue(main.excluded({'name':'test', 'city':'Berlin'}))

    def test_description_is_saved_and_published_without_scores(self):
        from bs4 import BeautifulSoup
        body = '=TEXT NOT A FORMULA\n' + ('Delivery in M\u00fcnchen: coordinate vendors.\n' * 1600) + '<img src=x onerror=alert(1)> END'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'job_tracker.xlsx'; page = Path(tmp)/'index.html'
            wb=Workbook(); ws=wb.active; ws.title='Jobs'
            ws.append(tracker.COLUMNS+['Relevance Score (1-10)', 'Relevance Evidence', 'Requirements to Check'])
            ws.append(['','Old UAE','Dubai','Project Manager','Dubai','https://example.com/job/124','','',7,'',''])
            wb.create_sheet('Abu Dhabi'); wb.save(path); wb.close()
            job = dict(self.candidate, description=body)
            unknown = dict(job, url='https://example.com/job/125', title='Programme Lead', description='')
            tracker.update_tracker(path,[job,unknown],related_roles_enabled=False)
            tracker.update_tracker(path,[dict(job,description='Short retry')],related_roles_enabled=False)
            with path.open('rb') as handle:
                wb=load_workbook(handle)
                self.assertNotIn('Abu Dhabi',wb.sheetnames)
                self.assertEqual(wb['Jobs'].max_row,3)
                self.assertEqual([c.value for c in wb['Jobs'][1]],tracker.COLUMNS)
                self.assertEqual(wb[tracker.DESCRIPTION_SHEET]['D2'].data_type, 's')
                self.assertEqual(tracker.read_descriptions(wb)[tracker.job_identity(job['company'],job['url'])],body)
                wb.close()
            website.generate(path,page)
            html=page.read_text(encoding='utf-8')
            soup=BeautifulSoup(html, 'html.parser')
            self.assertEqual(soup.select_one('.description-text').get_text(),body)
            self.assertFalse(soup.select('article img'))
            self.assertIn('Description not captured',html)
            self.assertNotIn('CV relevance',html)
            self.assertNotIn('Dubai',html)

    def test_pipeline_keeps_captured_description_and_does_not_score(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(main,'ROOT',Path(tmp)), \
             patch.object(main,'HEALTH_FILE',Path(tmp)/'health.json'), \
             patch.object(main,'scrape_company',return_value=[dict(self.candidate)]), \
             patch.object(main,'fetch_job_details',return_value=({},'')),patch.object(main.time,'sleep'):
            jobs,_,rows=main.scrape_all_any_city([{'name':'Test Employer','city':'Munich','careers_url':'https://example.com/jobs'}],self.profile)
        self.assertEqual(len(jobs),1)
        self.assertNotIn('relevance_score',jobs[0])
        self.assertEqual(jobs[0]['description'],self.candidate['description'])
        self.assertEqual(rows[0]['missing_descriptions'],0)

    def test_eu_greenhouse_uses_public_board(self):
        with patch.object(scrapers, 'scrape_html_board', return_value=[]) as reader:
            scrapers.scrape_greenhouse('enmacc','enmacc',eu=True)
        self.assertEqual(reader.call_args.args[1], 'https://job-boards.eu.greenhouse.io/enmacc')

    def test_eu_greenhouse_extracts_location_and_title_from_same_card(self):
        markup = '<a href="/constellrgmbh/jobs/123"><p class="body--medium">Space Program Manager</p><p class="body--metadata">Munich | Hybrid</p></a>'
        jobs = scrapers.extract_page(markup, 'https://job-boards.eu.greenhouse.io/constellrgmbh')
        self.assertEqual(len(jobs),1)
        self.assertEqual((jobs[0]['title'],jobs[0]['location']),('Space Program Manager','Munich | Hybrid'))

    def test_workday_rate_limit_pauses_details_for_same_host(self):
        from types import SimpleNamespace
        base = 'https://tenant.wd1.myworkdayjobs.com'
        scrapers.reset_headless_budget()
        self.addCleanup(scrapers.reset_headless_budget)
        with patch.object(scrapers.requests,'post',return_value=SimpleNamespace(status_code=429)) as post, patch.object(scrapers,'_safe_get') as get, patch.object(scrapers.time,'sleep'):
            result = scrapers.scrape_workday('Employer',base+'/Careers')
            self.assertEqual(result.pagination['completion'],'http_429')
            self.assertEqual(post.call_count, 3)  # Initial read plus two bounded retries.
            paused = scrapers.scrape_workday('Employer',base+'/Careers')
            self.assertEqual(paused.pagination['completion'], 'http_429_tenant_paused')
            self.assertEqual(scrapers.fetch_job_details(base+'/Careers/job/Munich/Manager'),({},''))
            self.assertEqual(post.call_count, 3)  # No additional request after the tenant is paused.
            get.assert_not_called()

    def test_affected_routes_are_included_in_audit(self):
        rows = {c['name']: c for c in main.load_yaml(main.COMPANIES_FILE)['companies']}
        for name in ('Constellr','yoummday GmbH','Munich Electrification','ARX Robotics'):
            allowed = {'replacement_route_github_pending'}
            if name == 'Constellr':
                allowed.add('replacement_web_checked_scraper_pending_2026-12-02')
            self.assertIn(rows[name]['verification_status'], allowed)

    def test_celonis_route_reads_feed_without_using_update_date(self):
        from types import SimpleNamespace
        from src.extraction import canonical_job_url
        rows = [dict(jobId=1, title='Project Manager', groupedLocation='Munich, Germany', updatedAt='2026-11-25'),
                dict(jobId=2, title='Program Manager', groupedLocation='Berlin, Germany')]
        company = next(c for c in main.load_yaml(main.COMPANIES_FILE)['companies'] if c['name']=='Celonis')
        with patch.object(scrapers,'_safe_get',return_value=SimpleNamespace(json=lambda: dict(jobs=rows,total=2))) as get:
            jobs = scrapers.scrape_company(company)
        get.assert_called_once_with('https://dxp-api.celonis.com/v1/jobs')
        self.assertEqual(jobs.pagination['completion'],'reported_total_reached')
        self.assertEqual(jobs[0]['location'],'Munich, Germany')
        self.assertFalse(jobs[0]['posted_date'])
        self.assertNotEqual(canonical_job_url(jobs[0]['url']),canonical_job_url(jobs[1]['url']))

    def test_celonis_incomplete_or_invalid_feed_is_not_marked_complete(self):
        from types import SimpleNamespace
        for payload, expected in ((dict(jobs=[],total=2),'feed_coverage_unverified'),
                                  (dict(jobs={}), 'invalid_feed')):
            with patch.object(scrapers,'_safe_get',return_value=SimpleNamespace(json=lambda: payload)):
                rows = scrapers.scrape_celonis('Celonis','https://careers.celonis.com/join-us/open-positions')
            self.assertEqual(rows.pagination['completion'],expected)

    def test_new_replacement_routes_are_in_existing_audit(self):
        companies = {c['name']: c for c in main.load_yaml(main.COMPANIES_FILE)['companies']}
        for name in ('Celonis','Fluence','TenneT','Linde'):
            self.assertEqual(companies[name]['verification_status'],'replacement_route_github_pending')
        self.assertIsNotNone(scrapers._WORKDAY_URL_RE.match(companies['Fluence']['careers_url']))

    def test_lever_keeps_qualification_and_additional_sections(self):
        from types import SimpleNamespace
        feed = [{'text':'Project Manager','hostedUrl':'https://jobs.lever.co/employer/123',
                 'descriptionBodyPlain':'Own programme delivery.',
                 'lists':[{'text':'Required qualifications','content':'<li>German C1</li><li>Five years of delivery</li>'}],
                 'additionalPlain':'Additional working conditions.'}]
        with patch.object(scrapers,'_safe_get',return_value=SimpleNamespace(json=lambda:feed)):
            job, = scrapers.scrape_lever('Employer','employer')
        self.assertIn('Required qualifications\n',job['description'])
        self.assertIn('German C1',job['description'])
        self.assertTrue(job['description'].endswith('Additional working conditions.'))
