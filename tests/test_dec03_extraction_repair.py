import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from src import diagnostics, extraction, main, matching, scrapers
from src.runtime import company_options
from src.source_quality import quality


class ExtractionRepair(unittest.TestCase):
    def setUp(self):
        scrapers.reset_headless_budget()
        self.addCleanup(scrapers.reset_headless_budget)

    def test_siemens_preserves_configured_search(self):
        company=next(c for c in main.load_yaml(main.COMPANIES_FILE)['companies'] if c['name']=='Siemens')
        with patch.object(scrapers,'scrape_generic',return_value=scrapers.SourceResult([],{'reader':'public_html','completion':'http_403'})) as generic, patch.object(scrapers,'_maybe_headless_upgrade',side_effect=lambda n,u,r:r):
            scrapers.scrape_company(company)
        generic.assert_called_once_with('Siemens',company['careers_url'])
        self.assertIn('42414=',company['careers_url'])

    def test_listing_timeout_reserves_details_and_preserves_partial(self):
        job={'title':'Project Manager','url':'https://example.com/job/1','location':'Munich'}
        with diagnostics.source_budget(2) as budget:
            def listing(company):
                diagnostics.checkpoint([job])
                time.sleep(.15)
                diagnostics.request_timeout()
                return [job]
            result=budget.listing_call(listing,{'listing_seconds':.05})
            self.assertTrue(budget.listing_interrupted)
            self.assertIsNone(result)
            self.assertEqual(budget.candidates,[job])
            self.assertFalse(budget.expired)
            self.assertGreater(budget.remaining(),.5)
            self.assertEqual(budget.call(lambda:'detail',phase='job_detail'),'detail')

    def test_cooperative_deadline_does_not_abort_pipeline(self):
        with diagnostics.source_budget(3) as budget:
            budget.enforced=False
            def deadline():raise diagnostics.SourceDeadline()
            self.assertEqual(budget.call(deadline,default='safe'), 'safe')
            self.assertTrue(budget.expired)

    def test_unverified_ats_failure_reaches_public_fallback(self):
        company={'name':'Employer','careers_url':'https://example.org/careers','ats':'smartrecruiters','board_token':'employer'}
        job={'url':'https://example.org/job/1','title':'Project Manager','location':'Munich'}
        recovered=scrapers.SourceResult([job],{'completion':'reported_total_reached','advertised_total':1})
        with patch.object(scrapers,'scrape_smartrecruiters',return_value=scrapers.SourceResult([],{'reader':'smartrecruiters_api','completion':'invalid_feed'})),patch.object(scrapers,'scrape_generic',return_value=recovered) as reader:
            self.assertEqual(len(scrapers.scrape_company(company)),1)
            reader.assert_called_once()

    def test_confirmed_empty_or_blocked_feed_not_retried(self):
        company={'name':'Employer','careers_url':'https://example.org/careers','ats':'smartrecruiters','board_token':'employer'}
        for stats in ({'reader':'smartrecruiters_api','completion':'reported_total_reached','advertised_total':0},{'reader':'smartrecruiters_api','completion':'http_429'}):
            with patch.object(scrapers,'scrape_smartrecruiters',return_value=scrapers.SourceResult([],stats)),patch.object(scrapers,'scrape_generic') as reader:
                self.assertEqual(scrapers.scrape_company(company).pagination,stats)
                reader.assert_not_called()

    def test_application_link_excluded_but_bmw_vacancy_preserved(self):
        self.assertFalse(extraction.is_vacancy_url('https://career5.successfactors.eu/careers?company=bmwag&career_job_req_id=202313&career_ns=job_application'))
        self.assertTrue(extraction.is_vacancy_url('https://www.bmwgroup.jobs/de/en/jobfinder/job-description-copy.202313.html'))

    def test_workday_preserves_additional_locations(self):
        data={'total':1,'jobPostings':[{'externalPath':'/job/Manager_R1','title':'Project Manager','locationsText':'2 Locations','locations':[{'city':'München','country':'DE'}, {'city':'Berlin','country':'DE'}]}]}
        response=SimpleNamespace(status_code=200,json=lambda:data,raise_for_status=lambda:None)
        with patch.object(scrapers,'_request',return_value=response),company_options({'max_pages':1}):
            result=scrapers.scrape_workday('Employer','https://tenant.wd1.myworkdayjobs.com/Careers')
        self.assertIn('München',result[0]['location'])
        self.assertEqual(matching.location_decision(result[0])['status'],'confirmed')
        self.assertEqual(result.pagination['completion'],'all_pages_fetched')

    def test_smartrecruiters_country_avoids_unnecessary_foreign_detail(self):
        rows=[{'id':'1','name':'Project Manager','location':{'city':'Unfamiliar City','country':'US'}}, {'id':'2','name':'Project Manager','location':{'city':'Unfamiliar City','country':'DE'}}, {'id':'3','name':'Project Manager','location':{'city':'London','country':'GB'},'additionalLocations':[{'city':'Munich','country':'DE'}]}]
        with patch.object(scrapers,'_safe_get',return_value=SimpleNamespace(json=lambda:{'content':rows,'totalFound':3})):
            result=scrapers.scrape_smartrecruiters('Employer','employer')
        self.assertEqual([matching.location_decision(j)['status'] for j in result],['outside','unconfirmed','confirmed'])

    def test_eightfold_exact_cap_completion_preserved(self):
        rows=[{'id':i,'title':'Project Manager','jobUrl':f'https://jobs.infineon.com/careers/job/{i}','location':'Munich'} for i in range(1,13)]
        responses=[SimpleNamespace(json=lambda:{'positions':rows[:10],'count':12}),SimpleNamespace(json=lambda:{'positions':rows[10:],'count':12})]
        with patch.object(scrapers,'scrape_html_board') as browser:
            result=scrapers.scrape_eightfold('Employer','https://jobs.infineon.com/careers','infineon.com',lambda *a,**k:responses.pop(0),max_pages=2)
        browser.assert_not_called()
        self.assertEqual(len(result),12)
        self.assertTrue(quality(result)['pagination_complete'])

    def test_multi_location_embedded_record(self):
        jobs=scrapers.json_records({'jobs':[{'title':'Project Manager','jobUrl':'https://example.org/job/123','locationsText':'Various','jobLocations':[{'city':'Munich','country':{'displayName':'Germany'}}]}]},'https://example.org/careers')
        self.assertEqual(matching.location_decision(jobs[0])['status'],'confirmed')
