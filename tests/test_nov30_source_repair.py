from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import yaml
from src import matching, scrapers
from src.onboard_company import propose

DESC = ('Lead cross-functional project delivery and manage governance, suppliers and risks. '
        'Create schedules, coordinate milestones, manage budgets and report progress to senior stakeholders.')


class SourceRepair(TestCase):
    def test_routes_target_boards_not_individual_jobs(self):
        rows = {r['name']: r for r in yaml.safe_load(Path('config/companies.yaml').read_text())['companies']}
        expected = {
            'Siemens Energy': 'jobs.siemens-energy.com/de_DE/jobs/SearchJobsGermany',
            'Webasto': 'jobs.webasto.com/?locale=de_DE',
            'Versicherungskammer Bayern': 'stellenangebote.vkb.de/',
            'Stadtwerke Muenchen': 'www.swm.de/karriere/jobboerse',
            'GEMA': 'jobs.gema.de/jobportal/gema/viewAusschreibungen.html',
            'Golding Capital Partners': 'recruiting.goldingcapital.com/',
            'Luxera Energy': 'join.com/companies/luxera-energy',
            'yoummday GmbH': 'www.yoummday.com/jobs/',
        }
        for name, route in expected.items():
            routes = {'https://' + route}
            statuses = {'replacement_route_github_pending'}
            if name == 'Siemens Energy':
                routes.add('https://jobs.omterra.com/de_DE/jobs/SearchJobsGermany')
                statuses.add('redirect_observed_scraper_pending_2026-12-02')
            self.assertIn(rows[name]['careers_url'], routes)
            self.assertIn(rows[name]['verification_status'], statuses)
            self.assertEqual(rows[name]['city'], 'Munich')

    def test_board_readers_accept_real_route_shapes_not_navigation(self):
        cases = (
            ('https://jobs.siemens-energy.com/de_DE/jobs/SearchJobsGermany', '/de_DE/jobs/FolderDetail/Project-Manager/297780'),
            ('https://stellenangebote.vkb.de/', '/offene-stellen/project-manager/8242bbb4-bde3-4e59-87db-a3cda43e111d'),
            ('https://www.swm.de/karriere/jobboerse', '/karriere/jobboerse?id=32255&decorative-slug'),
            ('https://jobs.gema.de/jobportal/gema/viewAusschreibungen.html', '/jobportal/gema/viewAusschreibung/2026-054.html'),
            ('https://recruiting.goldingcapital.com/', '/Project-Manager-de-j665.html'),
            ('https://join.com/companies/luxera-energy', '/companies/luxera-energy/16899964-project-manager'),
        )
        for board, detail in cases:
            with self.subTest(board=board):
                html = f'<a href="{detail}"><h3>Project Manager</h3><span class="job-location">Munich</span></a>'
                html += '<a href="/privacy">Privacy</a><a href="https://other.invalid' + detail + '">Other</a>'
                jobs = scrapers.repaired_board_cards(html,board)
                self.assertEqual([(j['title'], j['location'], j['posted_date']) for j in jobs], [('Project Manager','Munich','')])

    def test_siemens_energy_numeric_pagination_stays_within_search(self):
        url = 'https://jobs.siemens-energy.com/de_DE/jobs/SearchJobsGermany'
        html = ('<a href="/de_DE/jobs/HotJobs?folderOffset=10">1</a>'
                '<a href="/de_DE/jobs/searchJobsGermany/?folderOffset=20">2</a>')
        self.assertEqual(scrapers.next_link(html,url), 'https://jobs.siemens-energy.com/de_DE/jobs/searchJobsGermany/?folderOffset=20')

    def test_swm_takes_location_from_card_not_board(self):
        board = 'https://www.swm.de/karriere/jobboerse'
        html = '<a href="?id=32255&amp;slug"><h3>Project Manager</h3><p>Bauwesen / Mit Berufserfahrung / Unbefristet / Moosburg</p></a>'
        job, = scrapers.repaired_board_cards(html,board)
        self.assertEqual((job['location'],job['url']),('Moosburg',board+'?id=32255'))

    def test_greenhouse_visible_description_without_guessed_date(self):
        url = 'https://job-boards.eu.greenhouse.io/constellrgmbh/jobs/4957184101'
        html = f'<div><h1>Space Program Manager</h1><h2>Job description</h2><p>{DESC}</p><h2>Apply for this job</h2><form>Ignore me</form></div>'
        with patch.object(scrapers,'_safe_get',return_value=SimpleNamespace(url=url,text=html)):
            detail,_ = scrapers.fetch_job_details(url)
        self.assertEqual(detail['description'],DESC)
        self.assertNotIn('posted_date', detail)
        self.assertIsNotNone(matching.score_jobs([detail], {})[0]['relevance_score'])

    def test_celonis_detail_requires_same_id_and_ignores_update_date(self):
        route = 'https://boards-api.greenhouse.io/v1/boards/celonis/jobs/8037359003'
        payload = dict(id=8037359003,title='Lead Project Manager',content='&lt;p&gt;'+DESC+'&lt;/p&gt;',
                       updated_at='2026-11-28',location={'name':'Munich'})
        with patch.object(scrapers,'_safe_get',return_value=SimpleNamespace(json=lambda: payload)):
            detail,_ = scrapers.fetch_job_details(route)
            self.assertEqual(detail['description'],DESC)
            self.assertNotIn('posted_date',detail)
            payload['first_published']=(matching.today_local()-timedelta(days=1)).isoformat()
            self.assertEqual(scrapers.fetch_job_details(route)[0]['posted_date'],payload['first_published'])
            payload['id']+=1
            self.assertEqual(scrapers.fetch_job_details(route),({},''))

    def test_celonis_keeps_saved_tracker_url(self):
        page='https://careers.celonis.com/join-us/open-positions'
        data=dict(jobs=[dict(jobId=8037359003,title='Lead Project Manager',groupedLocation='Munich')],total=1)
        with patch.object(scrapers,'_safe_get',return_value=SimpleNamespace(json=lambda: data)):
            job,=scrapers.scrape_celonis('Celonis',page)
        self.assertEqual(job['url'], page+'/job-detail?jobId=8037359003')
        self.assertTrue(job['_detail_api_url'].endswith('/celonis/jobs/8037359003'))

    def test_audit_uses_configured_route(self):
        url='https://jobs.gema.de/jobportal/gema/viewAusschreibungen.html'
        with patch('src.onboard_company.discover_real_careers_url') as discover, patch('src.onboard_company.scrape_company',return_value=[]):
            entry,result=propose('GEMA',url,configured={'careers_url':url,'ats':'public_board'})
        discover.assert_not_called()
        self.assertEqual(entry['careers_url'],url)
        self.assertFalse(result['passes'])

    def test_yoummday_matches_card_location_not_search_page_locale(self):
        url='https://www.yoummday.com/jobs/'
        markup='<a href="?ashby_jid=5a298a6c-7fb1-4855-b20f-dbfa87425ede"><h3>Project Lead</h3><p>Project Operations \u2022 Berlin; Halle; Munich \u2022 Full time \u2022 Hybrid</p></a>'
        parsed = scrapers.extract_page(markup,url)
        self.assertEqual([(j['title'],j['location']) for j in parsed],[('Project Lead','Berlin; Halle; Munich')])
        self.assertEqual(scrapers.coverage_source('yoummday GmbH','https://www.yoummday.com/de/jobs/'),url)
